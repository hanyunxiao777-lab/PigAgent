"""对话与网站共用的运行事实。只从当前绑定的运行读取汇总，禁止跨档案比较。"""

from pig_agent.agent.state import TERMINAL
from .rules import diagnose
from pig_agent.agent.workflow.registry import describe


def report(run):
    """区分计算状态、待复核目标及可交付数量，输出供界面和对话直接使用的摘要。"""
    steps = run["steps"]
    findings = diagnose(steps)
    goals = [name for name, step in steps.items() if step["goal"]]
    review = [name for name in goals if (steps[name].get("business") or {}).get("can_use_downstream") is False]
    return dict(checkpoint="CP08" if run["status"] in TERMINAL else None,
                workflows=describe(steps), diagnostics=findings, goal_count=len(goals),
                delivered_count=len(run["delivered"]), review_required=review,
                paused=[key for key, step in steps.items() if step["status"] == "PAUSED"])


def revision_diff(agent, run):
    """只按数据库中登记的父运行取差异。限定同一档案版本，不混合两批个体的指标。"""
    parent_id = run.get("parent_run_id")
    if not parent_id:
        return None
    parent = agent.get_run(parent_id)
    for key in ("dataset_id", "version_id", "dataset_snapshot_id", "preview"):
        if run[key] != parent[key]:
            return {"status": "DIFFERENT_SCOPE"}
    changes, reused = [], []
    for name in sorted(run["steps"].keys() | parent["steps"].keys()):
        previous = parent["steps"].get(name, {})
        current = run["steps"].get(name, {})
        if current.get("reused_from") == parent_id:
            reused.append(name)
            continue
        # 同名节点也可能切换估计方法。只报告运行状态、业务状态和复用范围。
        changes.append(dict(step=name, before=previous.get("status"), after=current.get("status"),
                            before_business=(previous.get("business") or {}).get("business_status"),
                            after_business=(current.get("business") or {}).get("business_status")))
    return dict(status="OK", changed=changes, reused=reused)


def comparison(run):
    """只复述 compare_models 已校验同口径的验证指标，不对无关运行或不同性状做排序。"""
    step = run["steps"].get("compare", {})
    summary = step.get("summary", {})
    if step.get("status") != "SUCCEEDED" or not summary.get("metrics"):
        return {"status": "NO_COMPARISON", "hint": "尚无通过同口径校验的模型比较报告。"}
    return dict(status="OK", common_count=summary.get("common_count"), metrics=summary["metrics"],
                assessment=step.get("assessment"))
