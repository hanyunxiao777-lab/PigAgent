"""工具 03 和 04 共用的本地基因型产物格式。

矩阵每行对应一个位点，每列对应一个样本。0、1、2 表示第二种等位基因
的拷贝数，3 表示缺测。文件组使用 PLINK 位点优先的二进制格式，另存原始身份。
"""

import csv
import hashlib
import json
from dataclasses import astuple, dataclass, fields
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np


@dataclass(frozen=True, slots=True)
class SampleKey:
    """跨步骤保留 PED 的六个原始字段、规范个体号与源行，顺序由映射表控制。"""

    animal_id: str
    iid: str
    fid: str
    sire: str
    dam: str
    sex: str
    phenotype: str
    ped_line: int


@dataclass(frozen=True, slots=True)
class Variant:
    """一个 MAP 位点。原始编号可缺失，uid 在文件组内唯一，ref 仅为临时编码基准。"""

    chrom: str
    position: int
    uid: str
    original_id: str
    cm: str
    ref: str
    alt: str
    map_line: int


@dataclass
class Matrix:
    """内存中的基因型和有序映射。任何筛选必须同步重排矩阵和对应的轴标签。"""

    samples: list[SampleKey]
    variants: list[Variant]
    calls: np.ndarray


def sha256(path: Path) -> str:
    """按原始字节校验输入或已发布文件，避免同名文件被替换后继续沿用旧映射。"""
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _mapping(path: Path, items: list) -> None:
    """写入有序的行映射。文件内行序从 1 开始，筛选后仍保留原始 PED/MAP 行号。"""
    with path.open("w", encoding="utf8", newline="") as stream:
        writer = csv.writer(stream, delimiter="\t", lineterminator="\n")
        writer.writerow(["output_index", *(f.name for f in fields(items[0]))])
        for i, item in enumerate(items, 1):
            writer.writerow([i, *astuple(item)])


def _read_mapping(path: Path, kind: type) -> list:
    """按声明类型还原 TSV 字段并检查连续行号，防止映射表被单独排序。"""
    records = []
    with path.open(encoding="utf8", newline="") as stream:
        for i, row in enumerate(csv.DictReader(stream, delimiter="\t"), 1):
            if row.get("output_index") != str(i):
                raise ValueError(f"{path.name} 映射顺序异常")
            records.append(kind(*(f.type(row[f.name]) for f in fields(kind))))
    return records


def _fam(sample: SampleKey) -> str:
    """保持原始 FID/IID 及亲本编号体系，规范号另存于 sample_map.tsv。"""
    return "\t".join((sample.fid, sample.iid, sample.sire, sample.dam, sample.sex, sample.phenotype))


def _bim(variant: Variant) -> str:
    """BIM 的 A1 对应 ALT，A2 对应临时 REF。未知等位基因按 PLINK 的 0 表示。"""
    return "\t".join((variant.chrom, variant.uid, variant.cm, str(variant.position),
                      variant.alt, variant.ref))


def _write_bed(folder: Path, data: Matrix) -> None:
    """按位点分块压缩为 BED，四个样本占一字节，末字节的空余高位填零。"""
    # 内部剂量 0/1/2/缺测分别映射到 PLINK 的 11/10/00/01。
    codes = np.array([3, 2, 0, 1], dtype=np.uint8)
    shifts = np.arange(4, dtype=np.uint8) * 2
    with (folder / "data.bed").open("wb") as stream:
        stream.write(b"\x6c\x1b\x01")
        for start in range(0, len(data.variants), 2048):
            block = codes[data.calls[start:start + 2048]]
            block = np.pad(block, ((0, 0), (0, -block.shape[1] % 4)))
            packed = np.bitwise_or.reduce(block.reshape(len(block), -1, 4) << shifts, axis=2)
            stream.write(packed.tobytes())
    for filename, items, encode in (("data.fam", data.samples, _fam),
                                    ("data.bim", data.variants, _bim)):
        with (folder / filename).open("w", encoding="utf8", newline="\n") as stream:
            for item in items:
                stream.write(encode(item) + "\n")


def _read_bed(folder: Path, samples: list[SampleKey], variants: list[Variant]) -> Matrix:
    """验证 FAM/BIM 的每一行、BED 文件头及尺寸，再按行解码剂量矩阵。"""
    for filename, items, encode in (("data.fam", samples, _fam), ("data.bim", variants, _bim)):
        with (folder / filename).open(encoding="utf8") as stream:
            for item, line in zip(items, stream, strict=True):
                if encode(item) != line.rstrip("\n"):
                    raise ValueError(f"{filename} 与映射不符")
    width = (len(samples) + 3) // 4
    with (folder / "data.bed").open("rb") as stream:
        if stream.read(3) != b"\x6c\x1b\x01":
            raise ValueError("BED 文件头或存储方向错误")
        raw = np.fromfile(stream, dtype=np.uint8)
    if not samples or not variants or raw.size != width * len(variants):
        raise ValueError("BED 尺寸与映射不一致")
    raw = raw.reshape(len(variants), width)
    decode = np.array([2, 3, 1, 0], dtype=np.uint8)
    calls = np.empty((len(variants), len(samples)), dtype=np.uint8)
    for offset in range(4):
        part = calls[:, offset::4]
        part[:] = decode[(raw[:, :part.shape[1]] >> (offset * 2)) & 3]
    return Matrix(samples, variants, calls)


