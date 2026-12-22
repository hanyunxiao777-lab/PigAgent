"""Framework-neutral validation of task dependencies and selection of usable inputs."""


def validate_dag(dependencies, completed=()):
    waiting = set(dependencies)
    available = set(completed)
    while waiting:
        ready = {task for task in waiting if set(dependencies[task]) <= available}
        if not ready:
            return False
        waiting -= ready
        available |= ready
    return True


def resolve_dependencies(needs, *, usable, terminal, minimum=None):
    accepted = [key for key in needs if usable(key)]
    pending = [key for key in needs if key not in accepted and not terminal(key)]
    excluded = [key for key in needs if key not in accepted and key not in pending]
    if minimum is None:
        return ("blocked" if excluded else "waiting" if pending else "ready"), accepted, excluded
    # Wait for eligible candidates until they finish so scheduling order cannot affect the ranking.
    if pending:
        return "waiting", accepted, excluded
    return ("ready" if len(accepted) >= minimum else "blocked"), accepted, excluded
