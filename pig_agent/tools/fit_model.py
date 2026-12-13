"""08 单性状模型评估。按规范号分离训练、验证、候选及基准群，结果可复用。"""

from pathlib import Path

import numpy as np

from ..devices import preference
from pig_agent.domain.genotype_files import sha256
from pig_agent.domain.snapshot import snapshot_id
from ._common import digest, ids, matrix, number, tool
from ._models import (
    bayesian,
    blup,
    kaml,
    markers,
    model_spec,
    pedigree,
    regress,
    single_step,
)


@tool
def fit_model(
    dataset,
    cohorts,
    trait_code,
    model_id,
    *,
    source_dir=None,
    validation_ids=None,
    validation_split_id=None,
    pca=None,
    parameters=None,
    seed=0,
    higher_is_better=None,
    device=None,
    preview=False,
):
    """按一次已确认的分群和性状配置拟合。未指定排名方向时只交付估计值。

    验证个体先从训练名单剔除，任何预测都不读其标签。需要预测的候选、指数基准群
    和验证群取并集。实际训练名单、被排除成员、上游摘要和超参数随结果返回。
    """
    sid = snapshot_id(dataset)
    spec = model_spec(model_id)
    device = preference(device)
    if spec["estimate_type"] != "PREDICTION" and device == "cuda":
        raise ValueError("当前线性和贝叶斯求解器使用 NumPy，请指定 auto 或 cpu")
    if sid != cohorts["dataset_snapshot_id"] or cohorts["tool_id"] != "define_cohorts":
        raise ValueError("快照或分群来源不一致")
    trait = cohorts["trait_records"][trait_code]
    groups = cohorts["cohorts"]
    reference = ids(groups["reference"], "参考群")
    validation = [] if validation_ids is None else ids(validation_ids, "验证群")
    if bool(validation) != bool(validation_split_id):
        raise ValueError("验证成员和划分 ID 必须同时提供")
    outputs = list(
        dict.fromkeys(groups.get("candidate", []) + groups.get("index_base", []) + validation)
    )
    if not outputs or not set(outputs) <= set(groups["scope"]):
        raise ValueError("需要范围内的候选、基准或验证个体")
    if not trait["unit"] or not trait["protocol"]:
        raise ValueError("无已确认单位和口径的有效观测")
    if (
        type(seed) is not int
        or seed < 0
        or higher_is_better is not None
        and type(higher_is_better) is not bool
    ):
        raise ValueError("种子或排名方向无效")
    params = dict(parameters or {})
    held = set(validation)
    excluded = {}
    train = []
    for a in reference:
        if a in held:
            continue
        if trait["animals"][a]["value"] is None:
            excluded[a] = "缺有效单值"
        else:
            train.append(a)
    history = {"numpy": np.__version__, "cohort_parameters": cohorts["parameters"]}
    available = set(dataset["pigs"])
    if spec["requires_genotypes"]:
        if not source_dir:
            raise ValueError("模型需要最终质控目录")
        meta, data = matrix(source_dir, preview)
        if meta["dataset_snapshot_id"] != sid:
            raise ValueError("质控与档案版本不一致")
        history["genotypes"] = sha256(Path(source_dir) / "report.json")
        available = {s.animal_id for s in data.samples}
        if model_id != "ssgblup":
            excluded.update({a: "缺质控后样本" for a in train + outputs if a not in available})
            train = [a for a in train if a in available]
            outputs = [a for a in outputs if a in available]
    if len(train) < spec["min_training"] or not outputs:
        raise ValueError(f"有效训练样本不足 {spec['min_training']} 头或没有可预测个体")
    names = list(dict.fromkeys(train + outputs))
    y = np.array([number(trait["animals"][a]["value"]) for a in train])
    if not y.std():
        raise ValueError("训练标签没有变异")
    X = np.ones((len(names), 1))
    if pca is not None:
        if (
            pca["tool_id"] != "run_pca"
            or pca["status"] != "SUCCEEDED"
            or pca["dataset_snapshot_id"] != sid
            or pca["preview"]
            and not preview
            or set(pca["fit_ids"]) != set(train)
            or pca["input_sha256"] != history.get("genotypes")
        ):
            raise ValueError("PC 必须在当前训练集和相同质控产物上拟合")
        X = np.column_stack([X, [pca["pc_scores"][a] for a in names]])
        history["pca"] = digest(pca)
    kind = spec["estimate_type"]
    if kind != "PREDICTION" and X.shape[1] >= len(train):
        raise ValueError("固定效应过多，无法估计剩余变异")
    diagnostics = {}
    if model_id != "ablup":
        typed = [a for a in names if a in available]
        fitted = [a for a in train if a in available]
        if len(fitted) < 2:
            raise ValueError("分型训练样本不足")
        Z, scale, indices = markers(data, typed, fitted)
        history.update(
            marker_count=len(indices), variant_order=digest([data.variants[i].uid for i in indices])
        )
    opts = params.copy()
    try:
        if model_id in ("ablup", "gblup", "rrblup", "ssgblup", "kaml"):
            penalty = opts.pop("penalty", 1.0)
            if model_id == "kaml":
                estimates, diagnostics = kaml(Z, y, X, penalty, **opts)
            else:
                if model_id == "ablup":
                    K = pedigree(dataset["pigs"], names)
                else:
                    K = Z @ Z.T
                    if model_id != "rrblup":
                        K /= scale
                    if model_id == "ssgblup":
                        K = single_step(
                            pedigree(dataset["pigs"], names),
                            K,
                            [names.index(a) for a in typed],
                            opts.pop("blend", 0.05),
                        )
                if opts:
                    raise ValueError(f"未知参数 {list(opts)}")
                estimates, alpha = blup(K, y, X, penalty)
                if model_id == "rrblup":
                    # 在标记空间恢复岭回归效应，核对剂量顺序与个体域解的一致性。
                    effects = Z[: len(y)].T @ alpha
                    estimates = Z @ effects
                    diagnostics["effect_norm"] = float(np.linalg.norm(effects))
        elif model_id in ("bayes_lasso", "bslmm"):
            estimates, diagnostics = bayesian(model_id, Z, y, X, seed, **opts)
        else:
            features = np.column_stack([Z, X[:, 1:]])
            fit = features[: len(train)]
            features = (features - fit.mean(0)) / np.where(fit.std(0) > 0, fit.std(0), 1)
            estimates, diagnostics = regress(model_id, features, y, seed, opts, device)
    except RuntimeError as exc:
        raise ValueError(f"模型后端运行失败 {exc}") from exc
    except TypeError as exc:
        raise ValueError(f"超参数错误 {exc}") from exc
    if estimates.shape != (len(names),) or not np.isfinite(estimates).all():
        raise ValueError("求解器输出维度或数值无效")
    values = {a: float(x) for a, x in zip(names, estimates) if a in outputs}
    ranks = {}
    if higher_is_better is not None:
        candidates = set(groups.get("candidate", [])) & values.keys()
        ordered = sorted(candidates, key=lambda a: (-values[a] if higher_is_better else values[a], a))
        ranks = {a: i for i, a in enumerate(ordered, 1)}
    run = dict(
        device=diagnostics.get("device", "cpu"),
        device_policy=device,
        device_fallback=diagnostics.get("device_fallback"),
        dataset_snapshot_id=sid,
        model_id=model_id,
        adapter=spec,
        trait_code=trait_code,
        preview=preview,
        estimate_type=kind,
        unit=trait["unit"],
        protocol=trait["protocol"],
        parameters=params,
        validation_ids=validation,
        validation_split_id=validation_split_id,
        train_ids=train,
        prediction_ids=outputs,
        history=history,
        seed=seed,
        higher_is_better=higher_is_better,
    )
    return dict(
        **run,
        model_run_id=digest([run, values]),
        estimates=values,
        ranks=ranks,
        rank_scope="candidate",
        # 预测值还包含验证群和基准群。单独保存有资格参与本次选留的完整范围。
        candidate_ids=list(groups.get("candidate", [])),
        cutoff=cohorts["parameters"].get("cutoff"),
        excluded=excluded,
        diagnostics=diagnostics,
        reliability=None,
        reliability_method="本地求解器未估计可靠性",
    )
