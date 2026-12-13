"""工具 03。将导入快照登记的 PED/MAP 转成可校验的 BED 文件组及可选 VCF。"""

import argparse
import hashlib
import json
from pathlib import Path

import numpy as np

from pig_agent.domain.genotype_files import Matrix, SampleKey, Variant, publish, write_matrix
from .ingest import ImportResult
from pig_agent.domain.snapshot import load_snapshot, snapshot_id


def _read_map(path: Path, meta: dict) -> list[tuple]:
    """保持 MAP 原行序，同时校验摘要和位点总数。原始编号即使缺失也保留在映射中。"""
    variants = []
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for line_no, line in enumerate(stream, 1):
            digest.update(line)
            if line.strip():
                chrom, name, cm, bp = line.decode("utf-8-sig").split()
                variants.append((chrom, int(bp), name, cm, line_no))
    if digest.hexdigest() != meta["map_sha256"] or len(variants) != meta["variants"]:
        raise ValueError("MAP 与导入快照不一致，请核对来源或重新导入")
    return variants


def _calls(path: Path, meta: dict, refs: dict) -> tuple[list[SampleKey], np.ndarray]:
    """按原 PED 行号关联样本。用四位集合表示两枚碱基，保留杂合，0/0 表示缺测。

    仅接收二倍体未定相 SNP。半缺失、多字符以及非 A/C/G/T 的非零编码停止转换，
    避免在来源格式未确认时丢失信息。每行最多暂存一头猪的原始等位基因。
    """
    samples = []
    digest = hashlib.sha256()
    bits = np.full(256, 255, dtype=np.uint8)
    bits[list(b"0ACGT")] = [0, 1, 2, 4, 8]
    matrix = np.empty((meta["variants"], meta["samples"]), dtype=np.uint8, order="F")
    with path.open("rb") as stream:
        for number, line in enumerate(stream, 1):
            digest.update(line)
            if not line.strip():
                continue
            if number not in refs:
                raise ValueError(f"PED 第 {number} 行未关联规范个体，需先补全样本映射")
            animal, ref = refs[number]
            head = line.split(None, 6)
            if len(head) != 7:
                raise ValueError(f"PED 第 {number} 行缺少基因型")
            fid, iid, sire, dam, sex, phenotype = (v.decode("utf-8-sig") for v in head[:6])
            if iid != ref["sample_id"] or fid != ref["family_id"]:
                raise ValueError(f"PED 第 {number} 行样本身份或顺序变化")
            alleles = head[6].split()
            packed = b"".join(alleles).upper()
            if len(alleles) != 2 * meta["variants"] or len(packed) != len(alleles):
                raise ValueError(f"PED 第 {number} 行不是每个位点两个单字符等位基因")
            values = bits[np.frombuffer(packed, dtype=np.uint8)]
            left, right = values[::2], values[1::2]
            bad = (left == 255) | (right == 255) | ((left == 0) != (right == 0))
            if bad.any():
                raise ValueError(f"PED 第 {number} 行第 {bad.argmax()+1} 个位点半缺失或编码不支持")
            matrix[:, len(samples)] = left | right
            samples.append(SampleKey(animal, iid, fid, sire, dam, sex, phenotype, number))
    if digest.hexdigest() != meta["ped_sha256"] or len(samples) != meta["samples"]:
        raise ValueError("PED 与导入快照不一致，请核对来源或重新导入")
    if not samples or len(samples) != len(refs):
        raise ValueError("快照引用与 PED 样本数不一致")
    return samples, matrix


def _encode_variants(raw: list[tuple], matrix: np.ndarray) -> list[Variant]:
    """把集合编码就地转换为剂量。按 A/C/G/T 固定顺序选择临时 REF，不推断参考序列。

    全缺失位点保留未知等位基因供质控，单态位点 ALT 为 0。以染色体、坐标和
    原行构造唯一 ID，原始重名与同坐标记录仍可在质控时识别。
    """
    bases = {0: "0", 1: "A", 2: "C", 4: "G", 8: "T"}
    variants = []
    for start in range(0, len(raw), 2048):
        block = matrix[start:start + 2048]
        masks = np.bitwise_or.reduce(block, axis=1)
        # 最低有效位对应字母序最靠前的碱基，剩余位若超过一种则为多等位位点。
        ref = masks & (-masks)
        alt = masks ^ ref
        for offset, (a, b) in enumerate(zip(ref, alt)):
            chrom, pos, name, cm, line = raw[start + offset]
            if int(b) not in bases:
                raise ValueError(f"MAP 第 {line} 行包含多于两种等位基因，无法无损转换")
            uid = f"PA_{chrom}_{pos}_{line}"
            variants.append(Variant(chrom, pos, uid, name, cm, bases[int(a)], bases[int(b)], line))
        block[:] = np.where(block == 0, 3, np.where(block == ref[:, None], 0,
                                                   np.where(block == alt[:, None], 2, 1)))
    return variants


