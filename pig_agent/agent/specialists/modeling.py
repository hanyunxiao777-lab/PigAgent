from pig_agent.agent.workflow.eligibility import candidates, baseline


def execute(tool, kwargs):
    from pig_agent.tools import get_tool
    from pig_agent.domains.breeding.tool_catalog import CALCULATIONS
    spec = CALCULATIONS.get(tool)
    if spec is None or spec.owner != "modeling" or spec.stage != "worker":
        raise ValueError("任务超出专业工具范围")
    return get_tool(tool)(**kwargs)


def review_result(tool, metrics):
    if tool == "fit_model":
        if not metrics.get("train_count") or not metrics.get("estimates_count"):
            return "blocked", "训练或估计结果为空，请核对标签和分群。"
        return "ok", "已核对训练头数及估计条数。未验证的估计不能说明泛化能力。"
    rows = [m for m in metrics.get("metrics", []) if m.get("correlation") is not None]
    if not metrics.get("common_count") or not rows:
        return "partial", "缺少共同验证样本或相关系数，不能推荐优胜模型。"
    best = max(m["correlation"] for m in rows)
    metrics["highest_correlation"] = best
    metrics["leaders"] = [m["model_id"] for m in rows if abs(m["correlation"]-best) < 1e-8]
    if best <= 0:
        return "warning", "验证相关性非正，复核方向、标签和划分后再考虑使用。"
    return "ok", "已核对共同验证集。最高相关系数单独列示，择优按方案主指标执行，不自动替换模型。"


def run(turn):
    traits = list(turn.info["summary"]["traits"])
    selected = [t for t in traits if t in turn.text] or traits
    base = baseline(turn.data)
    results = []
    for trait in selected[:8]:
        heads = sum(any(row["status"] == "valid" for row in pig["traits"].get(trait, []))
                    for pig in turn.data["pigs"].values())
        # Recount from the current snapshot even for older cached inspections.
        item = candidates({**turn.info, "valid_heads": {trait: heads}}, trait)
        item["valid_heads"] = heads
        item["baseline"] = base if any(m["model_id"] == base for m in item["available"]) else None
        results.append(item)
    return dict(traits=results, remaining=max(0, len(selected)-8), mode="eligibility")
