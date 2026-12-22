"""Breeding decision rules. Limits are supplied by the confirmed plan."""
from pig_agent.platform_core.rules import RuleEngine, Threshold
from .semantics import count, number, rate, ratio


def best_correlation(summary):
    values = [number(row["correlation"]) for row in summary["metrics"] if row.get("correlation") is not None]
    if any(abs(n) > 1 for n in values):
        raise ValueError("相关系数越界")
    return max(values, default=None)


DEFINITIONS = (
    Threshold("min_sample_retention", "genotype_qc", "sample_retention", "ge", 0, 1,
              "LOW_RETENTION", "质控样本保留率须达到确认值"),
    Threshold("min_variant_retention", "genotype_qc", "variant_retention", "ge", 0, 1,
              "LOW_VARIANT_RETENTION", "位点保留率须达到确认值"),
    Threshold("min_best_correlation", "compare_models", "best_correlation", "ge", -1, 1,
              "LOW_VALIDATION", "共同验证集最高相关系数须达到确认值", unit="相关系数"),
    Threshold("min_common_heads", "compare_models", "common_heads", "ge", 1, 2147483647,
              "SMALL_VALIDATION", "共同验证个体头数不足", unit="头"),
    Threshold("min_common_coverage", "compare_models", "common_coverage", "ge", 0, 1,
              "LOW_COMMON_COVERAGE", "共同验证个体占全部验证个体比例偏低", severity="partial"),
    Threshold("min_trait_count", "compute_index", "trait_count", "ge", 1, 100000,
              "INSUFFICIENT_TRAITS", "指数绑定的性状数不足", unit="个性状"),
    Threshold("max_selection_rate", "select_animals", "selection_rate", "le", 0, 1,
              "HIGH_SELECTION_RATE", "入选头数占候选头数比例超过上限"),
    Threshold("min_selection_fulfillment", "select_animals", "selection_fulfillment", "ge", 0, 1,
              "SELECTION_SHORTFALL", "选留名额完成率不足", severity="partial"),
    Threshold("min_sires", "match_pairs", "sires", "ge", 1, 2147483647,
              "TOO_FEW_SIRES", "参与配种的公猪头数不足", unit="头"),
    Threshold("max_sire_share", "match_pairs", "sire_share", "le", 0, 1,
              "SIRE_CONCENTRATION", "单头公猪分配窝数占已分配总窝数比例过高"),
    Threshold("max_expected_inbreeding", "match_pairs", "expected_inbreeding", "le", 0, 1,
              "INBREEDING_LIMIT", "最高预期后代近交系数超过上限，仅适用于系谱 A 或 A/2"),
    Threshold("warn_min_coverage", "compare_models", "lowest_coverage", "ge", 0, 1,
              "LOW_COVERAGE", "存在覆盖率偏低的验证模型", severity="warning"),
    Threshold("min_index_coverage", "compute_index", "index_coverage", "ge", 0, 1,
              "LOW_INDEX_COVERAGE", "有指数评分的候选个体占比须达到确认值"),
    Threshold("min_litter_fulfillment", "match_pairs", "litter_fulfillment", "ge", 0, 1,
              "LITTER_SHORTFALL", "已分配窝数占目标窝数的比例偏低", severity="partial"),
    Threshold("max_unresolved_rate", "impute", "unresolved_rate", "le", 0, 1,
              "IMPUTATION_INCOMPLETE", "未解决基因型占比过高", severity="partial"),
)


def unresolved_rate(summary):
    n = count(summary["unresolved"])
    return ratio(n, n + count(summary["imputed"]))


