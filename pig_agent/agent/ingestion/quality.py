"""从统一档案提取数据损失、身份对齐和事件覆盖，质量确认只对当前批次生效。"""

from collections import Counter
from pig_agent.tools._common import digest


def assess(data, snapshot):
    """按来源统计被拒的行和包含重复观测的行。重复行已包含在接受行中，不重复扣减。"""
    summary = data["summary"]
    duplicates = set()
    undated = invalid_events = 0
    for pig in data["pigs"].values():
        for items in [*pig["traits"].values(), pig["events"]]:
            for item in items:
                if item["status"] == "duplicate":
                    src = item["source"]
                    duplicates.add((src["file"], src["sheet"], src["row"]))
                if "measured_on" in item and item["status"] == "valid" and not item["measured_on"]:
                    undated += 1
                if "occurred_on" in item and (not item["occurred_on"] or item["status"] != "valid"):
                    invalid_events += 1
    counts = Counter((file, sheet) for file, sheet, _ in duplicates)
    tables = []
    for i, table in enumerate(data["tables"]):
        rejected = table.get("rejected_rows", [])
        tables.append(dict(number=i + 1, total=table["rows"] + len(rejected), accepted=table["rows"],
                           rejected=len(rejected), rejected_rows=rejected, conflicts=table.get("conflict_fields", 0),
                           duplicate_rows=counts[table["file"], table["sheet"]]))
    groups = data["genotype_sets"].values()
    unmatched = sum(g["samples"] - g["linked_samples"] for g in groups)
    metrics = dict(rejected=sum(t["rejected"] for t in tables), duplicate_rows=len(duplicates),
                   conflicts=summary.get("conflict_fields", 0), invalid_events=invalid_events,
                   unmapped_samples=unmatched, missing_genotypes=len(summary["missing_genotypes"]),
                   genotype_only=len(summary["genotype_only"]), multiple_samples=len(summary["multiple_samples"]))
    no_link = bool(groups and tables and not summary["matched"])
    codes = [name.upper() for name, count in metrics.items() if count]
    if no_link:
        codes.append("NO_LINK")
    return dict(**metrics, tables=tables, matched=summary["matched"], animals=summary["animals"],
                tabular_animals=summary["tabular_animals"], genotyped=summary["genotyped"],
                samples=sum(g["samples"] for g in groups), undated_measurements=undated, no_link=no_link,
                reason_codes=codes, requires_review=bool(codes), quality_id=digest([snapshot, tables, metrics]))


def guard(tool, params, quality, acknowledged, preview):
    """只限制受影响的分支。确认范围损失不能使未匹配样本变成有效训练资料。"""
    joint = tool == "fit_model" and params.get("model_id") != "ablup"
    if joint and quality["no_link"]:
        return "表型与芯片匹配为零，请补交编号对照表"
    if joint and quality["multiple_samples"]:
        return "同一个体关联多个样本，请核对并更正样本映射"
    if not preview and not acknowledged and quality["requires_review"] and (
        joint or tool in ("compute_index", "select_animals", "match_pairs", "cull_animals", "compute_replacements")
    ):
        return "请核对数据质量与分析范围，修正资料或确认可用范围"
    return None
