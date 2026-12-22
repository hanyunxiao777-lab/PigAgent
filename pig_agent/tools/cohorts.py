"""工具 02。基于一次导入的档案划分群体，生成可追溯的性状记录和达标统计。

成员资格、测定有效性和逐猪目标判定分开处理。群体之间可以重叠，每头猪的
测定只筛选一次，后续模型可以按成员清单引用同一批档案内的原始观测。
"""

import argparse
import json
import math
import operator
from collections import Counter
from copy import deepcopy
from datetime import date
from fractions import Fraction
from pathlib import Path
from typing import TypedDict, get_args
from pig_agent.domains.breeding.semantics import ratio

from .ingest import ImportResult
from pig_agent.domain.records import InfoField, Observation, PigRecord, exclusion_reason, observations_for
from pig_agent.domain.snapshot import load_snapshot, snapshot_id


# 仅接受声明过的群体角色和比较符，拒绝把用户文本作为 Python 表达式执行。
ROLES = ("reference", "candidate", "index_base")
DIMENSIONS = ("sex", "farm", "generation", "batch", "family")
COMPARISONS = {"≥": operator.ge, ">=": operator.ge, "≤": operator.le, "<=": operator.le,
               "=": operator.eq}


class Target(TypedDict):
    """逐猪目标，由用户提供比较方向、数值和与观测一致的单位。零是合法目标。"""

    op: str
    value: float
    unit: str


class TraitRule(TypedDict, total=False):
    """一个性状的取值和判断规则。缺省仅自动使用单条有效观测。

    aggregate 可选 mean 或 latest。缺省时多条测定仅交付明细。
    target 省略时不产生达标名单，避免把尚未提供的阈值当成零。
    """

    aggregate: str
    target: Target


class CohortPlan(TypedDict, total=False):
    """可序列化的群体分析方案，所有字段都可省略。

    scope 限定公共范围，groups 按角色在范围内再筛选。cutoff 使用 ISO 日期。
    traits 的键是快照中的规范性状代码，省略时查看本次导入实际出现的性状。
    """

    scope: dict
    groups: dict[str, dict]
    cutoff: str
    traits: dict[str, TraitRule]


def _check_keys(value, allowed, name: str) -> None:
    """拒绝非对象配置及未知键，避免拼错筛选字段后悄悄扩大范围。"""
    if not isinstance(value, dict) or value.keys() - set(allowed):
        raise ValueError(f"{name} 应为对象，支持字段 {sorted(allowed)}")


def _filters(rule: dict, name: str, registered: set[str]) -> dict:
    """校验字段与性状代码，将非空字符串列表编译为集合，供逐猪匹配复用。"""
    _check_keys(rule, (*get_args(InfoField), "animal_ids", "has_genotype", "require_traits"), name)
    filters = {}
    for key, values in rule.items():
        if key == "has_genotype":
            if not isinstance(values, bool):
                raise ValueError(f"{name}.has_genotype 必须为布尔值")
            filters[key] = values
        else:
            if not isinstance(values, list) or not values or not all(
                isinstance(v, str) and v.strip() for v in values
            ):
                raise ValueError(f"{name}.{key} 需要非空文本列表")
            filters[key] = set(values)
            if key == "require_traits" and filters[key] - registered:
                raise ValueError(f"{name} 包含字典未登记的性状 {sorted(filters[key] - registered)}")
    return filters


def _matches(pig: PigRecord, filters: dict, cutoff: date | None) -> bool:
    """普通字段在指定集合内即可。明确列出的必需性状则须逐项有截止日内的有效测定。"""
    for key, values in filters.items():
        if key == "has_genotype":
            # 这里只判断是否已有文件引用，不能据此推断已通过基因型质控。
            if bool(pig["genotype_refs"]) != values:
                return False
        elif key == "require_traits":
            # 只有显式要求时才按表型过滤，避免候选猪因尚无测定而提前被排除。
            if any(not observations_for(pig, code, cutoff=cutoff) for code in values):
                return False
        elif key == "animal_ids":
            if pig["animal_id"] not in values:
                return False
        elif pig["info"].get(key) not in values:
            return False
    return True


