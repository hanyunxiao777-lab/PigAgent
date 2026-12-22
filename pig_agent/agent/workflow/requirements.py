"""让预检查询与实际建单共用相同的目标展开和 DAG 校验，不保存草案。"""

from copy import deepcopy

from pig_agent.agent.planning.cards import issue_card
from pig_agent.agent.planning.modes import expand
from pig_agent.agent.planning.planner import compile_steps, pending_rules
from .registry import GOALS, describe
from .eligibility import candidates


def requirements(agent, request, goal, *, form=False, inspected=None):
    """基于当前绑定档案做只读试编译。返回缺件类型和字段名，不回传名单、路径或业务值。"""
    if not request or (goal not in GOALS and not (form and request.get("mode") == "manual" and goal is None)):
        raise ValueError("请绑定档案并指定有效目标")
    # 查询不同目标时不带入原任务的独立步骤或审批凭据。
    current = form or request.get("goal") == goal
    task = deepcopy(request) if current else {"inputs": deepcopy(request["inputs"])}
    if not form:
        task.update(goal=goal, mode="recommended", preview=request.get("preview", True))
    dataset, info = inspected if inspected is not None else agent.catalog.read(task["inputs"])
    expand(task, dataset)
    from pig_agent.agent.planning.policies import prepare
    task, policy = prepare(agent.store, task)
    nodes = compile_steps(task, info, "inspection", weights_file=agent.store.paths.weights_file)
    blockers = [issue_card(key, node["blocked"]) for key, node in nodes.items() if node["blocked"]]
    # 无测定标签时 expand 不会虚构性状模型，需要提醒用户补交数据。
    if goal in ("evaluation", "genomic_selection") and not task.get("models"):
        blockers.append(issue_card("models", "缺少有效标签"))
    result = dict(goal=goal, workflows=describe(nodes), blockers=blockers,
                  pending_rules=pending_rules(task), preview=task.get("preview", False))
    if form and (goal in ("evaluation", "genomic_selection") or "models" in task):
        result["models"] = {code: [m["model_id"] for m in candidates(info, code)["available"]]
                            for code in info["summary"]["traits"]}
    if form:
        if policy:
            result["business_policy"] = policy
        result["decision_rules"] = {k: v["decision_rules"] for k, v in nodes.items() if v.get("decision_rules")}
    return result
