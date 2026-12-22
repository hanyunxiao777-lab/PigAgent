"""运行级证据视图。只从本账号的已确认方案和核验过的产物构建。"""
from collections import defaultdict
from pathlib import Path
from pig_agent.tools._common import digest
from .state import TERMINAL, write_json
from .runtime.adapters import publication
from pig_agent.platform_core.artifacts import resolve
from pig_agent.domains.breeding.adaptation import bind_inputs
from .workflow.consistency import compare
from .execution import amendment


def protocol(model, implementation):
    keys = ("dataset_snapshot_id", "model_id", "trait_code", "unit", "protocol", "parameters",
            "seed", "estimate_type", "preview", "device_policy", "device", "higher_is_better")
    history = {k:model["history"].get(k) for k in ("numpy","genotypes","cohort_parameters")}
    # 拟合群变化时主成分载荷与最终保留位点允许变化，匹配的是预处理方案。
    history["pca"] = bool(model["history"].get("pca"))
    return digest([implementation, {k: model[k] for k in keys}, history])


def lineage(models, comparison, implementation):
    scores = comparison.get("comparison", {})
    result = {}
    for name, model in models.items():
        key = model["model_run_id"]
        signature = protocol(model, implementation)
        row = dict(run=key, model=model["model_id"], trait=model["trait_code"], unit=model["unit"],
                   protocol=signature, pca=bool(model["history"].get("pca")),
                   training=len(model["train_ids"]), split=model["validation_split_id"],
                   validation=len(model["validation_ids"]), links=[], status="unvalidated")
        if key in scores:
            row.update(status="direct", metrics=scores[key], common=comparison["common_count"])
        elif not model["validation_ids"]:
            for label, source in models.items():
                if source["model_run_id"] not in scores or signature != protocol(source, implementation):
                    continue
                training = set(model["train_ids"])
                held = set(source["validation_ids"])
                if training - held == set(source["train_ids"]):
                    row["links"].append(dict(step=label, source=source["model_run_id"],
                        split=source["validation_split_id"], added=len(training & held)))
            if row["links"]:
                row["status"] = "refit" if any(x["added"] for x in row["links"]) else "same_protocol"
        result[name] = row
    return result


