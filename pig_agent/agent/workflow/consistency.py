"""在主管放行前交叉核对实际产物。事件只保存步骤、规则与摘要。"""
from math import isclose, isfinite
from statistics import correlation, StatisticsError
from pig_agent.domains.breeding.semantics import comparison_scope, validate_metrics



class Conflict(ValueError):
    def __init__(self, code, message):
        self.code = code
        super().__init__(message)


def require(ok, code, message):
    if not ok:
        raise Conflict(code, message)


def fit(r, args):
    from pig_agent.tools._models import model_spec
    require(r["estimate_type"] == model_spec(args["model_id"])["estimate_type"],
            "ESTIMATE_TYPE", "预测值、育种值或基因组育种值类型不匹配")
    cohorts = args["cohorts"]
    groups = cohorts["cohorts"]
    trait = cohorts["trait_records"][args["trait_code"]]
    train, valid = set(r["train_ids"]), set(r["validation_ids"])
    require((r["model_id"], r["trait_code"], r["unit"], r["protocol"]) ==
            (args["model_id"], args["trait_code"], trait["unit"], trait["protocol"]),
            "TRAIT", "模型、性状、单位或测定口径与方案不符")
    require(r["parameters"] == (args.get("parameters") or {}), "PARAMETERS", "模型实际参数与执行参数不符")
    require(valid == set(args.get("validation_ids") or []) and not train & valid
            and len(valid) == len(r["validation_ids"])
            and r["validation_split_id"] == args.get("validation_split_id")
            and len(train) == len(r["train_ids"]), "SPLIT", "训练名单重复、验证划分改变或发生泄漏")
    expected = {a for a in groups["reference"] if a not in valid and trait["animals"][a]["value"] is not None}
    outputs = valid | set(groups.get("candidate", [])) | set(groups.get("index_base", []))
    if args.get("source_dir") and r["model_id"] not in ("ssgblup", "ablup"):
        from pig_agent.tools._common import matrix
        _, data = matrix(args["source_dir"], r["preview"])
        typed = {s.animal_id for s in data.samples}
        expected &= typed
        outputs &= typed
    require(train == expected, "TRAIN_SCOPE", "训练名单与有效参考群、验证划分或质控名单不符")
    require(set(r["estimates"]) == outputs == set(r["prediction_ids"]) and
            all(isfinite(x) for x in r["estimates"].values()),
            "PREDICTION_SCOPE", "预测名单或估计值与可预测范围不符")


def compare(r, args):
    runs = args["evaluations"]
    scope = comparison_scope(runs[0])
    require(all(comparison_scope(m) == scope for m in runs) and
            r["estimate_type"] == runs[0]["estimate_type"], "SEMANTICS", "模型比较语义不一致")
    valid = set(runs[0]["validation_ids"])
    truth = {k: float(args["targets"][k]) for k in valid if args["targets"].get(k) is not None}
    common = set(truth)
    scores = r["comparison"]
    require(set(scores) == {m["model_run_id"] for m in runs} and set(r["validation_ids"]) == valid
            and r["unit"] == args["unit"] and r["trait_code"] == runs[0]["trait_code"],
            "MODEL_BINDING", "比较结果未绑定原模型、性状、单位或验证集")
    for m in runs:
        row = scores[m["model_run_id"]]
        validate_metrics(row, r["common_count"], len(valid))
        covered = {k for k in truth if m["estimates"].get(k) is not None}
        common &= covered
        require(row["model_id"] == m["model_id"] and row["covered"] == len(covered)
                and isclose(row["coverage"], len(covered)/len(valid)),
                "COVERAGE", "模型验证覆盖与实际标签、预测不符")
    require(common and sorted(common) == r["common_ids"] and len(common) == r["common_count"],
            "COMMON", "共同验证名单不符")
    for m in runs:
        y = [truth[k] for k in sorted(common)]
        x = [m["estimates"][k] for k in sorted(common)]
        errors = [abs(a-b) for a,b in zip(x,y)]
        expected = dict(mae=sum(errors)/len(y), rmse=(sum(e*e for e in errors)/len(y))**.5)
        try:
            expected["correlation"] = correlation(x, y)
        except StatisticsError:
            expected["correlation"] = None
        row = scores[m["model_run_id"]]
        requested = set(args.get("metrics", expected))
        require(set(row) & expected.keys() == requested, "METRICS", "评价指标与请求不符")
        for k in requested:
            value = expected[k]
            require(row[k] is value or (None not in (row[k], value) and isclose(row[k], value, abs_tol=1e-10)),
                    "METRICS", f"{k} 与共同验证集重算结果不符")


