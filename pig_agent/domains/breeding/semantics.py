"""Snapshot-bound definitions shared by planning, execution, review and presentation."""
from collections import Counter, defaultdict
from dataclasses import dataclass
from hashlib import sha256
import json
from math import isclose, isfinite

from pig_agent.domain.traits import normalize


VERSION = "breeding.semantics@1"
COHORTS = {"scope": "分群范围", "reference": "参考群", "candidate": "候选群", "index_base": "指数基础群"}
ESTIMATES = {"EBV": "估计育种值", "GEBV": "基因组估计育种值", "PREDICTION": "模型预测值"}
UNITS = {
    "max_sire_litters": "窝", "bound_trait_count": "个性状", "max_expected_inbreeding": "比例",
    "selection_candidates": "头", "selection_target": "头",
    **{key: "头" for key in ("animals", "valid_heads", "recorded_heads", "total_heads", "train_count",
                           "validation_count", "common_count", "covered", "used_males", "used_females",
                           "selected_count", "matched_count", "candidate_count", "total", "counts",
                           "母_heads", "公_heads", "母_selected", "公_selected", "genotyped", "matched")},
    **{role + "_count": "头" for role in COHORTS},
    **{key: "条观测" for key in ("valid_records", "missing_records", "records", "screened")},
    **{key: "个样本" for key in ("samples", "input_samples", "pc_scores_count", "unmatched_samples")},
    **{key: "个位点" for key in ("variants", "input_variants")},
    **{key: "窝" for key in ("allocated", "allocated_litters", "remaining", "target_litters")},
    "pairs_count": "对", "matches_count": "对", "imputed": "个基因型", "unresolved": "个基因型",
    "estimates_count": "条估计", "index_scores_count": "条指数", "母_raw": "头", "公_raw": "头",
    "n_components": "个主成分", "sample_retention": "比例", "coverage": "比例",
}


@dataclass(frozen=True)
class Metric:
    direction: str
    unit: str
    population: str
    minimum: float
    maximum: float | None = None


METRICS = {
    "correlation": Metric("max", "无量纲", "common_count", -1, 1),
    "mae": Metric("min", "trait", "common_count", 0),
    "rmse": Metric("min", "trait", "common_count", 0),
}
RATIOS = {"coverage": ("covered", "validation_count"), "sample_retention": ("samples", "input_samples"),
          "variant_retention": ("variants", "input_variants"), "attainment": ("passed", "denominator")}


def digest(value):
    body = json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    return sha256(body.encode("utf8")).hexdigest()


def count(value):
    if type(value) is not int or value < 0:
        raise ValueError("计数必须是非负整数")
    return value


def number(value):
    if type(value) not in (int, float) or not isfinite(value):
        raise ValueError("指标必须是有限数值")
    return value


def ratio(n, d, stored=None):
    if count(n) > count(d) or not d:
        raise ValueError("比例缺少有效分母或分子超过分母")
    if stored is not None and not isclose(number(stored), n / d, abs_tol=1e-10):
        raise ValueError("报告比例与分子分母不一致")
    return n / d


def rate(key, values):
    numerator, denominator = RATIOS[key]
    return ratio(values[numerator], values[denominator], values.get(key))


def metric_units(unit):
    return {k: unit if m.unit == "trait" else m.unit for k, m in METRICS.items()}


def validate_metrics(row, common, validation):
    if not count(common) or count(row["covered"]) < common:
        raise ValueError("共同验证数无效或超过单模型覆盖数")
    rate("coverage", {**row, "validation_count": validation})
    for key, rule in METRICS.items():
        if key not in row or (key == "correlation" and row[key] is None):
            continue
        value = number(row[key])
        if (value < rule.minimum or (rule.maximum is not None and value > rule.maximum)
                or (key == "correlation" and common < 2)):
            raise ValueError("模型评价值或共同样本量无效")
    if "rmse" in row and "mae" in row and row["rmse"] + 1e-12 < row["mae"]:
        raise ValueError("同一批样本的 RMSE 不应小于 MAE")


def describe(dataset, snapshot):
    """Read actual measurements. A dictionary default never fills a missing observation unit."""
    registry = dataset["registry"]
    definitions = {item["code"]: item for item in registry["traits"]}
    heads, observations = Counter(), Counter()
    pairs = defaultdict(set)
    for pig in dataset["pigs"].values():
        for code, rows in pig["traits"].items():
            valid = [row for row in rows if row["status"] == "valid"]
            heads[code] += bool(valid)
            observations[code] += len(valid)
            pairs[code].update((row.get("unit") or "", row.get("protocol") or "") for row in valid)
    traits = {}
    for code in dataset["summary"]["traits"]:
        definition = definitions.get(code, {})
        bindings = sorted(pairs[code])
        unit, protocol = bindings[0] if len(bindings) == 1 else ("", "")
        status = ("mixed" if len(bindings) > 1 else "missing" if not bindings else
                  "defined" if unit.strip() and protocol.strip() else "incomplete")
        traits[code] = dict(valid_heads=heads[code], valid_records=observations[code], status=status,
                            unit=unit or None, binding=digest([code, bindings]),
                            aliases=[normalize(s) for s in (code, definition.get("name", code),
                                                           *definition.get("aliases", []))])
    return dict(version=VERSION, snapshot=snapshot, registry_version=registry["version"], traits=traits)


def canonical_trait(info, label):
    if label in info["summary"]["traits"]:
        return label
    matches = [k for k, v in info.get("semantics", {}).get("traits", {}).items()
               if normalize(label) in v["aliases"]]
    if len(matches) != 1:
        raise ValueError("性状未登记或含义不唯一")
    return matches[0]


def guidance(role):
    data = dict(version=VERSION, counts="头数按个体去重，观测按记录计数，样本不等同于个体")
    if role in ("modeling", "breeding", "supervisor"):
        data.update(cohorts=COHORTS, estimates=ESTIMATES,
                    metrics={k: vars(m) for k, m in METRICS.items()},
                    coverage="已覆盖验证个体数 / 全部验证个体数")
    if role in ("quality", "genomics", "supervisor"):
        data["ratios"] = {k: list(v) for k, v in RATIOS.items()}
    return data


def comparison_intent(run):
    return digest([VERSION, run["dataset_snapshot_id"], run["preview"], run["trait_code"], run["unit"],
                   run["protocol"], run["estimate_type"], run["validation_split_id"],
                   sorted(run["validation_ids"]), run["history"]["cohort_parameters"]])


def comparison_scope(run):
    return digest([comparison_intent(run), sorted(run["train_ids"])])
