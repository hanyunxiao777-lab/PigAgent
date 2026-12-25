"""请求级主管图。图内只传递路由元数据，业务对象始终留在当前会话。"""
import re
from dataclasses import dataclass, field
from functools import lru_cache
from time import perf_counter
from typing import TYPE_CHECKING, TypedDict, Annotated
from operator import or_
from copy import deepcopy
from contextvars import Context
from pathlib import Path
from hashlib import sha256
import json
from types import SimpleNamespace
from pig_agent.domains.breeding.plugins import CAPABILITIES
from .followup import role_feedback, feedback, resolve, changes, add_checks
from .reasoning import agent_graph, propose, ROLES
from ..harness import turn_ledger as ledger
from .replanning import amend
from .review import PASS, adjudicate, limited_goals, verified_context
from pig_agent.agent.contracts import build_report
from pig_agent.agent.state import write_json


def progress(session, phase, active=(), done=(), replans=0):
    scope = getattr(session, "checkpoint_scope", None)
    if scope:
        key, revision = scope
        try:
            folder = Path(session.agent.store.root) / "checkpoints"
            folder.mkdir(parents=True, exist_ok=True)
            write_json(folder / (key + ".json"), dict(revision=revision, phase=phase,
                       active=list(active), done=list(done), replans=replans))
        except OSError:
            pass

SPECIALISTS = {role: CAPABILITIES.agent(role).run for role in CAPABILITIES.agents}

from langgraph.types import Send
from pig_agent.platform_core.protocol import TaskRequest, TaskRequestMessage, TaskResult, TaskResultMessage
from pig_agent.platform_core.sdk import AgentRegistry, AgentSpec
from pig_agent.platform_core.artifacts import inline_reference
from pig_agent.domains.breeding.tool_catalog import CALCULATIONS
from langgraph.graph import END, START, StateGraph
from langgraph.runtime import Runtime

if TYPE_CHECKING:
    from pig_agent.agent.dialogue.react import Conversation


@dataclass
class Turn:
    session: "Conversation"
    text: str
    result: dict = field(default_factory=dict)
    data: dict | None = None
    info: dict | None = None
    search: dict | None = None
    issues: list = field(default_factory=list)
    requests: dict = field(default_factory=dict)
    tool_goals: dict = field(default_factory=dict)
    dependencies: dict = field(default_factory=dict)
    feedback: dict = field(default_factory=dict)
    intent: str = ""
    intelligent: bool = False
    roles: dict = field(default_factory=dict)


class GraphState(TypedDict):
    ledger: Annotated[dict, ledger.merge]
    contract: dict
    amendments: list
    reopen: list
    intent: str
    execution: dict
    evidence_id: str
    plan_diff: dict
    request_id: str
    port_version: int
    context_id: str
    route: str
    domains: list[str]
    status: str
    tasks: dict[str, str]
    results: Annotated[dict, or_]
    task_messages: Annotated[dict, or_]
    dependencies: dict[str, list[str]]
    waves: list[list[str]]
    negotiation_log: list[dict]
    planner: str
    replans: int
    blocked: list[str]
    requests: dict
    tool_goals: dict
    snapshot: str
    local: Annotated[dict, or_]
    resumed: bool
    roles: dict[str, str]


DOMAINS = {
    "quality": r"质控|异常|缺失|离群|校正|冲突|质量控制|查重|系谱检查",
    "genomics": r"基因|芯片|位点|填充|PCA|主成分|群体结构|SNP",
    "modeling": r"模型|训练|参数优化|交叉验证",
    "breeding": r"选配|选种|选留|育种值|指数|淘汰|后备|遗传评估|配种|核心群更新",
    "report": r"报告|结果|解读|归因",
}
READ = re.compile(r"只读|只看|仅查看|不要(?:生成|起草|修改|执行)|仅解释|只解释|只查|只检查|只想了解|仅咨询|先别起草")
QUESTION = re.compile(r"什么是|是什么|什么意思|原理|为何|为什么|如何|怎么|解释|介绍")
ACTION = re.compile(r"起草|生成方案|出方案|安排|继续|再做|并做|执行|修复|改成|改为|帮我做|帮我跑")


