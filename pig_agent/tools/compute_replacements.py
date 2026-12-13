"""16 按期末存栏计算更新数。十进制运算避免浮点误差造成多进一头。"""

from decimal import Decimal

from ._common import ROUNDING, number, tool
from .summarize_core import core_context


@tool
def compute_replacements(core, *, rates=None, basis=None, rounding=None, group_by="sex", aggregate=None):
    """使用快照周期，按性别或场区等互斥字段分组。比例使用小数或百分号字符串。

    各组先取整，明确指定 sum_rounded 时再相加。未给取整规则仍保留可核对的乘积。
    """
    report = core_context(core)
    if group_by not in ("sex", "farm", "batch", "status", "breed"):
        raise ValueError("不支持该分组字段")
    if aggregate not in (None, "sum_rounded"):
        raise ValueError("仅支持分组取整后相加")
    bases = {"公": 0, "母": 0} if group_by == "sex" else {}
    for row in core["core_metrics"].values():
        key = row.get(group_by) or "未知"
        bases[key] = bases.get(key, 0) + 1
    issues, groups = [], {}
    if not report["period"] or not report["period"].get("cutoff"):
        issues.append("缺少统计截止日")
    if basis != "closing_stock":
        issues.append("请确认采用期末存栏 closing_stock")
    if not rates:
        issues.append("缺分组更新率")
    if rounding not in ROUNDING:
        issues.append("请指定 up、down 或 nearest 取整")
    # 周期、口径和取整属于全局条件。个别分组缺基数只阻塞该组与合计，
    # 其他组是否能计算不应取决于调用方写入字典的先后顺序。
    ready = not issues
    for key, rate in (rates or {}).items():
        if key not in bases:
            issues.append(f"{key} 无基数")
            continue
        if isinstance(rate, str) and rate.endswith("%"):
            try:
                ratio = Decimal(rate[:-1]) / 100
            except ArithmeticError as exc:
                raise ValueError("百分比格式无效") from exc
        else:
            number(rate)
            ratio = Decimal(str(rate))
        if not ratio.is_finite() or not 0 <= ratio <= 1:
            raise ValueError("更新率必须在 0 至 100% 之间")
        raw = bases[key] * ratio if basis == "closing_stock" else None
        result = None
        if raw is not None and ready:
            result = int(raw.to_integral_value(rounding=ROUNDING[rounding]))
        groups[key] = dict(
            base=bases[key],
            rate=float(ratio),
            raw=float(raw) if raw is not None else None,
            replacements=result,
        )
    total = sum(g["replacements"] for g in groups.values()) if aggregate and not issues else None
    return dict(
        **report,
        status="BLOCKED" if issues else "SUCCEEDED",
        issues=issues,
        groups=groups,
        bases=bases,
        group_by=group_by,
        basis=basis,
        rounding=rounding,
        total=total,
        aggregate=aggregate,
    )
