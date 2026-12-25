"""跨轮决策只引用会话绑定的运行。计算版本、授权和复用由控制器确定。"""
import re
from copy import deepcopy


from ..state import TERMINAL
from ..runtime.run_control import execution_feedback

WRITE = re.compile(r"重跑|重新|修复|调整|修改|改[为成到]|换[成个两一]|追加|试算|起草|再做|再跑|再算|继续|执行|生成|补做|增加|再用|做一下|跑一下|进行选配")
NEGATIVE = re.compile(r"不要|不用|别(?:再|改|跑|做)|暂不|无需|先不|只需|仅需|只想|先看|仅看|只比较|只对比|只分析|仅分析|能否|可否|是否|怎么|如何|为什么|能不能|可以吗")
MUTATIONS = {"MODIFY", "REPLAN", "RESUME", "COMPARE", "EXTEND", "CREATE"}


def feedback(session):
    """从权威运行读取精简事实，避免把原始输入和个体记录交给规划器。"""
    if not session.run_id:
        return {}
    from ..dialogue.react import safe_settings
    run = session.agent.get_run(session.run_id)
    terminal = run["status"] in TERMINAL
    if (run["plan_id"] != session.plan["plan_id"]
            or run.get("dataset_snapshot_id") != session.plan.get("dataset_snapshot_id")):
        raise ValueError("运行与方案不匹配")
    saved = run.get("execution_feedback")
    result = deepcopy(saved) if terminal and saved else execution_feedback(run)
    from pig_agent.domains.breeding.tool_catalog import CALCULATIONS
    owners = {}
    rows = {}
    relevant = set(result["failed"]) | set(result["held"])
    for key, step in run["steps"].items():
        spec = CALCULATIONS.get(step.get("tool_id"))
        if spec and spec.stage == "worker":
            owners[key] = spec.owner
        if step.get("goal") or key in relevant:
            summary = {k: v for k, v in (step.get("summary") or {}).items()
                       if type(v) in (int, float) or k in ("trait_code", "unit", "model_id") and isinstance(v, str)}
            rows[key] = dict(status=step["status"], metrics=dict(list(summary.items())[:10]))
    result.update(owners={k:owners[k] for k in list(rows)[:12] if k in owners}, terminal=terminal,
                  settings=safe_settings(session.request), goals=dict(list(rows.items())[:12]),
                  omitted=max(0, len(rows)-12))
    if terminal and run.get("plan_hash"):
        evidence = session.agent.evidence(session.run_id)
        session.followup_evidence_id = evidence["id"]
        trial = evidence.get("trial") or {}
        if trial.get("warnings") and not trial.get("winner"):
            result["checks"].setdefault("modeling", []).append("compare")
        result["trial"] = {k: trial[k] for k in ("objective", "winner", "common", "warnings", "additional") if k in trial}
        result["trial"]["rows"] = [
            dict(step=row["step"], eligible=row["eligible"],
                 metrics={k: v for k, v in row["metrics"].items() if k in {"correlation", "mae", "rmse"}})
            for row in trial.get("rows", [])[:8]]
        result["options"] = {}
        if session.request.get("mode", "recommended") == "recommended":
            if trial.get("additional"):
                result["options"]["0"] = "按同一验证条件追加候选试算"
            for i, strategy in enumerate(evidence["strategies"][:4], 1):
                if strategy.get("patch"):
                    result["options"][str(i)] = strategy["title"]
    return result


def role_feedback(name, execution):
    payload = dict(execution)
    owners = payload.pop("owners", {})
    payload["owned"] = [k for k,v in owners.items() if v == name]
    if name == "modeling":
        payload["owned"].extend(r["step"] for r in execution.get("trial", {}).get("rows", [])
                                if r["step"] not in payload["owned"])
    return payload


def advice(name, proposal, execution):
    """Keep only proposals grounded in this role's current receipts."""
    steps = set(proposal["steps"])
    if not steps or not steps <= set(execution.get("owned", ())):
        return None
    action = proposal["action"]
    option = proposal.get("option")
    if action in {"compare", "revise"}:
        if str(option) not in execution.get("options", {}) or (action == "compare") != (option == 0):
            return None
    elif option is not None:
        return None
    if action == "consult" and proposal.get("peer") in (None, name):
        return None
    if action == "accept" and steps.intersection(execution.get("failed", []) + execution.get("held", [])):
        return None
    return dict(action=action, steps=sorted(steps), option=option,
                peer=proposal.get("peer") if action == "consult" else None)


def add_checks(turn, tasks):
    """对缺失的专业复核只补充只读分支，不替换用户任务或授权。"""
    for role in turn.feedback.get("checks", {}):
        if role in turn.roles.values() or len(tasks) >= 16:
            continue
        key = "verify_" + role
        while key in tasks:
            key += "_"
        tasks[key] = "复核上次运行中未通过的步骤，判断是否需要补充数据或修订方案"
        turn.roles[key] = role
        turn.dependencies[key] = []
        turn.tool_goals[key] = []


def resolve(turn, route, read_only):
    """意图和路由需要同时支持修订，且用户本轮明确要求变动。"""
    if not turn.feedback:
        return route
    intent = turn.intent or ("MODIFY" if route == "planning" else "REVIEW")
    if route == "knowledge" and set(turn.roles.values()) == {"knowledge"}:
        return "knowledge"
    contract = getattr(getattr(turn.session, "harness", None), "contract", None)
    requested = (not contract.read_only and (WRITE.search(turn.text) or
                 set(contract.required) & {"comparison_draft", "plan"})) if contract else (
                     WRITE.search(turn.text) and not NEGATIVE.search(turn.text))
    if (route == "planning" and intent in MUTATIONS and turn.feedback["terminal"]
            and not read_only and requested
            and turn.session.policy.replan and turn.session.policy.replans):
        return "diagnosis"
    return "review"


def changes(plan, base):
    diff = plan["changes"]
    previous = set((base or {}).get("steps", {}))
    return dict(reuse=diff["reuse"], removed=diff["removed"], blocked=list(diff["blocked"]),
                add=[k for k in diff["compute"] if k not in previous],
                recompute=[k for k in diff["compute"] if k in previous])
