from collections import Counter, defaultdict
from statistics import median
from pig_agent.agent.contracts import Issue


def execute(tool, kwargs):
    from pig_agent.tools import get_tool
    from pig_agent.domains.breeding.tool_catalog import CALCULATIONS
    spec = CALCULATIONS.get(tool)
    if spec is None or spec.owner != "quality" or spec.stage != "worker":
        raise ValueError("任务超出专业工具范围")
    inspection = audit(kwargs["dataset"])
    output = get_tool(tool)(**kwargs)
    output["phenotype_review"] = dict(screened=inspection["screened"], counts=inspection["counts"])
    return output


def review_result(tool, metrics):
    if metrics.get("phenotype_review", {}).get("counts"):
        return "warning", "表型筛查存在待复核观测，不能仅按离群标记淘汰。"
    if tool == "ingest" and metrics.get("requires_review"):
        return "warning", "导入质量需复核，请检查拒绝、冲突和样本关联。"
    if tool == "define_cohorts" and metrics.get("scope_count") == 0:
        return "blocked", "分群为空，请核对过滤范围。"
    return "ok", "已核对档案或分群数量。"


def audit(data):
    """只生成复核建议。来源序号对应当前快照的 tables，不输出文件路径。"""
    tables = {(t["file"], t["sheet"]): i for i, t in enumerate(data.get("tables", []), 1)}
    groups = defaultdict(list)
    counts = Counter()
    examples = []

    def flag(kind, animal, trait, item, advice, **evidence):
        counts[kind] += 1
        if len(examples) >= 100:
            return
        src = item.get("source") or {}
        examples.append(Issue(kind=kind, animal=animal, trait=trait, table=tables.get((src.get("file"), src.get("sheet"))),
                             row=src.get("row"), column=item.get("column"), raw=item.get("raw_value"),
                             advice=advice, **evidence).model_dump(exclude_unset=True))

    for animal, pig in data["pigs"].items():
        info = pig["info"]
        sire, dam = info.get("sire_id"), info.get("dam_id")
        if animal in (sire, dam) or (sire and sire == dam):
            flag("pedigree", animal, "parents", {}, "核对亲本编号和系谱原表，不自动替换。")
        for trait, items in pig["traits"].items():
            for item in items:
                status = item["status"]
                if status != "valid":
                    flag(status, animal, trait, item, {"missing": "回查原表补录，勿填零。",
                         "duplicate": "核实是否重复测定，保留原始来源。"}.get(status, "核实原值、单位和测定口径。"))
                    continue
                birth, measured = info.get("birth_date"), item.get("measured_on")
                if birth and measured and str(measured) < str(birth):
                    flag("date_conflict", animal, trait, item, "核对出生日期与测定日期。")
                    continue
                key = (trait, item.get("unit"), *(info.get(k) for k in ("farm", "breed", "batch", "sex")),
                       item.get("stage"), item.get("parity"))
                if key[1] and key[4]:
                    groups[key].append((animal, item))
    tested = 0
    for key, rows in groups.items():
        if len(rows) < 10 or len({a for a, _ in rows}) != len(rows):
            continue
        center = median(i["value"] for _, i in rows)
        mad = median(abs(i["value"] - center) for _, i in rows)
        if not mad:
            continue
        tested += len(rows)
        for animal, item in rows:
            score = 0.6745 * abs(item["value"] - center) / mad
            if score > 3.5:
                flag("outlier", animal, key[0], item, "核对日龄、单位与测量记录，保留真实极端值。",
                     median=center, mad=mad, score=round(score, 3), group_size=len(rows))
    return dict(counts=dict(counts), screened=tested, examples=examples,
                truncated=sum(counts.values()) > len(examples), mode="review_only")


def run(turn):
    result = audit(turn.data)
    metrics = turn.info.get("quality", {})
    review = {
        "rejected": "回查导入拒绝行，核对字段格式后重新导入。",
        "conflicts": "核对多表冲突字段及来源，勿覆盖原始值。",
        "unmapped_samples": "核对芯片样本号与个体号映射。",
        "multiple_samples": "核实重复采样及样本归属。",
        "missing_genotypes": "区分未采样个体与漏关联样本，核查分析范围。",
        "undated_measurements": "回查测定日期，避免混用不同阶段的观测。",
    }
    result["import_checks"] = {k: {"count": metrics[k], "advice": v}
                               for k, v in review.items() if metrics.get(k)}
    result["advice"] = {issue["kind"]: issue["advice"] for issue in result["examples"]}
    return result
