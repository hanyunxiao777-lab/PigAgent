"""14 核心群快照。以规范号清单确定范围，状态取截止日值，事件计数按闭区间统计。"""

from collections import Counter, defaultdict
from datetime import date

from pig_agent.domain.snapshot import snapshot_id
from ._common import ids, number, tool


def _latest(points):
    """在同一字段的带日期观测中取最新值。同日多值有冲突时保留未知。"""
    if not points:
        return None
    last = max(day for day, _ in points)
    values = {v for day, v in points if day == last}
    return values.pop() if len(values) == 1 else None


def metrics_at(pig, end, start=None, mating_complete=False):
    """汇集单猪静态信息、截止日有效表型及状态。缺日期记录不参与时间筛选。

    约定 mating 事件每条表示一次已配窝记录。无记录仅在调用方确认登记完整时计零。
    繁殖性状同时保留胎次明细，最新数值按各自测定日确定。
    """
    row = dict(pig["info"])
    if row.get("birth_date"):
        birth = date.fromisoformat(row["birth_date"])
        if birth > end:
            raise ValueError(f"{pig['animal_id']} 截止日尚未出生")
        row["age_months"] = (
            (end.year - birth.year) * 12 + end.month - birth.month - int(end.day < birth.day)
        )
    history, litters = defaultdict(list), []
    for code, observations in pig["traits"].items():
        valid = [
            o
            for o in observations
            if o["status"] == "valid" and o["measured_on"] and o["measured_on"] <= end
        ]
        # 混合测定口径时禁止将最后一条当作统一口径的数值。
        if len({(o["unit"], o["protocol"]) for o in valid}) == 1:
            row[code] = _latest([(o["measured_on"], o["value"]) for o in valid])
            row[code + "_unit"] = valid[0]["unit"]
        if code in ("TNB", "NBA"):
            for obs in valid:
                day = obs["measured_on"]
                litters.append(
                    dict(trait=code, day=day.isoformat(), parity=obs["parity"], value=obs["value"])
                )
                if obs["parity"] and obs["parity"].isdigit():
                    history["parity"].append((day, int(obs["parity"])))
    matings = 0
    uncertain_matings = False
    for event in pig["events"]:
        day = event["occurred_on"]
        if event["kind"] == "mating" and (not day or (
            event["status"] != "valid" and day <= end and (not start or start <= day)
        )):
            uncertain_matings = True
        if event["status"] != "valid" or not day or day > end:
            # 同日冲突不能悄悄回退到更早的正常值。用户修正后按新版本重新判定。
            if day and day <= end and event["status"] == "duplicate":
                for key in event["details"].keys() & {"parity", "teats", "health", "defect", "status", "mating_count"}:
                    history[key].append((day, None))
            continue
        if event["kind"] == "mating" and (not start or start <= day):
            matings += 1
        for key, value in event["details"].items():
            # 仅允许状态字段进入快照，避免原表中的同名列覆盖静态身份或性状。
            if key in ("parity", "teats", "mating_count"):
                value = int(value) if value.isdigit() else None
            elif key not in ("health", "defect", "status"):
                continue
            history[key].append((day, value))
    row.update({key: _latest(points) for key, points in history.items()})
    # 累计快照只能用于未限定起点的统计，绝不与逐窝事件累加。混合来源不明时保留未知。
    cumulative = row.pop("mating_count", None)
    if uncertain_matings or (history.get("mating_count") and matings and not start):
        count = None
    elif not start and history.get("mating_count"):
        count = cumulative
    else:
        count = matings if matings or mating_complete else None
    row.update(litters=litters, mating_count=count)
    return row


def checked_scores(report, sid, preview, end, field="index_scores"):
    """逐次校验排名依据的来源，防止跨快照或将预览当作正式结果。"""
    if (
        report["status"] != "SUCCEEDED"
        or report["dataset_snapshot_id"] != sid
        or report["preview"]
        and not preview
    ):
        raise ValueError("排名结果不可用、快照不符或仅限预览")
    if not report.get("business", {}).get("can_use_downstream", True):
        raise ValueError("排名证据不完整，请核对上游报告")
    cutoff = report.get("cutoff") or report.get("history", {}).get("cohort_parameters", {}).get("cutoff")
    if not cutoff:
        raise ValueError("排名缺少数据截止日，请按决策日期重新分群评估")
    if date.fromisoformat(cutoff) > end:
        raise ValueError("排名所用数据晚于决策截止日")
    return report[field]


