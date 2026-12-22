"""按实际工具归属执行和复核，数值来自发布时核验的产物。"""
from pig_agent.domains.breeding.plugins import CAPABILITIES
from pig_agent.domains.breeding.tool_catalog import CALCULATIONS
from pig_agent.agent.state import TERMINAL
from pig_agent.agent.contracts import Contract, Text
from pig_agent.agent.orchestration.reasoning import ask
from pydantic import Field, ValidationError
from typing import Literal
from pig_agent.agent.planning.planner import pending_rules
from pig_agent.agent.facts import render, statement
from pig_agent.agent.workflow.consistency import decision_warning
import re

knowledge = CAPABILITIES.agent("knowledge")


def owner(tool):
    return CAPABILITIES.agent(CAPABILITIES.calculations[tool].owner)


def compute(tool, kwargs):
    # 仅允许计划编译器登记的计算工具，模型无法提供函数名或文件路径。
    role = owner(tool)
    if CALCULATIONS[tool].stage != "worker":
        raise ValueError("导入仅在档案发布阶段执行")
    return role.execute(tool, kwargs)


def review_metrics(step, metrics):
    """将转换工具的已知口径警告同时传给调度复核和报告复核。"""
    if step["tool_id"] == "convert_genotypes":
        warnings = [s for s in step.get("issues", []) if isinstance(s, str) and (
            s.startswith(("仅预览，芯片或参考组装版本未确认", "REF 按碱基顺序临时指定"))
            or re.fullmatch(r"\d+ 个位点缺少原编号，使用组内唯一 ID", s))]
        if warnings:
            metrics["conversion_warnings"] = warnings
    return metrics


def feedback(run, brief):
    rows, actions = {}, []
    for name, step in run["steps"].items():
        role = owner(step["tool_id"])
        metrics = review_metrics(step, dict(brief["steps"][name]["summary"]))
        business = step.get("business") or {}
        if step["tool_id"] == "ingest":
            metrics["requires_review"] = bool((run.get("quality") or {}).get("requires_review"))
        if step["tool_id"] == "define_cohorts" and step.get("summary", {}).get("phenotype_review"):
            metrics["phenotype_review"] = step["summary"]["phenotype_review"]
        conclusion, fact_status = "", "unavailable"
        if step["status"] != "SUCCEEDED":
            verdict = "partial" if step.get("deliverable") else "blocked"
            note = "等待前置结果。" if step.get("blocked_by") else "本步骤未完成，请核对缺件和诊断。"
        elif business.get("can_use_downstream") is False:
            verdict = "blocked"
            note = (step.get("professional_review") or {}).get("note", "未通过业务门槛，禁止下游使用。")
        else:
            try:
                conclusion = statement(step["tool_id"], metrics)
                if not conclusion:
                    raise ValueError("没有可验证的指标")
                verdict, note = role.review_result(step["tool_id"], metrics)
                if step.get("excluded_dependencies") and verdict != "blocked":
                    verdict = "partial"
                    note += "已排除无法比较的候选，并重新核验共同验证集。"
                warning = decision_warning(run["steps"], step)
                if warning and verdict != "blocked":
                    verdict = "warning" if verdict == "ok" else verdict
                    note += warning
                fact_status = "verified"
                if verdict == "blocked":
                    conclusion = ""
            except (KeyError, ValueError, TypeError, ArithmeticError):
                metrics, conclusion, fact_status = {}, "", "invalid"
                verdict, note = "blocked", "指标缺失或不一致，已隐藏该步骤数值，请核对产物。"
        if step.get("rule_results") and business.get("can_use_downstream") is not False:
            from pig_agent.domains.breeding.decision_rules import merge_review
            verdict, note = merge_review(step, verdict, note)
        if step.get("assessment"):
            metrics["assessment"] = step["assessment"]
        if verdict != "ok" and not step.get("blocked_by") and step["status"] != "CANCELLED":
            actions.append(name)
        rows[name] = dict(agent=CAPABILITIES.calculations[step["tool_id"]].owner, tool=step["tool_id"], status=step["status"],
                          fact_status=fact_status, conclusion=conclusion, verdict=verdict, note=note, metrics=metrics, reused=bool(step.get("reused_from")),
                          evidence=(step.get("artifact") or {}).get("sha256"),
                          artifact_ref=(step.get("artifact_ports") or {}).get("report"),
                          dispatch_agent=step.get("dispatch_agent"), priority=step.get("agent_priority"),
                          effective_parameters=step.get("effective_parameters", {}),
                          rule_results=step.get("rule_results", []), professional_review=step.get("professional_review"))
    return dict(schema_version=1, scope="execution", run_id=run["run_id"], preview=run["preview"],
                parent_run_id=run.get("parent_run_id"), diagnostics=brief["diagnostics"],
                status=run["status"], steps=rows, review_steps=actions,
                consistency_events=run.get("consistency_events", []), adaptations=run.get("adaptations", []),
                governance=dict(limits=run.get("limits"), events=run.get("budget_events",[]),
                                attempts=sum(s.get("attempt",0) for s in run["steps"].values())),
                guidance=knowledge.explain(i["code"] for i in brief["diagnostics"]),
                requires_confirmation=True)


