import re


def execute(tool, kwargs):
    from pig_agent.tools import get_tool
    from pig_agent.domains.breeding.tool_catalog import CALCULATIONS
    spec = CALCULATIONS.get(tool)
    if spec is None or spec.owner != "genomics" or spec.stage != "worker":
        raise ValueError("任务超出专业工具范围")
    return get_tool(tool)(**kwargs)


def review_result(tool, metrics):
    if tool == "convert_genotypes" and metrics.get("conversion_warnings"):
        return "warning", "转换完成，可继续质控与群体结构分析。" + "；".join(metrics["conversion_warnings"])
    if tool == "genotype_qc" and metrics.get("input_samples"):
        metrics["sample_retention"] = metrics["samples"] / metrics["input_samples"]
        if not metrics["samples"] or not metrics.get("variants"):
            return "blocked", "质控后无可用样本或位点，核对批次与过滤原因。"
    if tool == "run_pca":
        ratios = metrics.get("variance_explained", [])
        if not ratios or any(x < 0 or x > 1 for x in ratios) or sum(ratios) > 1.00001:
            return "blocked", "解释方差缺失或异常，停止解释群体结构。"
        metrics["reported_variance"] = sum(ratios)
    if tool == "impute" and metrics.get("unresolved"):
        return "partial", "仍有未填充位点，请核查后续模型输入。"
    return "ok", "已核对基因型处理结果。"


def run(turn):
    summary = turn.info["summary"]
    goals = [g for g, pattern in (("qc", "芯片质控|基因型质控"), ("impute", "填充"),
                                  ("pca", "PCA|群体结构|主成分")) if re.search(pattern, turn.text, re.I)]
    checks = [turn.check(goal) for goal in getattr(turn, "goals", goals)]
    return dict(genotyped=summary["genotyped"], matched=summary["matched"],
                unmatched_samples=sum(g["samples"] - g["linked_samples"] for g in turn.data["genotype_sets"].values()),
                checks=checks, mode="preflight")
