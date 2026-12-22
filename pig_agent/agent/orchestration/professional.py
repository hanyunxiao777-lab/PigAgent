"""Role-owned choices over compiled calculations. No model calls inside scheduler transactions."""
from collections import defaultdict

from pydantic import Field, ValidationError

from pig_agent.domains.breeding.tool_catalog import CALCULATIONS
from pig_agent.platform_core.protocol import Contract
from pig_agent.platform_core.artifacts import usable
from pig_agent.domains.breeding.decision_rules import merge_review


class Order(Contract):
    order: list[int] = Field(min_length=1, max_length=128)


def choose_order(session, nodes, compute):
    """Give each specialist only its own compiled alternatives and anonymous dependency ids."""
    from .reasoning import ask, ROLES
    groups = defaultdict(list)
    ids = {key: i for i, key in enumerate(compute)}
    for key in compute:
        spec = CALCULATIONS[nodes[key]["tool_id"]]
        if spec.stage == "worker":
            groups[spec.owner].append(key)
    decisions = {}
    for role, keys in groups.items():
        if len(keys) < 2 or len(keys) > 128:
            continue
        # A serial chain has no scheduling choice and needs no extra model call.
        ancestors = {}
        def dependencies(key):
            if key not in ancestors:
                parents = set(nodes[key]["needs"]) & ids.keys()
                ancestors[key] = parents.union(*(dependencies(p) for p in parents))
            return ancestors[key]
        if all(a in dependencies(b) or b in dependencies(a)
               for i, a in enumerate(keys) for b in keys[i + 1:]):
            continue
        choices = []
        for key in keys:
            node = nodes[key]
            choices.append(dict(id=ids[key], tool=node["tool_id"], goal=node["goal"],
                                dependencies=[ids[k] for k in node["needs"] if k in ids],
                                consumers=sum(key in n["needs"] for n in nodes.values()),
                                model=node["params"].get("model_id")))
        answer = ask(session, role + ".schedule",
                     ROLES[role] + '。为已编译的工具选择执行优先级，优先解锁关键依赖和早期质量检查。'
                     '仅返回 {"order":[编号,...]}，每个候选编号恰好一次，不能修改参数或审批。',
                     {"choices": choices})
        try:
            order = Order.model_validate(answer).order
        except ValidationError:
            continue
        if sorted(order) == sorted(ids[k] for k in keys):
            decisions.update({compute[i]: rank for rank, i in enumerate(order)})
    return decisions


def select_ready(run):
    """Re-evaluate the frontier after every receipt. Never activate an unconfirmed node."""
    steps = run["steps"]
    candidates = []
    running = defaultdict(int)
    unlocks = defaultdict(int)
    for step in steps.values():
        if step["status"] == "RUNNING":
            running[CALCULATIONS[step["tool_id"]].owner] += 1
        if step["status"] == "PENDING":
            for parent in step["needs"]:
                unlocks[parent] += 1
    for key, step in steps.items():
        if step["status"] != "READY":
            continue
        spec = CALCULATIONS[step["tool_id"]]
        if spec.stage != "worker":
            raise ValueError("非计算工具不能领取后台任务")
        priority = step.get("agent_priority", 128)
        score = (not step.get("consistency_retry", False), running[spec.owner],
                 priority, -unlocks[key], not step["goal"], key)
        candidates.append((score, key))
    return min(candidates)[1] if candidates else None


def review_completed(run):
    """Apply deterministic specialist decisions before allowing dependent calls."""
    from pig_agent.agent.execution import owner, review_metrics
    from pig_agent.agent.workflow.consistency import decision_warning
    for key, step in run["steps"].items():
        if step["status"] != "SUCCEEDED" or "professional_review" in step:
            continue
        tool = step["tool_id"]
        metrics = review_metrics(step, dict(step.get("summary") or {}))
        if tool == "ingest":
            metrics["requires_review"] = bool((run.get("quality") or {}).get("requires_review"))
        try:
            level, note = owner(tool).review_result(tool, metrics)
            if not usable(step):
                level, note = "blocked", "未通过业务门槛，暂停依赖此结果的计算。"
            elif level != "blocked":
                if step.get("excluded_dependencies"):
                    level, note = "partial", note + " 已排除不可用的候选。"
                warning = decision_warning(run["steps"], step)
                if warning:
                    level = "warning" if level == "ok" else level
                    note += warning
        except (KeyError, ValueError, TypeError, ArithmeticError):
            level, note = "blocked", "专业指标不足或格式不符，需复核。"
        level, note = merge_review(step, level, note)
        step["professional_review"] = dict(agent=CALCULATIONS[tool].owner, verdict=level, note=note,
                                            action="revise_plan" if level == "blocked" else "continue")
        if level == "blocked":
            business = dict(step.get("business") or {})
            business.setdefault("business_status", "NEEDS_REVIEW")
            business.setdefault("reason_codes", ["PROFESSIONAL_REVIEW"])
            business.setdefault("allowed_actions", ["view_partial", "revise_plan"])
            business.update(can_use_downstream=False, can_release=False)
            step["business"] = business
            run.setdefault("review_events", []).append(dict(step=key, **step["professional_review"]))
