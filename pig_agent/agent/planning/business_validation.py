"""汇总业务目标及其交付权限。运行状态只说明计算是否执行完毕。"""


def outcome(report, *, preview=False):
    """用工具明细推导实际数量、缺额和证据缺口，任何时候都不通过放宽条件来填补名额。"""
    name = report["tool_id"]
    target = actual = gap = unit = None
    unknown = 0
    reasons = []
    if report["status"] != "SUCCEEDED":
        reasons.append("STEP_BLOCKED")
    elif name == "select_animals":
        actual, unit = len(report["selected"]), "头"
        if report["targets"]:
            target = sum(report["targets"].values())
            gap = sum(report["unfilled"].values())
        unknown = sum(value.startswith(("资格数据不足", "缺")) for value in report["reasons"].values())
        if unknown:
            reasons.append("ELIGIBILITY_UNKNOWN")
    elif name == "match_pairs":
        target = report["constraints"]["total_litters"]
        actual, gap, unit = report["allocated"], report["remaining"], "窝"
        for row in report["unallocated"]:
            if any("未知" in r or "不足" in r or "缺评分" in r for r in row["reasons"]):
                unknown += 1
        if unknown:
            reasons.append("PAIR_EVIDENCE_MISSING")
        for sex in ("male", "female"):
            capacity = report.get(sex + "_capacity_total")
            if gap and capacity is not None and capacity < target:
                reasons.append(sex.upper() + "_CAPACITY_LIMIT")
    elif name == "cull_animals":
        actual, unit = len(report["matched"]), "头"
        unknown = len(report["insufficient"])
        if unknown:
            reasons.append("CULL_EVIDENCE_MISSING")
    elif name == "compute_index":
        unknown = len(report["missing"])
        if unknown:
            reasons.append("INCOMPLETE_INDEX")
    # 仅有试算亲缘的报告可继续做逐对过滤，但不能被标成可签发的名单。
    evidence_gaps = name == "score_pairs" and any(
        not pair.get("relationship_verified") or pair.get("score") is None for pair in report.get("pairs", [])
    )
    if evidence_gaps:
        reasons.append("PAIR_EVIDENCE_MISSING")
    if gap and not reasons:
        reasons.append("QUOTA_SHORTFALL")
    if "STEP_BLOCKED" in reasons or unknown:
        state = "NEEDS_INPUT"
    elif gap:
        state = "PARTIALLY_FULFILLED" if actual else "UNFULFILLED"
    elif target is not None or name in ("cull_animals", "select_animals", "compute_replacements"):
        state = "FULFILLED"
    else:
        state = "NOT_APPLICABLE"
    usable = state in ("NOT_APPLICABLE", "FULFILLED")
    return dict(business_status=state, target=target, actual=actual, gap=gap, unit=unit,
                unknown=unknown, unknown_unit="对" if name == "match_pairs" else "头",
                reason_codes=reasons, constraints_verified=report.get("verified"),
                can_use_downstream=usable, can_release=usable and not evidence_gaps and not preview and not report.get("preview"),
                allowed_actions=["results"] if usable else ["view_partial", "revise_plan"])
