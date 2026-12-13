"""11 以确认的阶段得分排序，再应用资格、分性别目标与同窝上限。"""

from collections import Counter
from datetime import date
from decimal import Decimal

from pig_agent.domain.snapshot import snapshot_id
from ._common import ROUNDING, count, evaluate, ids, number, tool
from .summarize_core import checked_scores, metrics_at


def _targets(quotas, rates, rounding, sizes):
    """选留率的分母为该性别全部候选猪，人数与比例只能采用一种口径。"""
    if quotas is not None and rates is not None:
        raise ValueError("请在固定名额和按比例留种之间选择一种")
    if quotas is not None:
        return {s: count(n) for s, n in quotas.items()}
    if not rates or rounding not in ROUNDING:
        return {}
    result = {}
    for sex, rate in rates.items():
        if not 0 <= number(rate) <= 1:
            raise ValueError("选留率须在 0 到 1 之间")
        raw = Decimal(str(rate)) * sizes[sex]
        result[sex] = int(raw.to_integral_value(rounding=ROUNDING[rounding]))
    return result


@tool
def select_animals(
    dataset,
    candidates,
    ranking,
    *,
    stage,
    cutoff,
    basis="IT",
    higher_is_better=None,
    rules=None,
    mode="AND",
    quotas=None,
    rates=None,
    rounding=None,
    per_litter=None,
    litter_tiers=None,
    tier_limits=None,
    preview=False,
):
    """接受 10 的 IT、08 的 GEBV 或外部确认的窝分数报告。按分数后按规范号稳定排序。

    先检查资格，再扣同窝同性别名额，最后扣性别总名额。空规则列表表示确认不另设资格条件，
    None 表示尚未提供规则。只有同窝限额时，允许按各窝独立选留。
    """
    if stage not in ("产房", "保育", "测定") or (higher_is_better is not None and type(higher_is_better) is not bool):
        raise ValueError("阶段或排序方向不正确")
    sid = snapshot_id(dataset)
    expected = {"IT": "compute_index", "GEBV": "fit_model"}.get(basis)
    if expected and ranking.get("tool_id") != expected:
        raise ValueError("排名工具与选留依据不一致")
    field = {"IT": "index_scores", "GEBV": "estimates", "litter": "litter_scores"}[basis]
    end = date.fromisoformat(cutoff)
    scores = checked_scores(ranking, sid, preview, end, field)
    if basis == "GEBV" and ranking["estimate_type"] != "GEBV":
        raise ValueError("排名类型必须是 GEBV")
    # 不能把基准群或验证群的预测值误用为本次候选资格。核对范围后再算比例分母。
    candidates = ids(candidates)
    approved = ranking.get("candidate_ids")
    if approved is None:
        raise ValueError("缺少已确认的候选群，请重新生成排名")
    outside = sorted(set(candidates) - set(approved))
    if outside:
        raise ValueError(f"候选范围越界 {len(outside)} 头，请复核 {outside[:5]}")
    direction = ranking.get("higher_is_better")
    if direction is not None and type(direction) is not bool:
        raise ValueError("排名方向无效")
    if higher_is_better is not None and direction is not None and higher_is_better != direction:
        raise ValueError("选留与上游排序方向冲突，请重新确认")
    if higher_is_better is None:
        higher_is_better = direction
    if higher_is_better is None:
        raise ValueError("缺少排序方向，请确认后再选留")
    rows = {a: metrics_at(dataset["pigs"][a], end) for a in candidates}
    values, reasons, checks = {}, {}, {}
    sizes = Counter(row.get("sex", "未知") for row in rows.values())
    for a, row in rows.items():
        key = row.get("litter_id") if basis == "litter" else a
        if scores.get(key) is None:
            reasons[a] = "缺排名数据"
        else:
            values[a] = number(scores[key])
    order = sorted(values, key=lambda a: (-values[a] if higher_is_better else values[a], a))
    targets = _targets(quotas, rates, rounding, sizes)
    if targets.keys() - {"公", "母"} or per_litter is not None and tier_limits is not None:
        raise ValueError("性别名额或分档上限配置不正确")
    issues = []
    if rules is None:
        issues.append("待确认资格条件")
    if not targets and not per_litter and not tier_limits or rates is not None and not targets:
        issues.append("待确认选留名额或比例与取整规则")
    if not order:
        issues.append("没有可用排名")
    selected, used, by_litter = [], Counter(), Counter()
    for a in order:
        row = rows[a]
        sex, litter = row.get("sex"), row.get("litter_id")
        if rules:
            units = {k[:-5]: v for k, v in row.items() if k.endswith("_unit")}
            units.update(age_months="月", teats="个", parity="胎", mating_count="窝")
            passed, checks[a] = evaluate(row, rules, mode, units)
            if passed is not True:
                reasons[a] = "资格数据不足" if passed is None else "资格未通过"
                continue
        if issues:
            continue
        if not sex or targets and sex not in targets:
            reasons[a] = "缺性别" if not sex else "不在目标范围"
            continue
        limits = per_litter
        if tier_limits is not None:
            tier = (litter_tiers or {}).get(litter)
            if tier not in tier_limits:
                reasons[a] = "缺窝分档或分档名额"
                continue
            limits = tier_limits[tier]
        if limits is not None:
            if not litter or sex not in limits:
                reasons[a] = "缺窝号或同窝名额"
                continue
            if by_litter[litter, sex] >= count(limits[sex]):
                reasons[a] = "同窝名额已满"
                continue
        if targets and used[sex] >= targets[sex]:
            reasons[a] = "性别名额已满"
            continue
        selected.append(a)
        used[sex] += 1
        by_litter[litter, sex] += 1
    return dict(
        status="BLOCKED" if issues else "SUCCEEDED",
        issues=issues,
        preview=preview,
        dataset_snapshot_id=sid,
        stage=stage,
        cutoff=cutoff,
        basis=basis,
        scores=values,
        candidate_ids=candidates,
        ranking_cutoff=ranking.get("cutoff"),
        ranking_id=ranking.get("model_run_id") or ranking.get("bindings"),
        ranks={a: i for i, a in enumerate(order, 1)},
        selected=selected,
        reasons=reasons,
        checks=checks,
        denominators=dict(sizes),
        targets=targets,
        unfilled={s: n - used[s] for s, n in targets.items()},
        proportions={s: used[s] / n for s, n in sizes.items()},
        rules=rules,
        mode=mode,
        per_litter=per_litter,
        litter_tiers=litter_tiers,
        tier_limits=tier_limits,
        rates=rates,
        rounding=rounding,
        higher_is_better=higher_is_better,
    )
