import re


def execute(tool, kwargs):
    from pig_agent.tools import get_tool
    from pig_agent.domains.breeding.tool_catalog import CALCULATIONS
    spec = CALCULATIONS.get(tool)
    if spec is None or spec.owner != "breeding" or spec.stage != "worker":
        raise ValueError("任务超出专业工具范围")
    return get_tool(tool)(**kwargs)


def review_result(tool, metrics):
    if tool == "match_pairs" and metrics.get("remaining"):
        return "partial", "窝数未满足，请核对配种容量及亲缘约束。"
    key = {"compute_index":"index_scores_count","select_animals":"selected_count",
           "score_pairs":"pairs_count","match_pairs":"matches_count"}.get(tool)
    if key and not metrics.get(key):
        return "warning", "没有可交付条目，核对候选范围和业务规则。"
    return "ok", "已核对该步骤实际交付量，正式决策仍需业务确认。"


def run(turn):
    goals = [g for g, pattern in (("evaluation", "评估|育种值"), ("genomic_selection", "指数|选留|选种"), ("mating", "配种|选配"),
                                  ("culling", "淘汰"), ("replacement", "后备|更新"))
             if re.search(pattern, turn.text)]
    return dict(checks=[turn.check(g) for g in getattr(turn, "goals", goals)],
                mode="preflight")