def decide(text, *, bound, run, previous=None):
    domains = [key for key, pattern in DOMAINS.items() if re.search(pattern, text, re.I)]
    mixed = re.search(r"(?:然后|接着|再|并|[，,；;。])\s*(?:帮我)?(?:分析|检查|推荐|跑|做|执行|生成)", text)
    question = QUESTION.search(text) and not ACTION.search(text) and not mixed
    if run:
        route = "diagnosis" if not READ.search(text) and re.search("修复|调整|修改|重跑|重新|起草|改为|改成", text) else "review"
    elif previous == "knowledge" and re.search(r"^(那呢|那它|它的|继续讲|举个例子|再解释|能举例|详细点)", text) and not ACTION.search(text):
        route = "knowledge"
    elif not bound and not question and (mixed or re.search("帮我分析|检查这批|^做|^跑|起草|出方案|帮我做|帮我跑|生成方案", text)):
        route = "missing_input"
    elif not bound or (question and not re.search("本批|这批|当前|档案|数据集|本次|我的|这份|方案|结果", text)):
        route = "knowledge"
    elif question or READ.search(text) or re.search("查看|检查一下|查一下|有多少|能否|是否", text) and not ACTION.search(text):
        route = "inspect"
    else:
        route = "planning"
    return {"route": route, "domains": domains or (["knowledge"] if route == "knowledge" else [])}


def split_tasks(text, decision):
    if decision["route"] == "knowledge":
        return {"knowledge": text}
    if decision["route"] in {"review", "diagnosis", "missing_input"}:
        return {}
    tasks = {}
    for clause in re.split(r"[，,。；;？?]|然后|再帮我|接着|并(?=检查|分析|推荐|做)|再(?=检查|分析|推荐|做)", text):
        if not clause or re.match(r"\s*(不要|不用|跳过|不做|别做|无需)", clause):
            continue
        if QUESTION.search(clause) and not re.search("本批|这批|当前|我的|档案|结果", clause):
            tasks["knowledge"] = (tasks.get("knowledge", "") + " " + clause).strip()
            continue
        for name, pattern in DOMAINS.items():
            if name in SPECIALISTS and re.search(pattern, clause, re.I):
                tasks[name] = (tasks.get(name, "") + " " + clause).strip()
    return tasks