def _convert(folder: Path, report: dict, dataset: ImportResult, source_dir: Path) -> None:
    """核对来源元数据与身份映射，完成转换及回读。正式产物必须明确芯片和组装。"""
    key = report["dataset"]
    if key not in dataset["genotype_sets"]:
        raise ValueError(f"快照未登记基因型文件组 {key}")
    meta = dataset["genotype_sets"][key]
    if meta["assembly"] and report["assembly"] and meta["assembly"] != report["assembly"]:
        raise ValueError("提供的组装版本与档案不符，格式转换不能替代坐标转换")
    report["assembly"] = report["assembly"] or meta["assembly"].strip()
    if not report["assembly"] or not report["chip"]:
        if not report["preview"]:
            raise ValueError("正式转换需要确认芯片和参考组装版本")
        report["issues"].append("仅预览，芯片或参考组装版本未确认")
    for kind in ("ped", "map_file"):
        if Path(meta[kind]).name != meta[kind]:
            raise ValueError("快照中的文件名不得包含目录")
    report["source"] = meta
    report["issues"].append("REF 按碱基顺序临时指定，未与参考基因组核对")
    if meta["unnamed"]:
        report["issues"].append(f"{meta['unnamed']} 个位点缺少原编号，使用组内唯一 ID")
    refs = {}
    for animal, pig in dataset["pigs"].items():
        for ref in pig["genotype_refs"]:
            if ref["dataset"] == key:
                if ref["row"] in refs:
                    raise ValueError("同一 PED 行关联到多个档案")
                refs[ref["row"]] = animal, ref
    raw = _read_map(source_dir / meta["map_file"], meta)
    samples, calls = _calls(source_dir / meta["ped"], meta, refs)
    variants = _encode_variants(raw, calls)
    write_matrix(folder, Matrix(samples, variants, calls), report["target_format"])
    report.update(samples=len(samples), variants=len(variants), provisional_ref=True,
                  missing_calls=int(np.count_nonzero(calls == 3)), verified=True)


def convert_genotypes(dataset: ImportResult, group: str, source_dir: Path | str,
                      output_dir: Path | str, *, chip: str = "", assembly: str = "",
                      target_format: str = "bed", preview: bool = False) -> dict:
    """转换快照中指定的一组 PED/MAP，返回报告并写入新目录。

    source_dir 指向原始文件所在目录，group 为 genotype_sets 中的键。默认输出
    BED/BIM/FAM，选择 vcf 时同时输出未定相 VCF。preview 必须显式开启，预览标记
    向下游传播。缺件或校验失败返回 BLOCKED，已有目录不会被覆盖。
    """
    if type(preview) is not bool:
        raise ValueError("preview 必须为布尔值")
    report = dict(tool_id="convert_genotypes", dataset_snapshot_id=snapshot_id(dataset),
                  dataset=group, chip=chip.strip(), assembly=assembly.strip(), preview=preview,
                  target_format=target_format, backend="numpy", representation="diploid_hardcall")
    return publish(Path(output_dir), report, _convert, dataset, Path(source_dir))


def main(argv: list[str] | None = None, *, prog: str | None = None) -> int:
    """命令行入口。依次指定档案、文件组键、来源目录与新输出目录，阻塞返回 1。"""
    parser = argparse.ArgumentParser(prog=prog, description="将已登记 PED/MAP 转为 BED 或 VCF")
    parser.add_argument("snapshot")
    parser.add_argument("group")
    parser.add_argument("source_dir")
    parser.add_argument("output_dir")
    parser.add_argument("--chip", default="")
    parser.add_argument("--assembly", default="")
    parser.add_argument("--format", choices=("bed", "vcf"), default="bed")
    parser.add_argument("--preview", action="store_true")
    args = parser.parse_args(argv)
    try:
        result = convert_genotypes(load_snapshot(args.snapshot), args.group, args.source_dir,
                                   args.output_dir, chip=args.chip, assembly=args.assembly,
                                   target_format=args.format, preview=args.preview)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["status"] == "SUCCEEDED" else 1


if __name__ == "__main__":
    raise SystemExit(main())
