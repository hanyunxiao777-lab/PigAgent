"""工具 04。对单芯片或最终合并后的二倍体硬调用执行分阶段质控。

每一关只处理前一关留下的样本或位点。审计表记录当时的分母、实际统计量和
首次剔除原因。统计群只用于最终 MAF/HWE，不会把其他合格个体从输出中移除。
"""

import argparse
import csv
import json
import math
from collections import Counter
from dataclasses import asdict, dataclass
from functools import lru_cache
from pathlib import Path

import numpy as np

from pig_agent.domain.genotype_files import Matrix, load_matrix, publish, sha256, write_matrix


@dataclass(frozen=True)
class QCProfile:
    """通用候选模板。所有数值门槛使用严格大于，最少交付数量使用大于等于。

    样本和位点检出率可以交换先后顺序。重复坐标或同名位点默认整组剔除，
    keep_first 按输入顺序保留首次出现项。常染色体按原始标签精确匹配。
    """

    version: str = "pig-qc-v1"
    sample_rate: float = 0.90
    variant_rate: float = 0.90
    maf: float = 0.01
    hwe_p: float = 1e-6
    order: str = "sample_first"
    duplicates: str = "exclude_all"
    autosomes: tuple[str, ...] = tuple(map(str, range(1, 19)))
    min_samples: int = 1
    min_variants: int = 1

    def __post_init__(self):
        """提前拒绝越界、布尔冒充数值、未知策略和空模板版本，避免误用默认参数。"""
        for name in ("sample_rate", "variant_rate", "maf", "hwe_p"):
            value = getattr(self, name)
            if type(value) not in (int, float) or not 0 <= value <= (0.5 if name == "maf" else 1):
                raise ValueError(f"模板 {name} 超出范围")
        if not isinstance(self.version, str) or not self.version.strip():
            raise ValueError("模板版本不能为空")
        if self.order not in ("sample_first", "variant_first"):
            raise ValueError("未知的检出率检查顺序")
        if self.duplicates not in ("exclude_all", "keep_first"):
            raise ValueError("未知的重复位点策略")
        if not isinstance(self.autosomes, (list, tuple)) or not self.autosomes or not all(
            isinstance(c, str) and c.strip() for c in self.autosomes
        ):
            raise ValueError("常染色体标签必须为非空文本列表")
        object.__setattr__(self, "autosomes", tuple(self.autosomes))
        if any(type(x) is not int or x < 1 for x in (self.min_samples, self.min_variants)):
            raise ValueError("最少交付数量须为正整数")


@lru_cache(maxsize=4096)
def _hwe_distribution(n: int, copies: int) -> tuple[float, ...]:
    """固定非缺失个体数和较少等位基因拷贝数，枚举可能的杂合子数及双侧精确 P 值。

    杂合子数 h 的奇偶性由 copies 决定。初始权重是对应的基因型排列数乘 2**h，
    相邻 h 相差 2，按整数递推。将同权重的结果一起累加，避免浮点舍入拆开并列概率。
    同一统计群中大量位点共享 n 和 copies，因此缓存整个分布。
    """
    h = copies % 2
    rare = (copies - h) // 2
    weight = math.comb(n, h) * math.comb(n - h, rare) * (2 ** h)
    weights = [weight]
    while h < copies:
        common = n - h - rare
        weight = weight * 4 * rare * common // ((h + 1) * (h + 2))
        weights.append(weight)
        h += 2
        rare -= 1
    total = sum(weights)
    cumulative = 0
    lookup = {}
    for weight, count in sorted(Counter(weights).items()):
        cumulative += weight * count
        lookup[weight] = cumulative / total
    return tuple(lookup[w] for w in weights)