def build(agent, run_id):
    from .dialogue.react import safe_run
    run = agent.get_run(run_id)
    if run["status"] not in TERMINAL:
        raise ValueError("请等待计算结束")
    plan = agent.store.read(run["plan_id"], plan=True)
    if plan["plan_hash"] != run["plan_hash"] or digest({k:v for k,v in plan.items()
            if k not in ("family","revision","plan_hash")}) != run["plan_hash"]:
        raise ValueError("计划与运行不一致")
    sid = run["dataset_snapshot_id"]
    if run.get("business_policy") != plan.get("business_policy"):
        raise ValueError("运行的业务策略与确认方案不一致")
    if (sid != plan["dataset_snapshot_id"] or set(run["steps"]) != set(plan["steps"])
            or any(run[k] != plan[k] for k in ("plan_id","dataset_id","version_id","parent_run_id"))
            or run["preview"] != plan["request"]["preview"]):
        raise ValueError("档案或步骤不一致")
    report = safe_run(run)["execution_report"]
    nodes, models, comparison, outputs = {}, {}, {}, {}
    for name, step in run["steps"].items():
        node = plan["steps"][name]
        if any(node[k] != step[k] for k in ("tool_id","key","needs")):
            raise ValueError("执行依赖与计划不一致")
        if any(node.get(k) != step.get(k) for k in ("adaptive", "training_gate", "input_policy", "min_success", "capability", "review", "decision_rules")):
            raise ValueError("动态决策规则与计划不一致")
        parents = {k: (run["steps"].get(k,{}).get("artifact") or {}).get("sha256") for k in node["needs"]}
        if any(parents.get(k) != v for k,v in step.get("verified_inputs",{}).items()):
            raise ValueError("上游证据已变化，请重新计算")
        artifact = step.get("artifact")
        if step["status"] == "SUCCEEDED" and not artifact:
            raise ValueError("缺少已发布产物")
        view = report["steps"][name]
        nodes[name] = dict(tool=node["tool_id"], agent=view["agent"], status=step["status"],
            verdict=view["verdict"], fact_status=view["fact_status"], conclusion=view["conclusion"],
            reason=view["note"], inputs=parents, parameters=digest(node["params"]),
            artifact=view["evidence"], reused_from=step.get("reused_from"), attempt=step.get("attempt_id"),
            assessment=step.get("assessment"), policy=node.get("review"), capability=node.get("capability"))
        if not artifact:
            continue
        raw = resolve(step, sid)
        current = publication(Path(artifact["path"]), node, sid)
        if node.get("decision_rules") and step["status"] == "SUCCEEDED":
            from pig_agent.domains.breeding.decision_rules import ENGINE
            expected_rules = ENGINE.evaluate(node["tool_id"], node["decision_rules"], current["summary"])
            if expected_rules != step.get("rule_results") or node["decision_rules"] != step.get("decision_rules"):
                raise ValueError("专业规则裁决与原件不一致")
            if any(row["verdict"] == "blocked" for row in expected_rules) and (
                    (step.get("business") or {}).get("can_use_downstream") is not False
                    or (step.get("business") or {}).get("can_release") is not False):
                raise ValueError("专业规则阻断与实际放行状态冲突")
            nodes[name]["rule_results"] = expected_rules
        nodes[name]["ports"] = current["artifact_ports"]
        if "input_ports" in step:
            expected = bind_inputs(step, run["steps"], sid)
            if (step["input_ports"] != expected or step.get("verified_inputs") !=
                    {k: port["sha256"] for k, port in expected.items()}):
                raise ValueError("运行输入与证据端口不符")
            nodes[name]["input_ports"] = expected
        if "artifact_ports" not in step and "n_components" not in step["summary"]:
            current["summary"].pop("n_components", None)
        if "semantics" not in plan["inspection"]:
            for field in ("label_heads", "comparison_intent", "comparison_scope", "top"):
                if field not in step["summary"]:
                    current["summary"].pop(field, None)
        if node.get("adaptive") and step["status"] == "SUCCEEDED":
            from pig_agent.domains.breeding.adaptation import verified_parameters
            parameters = verified_parameters(node, run["steps"], current["summary"])
            if parameters != step.get("effective_parameters"):
                raise ValueError("动态参数与发布证据不符")
            nodes[name]["effective_parameters"] = parameters
        if (current["artifact"] != artifact or current["summary"] != step["summary"]
                or current["status"] != step["status"]):
            raise ValueError(f"{name} 摘要与原件不一致，请重新复核")
        if step["status"] != "SUCCEEDED":
            continue
        if raw["tool_id"] == "fit_model":
            models[name] = raw
        elif raw["tool_id"] == "compare_models":
            comparison = raw
        elif raw["tool_id"] in ("match_pairs","select_animals","compute_index","genotype_qc"):
            outputs[name] = raw
    if comparison:
        config = plan["steps"]["compare"]
        selected = run["steps"]["compare"].get("accepted_dependencies", config["refs"]["evaluations"])
        compare(comparison, dict(config["params"], evaluations=[models[k] for k in selected]))
    pca = {k:v for k,v in plan["request"].get("pca",{}).items() if k not in ("fit_ids","project_ids")}
    family = lineage(models, comparison, digest([plan["implementation"],pca]))
    for name, step in run["steps"].items():
        ids = step.get("summary",{}).get("decision_models", [])
        if ids:
            nodes[name]["models"] = [k for k,v in family.items() if v["run"] in ids]
            if set(ids) != {family[k]["run"] for k in nodes[name]["models"]}:
                raise ValueError("无法溯源决策模型")
    meta = agent.catalog.metadata(run["dataset_id"],run["version_id"])
    approval = meta.get("correction",{})
    change = amendment(run, plan, report, meta.get("sample"))
    from .trials import rank, draft_patch
    from .harness.governance import limits
    trial = rank(plan,run,models,comparison,plan.get("objective","correlation"))
    try:
        patch = draft_patch(plan,limits(agent.store.config)["candidates"],run)
        trial["additional"] = list(patch["models"])
        if not comparison:
            trial["holdout"] = len(patch["compare"]["targets"])
    except ValueError:
        if trial:
            trial["additional"] = []
    options = strategies(plan, run, family, outputs, change, trial)
    data = dict(schema=1, run_id=run_id, parent=run.get("parent_run_id"), plan_id=run["plan_id"],
        revision=plan["revision"], plan_hash=run["plan_hash"], implementation=plan["implementation"],
        dataset=run["dataset_id"], version=run["version_id"], snapshot=sid, preview=run["preview"],
        confirmation=run.get("confirmation"), confirmed_at=run.get("confirmed_at"),
        parent_version=meta.get("parent_version"), correction={k:approval[k] for k in ("id","approved","chat_id") if k in approval},
        quality_ack=plan["request"].get("quality_ack"), request_id=plan.get("request_id"),
        strategy=plan.get("strategy"), citations=plan.get("evidence", []),
        events=report["consistency_events"], adaptations=run.get("adaptations", []),
        nodes=nodes, lineage=family, strategies=options,
        **({"business_policy": plan["business_policy"]} if plan.get("business_policy") else {}),
        trial=trial, governance=report["governance"])
    data["id"] = digest(data)
    folder = agent.store.root / "runs" / run["run_id"] / "evidence"
    folder.mkdir(parents=True, exist_ok=True)
    write_json(folder / (data["id"]+".json"), data)
    return data


