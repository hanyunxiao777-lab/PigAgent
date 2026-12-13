"""将用户在方案中指定的门槛绑定到对应节点，不为企业预设业务合格线。"""

import math


def configure_checks(steps, rules):
    """校验质控与验证门槛。比较结果仅作为选育决策的额外依赖，不改动工具入参。"""
    checks = {"min_sample_retention": ("qc", 0), "min_best_correlation": ("compare", -1)}
    for metric, value in rules.items():
        if metric not in checks:
            raise ValueError("未知复核指标，请检查 review")
        key, low = checks[metric]
        if key not in steps:
            raise ValueError(f"{metric} 需要先配置 {key} 步骤")
        if type(value) not in (int, float) or not low <= value <= 1:
            raise ValueError(f"{metric} 必须在 {low} 至 1 之间")
        steps[key]["review"] = {metric: value}
        if key == "compare":
            # 比较节点的指标来自同一验证划分。没有可用相关系数时拒绝放行。
            for child in ("index", "selection"):
                if child in steps:
                    steps[child]["needs"] = sorted(set(steps[child]["needs"]) | {key})


def evaluate(step):
    """计算成功与允许下游使用分别判定。未设置门槛时保持专业工具原有业务判定。"""
    if step["status"] != "SUCCEEDED" or not step.get("review") or "assessment" in step:
        return
    metric, limit = next(iter(step["review"].items()))
    summary = step.get("summary", {})
    if metric == "min_sample_retention":
        before, after = summary.get("input_samples"), summary.get("samples")
        value = after / before if before and after is not None else None
        code = "LOW_RETENTION"
    else:
        values = [row.get("correlation") for row in summary.get("metrics", [])]
        value = max((n for n in values if n is not None and math.isfinite(n)), default=None)
        code = "LOW_VALIDATION"
    passed = value is not None and value >= limit
    step["assessment"] = dict(metric=metric, limit=limit, actual=value, passed=passed)
    if not passed:
        step["business"] = dict(business_status="NEEDS_REVIEW", can_use_downstream=False,
                                can_release=False, reason_codes=[code if value is not None else "NO_METRIC"],
                                allowed_actions=["view_partial", "revise_plan"])


def checkpoints(plan):
    """生成当前方案实际涉及的检查点，字段核对和意图理解由各自的上游入口负责。"""
    keys = plan["steps"]
    result = ["CP03", "CP04"]
    if "qc" in keys:
        result.append("CP05")
    if "compare" in keys or any(node["tool_id"] == "fit_model" for node in keys.values()):
        result.append("CP06")
    if keys.keys() & {"selection", "matching", "cull", "index", "pairs"}:
        result.append("CP07")
    return result + ["CP08", "CP09"]