def amendment(run, plan, report, sample=None):
    """只从当前版本绑定的示例补件中选择已知修正；个人参数由用户补充。"""
    if run["plan_id"] != plan["plan_id"] or report["run_id"] != run["run_id"]:
        raise ValueError("复核结果与方案不一致")
    pending = pending_rules(plan["request"])
    roots = [k for k in report["review_steps"] if not run["steps"][k].get("blocked_by")]
    affected = set(roots)
    while True:
        more = {k for k, node in plan["steps"].items() if affected.intersection(node["needs"])} - affected
        if not more:
            break
        affected.update(more)
    change = dict(missing=pending, roots=roots, affected=sorted(affected), patch={})
    if (run["preview"] and "replacements" in roots and "rounding" in pending.get("replacements", [])
            and sample and sample.get("settings",{}).get("replacements") == plan["request"]["replacements"]):
        rules = sample.get("supplement", {}).get("replacements", {})
        if rules.get("rounding") in ("up","down","nearest") and rules.get("aggregate") == "sum_rounded":
            change["patch"] = {"replacements": {"rounding":rules["rounding"],"aggregate":"sum_rounded"}}
    return change


class Interpretation(Contract):
    summary: Text = Field(max_length=600)
    evidence: list[int] = Field(min_length=1, max_length=8)
    next_action: Literal["review", "supplement", "complete"]


def grounded_interpretation(decision, keys, rows):
    if any(i < 1 or i > len(keys) for i in decision.evidence):
        raise ValueError("无效证据编号")
    selected = {keys[i-1] for i in decision.evidence}
    refs = [k for k, row in rows.items() if k in selected or row["tool"] == "ingest"
            or row.get("verdict", "ok") != "ok"]
    summary = "。".join(render(rows[k]).rstrip("。") for k in refs)
    return dict(summary=summary, evidence=refs, next_action=decision.next_action,
                source="verified_metrics")


def interpret(session, run):
    from pig_agent.agent.dialogue.react import safe_run
    if run["status"] not in TERMINAL:
        raise ValueError("请等待计算结束")
    report = safe_run(run)["execution_report"]
    rows = report["steps"]
    from pig_agent.config import retrieval_enabled
    report["references"] = knowledge.references(s["tool"] for s in rows.values()) if retrieval_enabled(session.config) else []
    keys = list(rows)
    payload = [dict(id=i, **{f:s[f] for f in ("tool","verdict","metrics","status","note")})
               for i,s in enumerate(rows.values(), 1)]
    action = "supplement" if run["unresolved"] else "review" if report["review_steps"] or run["status"] != "SUCCEEDED" else "complete"
    system = """你是种猪计算复核员，物种仅限猪。仅返回 JSON {"summary":"中文结论和下一步","evidence":[1,2],"next_action":"complete"}。
summary 限150字以内。evidence 选择1至4个最关键步骤的整数id，不要列举全部。next_action 必须照抄 required_action。
只解释已提供的指标，不添加未提供的参数。预览仅供演练。不得指定业务规则、宣称已正式发布或把相关性作为因果。"""
    args = dict(preview=run["preview"], steps=payload, required_action=action,
                diagnostics=[d["message"] for d in brief_diagnostics(report)])
    for attempt in range(2):
        answer = ask(session, "execution_review", system, args)
        try:
            decision = Interpretation.model_validate(answer)
        except ValidationError:
            continue
        if (all(1 <= i <= len(keys) for i in decision.evidence) and decision.next_action == action
                and not re.search("牛|羊|奶量|鸡群", decision.summary)):
            report["interpretation"] = grounded_interpretation(decision, keys, rows)
            break
    report["required_action"] = action
    return report


def brief_diagnostics(report):
    return [d for d in report["diagnostics"] if d.get("message")][:8]