def build_graph(saver=None):
    def supervise(state, runtime: Runtime[Turn]):
        session, text = runtime.context.session, runtime.context.text
        started = perf_counter()
        decision = decide(text, bound=bool(session.request), run=bool(session.run_id), previous=session.last_route)
        tasks = split_tasks(text, decision)
        turn = runtime.context
        planner = "rules"
        if session.harness.contract.path == "direct":
            decision.update(route="review", domains=[])
            tasks = {}
            planner = "direct"
        elif session.policy.llm_supervisor and decision["route"] != "missing_input":
            if session.client is None:
                from pig_agent.clients import LLMClient
                session.client = LLMClient(session.config, max_retries=0)
            turn.feedback = feedback(session)
            plan = propose(turn)
            planner = "fallback"
            if plan:
                route, proposed, deps, roles, tool_goals = plan
                if not session.request and set(roles.values()) - {"knowledge"}:
                    decision["route"], tasks = "missing_input", {}
                elif route != "knowledge" or set(roles.values()) == {"knowledge"}:
                    tasks, turn.dependencies = proposed, deps
                    turn.roles, turn.tool_goals = roles, tool_goals
                    turn.intelligent, planner = True, "llm"
                    if not session.request or set(roles.values()) == {"knowledge"}:
                        route = "knowledge"
                    elif session.harness.contract.read_only or (decision["route"] in {"inspect", "knowledge"}
                            and not set(session.harness.contract.required) & {"plan","comparison_draft"}):
                        route = "inspect"
                    route = resolve(turn, route, session.harness.contract.read_only)
                    if session.run_id and session.harness.contract.read_only:
                        route = "review" if route != "knowledge" else route
                    if route == "diagnosis":
                        add_checks(turn, tasks)
                    decision.update(route=route, domains=list(dict.fromkeys(roles.values())))
        if session.harness.contract.draft_only or session.harness.contract.read_only:
            session.authorization = None
        if session.harness.contract.read_only and decision["route"] in {"planning", "diagnosis"}:
            decision["route"] = "review" if session.run_id else "inspect"
        if session.run_id and planner == "fallback":
            decision["route"] = "review"
        decision["intent"] = turn.intent or {"knowledge":"ANSWER", "inspect":"INSPECT", "review":"REVIEW",
            "diagnosis":"MODIFY", "planning":"MODIFY" if session.plan else "CREATE"}.get(decision["route"], "CLARIFY")
        decision["execution"] = turn.feedback
        decision["evidence_id"] = session.followup_evidence_id
        if getattr(turn, "recover_read_only", False) and decision["route"] in {"planning","diagnosis"}:
            decision["route"] = "review" if session.run_id else "inspect"
        if not turn.intelligent:
            turn.dependencies = {name: [] for name in tasks}
            if planner == "fallback" and decision["route"] == "planning":
                decision["route"] = "inspect"
        turn.roles = turn.roles if turn.intelligent else {task: task for task in tasks}
        if session.harness.contract.quality_first and session.request:
            qc = [k for k, role in turn.roles.items() if role == "quality"]
            if not qc and len(tasks) < 16:
                key = "quality_gate"
                while key in tasks:
                    key += "_"
                tasks[key] = "先检查表型与数据质量"
                turn.roles[key] = "quality"
                turn.dependencies[key] = []
                qc.append(key)
            if not session.harness.contract.valid_order(turn.roles, turn.dependencies):
                for key, role in turn.roles.items():
                    if role in {"modeling", "breeding"} and not set(qc).intersection(turn.dependencies[key]):
                        turn.dependencies[key].extend(qc)
            from pig_agent.platform_core.dispatch import validate_dag
            if not qc or not validate_dag(turn.dependencies):
                decision["route"], tasks = "missing_input", {}
                turn.roles, turn.dependencies = {}, {}
        roles = set(turn.roles.values())
        if decision["route"] == "planning" and "quality" in roles and not roles - {"quality", "knowledge"}:
            if re.search("表型|缺失|异常|离群|逻辑冲突|校正|系谱|数据质控", text):
                decision["route"] = "inspect"
        session._trace.record("supervisor", started, route=decision["route"], domains=decision["domains"],
                              intent=decision["intent"])
        turn.requests = tasks
        if roles - {"knowledge"}:
            try:
                data, info = session.agent.catalog.read(deepcopy(session.request["inputs"]))
                if session.run_id and info.get("dataset_snapshot_id") != session.plan.get("dataset_snapshot_id"):
                    raise ValueError("运行与档案快照不匹配")
                if isinstance(data, dict) and isinstance(info, dict):
                    turn.data, turn.info = data, info
            except (ValueError, OSError, KeyError, TypeError):
                pass
        return {**ledger.checkpoint(session), **decision, "tasks": {name: "requested" for name in tasks}, "status": "routed",
                "dependencies": dict(turn.dependencies), "requests": dict(tasks), "roles": turn.roles, "tool_goals": dict(turn.tool_goals),
                "snapshot": (turn.info or {}).get("dataset_snapshot_id", ""),
                "waves": [], "replans": 0, "blocked": [], "planner": planner}

    def specialist(packet, runtime: Runtime[Turn]):
        message = TaskRequestMessage.model_validate(packet["message"])
        task_id = message.task_id
        name = message.payload.agent
        registry = AgentRegistry(
            (AgentSpec(role, ROLES[role], frozenset({"breeding.preflight"}),
                       frozenset(tool.name for tool in CALCULATIONS.values() if tool.owner == role)),
             handler) for role,handler in SPECIALISTS.items()
        )
        branch = SimpleNamespace(search=None, issues=[])
        started = perf_counter()
        turn = runtime.context
        from pig_agent.platform_core.lifecycle import Lifecycle
        lifecycle = Lifecycle(emit=lambda event: turn.session._trace.record(
            "lifecycle", perf_counter(), task_id=task_id, event=event))

        def run_agent(handler):
            if name != "knowledge" and turn.data is None:
                return {"status": "needs_input"}
            upstream = {}
            snapshot = (turn.info or {}).get("dataset_snapshot_id") or message.request_id
            if set(message.payload.inputs) != set(message.payload.depends_on):
                raise ValueError("分派任务缺少依赖端口")
            for key, binding in message.payload.inputs.items():
                source = TaskResultMessage.model_validate(packet["upstream"][key])
                if (binding.from_task != key or binding.port != "facts" or source.task_id != key
                        or source.request_id != message.request_id or source.context_id != message.context_id
                        or source.payload.execution != "succeeded" or source.payload.fact != "verified"):
                    raise ValueError("前置任务不属于当前请求或未核验")
                facts = verified_context({key: source.payload.summary})[key]
                expected = inline_reference(facts["agent"], snapshot, facts)
                if source.payload.ports["facts"].model_dump() != expected:
                    raise ValueError("前置事实与快照或内容摘要不一致")
                upstream[key] = facts
            job = SimpleNamespace(text=message.payload.goal)
            if name == "knowledge":
                job.search = turn.session._search if turn.session.kb is not None else None
            else:
                job.data, job.info = turn.data, turn.info
            if name in {"genomics", "breeding"}:
                if turn.intelligent:
                    job.goals = message.payload.parameters.get("goals", [])
                from pig_agent.agent.workflow.requirements import requirements
                job.check = lambda goal: requirements(turn.session.agent, turn.session.request, goal,
                                                       inspected=(turn.data, turn.info))
            def run():
                output = dict(handler(job))
                if name == "knowledge":
                    branch.search = output.pop("evidence", None)
                if name == "quality":
                    branch.issues = output.pop("examples")
                return output

            result = {"status": "checked"}
            if turn.intelligent:
                def context():
                    if name == "knowledge":
                        return {"retrieval_enabled": job.search is not None, "question": job.text}
                    from pig_agent.agent.dialogue.react import safe_inspection
                    return safe_inspection(turn.info)

                ctx = SimpleNamespace(session=turn.session, turn=branch, job=job, run=run, context=context,
                                      task_id=task_id, lifecycle=lifecycle,
                                      observations=dict(goal=job.text, upstream=upstream), result=result)
                if turn.feedback and name != "knowledge":
                    ctx.observations["execution"] = role_feedback(name, turn.feedback)
                if packet.get("recheck"):
                    ctx.rechecks = packet["recheck"].get("checks", [])
                    ctx.observations["recheck"] = {"proposals": packet["recheck"]["proposals"]}
                hints = turn.session._trace.context.memory(turn.session, name)
                if hints:
                    ctx.observations["historical_hints"] = hints
                # 子图仅使用显式上下文，避免继承父图的同步写入器和任务命名空间。
                reviewed = Context().run(agent_graph(name).invoke, {"used": []},
                                         config={"recursion_limit": 40}, context=ctx)
                result.update(verdict=reviewed["verdict"], actions=reviewed["used"])
                ctx.negotiation.finalize(reviewed.get("peer_response"))
                if result["verdict"] == "blocked" and "verification" not in result:
                    from .reasoning import secondary
                    result["verification"] = secondary(name, ctx)
                if result.get("followup", {}).get("action") == "consult" and not packet.get("recheck"):
                    result["verdict"] = "replan"
            else:
                result.update(run())
            adjudicate(name, job, result)
            if result.get("evidence_conflict"):
                if name == "quality":
                    branch.issues = []
                if name == "knowledge":
                    branch.search = None
            return result

        try:
            result = registry.invoke(message.payload,run_agent,lifecycle=lifecycle,
                                     verify=lambda value: dict(value))
        except (ValueError, KeyError, TypeError, OSError, RuntimeError) as exc:
            result = {"status": "unavailable", "error": type(exc).__name__}
        result["elapsed_ms"] = round((perf_counter() - started) * 1000, 2)
        result["agent"] = name
        status = result["status"]
        verdict = result.get("verdict")
        ports = {}
        if status == "checked" and verdict in PASS and not result.get("evidence_conflict"):
            snapshot = (turn.info or {}).get("dataset_snapshot_id") or message.request_id
            facts = verified_context({task_id: result})[task_id]
            ports["facts"] = inline_reference(name, snapshot, facts)
        normalized = TaskResult(
            execution={"checked":"succeeded","needs_input":"waiting_input"}.get(status,"failed"),
            fact="invalid" if result.get("evidence_conflict") else
                 "verified" if status=="checked" and verdict in PASS else "unavailable",
            verdict=verdict if verdict in PASS else "blocked",
            next_action="replan" if verdict=="replan" else "continue" if verdict in PASS
                        else "ask_user" if status=="needs_input" else "stop",
            summary=result, ports=ports,
        )
        output = TaskResultMessage(message_id=f"{message.message_id}.result", context_id=message.context_id,
            request_id=message.request_id, trace_id=message.trace_id, task_id=task_id,
            causation_id=message.message_id, payload=normalized)
        return {"ledger": ledger.snapshot(turn.session), "results": {task_id: output.payload.summary},
                "task_messages": {task_id: output.model_dump(mode="json")},
                "local": {task_id: {"issues": branch.issues, "search": branch.search}}}

    def dispatch_wave(state):
        if state["status"] != "running":
            return "aggregate"
        request_id = state["request_id"]
        wave = len(state["waves"])
        return [Send("specialist", dict(message=TaskRequestMessage(
                    message_id=f"{request_id}.{wave}.{task_id}", request_id=request_id,
                    context_id=state.get("context_id",request_id), trace_id=request_id, task_id=task_id,
                    payload=TaskRequest(capability="breeding.preflight", agent=state["roles"][task_id],
                        goal=state["requests"][task_id], depends_on=state["dependencies"][task_id],
                        inputs={key: {"from_task": key, "port": "facts"} for key in state["dependencies"][task_id]},
                        parameters={"goals":state["tool_goals"].get(task_id,[])},
                        output_contract="breeding.preflight.result@1", mode="read_only"),
                ).model_dump(mode="json"),
                recheck=({"reason": "重新核对本任务的冲突证据",
                          "checks": state["results"][task_id].get("model_negotiation", {}).get("rechecks", []),
                          "proposals": [r["proposal"] for r in state["results"][task_id].get(
                              "model_negotiation", {}).get("replies", [])]}
                         if task_id in state["results"] else None),
                upstream={key:state.get("task_messages", {}).get(key) for key in state["dependencies"][task_id]}))
                for task_id in state["waves"][-1]]

    def schedule(state, runtime: Runtime[Turn]):
        turn = runtime.context
        results = state["results"]
        reopen = set(state.get("reopen", []))
        pending = (turn.requests.keys() - results.keys()) | reopen
        failed = {k for k, r in results.items() if r["status"] != "checked"
                  or r.get("verdict", "ok") not in PASS}
        count = state["replans"]
        amendments = list(state.get("amendments", []))
        policy = turn.session.policy
        latest = state["waves"][-1] if state["waves"] else []
        log = list(state.get("negotiation_log", []))
        for key in latest:
            if results[key].get("model_negotiation"):
                log.append(dict(task_id=key, wave=len(state["waves"]), **results[key]["model_negotiation"]))
        if (turn.intelligent and failed.intersection(latest) and policy.replan
                and (pending or any(results[k].get("verdict") == "replan" and
                                        sum(k in w for w in state["waves"]) == 1 for k in latest))
                and turn.session._budget.claim_replan(turn.session.session_replans, schedule=True)):
            count += 1
            progress(turn.session, "replan", done=results, replans=count)
            # Only the disputed read-only branch may reopen, once, with the same authority.
            retry = {k for k in latest if (results[k].get("evidence_conflict") or
                     (results[k].get("verdict") == "replan" and
                      results[k].get("model_negotiation", {}).get("decision") == "replan"))
                     and sum(k in wave for wave in state["waves"]) == 1}
            retry.update(k for k in latest if results[k].get("verdict") == "replan"
                         and (results[k].get("disagreement") or results[k].get("followup", {}).get("action") == "consult")
                         and sum(k in wave for wave in state["waves"]) == 1)
            for key in sorted(retry):
                peer = results[key].get("followup", {}).get("peer")
                if peer in SPECIALISTS and len(turn.requests) < 16 and turn.data is not None:
                    task = "consult_" + str(len(turn.requests))
                    while task in turn.requests:
                        task += "_"
                    if not turn.session.harness.contract.valid_order(
                            {**turn.roles, task:peer}, {**turn.dependencies, task:turn.dependencies[key]}):
                        continue
                    turn.roles[task] = peer
                    turn.requests[task] = "独立补查当前实测结果及限制，核实是否影响原任务"
                    turn.dependencies[task] = list(turn.dependencies[key])
                    turn.tool_goals[task] = []
                    turn.dependencies[key].append(task)
                    pending.add(task)
                    amendments.append(dict(op="ADD_TASK", task=task, agent=peer, consumer=key))
            reconsider = set()
            if retry:
                pending = pending | retry
                amendments.extend(dict(op="RETRY_TASK", task=k) for k in sorted(retry))
                plan = None
            elif any(r.get("evidence_conflict") for r in results.values()):
                # 重试失败后保持依赖，不允许用新的文本计划绕过证据门槛。
                plan = None
            elif pending:
                # A model may explicitly re-open one failed read-only prerequisite.
                # Existing successes remain immutable and failed dependencies cannot disappear.
                reconsider = {k for k in latest if results[k].get("verdict") == "replan"
                              and sum(k in w for w in state["waves"]) == 1}
                plan = propose(turn, verified_context(results), {k: turn.requests[k] for k in pending},
                               reopen=reconsider)
            else:
                plan = None
                retry = {k for k in latest if results[k].get("verdict") == "replan"
                         and sum(k in w for w in state["waves"]) == 1}
                pending.update(retry)
                amendments.extend(dict(op="RETRY_TASK", task=k) for k in sorted(retry))
            if plan:
                allowed = set(SPECIALISTS) if turn.data is not None else {"knowledge"}
                retries = reconsider.intersection(plan[1])
                changed = amend(turn, pending | retries, plan, results.keys() - retries, allowed)
                if changed:
                    amendments.extend(changed)
                    amendments.extend(dict(op="RETRY_TASK", task=k) for k in sorted(retries))
                    pending = (turn.requests.keys() - results.keys()) | reopen | retries
        ready = sorted(k for k in pending if set(turn.dependencies[k]) <= results.keys() - failed)
        progress(turn.session, "running" if ready else "aggregate", ready, results, count)
        return {"reopen": sorted((pending & results.keys()) - set(ready)),
                "ledger": ledger.snapshot(turn.session), "amendments": amendments, "negotiation_log": log, "waves": [*state["waves"], ready] if ready else state["waves"],
                "tool_goals": dict(turn.tool_goals),
                "status": "running" if ready else "finished", "replans": count,
                "blocked": [] if ready else sorted(pending), "dependencies": dict(turn.dependencies),
                "requests": dict(turn.requests),
                "roles": dict(turn.roles),
                "domains": list(dict.fromkeys(turn.roles.values())) if turn.intelligent else state["domains"]}

    def execute(state, runtime: Runtime[Turn]):
        turn = runtime.context
        local = state.get("local", {})
        turn.issues = [issue for task in sorted(local) if task in state["results"]
                       for issue in local[task]["issues"]] if "issues" not in local else local["issues"]
        retrieved = [local[task]["search"] for task in sorted(local) if task in state["results"]
                     and local[task]["search"] is not None]
        turn.search = local.get("search")
        if retrieved:
            selected = next((row for row in retrieved if row.get("hits")), retrieved[0])
            hits = {}
            for row in retrieved:
                if row.get("index_version") == selected.get("index_version"):
                    for hit in row.get("hits", []):
                        hits[(hit.get("source"), hit.get("parent_id"), hit.get("section"))] = hit
            turn.search = {**selected, "hits": list(hits.values())[:12]}
        for name, result in state["results"].items():
            turn.session._trace.record("specialist", perf_counter() - result["elapsed_ms"] / 1000,
                                       name=name, status=result["status"])
        results = {**state["results"], **{name: {"status": "blocked", "agent": turn.roles.get(name, name)} for name in state["blocked"]}}
        route = state["route"]
        if turn.intelligent and route == "planning":
            allowed = limited_goals(results)
            if allowed is not None and (not allowed or not turn.session.new_analysis or turn.session.authorization):
                route = "inspect"
        if route == "diagnosis" and (set(turn.feedback.get("checks", {})) - set(turn.roles.values())
                                     or state["blocked"] or limited_goals(results) is not None
                                     or any(v["status"] != "checked" for v in results.values())):
            route = "review"
        turn.session._budget.replans = max(turn.session._budget.replans, state["replans"])
        base = turn.session.plan
        turn.session.execution_context = dict(intent=state.get("intent"), execution=turn.feedback)
        if route == "diagnosis" and turn.feedback.get("options"):
            options = dict(turn.feedback["options"])
            if state.get("intent") != "COMPARE" or "comparison_draft" not in turn.session.harness.contract.required:
                options.pop("0", None)
            else:
                options = {k:v for k,v in options.items() if k == "0"}
            turn.session.execution_context.update(options=options, evidence_id=state.get("evidence_id"))
        turn.result.update(turn.session._react(turn.text, route, state["domains"], results, turn.search, turn.info))
        if results:
            turn.result["reply"]["facts"]["decision_report"] = build_report(state["request_id"], results)
            turn.result["reply"]["facts"]["negotiations"] = state.get("negotiation_log", [])
        if turn.issues:
            turn.result["reply"]["facts"]["quality_examples"] = turn.issues
        status = "drafted" if "plan" in turn.result else "answered"
        if turn.result["reply"]["facts"].get("questions"):
            status = "needs_clarification"
        delivery = turn.session.harness.finish(turn.result, results)
        if delivery["status"] not in {"COMPLETED","WAITING_APPROVAL"} and status == "answered":
            status = delivery["status"].lower()
        diff = changes(turn.session.plan, base) if status == "drafted" else {}
        return {"ledger": ledger.snapshot(turn.session), "plan_diff": diff, "status": status, "tasks": {k: v["status"] for k, v in results.items()}, "route": route,
                "local": {"answer": turn.result}}

    def missing_input(state, runtime: Runtime[Turn]):
        from pig_agent.agent.dialogue.react import reply_card

        answer = "请先绑定要分析的档案及版本，再提交分析需求。"
        card = reply_card(message=dict(answer=answer, limitations=[], evidence_ids=[]))
        card["message_source"] = "local_fallback"
        runtime.context.result.update(answer=answer, reply=card)
        card["facts"]["delivery"] = dict(status="NEEDS_INPUT", required=["dataset"], missing=["dataset"])
        return {"status": "needs_input", "local": {"answer": runtime.context.result}}

    graph = StateGraph(GraphState, context_schema=Turn)
    graph.add_node("supervisor", supervise)
    graph.add_edge(START, "supervisor")
    graph.add_node("schedule", schedule)
    graph.add_conditional_edges("supervisor", lambda s: "missing_input" if s["route"] == "missing_input" else "schedule",
                                ["schedule", "missing_input"])
    graph.add_conditional_edges("schedule", dispatch_wave, ["specialist", "aggregate"])
    graph.add_node("missing_input", missing_input)
    graph.add_edge("missing_input", END)
    graph.add_node("specialist", specialist)
    graph.add_edge("specialist", "schedule")
    graph.add_node("aggregate", execute)
    graph.add_edge("aggregate", END)
    return graph.compile(checkpointer=saver)


