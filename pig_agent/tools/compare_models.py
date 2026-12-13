"""09 在相同验证目标的共同覆盖集合上比较各模型。"""

import numpy as np

from ._common import digest, number, tool


@tool
def compare_models(evaluations, targets, *, target_name, unit, metrics=("correlation", "mae", "rmse")):
    """显式传入独立的验证目标或遗传值代理。逐模型报告覆盖率，常量向量不报相关系数。"""
    if (
        len(evaluations) < 2
        or not target_name
        or not metrics
        or set(metrics) - {"mae", "rmse", "correlation"}
    ):
        raise ValueError("至少两个评估结果、具名验证目标和有效指标")
    first = evaluations[0]
    validation = set(first["validation_ids"])
    if not validation or not first["validation_split_id"] or first["unit"] != unit:
        raise ValueError("缺少验证划分或目标单位不一致")
    truth = {a: number(targets[a]) for a in sorted(validation) if targets.get(a) is not None}
    common = set(truth)
    scores = {}
    for run in evaluations:
        if (
            run["status"] != "SUCCEEDED"
            or run["tool_id"] != "fit_model"
            or any(
                run[k] != first[k]
                for k in (
                    "trait_code",
                    "estimate_type",
                    "unit",
                    "protocol",
                    "preview",
                    "dataset_snapshot_id",
                    "validation_split_id",
                )
            )
            or run["history"]["cohort_parameters"] != first["history"]["cohort_parameters"]
            or set(run["train_ids"]) != set(first["train_ids"])
            or set(run["validation_ids"]) != validation
            or validation.intersection(run["train_ids"])
        ):
            raise ValueError("模型训练清单、划分、结果语义或性状口径不一致")
        key = run["model_run_id"]
        if key in scores:
            raise ValueError("同一模型运行不能重复比较")
        usable = {a for a in truth if run["estimates"].get(a) is not None}
        common &= usable
        scores[key] = dict(
            model_id=run["model_id"], covered=len(usable), coverage=len(usable) / len(validation)
        )
    shared = sorted(common)
    for run in evaluations:
        row = scores[run["model_run_id"]]
        if not shared:
            continue
        pred = np.array([number(run["estimates"][a]) for a in shared])
        y = np.array([truth[a] for a in shared])
        if "mae" in metrics:
            row["mae"] = float(np.abs(pred - y).mean())
        if "rmse" in metrics:
            row["rmse"] = float(np.sqrt(np.mean((pred - y) ** 2)))
        if "correlation" in metrics:
            row["correlation"] = float(np.corrcoef(pred, y)[0, 1]) if pred.std() and y.std() else None
            if row["correlation"] is None:
                row["reason"] = "样本不足或向量为常量"
    return dict(
        status="SUCCEEDED" if shared else "BLOCKED",
        issues=[] if shared else ["无共同验证样本"],
        common_ids=shared,
        common_count=len(shared),
        comparison=scores,
        target_name=target_name,
        target_id=digest(truth),
        trait_code=first["trait_code"],
        estimate_type=first["estimate_type"],
        validation_split_id=first["validation_split_id"],
        validation_ids=sorted(validation),
        unit=unit,
        preview=first["preview"],
        dataset_snapshot_id=first["dataset_snapshot_id"],
    )
