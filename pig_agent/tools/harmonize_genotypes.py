"""05 对齐到指定参考坐标。保留覆盖掩码，后续能区分未覆盖和芯片上的缺测。"""

from pathlib import Path

import numpy as np

from pig_agent.domain.genotype_files import Matrix, Variant, publish, sha256, write_matrix
from ._common import digest, matrix


def _orient(variant, reference, strand):
    """比较原碱基、互补链及交换顺序。无明确方向且有两种解释时隔离回文位点。"""
    if len(reference) != 2 or len(set(reference)) != 2 or not set(reference) <= set("ACGT"):
        raise ValueError("参考等位基因无效")
    if strand not in (None, "+", "-"):
        raise ValueError("链方向无效")
    choices = []
    for direction in ("+", "-"):
        if strand and strand != direction:
            continue
        pair = variant.ref + variant.alt
        if direction == "-":
            pair = pair.translate(str.maketrans("ACGT", "TGCA"))
        for swap in (False, True):
            oriented = pair[::-1] if swap else pair
            if oriented != "00" and all(a == "0" or a == b for a, b in zip(oriented, reference)):
                choices.append((direction, swap))
    if len(choices) != 1:
        raise ValueError("等位基因冲突或链方向不唯一")
    return choices[0]


def _align(folder, report, sources, reference, mappings):
    """对每组建立坐标索引，剔除多对一映射后按目标位置拼接各芯片样本列。"""
    if not sources or not reference or not report["assembly"]:
        raise ValueError("缺少源文件组、参考等位基因或目标组装")
    groups, samples, seen, iids = [], [], set(), set()
    report.update(
        inputs={}, conflicts=[], changes=[], reference_id=digest(reference), mapping_id=digest(mappings)
    )
    for name, path in sources.items():
        meta, data = matrix(path, report["preview"], final=False)
        if meta.get("uncovered"):
            raise ValueError(f"{name} 存在未填充的覆盖缺口，不能二次合并")
        if not meta["assembly"]:
            raise ValueError(f"{name} 缺少源组装版本")
        if (
            report.setdefault("dataset_snapshot_id", meta["dataset_snapshot_id"])
            != meta["dataset_snapshot_id"]
        ):
            raise ValueError("芯片来自不同档案快照")
        report["inputs"][name] = sha256(Path(path) / "report.json")
        if meta["assembly"] != report["assembly"] and not mappings.get(name):
            raise ValueError(f"{name} 需要坐标转换表")
        for sample in data.samples:
            if sample.animal_id in seen or sample.iid in iids:
                raise ValueError(f"跨芯片重复个体或样本 {sample.animal_id}/{sample.iid}，请先明确取舍")
            seen.add(sample.animal_id)
            iids.add(sample.iid)
            samples.append(sample)
        lookup, repeated = {}, set()
        for i, site in enumerate(data.variants):
            origin = f"{site.chrom}:{site.position}"
            rule = mappings.get(name, {}).get(site.uid, {})
            key = rule.get("target", origin if meta["assembly"] == report["assembly"] else None)
            try:
                if key not in reference:
                    raise ValueError("缺目标坐标或参考碱基")
                chrom, pos = key.rsplit(":", 1)
                if not chrom or int(pos) < 1 or str(int(pos)) != pos:
                    raise ValueError("目标坐标无效")
                if key in lookup or key in repeated:
                    repeated.add(key)
                    lookup.pop(key, None)
                    raise ValueError("同一芯片多位点映射到相同坐标")
                direction, flip = _orient(site, reference[key], rule.get("strand"))
                lookup[key] = (i, flip)
                if flip or direction == "-" or key != origin:
                    report["changes"].append([name, site.uid, key, direction, flip])
            except ValueError as exc:
                report["conflicts"].append([name, site.uid, str(exc)])
        if not lookup:
            raise ValueError(f"{name} 无可对齐位点")
        groups.append((data, lookup))
    sets = [set(index) for _, index in groups]
    combine = set.intersection if report["mode"] == "intersection" else set.union
    keys = sorted(combine(*sets), key=_coordinate)
    if not keys:
        raise ValueError("没有可交付的公共位点")
    calls = np.full((len(keys), len(samples)), 3, dtype=np.uint8)
    coverage = np.zeros((len(keys), len(groups)), dtype=bool)
    variants, boundaries = [], [0]
    for j, (data, lookup) in enumerate(groups):
        start = boundaries[-1]
        boundaries.append(start + len(data.samples))
        for i, key in enumerate(keys):
            if key in lookup:
                row, flip = lookup[key]
                values = data.calls[row]
                # 交换 REF/ALT 时保留缺失编码 3，仅变换有效剂量。
                calls[i, start : boundaries[-1]] = (
                    np.where(values == 3, 3, 2 - values) if flip else values
                )
                coverage[i, j] = True
    for i, key in enumerate(keys, 1):
        chrom, pos = key.rsplit(":", 1)
        variants.append(Variant(chrom, int(pos), key, key, "0", *reference[key], i))
    np.savez_compressed(
        folder / "coverage.npz", covered=coverage, boundaries=boundaries, groups=list(sources)
    )
    # 目标位点到各芯片原始 UID 的映射与矩阵同行，供冲突复核和结果追溯。
    with (folder / "origins.tsv").open("w", encoding="utf8") as stream:
        stream.write("\t".join(["target", *sources]) + "\n")
        for key in keys:
            stream.write(
                "\t".join([key] + [d.variants[ix[key][0]].uid if key in ix else "" for d, ix in groups])
                + "\n"
            )
    write_matrix(folder, Matrix(samples, variants, calls), "bed")
    report.update(
        samples=len(samples),
        variants=len(keys),
        uncovered=int((~coverage).sum()),
        sample_counts=np.diff(boundaries).tolist(),
        provisional_ref=False,
        verified=True,
    )


def _coordinate(key):
    """染色体按标签、染色体内按数值位置排序，保持各染色体作为连续区段。"""
    chrom, pos = key.rsplit(":", 1)
    return chrom, int(pos)


def harmonize_genotypes(
    sources,
    output_dir,
    *,
    assembly="",
    reference=None,
    mappings=None,
    mode="intersection",
    preview=False,
):
    """输入为芯片名到产物目录、目标坐标到 REF/ALT 对，以及可选的源 UID 坐标与链表。

    mappings 的内层条目形如 {"target":"1:100","strand":"-"}。并集模式发布覆盖掩码，
    后续必须先填充未覆盖位点。单芯片也可使用此入口确认临时 REF。
    """
    if mode not in ("intersection", "union"):
        raise ValueError("mode 应为 intersection 或 union")
    report = dict(
        tool_id="harmonize_genotypes",
        assembly=assembly,
        chip="+".join(sources),
        dataset="+".join(sources),
        mode=mode,
        preview=preview,
        representation="diploid_hardcall",
    )
    return publish(Path(output_dir), report, _align, sources, reference, mappings or {})
