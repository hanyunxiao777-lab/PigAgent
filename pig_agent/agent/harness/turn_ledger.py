"""Cumulative counters at LangGraph barriers, including successful sibling branches."""
from dataclasses import asdict
from .delivery import TaskContract


def merge(a, b):
    # Parallel nodes share one in-process meter. Summation would double-charge.
    if not a or not b:
        return b or a
    return {k: merge(a.get(k, {}), v) if isinstance(v, dict)
            else max(a.get(k, 0), v) for k, v in {**a, **b}.items()}


def snapshot(session):
    meter = session._trace.allowance.report()
    budget = session._budget
    with budget.repair_lock:
        return dict(calls=meter["calls"], tokens=meter["tokens"],
                    stages=meter["stage_calls"], tools=meter["tool_calls"], inspections=meter["inspections"],
                    repairs=dict(budget.repairs), replans=budget.replans,
                    corrections=dict(budget.corrections),
                    retries=budget.policy.retries-budget.remaining)


def restore(session, state):
    saved = state.get("contract")
    if saved:
        session.harness.contract = TaskContract(**{k:tuple(v) if isinstance(v,list) else v
                                                   for k,v in saved.items()})
    row = state.get("ledger")
    if not row:
        return
    meter, budget = session._trace.allowance, session._budget
    meter.count, meter.used = row["calls"], row["tokens"]
    meter.local_calls.update(row["stages"])
    meter.tools.update(row.get("tools", {}))
    meter.inspections = row["inspections"]
    budget.repairs.update(row["repairs"])
    budget.corrections.update(row["corrections"])
    budget.remaining = max(0, budget.policy.retries-row["retries"])
    budget.replans = row["replans"]


def checkpoint(session):
    return dict(ledger=snapshot(session), contract=asdict(session.harness.contract))
