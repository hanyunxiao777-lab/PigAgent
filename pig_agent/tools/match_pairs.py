"""13 硬约束下的确定性贪心选配，可对同一张评分表反复调整容量。"""

from collections import Counter

from ._common import count, digest, evaluate, number, tool


def _capacities(setting, animals):
    """容量可统一给整数或逐头指定。未提供的个体容量保持未知。"""
    if isinstance(setting, dict):
        return {a: count(setting[a]) for a in animals if setting.get(a) is not None}
    return dict.fromkeys(animals, count(setting))


@tool
def match_pairs(
    pair_report,
    *,
    total_litters=None,
    max_relationship=None,
    scale=None,
    forbid_same_litter=None,
    male_capacity=None,
    female_capacity=None,
    rules=None,
):
    """按得分降序、规范号升序分配，资格条件使用 12 保存的特征。记录无法判定及未配原因。

    每次分配不超过三项剩余容量。贪心不能保证全局最优，返回实际缺额，不放宽硬约束。
    """
    if pair_report["status"] != "SUCCEEDED" or pair_report["tool_id"] != "score_pairs":
        raise ValueError("需要有效的配对评分表")
    if not scale or scale != pair_report["scale"] or type(forbid_same_litter) is not bool:
        raise ValueError("需确认同窝规则和相同亲缘尺度")
    if rules is None:
        raise ValueError("需确认健康与缺陷限制，无额外限制请传空列表")
    pairs = pair_report["pairs"]
    if total_litters != 0 and not any(p["score"] is not None for p in pairs):
        raise ValueError("无可用配对得分，请先补充第 12 项的评分规则、指标或亲缘数据")
    target, limit = count(total_litters, "总窝数"), number(max_relationship, "亲缘上限")
    cap_m = _capacities(male_capacity, {p["male"] for p in pairs})
    cap_f = _capacities(female_capacity, {p["female"] for p in pairs})
    eligible, rejected, matched = [], [], []
    for p in pairs:
        m, f = p["male"], p["female"]
        reasons = []
        if m not in cap_m or f not in cap_f:
            reasons.append("容量未知")
        if p.get("relationship_verified") is not True:
            reasons.append("亲缘证据不足")
        if p["relationship"] is None or number(p["relationship"]) > limit:
            reasons.append("亲缘未知" if p["relationship"] is None else "亲缘超限")
        if forbid_same_litter and p["same_litter"] is not False:
            reasons.append("窝号未知" if p["same_litter"] is None else "同窝")
        if p["score"] is None:
            reasons.append("缺评分")
        if rules:
            passed, _ = evaluate(p["features"], rules)
            if passed is not True:
                reasons.append("资格数据不足" if passed is None else "资格不符")
        if reasons:
            rejected.append(dict(male=m, female=f, reasons=reasons))
        else:
            eligible.append(p)
    used_m, used_f, remaining = Counter(), Counter(), target
    for p in sorted(eligible, key=lambda p: (-number(p["score"]), p["male"], p["female"])):
        m, f = p["male"], p["female"]
        n = min(remaining, cap_m[m] - used_m[m], cap_f[f] - used_f[f])
        if n:
            matched.append(
                dict(male=m, female=f, litters=n, score=p["score"], relationship=p["relationship"])
            )
            remaining -= n
            used_m[m] += n
            used_f[f] += n
        else:
            reason = (
                "已达总目标"
                if not remaining
                else "公猪容量已满"
                if used_m[m] == cap_m[m]
                else "母猪容量已满"
            )
            rejected.append(dict(male=m, female=f, reasons=[reason]))
    # 从最终明细重新汇总，避免只检查分配时的计数器而漏掉写表错误。
    for field, caps in (("male", cap_m), ("female", cap_f)):
        totals = Counter()
        for item in matched:
            totals[item[field]] += item["litters"]
        if sum(totals.values()) != target - remaining or any(n > caps[a] for a, n in totals.items()):
            raise ValueError("分配复核未通过")
    # 确认每一条交付记录都能追溯到通过亲缘、同窝与资格检查的原始配对。
    permitted = {(p["male"], p["female"]) for p in eligible}
    if any((r["male"], r["female"]) not in permitted or r["relationship"] > limit for r in matched):
        raise ValueError("配对硬约束复核未通过")
    return dict(
        dataset_snapshot_id=pair_report["dataset_snapshot_id"],
        preview=pair_report["preview"],
        score_id=digest(pair_report),
        method="greedy",
        matches=matched,
        unallocated=rejected,
        allocated=target - remaining,
        remaining=remaining,
        verified=True,
        # 每个公猪的容量只计一次。只在容量全部已知时给出可证明的上限。
        male_capacity_total=sum(cap_m.values()) if len(cap_m) == len({p["male"] for p in pairs}) else None,
        female_capacity_total=sum(cap_f.values()) if len(cap_f) == len({p["female"] for p in pairs}) else None,
        constraints=dict(
            total_litters=target,
            max_relationship=limit,
            scale=scale,
            rules=rules,
            forbid_same_litter=forbid_same_litter,
            male_capacity=cap_m,
            female_capacity=cap_f,
        ),
    )