def verify(tool, result, args, parents, hashes):
    if tool == "fit_model":
        fit(result, args)
        if "genotypes" in result["history"]:
            require(result["history"]["genotypes"] in hashes.values(), "QC_SOURCE", "分型来源与质控产物不符")
    elif tool == "compare_models":
        compare(result, args)
    elif tool in ("genotype_qc", "run_pca"):
        source = next((parents[k] for k,v in hashes.items() if v == result["input_sha256"]), None)
        require(source is not None, "SOURCE", "输入矩阵摘要与上游不符")
        if tool == "genotype_qc":
            require(all(result["input_"+k] == source[k] >= result[k] for k in ("samples","variants")),
                    "QC_COUNT", "质控输入规模与来源不符或过滤后数量增加")
        else:
            ids = result["fit_ids"] + result["project_ids"]
            require(set(ids) == result["pc_scores"].keys() and len(ids) == len(result["pc_scores"])
                    and len(ids) <= source["samples"], "PCA_COUNT", "主成分得分与拟合、投影名单不符")
    elif tool == "score_pairs":
        selected = args.get("selection_report")
        if selected:
            pool = selected["selected"]
            pigs = args["dataset"]["pigs"]
            males = {k for k in pool if pigs[k]["info"]["sex"] == "公"}
            females = set(pool) - males
        else:
            males, females = set(args["males"]), set(args["females"])
        actual = {(p["male"],p["female"]) for p in result["pairs"]}
        require(len(actual) == len(result["pairs"]) == len(males)*len(females)
                and all(m in males and f in females for m,f in actual),
                "PAIR_SCOPE", "配对清单与选留名单或指定公母范围不符")
    elif tool in DECISIONS:
        from .reference import index_check, replacements_check, selection_check
        check = {"compute_index": index_check, "compute_replacements": replacements_check,
                 "select_animals": selection_check}.get(tool)
        if check:
            require(check(result, args), "REFERENCE", "独立复算发现指数、分母、配额或取整不符")
        if tool == "select_animals":
            selected = set(result["selected"])
            ranking = args["ranking"]
            require(len(selected) == len(result["selected"]) and selected <= set(ranking["candidate_ids"])
                    and selected <= result["scores"].keys() and not selected.intersection(result["reasons"]),
                    "SELECTION_SCOPE", "选留名单存在重复、越界、缺分或资格冲突")
        if tool == "match_pairs":
            from collections import Counter
            scored = {(p["male"],p["female"]): p for p in args["pair_report"]["pairs"]}
            used = {"male": Counter(), "female": Counter()}
            for pair in result["matches"]:
                source = scored.get((pair["male"],pair["female"]))
                require(source and source["relationship"] == pair["relationship"] <= args["max_relationship"]
                        and (not args["forbid_same_litter"] or source["same_litter"] is False)
                        and type(pair["litters"]) is int and pair["litters"] > 0,
                        "PAIR_RULE", "分配违反候选配对、亲缘或同窝限制")
                for sex in used:
                    animal = pair[sex]
                    used[sex][animal] += pair["litters"]
                    require(used[sex][animal] <= result["constraints"][sex+"_capacity"][animal],
                            "CAPACITY", "累计配种窝数超过个体容量")
        # 从冻结输入独立重放确定性决策，不再次调用模型或写入产物。
        from pig_agent.tools import get_tool
        expected = get_tool(tool)(**args)
        require(expected["status"] == "SUCCEEDED" and all(result[k] == expected[k] for k in DECISIONS[tool]),
                "DECISION", "决策与上游证据及已确认规则重放结果不符")


DECISIONS = {
    "cull_animals": ("matched","matched_count","unmatched","insufficient","total"),
    "compute_index": ("bindings","candidate_ids","index_scores","index_components","ranks","weights","coverage"),
    "select_animals": ("ranking_id","selected","scores","ranks","targets","unfilled","proportions","reasons"),
    "match_pairs": ("score_id","constraints","matches","allocated","remaining"),
    "compute_replacements": ("groups","total"),
}


def decision_warning(steps, step):
    """只在同一个模型运行上转移验证结论。正式重训与验证模型分开表述。"""
    bound = step.get("summary", {}).get("decision_models", [])
    if not bound:
        return ""
    matched = set()
    for check in steps.values():
        if check["tool_id"] != "compare_models" or check["status"] != "SUCCEEDED":
            continue
        threshold = (check.get("review") or {}).get("min_best_correlation")
        for key, value in check.get("summary", {}).get("validation_by_run", {}).items():
            if key not in bound or value is None:
                continue
            if value <= 0 or (threshold is not None and value < threshold):
                return "实际绑定的模型存在非正相关或低于比较门槛的情况，不能以其他模型的最佳成绩作为选留依据。"
            matched.add(key)
    if set(bound) - matched:
        return "部分或全部决策模型未直接参与可用的相关性验证，不能将其他运行的成绩归给本次决策。"
    return ""


def schedule(run):
    for key, step in run["steps"].items():
        event = step.pop("conflict", None)
        if event is None:
            continue
        affected = {key}
        while True:
            more = {k for k,s in run["steps"].items() if affected.intersection(s["needs"])} - affected
            if not more:
                break
            affected.update(more)
        retry = not step.get("consistency_retry")
        run.setdefault("consistency_events", []).append(dict(event, step=key, affected=sorted(affected),
            action="recompute" if retry else "blocked"))
        if retry:
            for field in ("rule_results", "assessment", "professional_review", "business", "artifact",
                          "artifact_ports", "summary", "deliverable"):
                step.pop(field, None)
            step.update(status="PENDING", consistency_retry=True, issues=[])
        else:
            step.update(status="BLOCKED", deliverable=False, issues=[event["message"]])