def _members(pigs: dict[str, PigRecord], plan: CohortPlan, cutoff: date | None,
             registered: set[str], issues: list[str]) -> dict[str, list[str]]:
    """生成公共范围和显式指定的角色清单，保留重叠成员并报告空群或未匹配编号。

    截止日后出生的个体不进入本期范围。缺少出生日期时仍可参与群体概况，
    但不据此推断历史在群状态。观测的日期限制另行执行。
    """
    groups = plan.get("groups", {})
    _check_keys(groups, ROLES, "groups")
    scope = _filters(plan.get("scope", {}), "scope", registered)
    members = {"scope": []}
    undated = 0
    for animal, pig in sorted(pigs.items()):
        if not _matches(pig, scope, cutoff):
            continue
        birth = pig["info"].get("birth_date")
        if cutoff and birth and date.fromisoformat(birth) > cutoff:
            continue
        if cutoff and not birth:
            undated += 1
        members["scope"].append(animal)
    if undated:
        issues.append(f"{undated} 头缺出生日期，保留在范围内，无法核实截止日时的年龄")
    for role, config in groups.items():
        filters = _filters(config, role, registered)
        members[role] = [a for a in members["scope"] if _matches(pigs[a], filters, cutoff)]
    for role, ids in members.items():
        if not ids:
            issues.append(f"{role} 没有符合条件的成员，请核对范围和缺失字段")
        rule = plan.get("scope", {}) if role == "scope" else groups[role]
        excluded = sorted(set(rule.get("animal_ids", [])) - set(ids))
        if excluded:
            issues.append(f"{role} 指定编号中有 {len(excluded)} 头未入群，示例 {excluded[:5]}")
    return members


def _profile(pigs: dict[str, PigRecord], ids: list[str]) -> dict:
    """按唯一成员汇总各维度和样本覆盖。分开返回缺失字段数，避免与文字标签混淆。"""
    profile = {}
    for key in DIMENSIONS:
        counts = Counter(pigs[a]["info"].get(key) for a in ids)
        missing = counts.pop(None, 0)
        profile[key] = {"counts": dict(counts), "missing": missing}
    return {"animals": len(ids), "genotyped": sum(bool(pigs[a]["genotype_refs"]) for a in ids),
            "dimensions": profile, "traits": {}}


def _check_rule(code: str, rule: TraitRule) -> None:
    """检查聚合方法及可选达标条件。错误单位与实际观测的匹配另由统计步骤处理。"""
    _check_keys(rule, ("aggregate", "target"), code)
    if "aggregate" in rule and rule["aggregate"] not in ("mean", "latest"):
        raise ValueError(f"{code} 重复测定取值规则应为 mean 或 latest")
    if "target" not in rule:
        return
    target = rule["target"]
    _check_keys(target, Target.__annotations__, f"{code}.target")
    if not isinstance(target.get("op"), str) or target["op"] not in COMPARISONS:
        raise ValueError(f"{code} 目标比较符应为 ≥、≤ 或 =")
    value = target.get("value")
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ValueError(f"{code} 目标值应为有限数值")
    if not isinstance(target.get("unit"), str) or not target["unit"].strip():
        raise ValueError(f"{code} 目标须指定单位")


def _select(items: list[Observation], indices: list[int], method: str | None) -> tuple[list[int], str]:
    """返回参与一猪一值计算的观测下标和选择原因，绝不以文件行序裁决并列。

    单次有效测定可直接使用。多次取最新时须能比较所有日期，并且最新日仅有一条。
    未能选择时保留有效下标供上游查阅，空的参与列表表示不能判断单值。
    """
    if not indices:
        return [], "unavailable"
    if len(indices) == 1:
        return indices, "single"
    if method == "mean":
        return indices, "mean"
    if method is None:
        return [], "needs_rule"
    dates = [items[i]["measured_on"] for i in indices]
    if None in dates:
        return [], "undated_latest"
    latest = max(dates)
    winners = [i for i in indices if items[i]["measured_on"] == latest]
    return (winners, "latest") if len(winners) == 1 else ([], "tied_latest")