def strategies(plan, run, family, outputs, change, trial=None):
    request = plan["request"]
    options = []
    def offer(title, reason, risk, roots, patch=None):
        impacted = set(roots)
        while True:
            more = {k for k,s in plan["steps"].items() if impacted.intersection(s["needs"])} - impacted
            if not more:
                break
            impacted.update(more)
        item = dict(title=title, reason=reason, risk=risk, roots=sorted(roots),
                    affected=sorted(impacted), patch=patch or {}, requires_confirmation=True)
        item["id"] = digest([run["run_id"],plan["plan_hash"],item])
        options.append(item)

    if change["patch"]:
        offer("补齐后备取整规则", "当前示例附有取整口径", "仅适用该示例预览", ["replacements"], change["patch"])
    groups = request.get("cohorts",{}).get("groups",{})
    ranked = defaultdict(list)
    for name,row in family.items():
        r = row.get("metrics",{}).get("correlation")
        if r is not None:
            ranked[row["trait"]].append((r,name))
    limit = request.get("review",{}).get("min_best_correlation",-1)
    for trait, choices in ranked.items():
        best = max(x[0] for x in choices)
        winners = [k for r,k in choices if abs(best-r)<1e-8]
        if trial:
            winners = [trial["winner"]] if trial["winner"] else []
        if (len(choices) < 2 or best <= 0 or best < limit or len(winners)!=1 or
                (run["steps"]["compare"].get("business") or {}).get("can_use_downstream") is False):
            offer("复核验证设计", f"{trait} 缺少可比较的模型或唯一达标的正相关优胜者", "核对标签方向、独立划分和样本量", ["compare"])
            continue
        if not {"candidate","index_base"}.intersection(groups):
            offer("补充预测群", "缺少正式预测范围", "需要人工确认名单", ["cohorts"])
            continue
        winner = winners[0]
        if any(any(link["step"] == winner for link in row["links"]) for row in family.values()):
            continue
        spec = {k:v for k,v in request["models"][winner[6:]].items()
                if k not in ("validation_ids","validation_split_id")}
        label = "refit_" + digest([winner,spec])[:12]
        if label in request["models"]:
            continue
        patch = {"models": {label:spec}}
        roots = ["model_"+label]
        if spec.get("use_pca"):
            spec["refit_pca"] = True
            roots.append("refit_pca_"+label)
        if trait in request.get("index",{}).get("bindings",{}) and family[winner]["metrics"]["covered"] and (
                run["steps"][winner]["summary"].get("estimate_type") == "GEBV"):
            patch["index"] = {"bindings":{trait:label}}
            roots.append("index")
        objective = (trial or {}).get("objective","correlation")
        offer(f"按验证方案重训 {trait} · {spec['model_id']}",
              f"{winner} 在共同验证集 {family[winner]['common']} 头上达标且 {objective} 最优（{family[winner]['metrics'].get(objective,best):.6g}）",
              "保留原验证结果。使用有效参考群重训，验证成绩仅代表原划分。"+("会更新指数绑定及下游决策。" if "index" in roots else "单独输出估计。"),
              roots, patch)
    for key, output in outputs.items():
        if output["tool_id"] == "match_pairs" and output.get("remaining"):
            n = output["allocated"]
            offer("按已分配窝数缩减目标", f"当前方案分配 {n} 窝，仍缺 {output['remaining']} 窝",
                  "缩减生产目标，保留全部亲缘和容量限制。也可补充候选个体。", [key],
                  {"matching":{"total_litters":n}} if n else None)
        if output["tool_id"] == "select_animals" and any(output["unfilled"].values()):
            quotas = {k:v-output["unfilled"][k] for k,v in output["targets"].items()}
            patch = {"selection":{"rates":None,"rounding":None,"quotas":quotas}} if sum(quotas.values()) else None
            offer("按符合条件的个体数调整选留名额", "存在未满足的性别名额",
                  "改用固定名额，不放宽资格和同窝限制。也可补充候选群。", [key], patch)
    for key, step in run["steps"].items():
        if step["tool_id"] == "compare_models" and not ranked:
            offer("核对验证集和评价指标", "缺少可用的验证相关系数", "检查标签、预测覆盖及常量向量，不自动选出优胜者", [key])
        if step.get("blocked_by"):
            continue
        if step["tool_id"] == "genotype_qc" and step.get("assessment",{}).get("passed") is False:
            offer("复查分型和样本映射", "样本保留率未达标", "保持质控门槛，核对批次后提交新版本", [key])
        if step["tool_id"] == "fit_model" and step["status"] in ("BLOCKED","FAILED"):
            spec = request["models"][key[6:]]
            if spec.get("model_id") != "ablup" and plan["inspection"].get("pedigree",{}).get("linked"):
                label = "pedigree_"+digest(key)[:10]
                if label not in request["models"] and not spec.get("validation_ids"):
                    offer("追加系谱模型对照", "分型模型未交付，档案存在亲本关联",
                          "仅补充 ABLUP 对照，仍需核对系谱完整性，不代替 GEBV。",
                          ["model_"+label], {"models":{label:dict(model_id="ablup",trait_code=spec["trait_code"])}})
    return options