def hwe_exact(hom_ref: int, het: int, hom_alt: int) -> float | None:
    """根据三类非缺失基因型计数返回双侧条件精确检验 P 值，不作 mid-P 修正。

    仅用于二等位常染色体硬调用。无有效样本时返回 None，单态位点返回 1，
    单态位点是否保留由独立的 MAF 门槛决定。
    """
    if any(type(x) is not int or x < 0 for x in (hom_ref, het, hom_alt)):
        raise ValueError("HWE 基因型计数必须为非负整数")
    n = hom_ref + het + hom_alt
    if not n:
        return None
    return _hwe_distribution(n, 2 * min(hom_ref, hom_alt) + het)[het // 2]


class _Screen:
    """一次质控运行的工作状态，两个布尔掩码始终与输入样本和位点的原顺序对齐。"""

    def __init__(self, data: Matrix, profile: QCProfile, report: dict):
        """初始化保留掩码、首次剔除原因及统计列。尚未执行的关卡在 TSV 中留空。"""
        self.data, self.profile, self.report = data, profile, report
        self.samples = np.ones(len(data.samples), dtype=bool)
        self.variants = np.ones(len(data.variants), dtype=bool)
        self.reasons = {"sample": [""] * len(data.samples), "variant": [""] * len(data.variants)}
        self.metrics = {"sample": {}, "variant": {}}
        self.stats = {}
        report["steps"] = []

    def reject(self, axis: str, reason: str, failed: np.ndarray, denominator=None) -> None:
        """按原始下标更新掩码，保存关卡前后数量。已有剔除原因的记录不会被覆盖。"""
        mask = self.samples if axis == "sample" else self.variants
        before = int(mask.sum())
        remove = mask & failed
        for i in np.flatnonzero(remove):
            self.reasons[axis][i] = reason
        mask[remove] = False
        self.report["steps"].append(dict(step=reason, axis=axis, before=before,
                                         removed=int(remove.sum()), after=int(mask.sum()),
                                         denominator=denominator))

    def loci(self) -> None:
        """先按常染色体标签筛选，再按坐标和有意义的原始编号检查重复，忽略占位符点号。"""
        variants = self.data.variants
        allowed = set(self.profile.autosomes)
        self.reject("variant", "non_autosomal_or_unknown",
                    np.array([v.chrom not in allowed for v in variants]))
        first = {}
        failed = np.zeros_like(self.variants)
        for i in np.flatnonzero(self.variants):
            v = variants[i]
            keys = [(v.chrom, v.position)]
            if v.original_id != ".":
                keys.append(v.original_id)
            for key in keys:
                earlier = first.setdefault(key, i)
                if earlier != i:
                    failed[i] = True
                    if self.profile.duplicates == "exclude_all":
                        failed[earlier] = True
        self.reject("variant", "duplicate", failed)

    def rates(self, axis: str) -> None:
        """按当前保留集合统计检出率。分块读矩阵，保存每项的有效数及当关分母。"""
        sample_step = axis == "sample"
        rows, cols = np.flatnonzero(self.variants), np.flatnonzero(self.samples)
        denominator = len(rows) if sample_step else len(cols)
        if not len(rows) or not len(cols):
            return
        mask = self.samples if sample_step else self.variants
        counts = np.zeros(len(mask), dtype=np.int64)
        for start in range(0, len(rows), 2048):
            chunk = rows[start:start + 2048]
            called = self.data.calls[np.ix_(chunk, cols)] != 3
            if sample_step:
                counts[cols] += called.sum(axis=0)
            else:
                counts[chunk] = called.sum(axis=1)
        rates = counts / denominator
        self.metrics[axis] = {i: (int(counts[i]), denominator, float(rates[i]))
                              for i in np.flatnonzero(mask)}
        threshold = self.profile.sample_rate if sample_step else self.profile.variant_rate
        self.reject(axis, axis + "_call_rate", rates <= threshold, denominator)

    def population_stats(self, population) -> None:
        """明确统计群后计算每个位点的 MAF 与 HWE，使用相同的非缺失样本。

        population 接受显式 all 或规范个体号列表。名单与通过检出率的样本取交集，
        报告未覆盖编号。一个个体若仍对应多个样本，暂停统计以避免重复加权。
        """
        if population != "all" and not (isinstance(population, (list, tuple)) and population
                                        and all(isinstance(a, str) and a.strip() for a in population)):
            self.report["issues"].append("最终质控需要明确统计群 all 或非空规范个体号列表")
            return
        wanted = None if population == "all" else set(population)
        cols = [i for i in np.flatnonzero(self.samples)
                if wanted is None or self.data.samples[i].animal_id in wanted]
        animals = [self.data.samples[i].animal_id for i in cols]
        self.report["statistics_animals"] = animals
        self.report["unavailable_animals"] = sorted(wanted - set(animals)) if wanted is not None else []
        if not cols or len(set(animals)) != len(cols):
            self.report["issues"].append("统计群为空或存在一猪多样本，请确认样本选择")
            return
        rows = np.flatnonzero(self.variants)
        maf_fail, hwe_fail = np.zeros_like(self.variants), np.zeros_like(self.variants)
        no_calls = np.zeros_like(self.variants)
        for start in range(0, len(rows), 2048):
            chunk = rows[start:start + 2048]
            block = self.data.calls[np.ix_(chunk, cols)]
            counts = [(block == gt).sum(axis=1) for gt in (0, 1, 2)]
            for i, x, y, z in zip(chunk, *counts):
                a, b, c = int(x), int(y), int(z)
                n = a + b + c
                if not n:
                    no_calls[i] = True
                    self.stats[i] = (0, 0, 0, 0, None, None)
                    continue
                maf = (2 * min(a, c) + b) / (2 * n)
                p = hwe_exact(a, b, c)
                self.stats[i] = (n, a, b, c, maf, p)
                maf_fail[i] = maf <= self.profile.maf
                hwe_fail[i] = p <= self.profile.hwe_p
        self.reject("variant", "no_population_calls", no_calls, len(cols))
        self.reject("variant", "maf", maf_fail, len(cols))
        self.reject("variant", "hwe", hwe_fail, len(cols))

    def audit(self, folder: Path, blocked: bool) -> None:
        """交付全量样本和位点表，含保留标记、首次失败原因与实际分母。

        未完成所需关卡时，将尚未被排除的行标为 pending，避免误当作最终保留清单。
        """
        for axis, items in (("sample", self.data.samples), ("variant", self.data.variants)):
            with (folder / f"{axis}_qc.tsv").open("w", encoding="utf8", newline="") as stream:
                writer = csv.writer(stream, delimiter="\t", lineterminator="\n")
                identity = ["animal_id", "iid"] if axis == "sample" else [
                    "uid", "original_id", "chrom", "position"]
                extra = [] if axis == "sample" else ["stat_n", "hom_ref", "het", "hom_alt", "maf", "hwe_p"]
                writer.writerow(["input_index", *identity, "decision", "reason", "called",
                                 "denominator", "call_rate", *extra])
                for i, item in enumerate(items):
                    reason = self.reasons[axis][i]
                    decision = "excluded" if reason else ("pending" if blocked else "kept")
                    values = [getattr(item, k) for k in identity]
                    metrics = self.metrics[axis].get(i, ("", "", ""))
                    stats = self.stats.get(i, [""] * 6) if axis == "variant" else []
                    writer.writerow([i + 1, *values, decision, reason, *metrics, *stats])


def _run_qc(folder: Path, report: dict, source: Path, profile: QCProfile, population,
            cohort_report: dict | None) -> None:
    """从经过摘要校验的文件组运行关卡，数量不足或统计群不明确时只交付审计表。"""
    parent, data = load_matrix(source)
    # 并集中的芯片未覆盖位置不可作为测定缺失直接扣分，须先填充或改用交集。
    if parent.get("uncovered", 0):
        raise ValueError("含芯片未覆盖位点，请先填充或使用芯片交集")
    if parent["preview"] and not report["preview"]:
        raise ValueError("预览文件不能用于正式质控，请确认元数据后重新转换")
    if not report["preview"] and (not parent["assembly"] or not parent["chip"]):
        raise ValueError("缺少参考组装或芯片信息")
    if parent["representation"] != "diploid_hardcall":
        raise ValueError("当前只接受二倍体硬调用，不能直接处理剂量")
    if cohort_report is not None:
        # 分群和转换必须来自同一份档案，不能因两批猪恰好同名而复用上一批名单。
        if (cohort_report.get("tool_id") != "define_cohorts"
                or cohort_report.get("dataset_snapshot_id") != parent["dataset_snapshot_id"]):
            raise ValueError("群体清单与转换产物的档案快照不一致")
        if not isinstance(population, str) or population not in cohort_report["cohorts"]:
            raise ValueError("请指定第 02 项已生成的群体角色")
        report["population_role"] = population
        population = cohort_report["cohorts"][population]
        if not isinstance(population, list):
            raise ValueError("群体角色必须对应规范个体号列表")
        report["population"] = population
    report.update({k: parent[k] for k in ("dataset_snapshot_id", "dataset", "assembly", "chip",
                                         "representation", "provisional_ref")})
    report.update(input_sha256=sha256(source / "report.json"), input_issues=parent["issues"],
                  input_samples=len(data.samples), input_variants=len(data.variants))
    screen = _Screen(data, profile, report)
    screen.loci()
    order = ("sample", "variant") if profile.order == "sample_first" else ("variant", "sample")
    for axis in order:
        screen.rates(axis)
    if report["stage"] == "final":
        screen.population_stats(population)
    samples, variants = np.flatnonzero(screen.samples), np.flatnonzero(screen.variants)
    report.update(samples=len(samples), variants=len(variants))
    if len(samples) < profile.min_samples or len(variants) < profile.min_variants:
        report["issues"].append("剩余样本或位点数不足，无法交付基因型")
    blocked = bool(report["issues"])
    screen.audit(folder, blocked)
    if blocked:
        report["status"] = "BLOCKED"
        return
    clean = Matrix([data.samples[i] for i in samples], [data.variants[i] for i in variants],
                   data.calls[np.ix_(variants, samples)])
    write_matrix(folder, clean, report["target_format"], provisional_ref=report["provisional_ref"])
    report["verified"] = True


def genotype_qc(source_dir: Path | str, output_dir: Path | str, *, stage: str,
                profile: QCProfile | None = None, population: str | list[str] | None = None,
                preview: bool = False, target_format: str = "bed",
                cohort_report: dict | None = None) -> dict:
    """质控一份已转换的文件组，返回逐关计数和审计文件摘要。

    chip 仅检查该芯片覆盖的位点和检出率，final 还需指定统计群。all 包含所有
    通过检出率的个体，不按系谱自动排除非创始者。也可指定个体号列表。
    若传入第 02 项的 cohort_report，则 population 是该报告中的角色名并核对快照。
    """
    if stage not in ("chip", "final") or type(preview) is not bool:
        raise ValueError("stage 必须是 chip 或 final，preview 必须是布尔值")
    if stage == "chip" and (population is not None or cohort_report is not None):
        raise ValueError("统计群仅用于最终质控")
    if cohort_report is not None and not isinstance(cohort_report, dict):
        raise ValueError("群体分析报告须为 JSON 对象")
    profile = profile or QCProfile()
    report = dict(tool_id="genotype_qc", stage=stage, profile=asdict(profile), preview=preview,
                  target_format=target_format, population=population, comparison=">",
                  hwe_method="exact_two_sided" if stage == "final" else None)
    return publish(Path(output_dir), report, _run_qc, Path(source_dir), profile, population, cohort_report)


def main(argv: list[str] | None = None, *, prog: str | None = None) -> int:
    """从命令行读取输入目录、模板和统计群。受阻时保留报告，返回状态码 1。"""
    parser = argparse.ArgumentParser(prog=prog, description="芯片内或最终基因型质控")
    parser.add_argument("source_dir", type=Path)
    parser.add_argument("output_dir", type=Path)
    parser.add_argument("--stage", choices=("chip", "final"), required=True)
    parser.add_argument("--profile", type=Path, help="质控模板 JSON")
    parser.add_argument("--population", help="all、规范个体号 JSON 数组文件路径或配合 --cohorts 的群体角色")
    parser.add_argument("--cohorts", type=Path, help="第 02 项输出的完整 JSON 报告")
    parser.add_argument("--format", choices=("bed", "vcf"), default="bed")
    parser.add_argument("--preview", action="store_true")
    args = parser.parse_args(argv)
    try:
        profile = QCProfile(**json.loads(args.profile.read_text(encoding="utf-8-sig"))) if args.profile else None
        population = args.population
        cohorts = json.loads(args.cohorts.read_text(encoding="utf-8-sig")) if args.cohorts else None
        if args.cohorts and not isinstance(cohorts, dict):
            raise ValueError("群体报告格式不正确")
        if cohorts is None and population and population != "all":
            population = json.loads(Path(population).read_text(encoding="utf-8-sig"))
            if not isinstance(population, list):
                raise ValueError("统计名单文件应只包含规范个体号数组")
        report = genotype_qc(args.source_dir, args.output_dir, stage=args.stage, profile=profile,
                             population=population, preview=args.preview, target_format=args.format,
                             cohort_report=cohorts)
    except (OSError, ValueError, TypeError) as exc:
        parser.error(str(exc))
    print(json.dumps({k: v for k, v in report.items() if k not in ("statistics_animals", "population")},
                     ensure_ascii=False, indent=2))
    return 0 if report["status"] == "SUCCEEDED" else 1


if __name__ == "__main__":
    raise SystemExit(main())