def _record(pig: PigRecord, code: str, cutoff: date | None, rule: TraitRule) -> dict:
    """保存有效观测及实际取值所用的零起始下标，按快照、个体、性状、下标可回查原件。

    下标指向原始列表，即使中间有缺测或日期越界也不重排。逐项汇总被排除原因，
    避免将口径待确认、无效或重复观测都报告成未测定。
    """
    items = pig["traits"].get(code, [])
    indices, rejected = [], Counter()
    for i, item in enumerate(items):
        reason = exclusion_reason(item, cutoff)
        if reason is None:
            indices.append(i)
        else:
            rejected[reason] += 1
    used, reason = _select(items, indices, rule.get("aggregate"))
    row = dict(valid_indices=indices, used_indices=used, reason=reason,
               excluded=dict(rejected), value=None)
    if used:
        # 用十进制文本构造精确分数，让 0.1 与 0.2 的均值按 0.15 判等。
        value = sum(Fraction(str(items[i]["value"])) for i in used) / len(used)
        row["value"] = float(value)
        if "target" in rule:
            target = rule["target"]
            row["met"] = COMPARISONS[target["op"]](value, Fraction(str(target["value"])))
    return row


def _summarize(rows: dict, ids: list[str], target: Target | None) -> dict:
    """按群体统计观测条数、可评估头数和取值失败原因，每头猪最多计入分母一次。

    没有有效观测、存在观测但无法聚合、可得单值三类互斥。没有目标时省略达标字段，
    分母为零时达标率为 None，避免将无法判断显示成全部未达标。
    """
    reasons, excluded = Counter(), Counter()
    observations = evaluable = passed = absent = 0
    for animal in ids:
        row = rows[animal]
        reasons[row["reason"]] += 1
        excluded.update(row["excluded"])
        observations += len(row["valid_indices"])
        evaluable += row["value"] is not None
        passed += row.get("met", False)
        absent += not row["valid_indices"] and not row["excluded"]
    unavailable = reasons["unavailable"]
    stats = dict(valid_observations=observations, animals_with_valid=len(ids) - unavailable,
                 evaluable=evaluable, unavailable=unavailable, no_records=absent,
                 unresolved=len(ids) - unavailable - evaluable, reasons=dict(reasons),
                 excluded_observations=dict(excluded))
    if target is not None:
        stats["attainment"] = dict(status="SUCCEEDED" if evaluable else "BLOCKED",
                                   passed=passed, denominator=evaluable,
                                   rate=ratio(passed, evaluable) if evaluable else None)
    return stats