@tool
def summarize_core(
    dataset,
    members,
    *,
    cutoff,
    start=None,
    index=None,
    farm=None,
    statuses=None,
    mating_complete=False,
    preview=False,
):
    """按指定核心群清单和可选场区、状态筛选，统计分性别存栏及 IT 中秩百分位。

    IT 百分位取 100 × (低于该分数的头数 + 同分头数的一半) / 有效头数。
    未知性别独立列示，不纳入公母分位计算。
    """
    sid = snapshot_id(dataset)
    end = date.fromisoformat(cutoff)
    begin = date.fromisoformat(start) if start else None
    if begin and begin > end or type(mating_complete) is not bool:
        raise ValueError("确认统计周期和登记完整性")
    scores = checked_scores(index, sid, preview, end) if index is not None else {}
    rows, excluded = {}, {}
    units = {
        "age_months": "月",
        "parity": "胎",
        "teats": "个",
        "mating_count": "窝",
        "IT_percentile": "%",
    }
    allowed = ids(statuses, "群体状态") if statuses is not None else None
    if not isinstance(members, (list, tuple)):
        raise TypeError("核心群需要个体清单")
    for a in ids(list(dict.fromkeys(members)), "核心群"):
        row = metrics_at(dataset["pigs"][a], end, begin, mating_complete)
        if farm and row.get("farm") != farm or allowed and row.get("status") not in allowed:
            excluded[a] = "场区或状态不符合或缺失"
            continue
        for k, v in row.items():
            if k.endswith("_unit") and units.setdefault(k[:-5], v) != v:
                raise ValueError(f"{k} 单位不一致")
        row["IT"] = number(scores[a]) if scores.get(a) is not None else None
        row["IT_percentile"] = None
        rows[a] = row
    if not rows:
        raise ValueError("无符合范围的核心群成员")
    counts, percentiles = {}, {}
    for sex in ("公", "母", "未知"):
        group = [a for a, r in rows.items() if r.get("sex", "未知") == sex]
        counts[sex] = len(group)
        usable = [a for a in group if rows[a]["IT"] is not None]
        percentiles[sex] = dict(n=len(usable), missing=sorted(set(group) - set(usable)))
        if sex == "未知":
            continue
        frequencies = Counter(rows[a]["IT"] for a in usable)
        below, ranks = 0, {}
        for score, n in sorted(frequencies.items()):
            ranks[score] = 100 * (below + n / 2) / len(usable)
            below += n
        for a in usable:
            rows[a]["IT_percentile"] = ranks[rows[a]["IT"]]
    coverage = {
        k: sum(r.get(k) is not None for r in rows.values())
        for k in set(units) | {"IT", "status", "health", "defect"}
    }
    return dict(
        dataset_snapshot_id=sid,
        preview=preview,
        period={"start": start, "cutoff": cutoff},
        core_metrics=rows,
        counts=counts,
        excluded=excluded,
        units=units,
        coverage=coverage,
        status_counts=dict(Counter(r.get("status") or "未知" for r in rows.values())),
        mating_count=sum(r["mating_count"] or 0 for r in rows.values())
        if coverage["mating_count"]
        else None,
        mating_complete=mating_complete,
        percentiles=percentiles,
        percentile_method="midrank_percent",
    )


def core_context(core):
    """供淘汰与更新复用同一次统计结果，保留统计周期、来源和预览标记。"""
    if core["tool_id"] != "summarize_core" or core["status"] != "SUCCEEDED":
        raise ValueError("需要可用的核心群快照")
    return dict(
        period=core.get("period"),
        dataset_snapshot_id=core["dataset_snapshot_id"],
        preview=core["preview"],
        counts=core["counts"],
    )
