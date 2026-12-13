"""06 小型已定相参考面板的双单倍型复制模型。输出保留在目标坐标集内。"""

from itertools import pairwise
from pathlib import Path

import numpy as np

from pig_agent.domain.genotype_files import publish, sha256, write_matrix
from ._common import digest, matrix, number


def _transition(weights, rate):
    """按给定概率独立重选两条供体链，利用边际和替代四维状态转移矩阵。"""
    n = len(weights)
    marginal = weights.sum(0)[None, :] + weights.sum(1)[:, None]
    return (1 - rate) ** 2 * weights + rate * (1 - rate) * marginal / n + rate**2 * weights.sum() / n**2


def _posterior(haps, observed, rates, error, rng):
    """前向滤波、后向平滑求三类基因型概率，再从条件分布抽取一条有序供体路径。

    每个隐状态是一对供体单倍型。观测缺失时发射概率为 1。已测定的位点只用于
    更新后验和定相，任何时候都不覆盖其原始剂量。
    """
    m, n = haps.shape
    history = np.empty((m, n, n))
    prev = np.full((n, n), 1 / n**2)
    for i in range(m):
        joint = _transition(prev, rates[i])
        if observed[i] != 3:
            dosage = haps[i][:, None] + haps[i][None, :]
            joint *= np.where(dosage == observed[i], 1 - error, error / 2)
        history[i] = prev = joint / joint.sum()
    gt = np.empty((m, 3))
    phase = np.empty((m, 2), dtype=np.uint8)
    backward = np.ones((n, n))
    next_pair = None
    for i in range(m - 1, -1, -1):
        dosage = haps[i][:, None] + haps[i][None, :]
        posterior = history[i] * backward
        gt[i] = np.bincount(dosage.ravel(), weights=posterior.ravel(), minlength=3) / posterior.sum()
        sample = history[i].copy()
        if next_pair is not None:
            r = rates[i + 1]
            links = np.full((2, n), r / n)
            links[np.arange(2), next_pair] += 1 - r
            sample *= links[0][:, None] * links[1][None, :]
        next_pair = np.unravel_index(rng.choice(n * n, p=(sample / sample.sum()).ravel()), (n, n))
        phase[i] = haps[i, list(next_pair)]
        if observed[i] != 3:
            backward *= np.where(dosage == observed[i], 1 - error, error / 2)
        backward = _transition(backward, rates[i])
        backward /= backward.sum()
    return gt, phase