shared_graph = lru_cache(maxsize=1)(build_graph)


def dispatch(session, text):
    from ..harness.delivery import TurnHarness
    session.harness = TurnHarness(session, text)
    progress(session, "planning")
    turn = Turn(session, text)
    scope = getattr(session, "checkpoint_scope", None)
    seed = {"request_id": session._trace.trace_id, "status": "received", "port_version": 2,
            "context_id": sha256(str(scope[0]).encode()).hexdigest() if scope else session._trace.trace_id}
    if not scope or session.authorization is not None:
        state = shared_graph().invoke(seed, context=turn)
    else:
        from langgraph.checkpoint.sqlite import SqliteSaver
        root = Path(session.agent.store.root) / "checkpoints"
        root.mkdir(parents=True, exist_ok=True)
        key = sha256(json.dumps([scope, text, session.request, session.run_id], sort_keys=True).encode()).hexdigest()
        config = {"configurable": {"thread_id": key}}
        with SqliteSaver.from_conn_string(str(root / "dialogues.sqlite")) as saver:
            graph = build_graph(saver)
            legacy = graph.get_state(config)
            if legacy.values and legacy.next and legacy.values.get("port_version") != 2:
                # 旧拓扑的挂起节点不能在新图中重放，绕开可能已经提交的写操作。
                config = {"configurable": {"thread_id": key + ".ports2"}}
                turn.recover_read_only = True
            previous = graph.get_state(config)
            if previous.values:
                state = previous.values
                ledger.restore(session, state)
                if previous.next:
                    if session.client is None and session.policy.llm_supervisor:
                        from pig_agent.clients import LLMClient
                        session.client = LLMClient(session.config, max_retries=0)
                    turn.feedback = state.get("execution", {})
                    turn.intent = state.get("intent", "")
                    if turn.feedback and (feedback(session) != turn.feedback or session.followup_evidence_id != state.get("evidence_id", "")):
                        raise ValueError("运行结果已更新，请基于当前状态重新提问")
                    turn.requests = dict(state.get("requests", {}))
                    turn.tool_goals = dict(state.get("tool_goals", {}))
                    turn.dependencies = dict(state.get("dependencies", {}))
                    turn.roles = dict(state.get("roles", {}))
                    turn.intelligent = state.get("planner") == "llm"
                    if state.get("snapshot"):
                        turn.data, turn.info = session.agent.catalog.read(deepcopy(session.request["inputs"]))
                        if turn.info["dataset_snapshot_id"] != state["snapshot"]:
                            raise ValueError("档案已变化，请重新发起任务")
                    if "aggregate" in previous.next and state["route"] in {"planning", "diagnosis"}:
                        # 上次可能已提交草案，不能自动重复提交。
                        graph.update_state(config, {"route": "review" if session.run_id else "inspect"}, as_node="schedule")
                    state = graph.invoke(None, config, context=turn, durability="sync")
                state["resumed"] = True
            else:
                state = graph.invoke(seed, config, context=turn, durability="sync")
    local = state.pop("local", {})
    state.pop("contract", None)
    session.session_replans += max(session._budget.replans, state.get("replans", 0))
    state["session_replans"] = session.session_replans
    state.pop("requests", None)
    execution = state.pop("execution", {})
    state.pop("evidence_id", None)
    if execution:
        state["base_status"] = execution["status"]
        state["review_required"] = sorted(set(execution["held"] + execution["failed"]))
    state.pop("snapshot", None)
    envelopes = state.pop("task_messages", {})
    state["task_ports"] = {k: v["payload"]["ports"] for k, v in envelopes.items()
                           if v.get("payload", {}).get("ports")}
    if not turn.result:
        turn.result = local["answer"]
        if turn.result["reply"].get("plan_id"):
            session.plan = session.agent.get_plan(turn.result["reply"]["plan_id"])
            session.request = session.plan["request"]
            session.run_id = session.plan.get("run_id")
            session.new_analysis = False
    facts = turn.result["reply"]["facts"]
    delivery = facts.get("delivery", {})
    changeset = state.get("plan_diff", {})
    attempts = state.get("replans", 0)
    facts["architecture"] = dict(
        required=len(delivery.get("required", [])), missing=len(delivery.get("missing", [])),
        failed_tasks=len(delivery.get("failed_tasks", [])),
        replan_attempts=attempts, plan_changes=len(state.get("amendments", [])),
        reused_steps=len(changeset.get("reuse", [])), recomputed_steps=len(changeset.get("recompute", [])),
        disagreements=sum(bool(r.get("disagreement")) for r in state.get("results", {}).values()),
        resumed=bool(state.get("resumed")))
    if session.policy.memory:
        session.working_constraints = list(session.harness.contract.constraints)
        summary = dict(required=list(session.harness.contract.required),
                       missing=turn.result["reply"]["facts"].get("delivery", {}).get("missing", []),
                       intent=state.get("intent"), route=state["route"], status=state["status"],
                       roles=list(dict.fromkeys(state.get("roles", {}).values())))
        session.prior_decisions = [*getattr(session, "prior_decisions", []), summary][-5:]
    turn.result["reply"]["facts"]["supervisor"] = state
    return turn.result