METRICS = {
    "common_heads": lambda s: count(s["common_count"]),
    "common_coverage": lambda s: ratio(s["common_count"], s["validation_count"]),
    "trait_count": lambda s: count(s["bound_trait_count"]),
    "selection_rate": lambda s: ratio(s["selected_count"], s["selection_candidates"]),
    "selection_fulfillment": lambda s: ratio(s["selected_count"], s["selection_target"]),
    "sires": lambda s: count(s["used_males"]),
    "sire_share": lambda s: ratio(s["max_sire_litters"], s["allocated_litters"]),
    "expected_inbreeding": lambda s: number(s["max_expected_inbreeding"]),
    "sample_retention": lambda s: rate("sample_retention", s),
    "variant_retention": lambda s: rate("variant_retention", s),
    "best_correlation": best_correlation,
    "lowest_coverage": lambda s: min(rate("coverage", {**r, "validation_count": s["validation_count"]})
                                    for r in s["metrics"]),
    "unresolved_rate": unresolved_rate,
    "index_coverage": lambda s: ratio(s["index_scores_count"], s["candidate_count"], s.get("coverage")),
    "litter_fulfillment": lambda s: ratio(s["allocated_litters"], s["target_litters"]),
}


ENGINE = RuleEngine(DEFINITIONS, METRICS)
TARGETS = {"genotype_qc": "qc", "compare_models": "compare", "impute": "impute",
           "compute_index": "index", "match_pairs": "matching", "select_animals": "selection"}


def attach(steps, values):
    for key, value in values.items():
        rule = ENGINE.definitions.get(key)
        if not rule:
            raise ValueError(f"未知复核指标 {key}")
        target = TARGETS[rule.tool]
        if target not in steps:
            raise ValueError(f"{key} 需要先配置 {target} 步骤")
        step = steps[target]
        if key == "max_expected_inbreeding":
            scale = step["params"].get("scale")
            if scale not in ("A", "A/2") or steps.get("pairs", {}).get("params", {}).get("method") != scale:
                raise ValueError("近交规则需要系谱计算的 A 或 A/2，且选配尺度一致")
        step.setdefault("review", {})[key] = value
        step["decision_rules"] = ENGINE.compile(step["review"], step["tool_id"])
        if target == "compare" and rule.severity == "blocked":
            for child in ("index", "selection"):
                if child in steps:
                    steps[child]["needs"] = sorted(set(steps[child]["needs"]) | {target})


def evaluate_step(step):
    if step["status"] != "SUCCEEDED" or not step.get("review") or "assessment" in step:
        return
    try:
        tool = step["tool_id"]
        rules = ENGINE.compile(step["review"], tool)
        if step.get("decision_rules", rules) != rules:
            raise ValueError("规则发生变化")
        results = ENGINE.evaluate(tool, rules, step.get("summary", {}))
    except (KeyError, ValueError, TypeError):
        results = [dict(rule="contract", reason_code="RULE_MISMATCH", verdict="blocked", passed=False,
                        reason="规则版本不符，请重新预检", limit=None, actual=None)]
    step["rule_results"] = results
    severity = {"ok": 0, "warning": 1, "partial": 2, "blocked": 3}
    primary = max(results, key=lambda item: severity[item["verdict"]])
    step["assessment"] = dict(metric=primary["rule"], limit=primary["limit"],
                              actual=primary["actual"], passed=primary["passed"])
    if primary["verdict"] == "blocked":
        business = dict(step.get("business") or {})
        reasons = [r["reason_code"] for r in results if r["verdict"] == "blocked"]
        business.update(business_status="NEEDS_REVIEW", can_use_downstream=False, can_release=False,
                        reason_codes=list(dict.fromkeys([*business.get("reason_codes", []), *reasons])),
                        allowed_actions=["view_partial", "revise_plan"])
        step["business"] = business


def merge_review(step, level, note):
    ranks = {"ok": 0, "warning": 1, "partial": 2, "blocked": 3}
    for row in step.get("rule_results", []):
        if row["passed"]:
            continue
        level = max((level, row["verdict"]), key=ranks.get)
        note += " " + row["reason"] + ("，指标缺失。" if row["actual"] is None else "，未通过。")
    return level, note