def _fill(folder, report, source, panel, chromosomes):
    """按染色体验证参考等位基因与相位，保留原始、填充和仍未解析三种来源。"""
    if not panel or not panel.get("version") or not panel.get("sites"):
        raise ValueError("缺少有版本的已定相参考面板")
    meta, data = matrix(source, report["preview"], final=False)
    if not meta["assembly"] or panel["assembly"] != meta["assembly"] or panel["species"] != "pig":
        raise ValueError("面板物种或组装版本不符")
    if meta["tool_id"] not in ("harmonize_genotypes", "genotype_qc") or meta["provisional_ref"]:
        raise ValueError("请先通过第 05 项确认参考等位基因和链方向")
    if meta["tool_id"] == "genotype_qc" and meta["stage"] != "chip":
        raise ValueError("填充需要芯片内质控或对齐产物")
    report.update(
        {k: meta[k] for k in ("dataset_snapshot_id", "dataset", "chip", "assembly", "representation")}
    )
    report.update(
        input_sha256=sha256(Path(source) / "report.json"),
        panel_version=panel["version"],
        panel_id=digest(panel),
        provisional_ref=False,
    )
    rate, error, minimum = (number(report[k]) for k in ("switch_rate", "error", "min_probability"))
    if not (0 < rate <= 1 and 0 < error < 0.5 and 0 <= minimum <= 1):
        raise ValueError("切换概率、误差或调用门槛无效")
    rng = np.random.default_rng(report["seed"])
    groups = {}
    for i, v in enumerate(data.variants):
        groups.setdefault(v.chrom, []).append(i)
    if chromosomes is not None:
        if not chromosomes or not set(chromosomes) <= groups.keys():
            raise ValueError("指定染色体没有对应的目标位点")
        groups = {k: groups[k] for k in dict.fromkeys(chromosomes)}
    if meta.get("uncovered") and len(groups) != len({v.chrom for v in data.variants}):
        raise ValueError("含芯片覆盖缺口时须处理全部染色体")
    original = data.calls == 3
    phase = np.full((*data.calls.shape, 2), 3, dtype=np.uint8)
    confidence = np.full(data.calls.shape, np.nan, dtype="f4")
    report["chromosomes"] = list(groups)
    for chrom, indices in groups.items():
        indices.sort(key=lambda i: data.variants[i].position)
        rows, cm = [], []
        for i in indices:
            v = data.variants[i]
            site = panel["sites"].get(f"{chrom}:{v.position}")
            if not site or [v.ref, v.alt] != [site["ref"], site["alt"]]:
                raise ValueError(f"{v.uid} 在面板中缺失或等位基因不匹配")
            rows.append(site["haps"])
            if "cm" in site:
                cm.append(number(site["cm"]))
        haps = np.asarray(rows)
        if haps.ndim != 2 or haps.shape[1] < 2 or not np.isin(haps, [0, 1]).all():
            raise ValueError("每行须提供相同顺序的 0/1 参考单倍型")
        if len(indices) * haps.shape[1] ** 2 > 25_000_000:
            raise ValueError("该染色体超出本地精确算法容量，请使用较小的参考面板或区间")
        haps = haps.astype(np.uint8)
        rates = np.full(len(indices), rate)
        if cm:
            if len(cm) != len(indices) or (np.diff(cm) < 0).any():
                raise ValueError("遗传图谱须完整且按位置非递减")
            rates[1:] = -np.expm1(-rate * np.diff(cm))
        for j, sample in enumerate(data.samples):
            obs = data.calls[indices, j]
            if (obs == 3).all():
                raise ValueError(f"{sample.iid} 在 {chrom} 上没有共享测定，无法推断")
            gt, path = _posterior(haps, obs, rates, error, rng)
            for t, i in enumerate(indices):
                call = int(obs[t])
                if call == 3:
                    confidence[i, j] = gt[t].max()
                    if gt[t].max() < minimum:
                        continue
                    call = int(gt[t].argmax())
                    data.calls[i, j] = call
                # 供体路径与保留调用不一致时，不能把无法确定方向的杂合子标成已定相。
                if call != 1:
                    phase[i, j] = call // 2
                elif path[t].sum() == 1:
                    phase[i, j] = path[t]
    filled = original & (data.calls != 3)
    # 保留并集结构性缺口。如果该位置未通过概率门槛，不能将其作为芯片漏检进入 04。
    if meta.get("uncovered"):
        mask = Path(source) / "coverage.npz"
        if sha256(mask) != meta["artifacts"]["coverage.npz"]:
            raise ValueError("覆盖掩码摘要不一致")
        with np.load(mask) as bundle:
            bounds = bundle["boundaries"]
            covered = bundle["covered"]
            report["uncovered"] = sum(
                int((data.calls[~covered[:, i], left:right] == 3).sum())
                for i, (left, right) in enumerate(pairwise(bounds))
            )
        if report["uncovered"]:
            report["issues"].append("部分未覆盖位置未通过概率门槛，请复核面板或改用交集")
    np.savez_compressed(
        folder / "imputation.npz", imputed=filled, confidence=confidence, phase=phase, direct=~original
    )
    report.update(
        samples=len(data.samples),
        variants=len(data.variants),
        direct=int((~original).sum()),
        imputed=int(filled.sum()),
        unresolved=int((data.calls == 3).sum()),
        phase_resolved=int((phase[:, :, 0] != 3).sum()),
        verified=True,
    )
    write_matrix(folder, data, "bed")


def impute(
    source_dir,
    output_dir,
    *,
    panel=None,
    chromosomes=None,
    switch_rate=0.01,
    error=0.001,
    min_probability=0.9,
    seed=0,
    preview=False,
):
    """按既有目标位点填补缺失，面板须提供 pig、版本、组装以及各坐标的有序单倍型。

    无图谱时 switch_rate 是相邻位点间重选概率。有 cm 图谱时按每厘摩的切换强度
    换算。低于 min_probability 的推断保留缺测供最终质控处理。
    """
    report = dict(
        tool_id="impute",
        preview=preview,
        seed=seed,
        switch_rate=switch_rate,
        error=error,
        min_probability=min_probability,
        method="diploid_copying_hmm",
    )
    return publish(Path(output_dir), report, _fill, source_dir, panel, chromosomes)
