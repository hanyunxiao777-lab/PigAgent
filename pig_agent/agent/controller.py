"""本地 Agent 控制器。预检、决策和执行分离，任何修订都必须单独确认。"""

from collections import Counter
from copy import deepcopy
from pathlib import Path
from time import monotonic, sleep

from ..clients.database import ReportCache
from pig_agent.domain.genotype_files import sha256
from pig_agent.domain.snapshot import load_snapshot, snapshot_id
from ..tools._common import digest
from pig_agent.agent.runtime.adapters import publication, read_artifact
from pig_agent.platform_core.artifacts import ArtifactStore, resolve, usable
from pig_agent.domains.breeding.adaptation import bind_inputs, verified_parameters
from pig_agent.agent.ingestion.catalog import Catalog
from pig_agent.agent.ingestion.inspection import fingerprint
from pig_agent.agent.planning.modes import expand, provenance, validate_grant
from pig_agent.agent.planning.planner import compile_steps, implementation_id, pending_rules
from pig_agent.agent.runtime.queue import queue_for
from pig_agent.agent.runtime.run_control import cancel
from .harness.recovery import commit
from .state import DEFAULT_WORKSPACE, TERMINAL, Store, log_event, token


def merge(original, patch):
    """递归应用补件。对象保留未改动键，数组整体替换，null 删除已有配置项。"""
    result = deepcopy(original)
    for k, v in patch.items():
        if v is None:
            result.pop(k, None)
        elif isinstance(result.get(k), dict) and isinstance(v, dict):
            result[k] = merge(result[k], v)
        else:
            result[k] = deepcopy(v)
    return result


def revise_request(original, patch):
    """合并方案参数，切换输入类型时重置旧来源，防止把档案编号和原件混合使用。"""
    request = merge(original, patch)
    sources = patch.get("inputs")
    if not isinstance(sources, dict):
        return request
    # 切换到另一数据集且未指定版本时，应读取该数据集的最新版本。
    # 仅给 version_id 时沿用原数据集。原件之间的补件仍保留未更改的来源配置。
    if "dataset_id" in sources:
        request["inputs"] = deepcopy(sources)
    elif "dataset_id" in original["inputs"] and sources.keys() - {"version_id"}:
        request["inputs"] = deepcopy(sources)
    elif "snapshot" in sources and sources["snapshot"] is not None:
        request["inputs"] = deepcopy(sources)
        if "source_dir" not in sources and "source_dir" in original["inputs"]:
            request["inputs"]["source_dir"] = original["inputs"]["source_dir"]
    elif "snapshot" in original["inputs"] and ("tables" in sources or "genotypes" in sources):
        request["inputs"] = deepcopy(sources)
        request["inputs"].pop("snapshot", None)
    return request


def reusable(previous, nodes, snapshot=None):
    """只从同工作空间的直接父运行取成功结果。上游有改动或损坏时下游也重新计算。"""
    matches = {}
    for key, node in nodes.items():
        step = previous.get(key, {})
        if (
            node["blocked"]
            or step.get("status") != "SUCCEEDED"
            or not usable(step)
            or step.get("excluded_dependencies")
            or step["key"] != node["key"]
            or any(ref not in matches for ref in node["needs"])
            or any(matches.get(ref, {}).get("sha256") != sha
                   for ref, sha in step.get("verified_inputs", {}).items())
        ):
            continue
        try:
            if snapshot is None:
                read_artifact(step["artifact"])
            else:
                resolve(step, snapshot, downstream=True)
        except (OSError, ValueError, KeyError):
            continue
        matches[key] = step["artifact"]
    return matches


