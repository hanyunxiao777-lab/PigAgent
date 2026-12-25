"""Atomic changes to the read-only DAG. No mutation of approved worker nodes."""
from pig_agent.platform_core.dispatch import validate_dag


def amend(turn, pending, plan, completed, allowed):
    if not plan:
        return []
    _, goals, deps, roles, tools = plan
    added = goals.keys() - pending
    if (pending.intersection(completed) or not pending <= goals.keys() or len(turn.requests) + len(added) > 16
            or not set(roles.values()) <= allowed or added.intersection(turn.requests)
            or not validate_dag(deps, completed)):
        return []
    contract = turn.session.harness.contract
    if not contract.valid_order({**turn.roles, **roles}, {**turn.dependencies, **deps}):
        return []
    changes = []
    for key in sorted(pending):
        old, new = set(turn.dependencies[key]), set(deps[key])
        if (roles[key] != turn.roles[key] or not old <= new
                or set(tools.get(key, [])) != set(turn.tool_goals.get(key, []))):
            return []
        if new != old:
            changes.append(dict(op="ADD_DEPENDENCY", task=key, after=sorted(new-old)))
    # Every additional node must feed an outstanding objective.
    used = set(pending)
    queue = list(pending)
    while queue:
        for parent in deps.get(queue.pop(), []):
            if parent not in used:
                used.add(parent)
                queue.append(parent)
    if not added <= used:
        return []
    for key in sorted(added):
        changes.append(dict(op="ADD_TASK", task=key, agent=roles[key]))
        turn.requests[key] = goals[key]
        turn.roles[key] = roles[key]
        turn.tool_goals[key] = tools.get(key, [])
    turn.dependencies.update(deps)
    return changes
