"""10 六性状选择指数，按规范个体号对齐，不以其他性状补齐缺项。"""

import json
import statistics

from ..paths import Workspace
from ._common import ids, number, tool

# 公开接口只定义性状代码。各单位的业务权重由本地用户提供，不随源码发布。
INDEX_TRAITS = frozenset(("TNB", "CV", "AGE", "FCR", "BF", "LMT"))
LOCAL_WEIGHTS = Workspace().weights_file


def resolve_weights(weights, *, weights_file=LOCAL_WEIGHTS):
    """优先使用任务明确给出的权重，省略时才读取本机的独立 JSON 文件。

    只检查固定路径，不遍历用户资料目录。返回经过校验的副本，便于计划在预检时
    固定参数，避免用户在等待确认时编辑文件导致实际执行的权重发生变化。
    """
    if weights is None:
        if weights_file is None or not weights_file.is_file():
            raise ValueError("请提供 index.weights 或命令行工作区 cli/inputs/index_weights.json 中的六项权重")
        weights = json.loads(weights_file.read_text(encoding="utf-8-sig"))
    if not isinstance(weights, dict) or set(weights) != INDEX_TRAITS:
        raise ValueError("需要 TNB、CV、AGE、FCR、BF、LMT 六个指数权重")
    return {code: number(value, "指数权重") for code, value in weights.items()}


@tool
def compute_index(evaluations, cohorts, *, ddof=1, weights=None, preview=False):
    """以性状代码为键绑定单次 GEBV 运行。样本标准差使用 ddof=1，总体标准差用 0。

    对每个性状独立统计基准群内有值者，不减均值。保留六项贡献、缺测清单和稳定排名。
    """
    if type(ddof) is not int or ddof not in (0, 1):
        raise ValueError("ddof 仅支持 0 或 1")
    weights = resolve_weights(weights)
    base = ids(cohorts["cohorts"]["index_base"], "基准群")
    candidates = ids(cohorts["cohorts"]["candidate"], "候选群")
    stats, bindings, values, issues = {}, {}, {}, []
    for code in weights:
        run = evaluations.get(code)
        if not run or run.get("status") != "SUCCEEDED":
            issues.append(f"{code} 缺少评估")
            continue
        trait = cohorts["trait_records"][code]
        if (
            run["tool_id"] != "fit_model"
            or run["estimate_type"] != "GEBV"
            or run["trait_code"] != code
            or run["history"]["cohort_parameters"] != cohorts["parameters"]
            or run["preview"]
            and not preview
            or not run["unit"]
            or run["unit"] != trait["unit"]
            or run["protocol"] != trait["protocol"]
            or run["dataset_snapshot_id"] != cohorts["dataset_snapshot_id"]
        ):
            raise ValueError(f"{code} 类型、版本、单位或口径不符")
        values[code] = run["estimates"]
        bindings[code] = run["model_run_id"]
        observed = [number(values[code][a]) for a in base if values[code].get(a) is not None]
        sd = (
            (statistics.stdev if ddof else statistics.pstdev)(observed) if len(observed) > ddof else None
        )
        stats[code] = dict(n=len(observed), missing=len(base) - len(observed), sd=sd, unit=run["unit"])
        if not sd:
            issues.append(f"{code} 基准群标准差为零或样本不足")
    scores, components, missing = {}, {}, {}
    for a in candidates:
        absent = [k for k in weights if values.get(k, {}).get(a) is None]
        if absent:
            missing[a] = absent
        elif not issues:
            parts = {}
            for k, w in weights.items():
                raw = number(values[k][a])
                z = raw / stats[k]["sd"]
                parts[k] = dict(gebv=raw, z=z, contribution=w * z)
            components[a] = parts
            scores[a] = sum(item["contribution"] for item in parts.values())
    ordered = sorted(scores, key=lambda a: (-scores[a], a))
    return dict(
        status="SUCCEEDED" if scores else "BLOCKED",
        issues=issues if scores or issues else ["无完整个体"],
        dataset_snapshot_id=cohorts["dataset_snapshot_id"],
        preview=preview,
        cutoff=cohorts["parameters"].get("cutoff"),
        bindings=bindings,
        weights=weights,
        ddof=ddof,
        index_base=base,
        candidate_ids=candidates,
        higher_is_better=True,
        baseline_stats=stats,
        index_scores=scores,
        index_components=components,
        missing=missing,
        coverage=len(scores) / len(candidates),
        ranks={a: i for i, a in enumerate(ordered, 1)},
    )