def _write_vcf(folder: Path, data: Matrix, provisional_ref: bool) -> None:
    """导出未定相 GT，逐位点标记临时 REF。没有任何可识别碱基时拒绝编造 REF。"""
    path = folder / "data.vcf"
    if any(v.ref == "0" for v in data.variants):
        raise ValueError("全缺失位点没有可用 REF，不能导出 VCF，请先输出 BED 并质控")
    if any(any(c in v.chrom for c in ":,<>") for v in data.variants):
        raise ValueError("染色体标签不符合 VCF 输出要求")
    gt = np.array([b"0/0\t", b"0/1\t", b"1/1\t", b"./.\t"], dtype="S4")
    header = "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\t"
    header += "\t".join(s.iid for s in data.samples)
    with path.open("wb") as stream:
        stream.write(b"##fileformat=VCFv4.2\n")
        for chrom in dict.fromkeys(v.chrom for v in data.variants):
            stream.write(f"##contig=<ID={chrom}>\n".encode())
        stream.write(b'##INFO=<ID=PR,Number=0,Type=Flag,Description="Provisional REF allele">\n')
        stream.write(b'##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n')
        stream.write((header + "\n").encode())
        for v, row in zip(data.variants, data.calls, strict=True):
            alt = "." if v.alt == "0" else v.alt
            # 对齐后已经核对 REF，不再沿用 PED 转换时的临时参考标记。
            info = "PR" if provisional_ref else "."
            prefix = f"{v.chrom}\t{v.position}\t{v.uid}\t{v.ref}\t{alt}\t.\t.\t{info}\tGT\t"
            stream.write(prefix.encode() + gt[row].tobytes()[:-1] + b"\n")
    with path.open("rb") as stream:
        actual = next((line for line in stream if line.startswith(b"#CHROM")), b"")
        if actual.decode().rstrip("\n") != header:
            raise ValueError("VCF 样本顺序不一致")
        for v, line in zip(data.variants, stream, strict=True):
            if (line.split(b"\t", 3)[2].decode() != v.uid
                    or line.count(b"\t") != len(data.samples) + 8):
                raise ValueError("VCF 位点顺序或列数不一致")


def write_matrix(folder: Path, data: Matrix, target_format: str, *, provisional_ref: bool = True) -> None:
    """写标准 BED 和双向映射，回读检查全矩阵一致性，可选额外发布 VCF。"""
    if target_format not in ("bed", "vcf"):
        raise ValueError("target_format 仅支持 bed 或 vcf")
    if data.calls.shape != (len(data.variants), len(data.samples)) or not data.calls.size:
        raise ValueError("矩阵与映射维度不一致或内容为空")
    _mapping(folder / "sample_map.tsv", data.samples)
    _mapping(folder / "variant_map.tsv", data.variants)
    _write_bed(folder, data)
    check = _read_bed(folder, data.samples, data.variants)
    if not np.array_equal(check.calls, data.calls):
        raise ValueError("BED 回读基因型不一致")
    if target_format == "vcf":
        _write_vcf(folder, data, provisional_ref)


def load_matrix(folder: Path) -> tuple[dict, Matrix]:
    """只读取完成写入且摘要匹配的文件组，拒绝把受阻报告或被改过的矩阵带入下游。"""
    report = json.loads((folder / "report.json").read_text(encoding="utf8"))
    if report["status"] != "SUCCEEDED" or report["tool_id"] not in (
        "convert_genotypes", "genotype_qc", "harmonize_genotypes", "impute"
    ):
        raise ValueError("输入工具未发布可用的基因型")
    for name in ("data.bed", "data.bim", "data.fam", "sample_map.tsv", "variant_map.tsv"):
        if sha256(folder / name) != report["artifacts"].get(name):
            raise ValueError(f"{name} 摘要不一致")
    samples = _read_mapping(folder / "sample_map.tsv", SampleKey)
    variants = _read_mapping(folder / "variant_map.tsv", Variant)
    if len(samples) != report["samples"] or len(variants) != report["variants"]:
        raise ValueError("样本或位点总数与报告不符")
    return report, _read_bed(folder, samples, variants)


def publish(output: Path, report: dict, worker, *args) -> dict:
    """在独立目录完成计算与校验后发布。输入错误只交付问题报告，不遗留半套文件。"""
    output = Path(output)
    if output.exists():
        raise FileExistsError(f"输出路径已存在，拒绝覆盖 {output}")
    output.parent.mkdir(parents=True, exist_ok=True)
    report.update(version="1.0", numpy_version=np.__version__, issues=[], artifacts={})
    with TemporaryDirectory(dir=output.parent) as tmp:
        folder = Path(tmp) / "result"
        folder.mkdir()
        try:
            worker(folder, report, *args)
            report.setdefault("status", "SUCCEEDED")
        except (ValueError, FileNotFoundError, KeyError) as exc:
            report["status"] = "BLOCKED"
            report["issues"].append(str(exc))
            folder = Path(tmp) / "blocked"
            folder.mkdir()
        report["artifacts"] = {p.name: sha256(p) for p in sorted(folder.iterdir())}
        (folder / "report.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf8")
        folder.rename(output)
    return report