class LocalAgent:
    """面向本地可信用户的编排接口。对象可跨进程重新创建，状态以工作空间为准。"""

    def __init__(self, workspace=DEFAULT_WORKSPACE, *, max_workers=2, config_path=None, _user_key=None):
        """限制每个运行同时启动的计算进程数，默认两个，确认后按该修订冻结。"""
        if type(max_workers) is not int or not 1 <= max_workers <= 16:
            raise ValueError("max_workers 必须为 1 到 16 的整数")
        self.store = Store(workspace, config_path=config_path, user_key=_user_key)
        self.report_cache = ReportCache(self.store.config, self.store.root)
        self.catalog = Catalog(self.store)
        from .planning.policies import PolicyCenter
        self.policies = PolicyCenter(self.store)
        self.max_workers = max_workers

    def inspect_dataset(self, inputs):
        """只读解析与来源核对，返回聚合覆盖和登记情况，不保存可运行的计划。"""
        info = self.catalog.read(deepcopy(inputs))[1]
        log_event(self.store.root, "dataset.inspected", animals=info["summary"]["animals"],
                  issues=len(info["issues"]))
        return info

    def import_dataset(self, inputs, *, dataset_id=None):
        """一次导入生成一个档案版本。传入数据集编号时保留旧版本并合并增量原件。"""
        return self.catalog.import_files(inputs, dataset_id)

    def draft_plan(self, request, *, evidence=None, authorization=None, suggestion=None, request_id=None,
                   reserved_plan_id=None, ordering=None):
        """预检并绑定档案版本，返回含范围、步骤、参数、复用清单及缺项的待确认方案。"""
        request = deepcopy(request)
        validate_grant(request, authorization)
        if authorization is not None:
            request.setdefault("preview", True)
        plan = self._draft(request, None, None, evidence, suggestion, authorization,
                           request_id=request_id,reserved_plan_id=reserved_plan_id, ordering=ordering)
        if authorization is not None:
            # 只有用户入口交来的当次授权才有效，修订、补件和新会话均不继承。
            self.confirm_plan(plan["plan_id"])
            return self.get_plan(plan["plan_id"])
        return plan

    def _draft(self, request, previous, parent, evidence=None, suggestion=None, authorization=None,
               *, request_id=None, strategy=None,reserved_plan_id=None, ordering=None):
        """按当前程序版本编译计划。确认前只归档数据，不启动分析或发布运行结果。"""
        inputs = request["inputs"]
        dataset, info = self.catalog.read(inputs)
        # 每个字段保留来源摘要，便于复核哪些值来自用户、技术推荐或程序默认。
        request.setdefault("mode", "recommended")
        request.setdefault("preview", True)
        original = previous or (self.store.read(parent["plan_id"], plan=True) if parent else {})
        revision = previous["revision"] + 1 if previous else 1
        suggested, proposals = suggestion or ({}, {})
        before = provenance(request, original.get("origins", {}), suggested, set(), revision)
        notes = expand(request, dataset)
        fields = provenance(request, {}, {}, set(), revision)
        origins = provenance(request, before, suggested, fields.keys() - before.keys(), revision)
        implementation = implementation_id()
        from .planning.policies import prepare
        task, policy = prepare(self.store, request)
        nodes = compile_steps(task, info, implementation, weights_file=self.store.paths.weights_file)
        plan_id = reserved_plan_id or token()
        # 同一份数据可服务多个分析任务。只改规则时复用版本，原件有变动时保留旧档案。
        base = previous or parent or {}
        meta = self.catalog.publish(dataset, info, inputs, dataset_id=base.get("dataset_id"), reuse=True)
        folder = self.catalog.folder(meta)
        sid = info["dataset_snapshot_id"]
        if "dataset_id" not in inputs:
            # 预检先校验用户的参数，执行图再固定到归档原件。确认时同时核对最初输入及归档。
            info["files"].update(meta["files"])
            info["sources"] = meta["sources"]
            if meta["sources"]:
                nodes = compile_steps(task, info, implementation, weights_file=self.store.paths.weights_file)
        same_version = parent and (parent.get("dataset_id"), parent.get("version_id")) == (
            meta["dataset_id"], meta["version_id"]
        )
        # 即使两个批次内容碰巧相同，结果中的档案引用也应指向用户实际选定的版本。
        cached = reusable(parent["steps"], nodes, sid) if same_version else {}
        blocked = {}
        for k, node in nodes.items():
            if node["blocked"]:
                blocked[k] = node["blocked"]
            elif any(ref in blocked for ref in node["needs"]) and (
                    not node.get("min_success") or
                    sum(ref not in blocked for ref in node["needs"]) < node["min_success"]):
                blocked[k] = "等待 " + ", ".join(ref for ref in node["needs"] if ref in blocked)
        diff = dict(
            reuse=list(cached),
            compute=[k for k in nodes if k not in blocked and k not in cached],
            blocked=blocked,
            removed=[k for k in parent["steps"] if k not in nodes] if parent else [],
        )
        from .harness.governance import limits
        quota = limits(self.store.config)
        if len(request.get("compare",{}).get("runs",[])) > quota["candidates"]:
            raise ValueError("候选方案数量超过 Harness 限制")
        if len([k for k in diff["compute"] if k != "ingest"]) > quota["attempts"]:
            raise ValueError("计划步骤超出计算预算，请缩小范围")
        plan = dict(
            protocol_version="1.0",
            limits=quota,
            objective=(strategy or {}).get("objective",original.get("objective","correlation")
                if original.get("request",{}).get("compare")==request.get("compare") else "correlation"),
            request_id=request_id, strategy=strategy,
            evidence=deepcopy(evidence or []),
            authorization=authorization,
            origins=origins,
            proposals=proposals,
            notes=notes,
            base_version=parent["version_id"] if parent else None,
            plan_id=plan_id,
            dataset_id=meta["dataset_id"],
            version_id=meta["version_id"],
            request=request,
            inspection=info,
            steps=nodes,
            changes=diff,
            pending_rules=pending_rules(request),
            implementation=implementation,
            dataset_snapshot_id=sid,
            max_workers=min(self.max_workers,quota["parallel"]),
            parent_run_id=parent["run_id"] if parent else None,
            cache=cached,
            staged_report=sha256(folder / "report.json"),
        )
        if nodes.get("pca", {}).get("adaptive"):
            notes.append("自动模式未指定主成分数，按质控后样本数减一、位点数和 2 的最小值拟合，无可用维度时停下。")
        if any(n.get("adaptive") == "qc_bounded_kaml_v1" for n in nodes.values()):
            notes.append("自动模式 KAML 未指定 top，取 5 与质控后位点数的较小值，不修改增权网格。")
        if nodes.get("compare", {}).get("input_policy"):
            notes.append("按共同训练名单选唯一最大的可比较组，保留最低成功数量；并列时请确认。")
        if ordering is not None:
            # The callback receives a copy and can only rank existing calculations.
            order = ordering(deepcopy(nodes), list(diff["compute"]))
            if any(key not in diff["compute"] or type(rank) is not int or not 0 <= rank < 128
                   for key, rank in order.items()):
                raise ValueError("专业工具优先级无效")
            plan["agent_order"] = order
        if policy:
            plan["business_policy"] = policy
        plan["plan_hash"] = digest(plan)
        commit(self, plan, previous)
        return self.get_plan(plan_id)

    def get_plan(self, plan_id):
        """展示已保存的具体修订。每个 plan_id 只标识一次不可变的修订。"""
        plan = self.store.read(plan_id, plan=True)
        run_id = self.store.confirmed(plan_id)
        plan["latest_plan_id"] = self.store.latest(plan["family"])
        plan["status"] = (
            "CONFIRMED"
            if run_id
            else ("AWAITING_CONFIRMATION" if plan_id == plan["latest_plan_id"] else "SUPERSEDED")
        )
        plan["run_id"] = run_id
        return plan

    def revise_plan(self, plan_id, patch, *, evidence=None, suggestion=None, request_id=None, ordering=None):
        """修改尚未启动的方案。新修订产生新 ID，旧修订不能再启动。"""
        old = self.store.read(plan_id, plan=True)
        if self.store.confirmed(plan_id):
            raise ValueError("已确认的方案请通过 resume_run 调整")
        parent = self.get_run(old["parent_run_id"]) if old["parent_run_id"] else None
        return self._draft(
            revise_request(old["request"], patch),
            old,
            parent,
            evidence if evidence is not None else old.get("evidence"), suggestion,
            request_id=request_id, ordering=ordering,
        )

    def resume_run(self, run_id, patch=None, *, evidence=None, suggestion=None, request_id=None, strategy=None, ordering=None):
        """从已结束的运行产生续跑草案。新数据或业务规则只影响新运行。"""
        parent = self.get_run(run_id)
        if parent["status"] not in TERMINAL:
            raise ValueError("运行仍在进行，请等待结束或先停止")
        old = self.store.read(parent["plan_id"], plan=True)
        request = revise_request(old["request"], patch or {})
        if not patch or "inputs" not in patch:
            # 只改规则时从已确认版本续跑，不依赖上传时的外部临时文件仍然存在。
            request["inputs"] = {k: parent[k] for k in ("dataset_id", "version_id")}
        return self._draft(
            request,
            None,
            parent,
            evidence if evidence is not None else old.get("evidence"), suggestion,
            request_id=request_id, strategy=strategy, ordering=ordering,
        )

    def evidence(self, run_id):
        from .evidence import build
        return build(self, run_id)

    def trial_plan(self, run_id, evidence_id, objective="correlation", *, request_id=None):
        from .trials import draft_patch
        from .harness.governance import limits
        center = self.evidence(run_id)
        if center["id"] != evidence_id or not center["trial"].get("additional") or objective not in ("correlation","mae","rmse"):
            raise ValueError("请选择已核验的验证结果和支持的主指标")
        if center["implementation"] != implementation_id():
            raise ValueError("程序版本已变化，请先重新预检")
        old = self.store.read(center["plan_id"], plan=True)
        patch = draft_patch(old,limits(self.store.config)["candidates"],self.get_run(run_id))
        return self.resume_run(run_id,patch,request_id=request_id,strategy=dict(evidence=evidence_id,objective=objective,
            title="并行模型试算", reason="使用相同验证划分比较候选，确认后启动"))

    def propose_strategy(self, run_id, evidence_id, strategy_id, *, request_id=None):
        center = self.evidence(run_id)
        item = next((s for s in center["strategies"] if s["id"] == strategy_id), None)
        if center["id"] != evidence_id or not item or not item["patch"]:
            raise ValueError("策略已变化或仅供人工复核，请重新加载证据")
        if center["implementation"] != implementation_id():
            raise ValueError("计算版本已变化，请重新预检")
        return self.resume_run(run_id, item["patch"], request_id=request_id, strategy=dict(
            id=strategy_id, evidence=evidence_id, reason=item["reason"], title=item["title"]))

    def _prepare(self, plan):
        """核对不可变输入和缓存。任何摘要变化都要求重新预检，禁止静默扩大重算范围。"""
        if (
            digest({k: v for k, v in plan.items() if k not in ("family", "revision", "plan_hash")})
            != plan["plan_hash"]
        ):
            raise ValueError("方案摘要不一致")
        if plan.get("strategy") and self.evidence(plan["parent_run_id"])["id"] != plan["strategy"]["evidence"]:
            raise ValueError("策略依据已变化，请重新生成草案")
        if implementation_id() != plan["implementation"]:
            raise ValueError("程序或模型依赖已变化，请重新预检")
        for path, checksum in plan["inspection"]["files"].items():
            if fingerprint(path) != checksum:
                raise ValueError(f"来源已变化，请重新预检 {path}")
        sid = plan["dataset_snapshot_id"]
        meta = self.catalog.metadata(plan["dataset_id"], plan["version_id"])
        folder = self.catalog.folder(meta)
        if (
            sha256(folder / "report.json") != plan["staged_report"]
            or snapshot_id(load_snapshot(folder / "pig_records.json")) != sid
        ):
            raise ValueError("预检快照已变化")
        steps = {}
        from .harness.governance import limits, worker_limits
        current_limits = limits(self.store.config)
        frozen = plan.get("limits") or current_limits
        effective = {key:min(value,current_limits[key]) for key,value in frozen.items()}
        if len(plan["request"].get("compare",{}).get("runs",[])) > effective["candidates"]:
            raise ValueError("候选数量超过当前 Harness 预算")
        from pig_agent.domains.breeding.plugins import CAPABILITIES
        for key, node in plan["steps"].items():
            CAPABILITIES.check_binding(node)
            stage = {k: node[k] for k in ("tool_id", "goal", "needs", "key")}
            if "max_expected_inbreeding" in (node.get("review") or {}):
                stage["relationship_scale"] = node["params"]["scale"]
            for rule in ("adaptive", "training_gate", "input_policy", "decision_rules", "capability"):
                if rule in node:
                    stage[rule] = node[rule]
            if key in plan.get("agent_order", {}):
                stage["agent_priority"] = plan["agent_order"][key]
            if node.get("min_success"):
                stage["min_success"] = node["min_success"]
            stage.update(status="PENDING", issues=[], review=node.get("review"))
            stage["limits"] = worker_limits(self.store.config,node["tool_id"],effective)
            if node["blocked"]:
                stage.update(status="BLOCKED", issues=[node["blocked"]])
            elif key in plan["cache"]:
                artifact = plan["cache"][key]
                cached_path = Path(artifact["path"])
                if sha256(cached_path) != artifact["sha256"]:
                    raise ValueError(f"{key} 缓存摘要已变化，请重新预检")
                stage.update(publication(cached_path, node, sid), reused_from=plan["parent_run_id"])
                stage["verified_inputs"] = {ref: plan["cache"][ref]["sha256"] for ref in node["needs"]}
            elif key == "ingest":
                stage.update(publication(folder / "report.json", node, sid))
            steps[key] = stage
        for step in steps.values():
            if step.get("reused_from"):
                step["input_ports"] = bind_inputs(step, steps, sid)
                if step.get("adaptive"):
                    step["effective_parameters"] = verified_parameters(step, steps, step["summary"])
        return steps

    def confirm_plan(self, plan_id, *, wait=False, timeout=None):
        """唯一启动入口。确认不可变的修订号，重复调用返回同一运行，默认后台执行。"""
        run_id = self.store.confirmed(plan_id)
        queue = None
        if not run_id:
            plan = self.store.read(plan_id, plan=True)
            steps = self._prepare(plan)
            # 先检查队列配置。运行与 outbox 同事务提交，短暂断线可由消费者补投。
            queue = queue_for(self.store)
            run_id, _ = self.store.create_run(plan, steps)
        if self.store.read(run_id)["status"] == "QUEUED":
            from pig_agent.agent.runtime.queue import SchedulingUnavailable
            try:
                (queue or queue_for(self.store)).add(self.store.user_key or "cli", run_id)
            except SchedulingUnavailable:
                # Durable confirmation stays queued; dispatches and outbox recover when Redis returns.
                pass
        return self.wait(run_id, timeout=timeout) if wait else self.get_run(run_id)

    def get_run(self, run_id):
        """从业务库查询进度和交付结果。查询不依赖 Redis，也不会启动计算。"""
        run = self.store.read(run_id)
        # 计数和交付清单由同一次只读快照生成，避免并发完成导致各处显示不一致。
        run["progress"] = dict(Counter(s["status"] for s in run["steps"].values()))
        run["delivered"] = [k for k, s in run["steps"].items() if s["goal"] and s.get("deliverable")]
        run["unresolved"] = {
            k: s["issues"] for k, s in run["steps"].items() if s["status"] in ("BLOCKED", "FAILED")
        }
        return run

    def watch(self, run_id, interval=0.25):
        """只在版本变化时交付运行进度，直到终态。停止消费不会撤销计算。"""
        if not 0.05 <= interval <= 60:
            raise ValueError("轮询间隔应在 0.05 至 60 秒之间")
        version = 0
        while True:
            run = self.get_run(run_id)
            if run["version"] != version:
                version = run["version"]
                yield run
            if run["status"] in TERMINAL:
                return
            sleep(interval)

    @property
    def artifacts(self):
        return ArtifactStore(self.store)

    def query_results(self, run_id, step=None):
        """无步骤名时列出已发布的交付内容。指定步骤时核验摘要并读取完整报告。"""
        run = self.get_run(run_id)
        steps = run["steps"]
        if step is None:
            return {k: v for k, v in steps.items() if v.get("deliverable")}
        if step not in steps or not steps[step].get("artifact"):
            raise ValueError(f"{step} 尚未发布报告")
        return resolve(steps[step], run["dataset_snapshot_id"], cache=self.report_cache)

    def review_execution(self, run_id):
        """显式请求模型复核。重读本账号的发布产物，禁止对摘要不一致的结果出报告。"""
        from .execution import interpret, amendment
        from .dialogue.react import Conversation
        from .observability import TurnTrace
        from pig_agent.clients.llm import LLMClient
        run = self.get_run(run_id)
        if run["status"] not in TERMINAL:
            raise ValueError("请等待本次运行结束")
        center = self.evidence(run_id)
        with LLMClient(self.store.config, max_retries=0) as client:
            session = Conversation(self, run_id=run_id, client=client)
            session._trace = TurnTrace(session)
            report = interpret(session, run)
            report.update(evidence_id=center["id"], lineage=center["lineage"], strategies=center["strategies"],
                          trial=center["trial"])
            meta = self.catalog.metadata(run["dataset_id"], run["version_id"])
            report["amendment"] = amendment(run, session.plan, report, meta.get("sample"))
            trace = session._trace.finish(None, None)
            report["governance"]["model_budget"] = trace["budget"]
            report["trace"] = {k: trace[k] for k in ("llm_calls", "ms", "input_tokens", "output_tokens")}
            report["errors"] = [s["error"] for s in trace["spans"] if s.get("error")]
            return report

    def cancel_run(self, run_id):
        """按运行号幂等停止。已交付结果保留，活动进程由监督器收回。"""
        cancel(self.store, run_id)
        return self.get_run(run_id)

    def wait(self, run_id, *, timeout=None):
        """等待指定运行结束。查询超时只结束等待，不会隐式取消后台作业。"""
        start = monotonic()
        while True:
            run = self.get_run(run_id)
            if run["status"] in TERMINAL:
                return run
            if timeout is not None and monotonic() - start >= timeout:
                raise TimeoutError(f"运行仍在进行 {run_id}")
            sleep(0.1)