def define_cohorts(dataset: ImportResult, plan: CohortPlan | None = None) -> dict:
    """读取一次导入结果和可选方案，返回成员、性状记录、分群摘要与待补事项。

    不修改输入档案。未指定群体角色时仅生成 scope。未指定性状时只检查已出现的
    性状。无分母或目标单位不符时暂停相应判断，其他性状与成员清单仍可独立使用。
    """
    plan = {} if plan is None else deepcopy(plan)
    _check_keys(plan, CohortPlan.__annotations__, "plan")
    if "cutoff" in plan and not isinstance(plan["cutoff"], str):
        raise ValueError("cutoff 应为 ISO 日期字符串")
    cutoff = date.fromisoformat(plan["cutoff"]) if "cutoff" in plan else None
    pigs = dataset["pigs"]
    issues = []
    registered = {entry["code"] for entry in dataset["registry"]["traits"]}
    members = _members(pigs, plan, cutoff, registered, issues)
    summaries = {role: _profile(pigs, ids) for role, ids in members.items()}
    present = sorted({code for pig in pigs.values() for code in pig["traits"]})
    rules = plan.setdefault("traits", {code: {} for code in present})
    _check_keys(rules, registered, "traits")
    records = {}
    blocked = any(not ids for ids in members.values())
    for code, rule in rules.items():
        _check_rule(code, rule)
        # 以导入快照的有效记录为准，禁止跨单位或跨口径汇总同一性状。
        definitions = {(o["unit"], o["protocol"]) for a in members["scope"]
                       for o in observations_for(pigs[a], code, cutoff=cutoff)}
        if len(definitions) > 1:
            raise ValueError(f"{code} 快照中存在多个有效单位或测定口径")
        unit, protocol = next(iter(definitions), (None, None))
        target = rule.get("target")
        mismatch = target is not None and unit is not None and target["unit"] != unit
        if mismatch:
            issues.append(f"{code} 目标单位 {target['unit']} 与观测单位 {unit} 不一致，未判断达标")
        effective = {k: v for k, v in rule.items() if k != "target" or not mismatch}
        rows = {a: _record(pigs[a], code, cutoff, effective) for a in members["scope"]}
        records[code] = {"unit": unit, "protocol": protocol, "animals": rows}
        for role, ids in members.items():
            stats = _summarize(rows, ids, effective.get("target"))
            if mismatch:
                # 单位不兼容时仍能交付已筛选的观测，但没有可比较的分子或分母。
                stats["attainment"] = dict(status="BLOCKED", reason="unit_mismatch",
                                           passed=None, denominator=None, rate=None)
            if target is not None and stats["attainment"]["status"] == "BLOCKED":
                blocked = True
            summaries[role]["traits"][code] = stats
            if ids and not stats["valid_observations"]:
                issues.append(f"{role} 的 {code} 无有效观测，请核对字段、测定口径与日期")
            if stats["unresolved"]:
                issues.append(f"{role} 的 {code} 有 {stats['unresolved']} 头多次测定无法取单值")
    # 只请求可用性时，即使观测全部待确认，也已完成这一统计任务。
    return dict(tool_id="define_cohorts", version="1.0", dataset_snapshot_id=snapshot_id(dataset),
                status="BLOCKED" if blocked else "SUCCEEDED",
                parameters=plan, cohorts=members, trait_records=records, summary=summaries,
                issues=issues, import_issues=list(dataset["issues"]))


def main(argv: list[str] | None = None, *, prog: str | None = None) -> int:
    """校验本地快照和可选 JSON 方案，打印摘要，按需将完整结果写到新文件。

    选择性状或角色有缺项时仍交付可用统计。步骤受阻返回 1，输入或输出路径错误
    由 argparse 以状态码 2 报告。已有文件不会被覆盖。
    """
    parser = argparse.ArgumentParser(prog=prog, description="群体划分、观测筛选及逐猪达标统计")
    parser.add_argument("snapshot", type=Path, help="统一导入生成的档案快照")
    parser.add_argument("--plan", type=Path, help="群体规则及性状取值方案 JSON")
    parser.add_argument("--output", type=Path, help="完整分析结果的新文件路径")
    args = parser.parse_args(argv)
    try:
        plan = json.loads(args.plan.read_text(encoding="utf-8-sig")) if args.plan else {}
        if not isinstance(plan, dict):
            raise ValueError("方案必须是 JSON 对象")
        result = define_cohorts(load_snapshot(args.snapshot), plan)
        if args.output:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            with args.output.open("x", encoding="utf8") as stream:
                json.dump(result, stream, ensure_ascii=False, indent=2, allow_nan=False)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    print(json.dumps({k: result[k] for k in ("status", "summary", "issues", "import_issues")},
                     ensure_ascii=False, indent=2))
    return 0 if result["status"] == "SUCCEEDED" else 1


if __name__ == "__main__":
    raise SystemExit(main())
