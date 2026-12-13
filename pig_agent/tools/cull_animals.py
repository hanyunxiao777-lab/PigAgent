"""15 仅给出规则命中明细，不会改写或删除原始档案。"""

from ._common import evaluate, tool
from .summarize_core import core_context


@tool
def cull_animals(core, *, rules=None, mode="AND", sex=None):
    """在核心群指标快照上判定淘汰条件，分别列出命中、未命中及数据不足的个体。"""
    report = core_context(core)
    if not rules:
        return dict(**report, status="BLOCKED", issues=["缺淘汰条件"])
    if sex not in ("公", "母", None):
        raise ValueError("需指定公、母或全群")
    groups = {True: [], False: [], None: []}
    checks = {}
    for animal, row in core["core_metrics"].items():
        if sex and row.get("sex") != sex:
            continue
        hit, details = evaluate(row, rules, mode, core["units"])
        groups[hit].append(animal)
        checks[animal] = details
    if not checks:
        raise ValueError("适用范围为空")
    return dict(
        **report,
        sex=sex,
        mode=mode,
        rules=rules,
        checks=checks,
        total=len(checks),
        matched=groups[True],
        matched_count=len(groups[True]),
        unmatched=groups[False],
        insufficient=groups[None],
    )
