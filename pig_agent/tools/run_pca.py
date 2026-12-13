"""07 以训练群拟合 PCA，逐块累积个体 Gram 矩阵，避免构建位点数平方的协方差阵。"""

from pathlib import Path

import numpy as np

from pig_agent.domain.genotype_files import publish, sha256
from ._common import ids, matrix, number


def _blocks(data, train, selected, missing, block=2048):
    """按训练样本估计均值和尺度，剔除单态或全缺失位点，验证个体仅参与投影。"""
    for offset in range(0, len(selected), block):
        indices = selected[offset : offset + block]
        raw = data.calls[indices].astype(float)
        fit = raw[:, train]
        count = (fit != 3).sum(1)
        mean = np.where(fit == 3, 0, fit).sum(1) / np.maximum(count, 1)
        if missing == "error" and (raw == 3).any():
            raise ValueError("输入有缺失调用")
        centered = np.where(raw == 3, 0, raw - mean[:, None])
        scale = np.sqrt((centered[:, train] ** 2).mean(1))
        keep = scale > 0
        yield indices[keep], mean[keep], scale[keep], centered[keep] / scale[keep, None]


def _pca(folder, report, source, fit_ids, project_ids, variant_ids):
    """保存训练得到的位点载荷、缩放参数、解释方差与每头猪的 PC 得分。"""
    parent, data = matrix(source, report["preview"])
    all_ids = [s.animal_id for s in data.samples]
    fit = all_ids if fit_ids is None else ids(fit_ids, "拟合群")
    project = [] if not project_ids else ids(project_ids, "投影群")
    if set(fit) & set(project) or not set(fit + project) <= set(all_ids):
        raise ValueError("拟合与投影成员重叠或不在质控清单")
    lookup = {a: i for i, a in enumerate(all_ids)}
    train = [lookup[a] for a in fit]
    output = [lookup[a] for a in fit + project]
    k, window = report["n_components"], report["ld_window"]
    if type(k) is not int or not 0 < k < len(train) or type(window) is not int or window < 0:
        raise ValueError("PC 数须小于拟合头数，LD 窗口须为非负整数")
    if not 0 <= number(report["ld_r2"]) <= 1 or report["missing"] not in ("mean", "error"):
        raise ValueError("LD 门槛或缺失处理规则无效")
    requested = None if variant_ids is None else set(ids(variant_ids, "位点"))
    selected = np.array(
        [i for i, v in enumerate(data.variants) if requested is None or v.uid in requested], dtype=int
    )
    if requested and len(requested) != len(selected):
        raise ValueError("指定的位点不在输入中")
    gram = np.zeros((len(train), len(train)))
    kept, recent = [], []
    for indices, _, _, z in _blocks(data, train, selected, report["missing"]):
        take = []
        for j, idx in enumerate(indices):
            if window:
                chrom = data.variants[idx].chrom
                x = z[j, train]
                if any(chrom == c and (x @ y / len(train)) ** 2 > report["ld_r2"] for c, y in recent):
                    continue
                recent.append((chrom, x))
                recent = recent[-window:]
            take.append(j)
            kept.append(int(idx))
        work = z[take][:, train]
        gram += work.T @ work
    eigen, u = np.linalg.eigh(gram)
    if not kept or eigen[-k] <= max(1, eigen[-1]) * 1e-12:
        raise ValueError("可用位点或独立主成分不足")
    values = eigen[::-1][:k]
    basis = u[:, ::-1][:, :k] / np.sqrt(values)
    # 固定特征向量正负号，便于相同输入下的结果核对。
    basis *= np.sign(basis[np.abs(basis).argmax(0), np.arange(k)])
    scores = np.zeros((len(output), k))
    centers, scales, loadings = [], [], []
    for indices, means, sd, z in _blocks(data, train, np.asarray(kept), report["missing"]):
        loading = z[:, train] @ basis
        scores += z[:, output].T @ loading
        loadings.append(loading)
        centers.extend(means)
        scales.extend(sd)
    np.savez_compressed(
        folder / "pc_transform.npz",
        loadings=np.vstack(loadings),
        mean=centers,
        scale=scales,
        variant_ids=[data.variants[i].uid for i in kept],
    )
    threshold = report["outlier_sd"]
    flagged = []
    if threshold is not None:
        if number(threshold) <= 0:
            raise ValueError("离群门槛须大于零")
        flagged = [
            a
            for a, row in zip(fit + project, scores)
            if (np.abs(row) > threshold * np.sqrt(values / (len(fit) - 1))).any()
        ]
    report.update(
        dataset_snapshot_id=parent["dataset_snapshot_id"],
        fit_ids=fit,
        project_ids=project,
        input_sha256=sha256(Path(source) / "report.json"),
        variants=len(kept),
        pc_scores=dict(zip(fit + project, scores.tolist())),
        variance_explained=(values / eigen.sum()).tolist(),
        outliers=flagged,
    )


def run_pca(
    source_dir,
    output_dir,
    *,
    fit_ids=None,
    project_ids=None,
    n_components=2,
    variant_ids=None,
    ld_window=0,
    ld_r2=0.8,
    missing="mean",
    outlier_sd=None,
    preview=False,
):
    """按方案拟合主成分。ld_window 指最近保留的位点数，零表示不剪枝。

    默认全体拟合。比较模型时显式提供互斥的拟合和投影清单。缺失值可按训练均值
    填入或拒绝。离群标记不改变成员资格。
    """
    report = dict(
        tool_id="run_pca",
        preview=preview,
        n_components=n_components,
        ld_window=ld_window,
        ld_r2=ld_r2,
        missing=missing,
        outlier_sd=outlier_sd,
    )
    return publish(Path(output_dir), report, _pca, source_dir, fit_ids, project_ids, variant_ids)
