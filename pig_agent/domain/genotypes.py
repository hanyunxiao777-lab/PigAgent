"""登记 PLINK PED/MAP。逐行检查文件结构，档案中只保留样本定位信息。"""

import hashlib
import math
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, TypedDict

from .records import GenotypeRef, InfoField


@dataclass(frozen=True)
class PedMap:
    """描述一次配套读取的 PED 样本文件和 MAP 位点文件。

    sample_ids 按 IID 查规范个体号，也用于转换亲本号。省略它表示原编号已统一。
    dataset 用于区分不同批次或芯片，assembly 记录已确认的参考组装版本。
    两个路径由调用方配对，文件名不会被用来推断品种或参考组装。
    """

    ped: Path
    map_file: Path
    sample_ids: Mapping[str, str] | None = None  # IID → 规范个体号
    dataset: str = ""
    assembly: str = ""

    @property
    def key(self) -> str:
        """返回文件组在本次快照中的引用键，未指定名称时采用 PED 的文件名主干。

        多个目录下若有同名文件，调用方应给出不同的 dataset，避免样本引用歧义。
        """
        return self.dataset.strip() or self.ped.stem


class Sample(TypedDict):
    """一行 PED 解析后、并入档案前的临时记录。

    animal_id 用于关联表格，info 只含可识别的性别和亲本，ref 保留原始样本位置。
    等位基因仍保存在 PED 中，读取下一行时无需保留上一行的完整基因型。
    """

    animal_id: str
    info: dict[InfoField, str]
    ref: GenotypeRef


def _map_summary(path: Path) -> dict:
    """逐行核对四列 MAP 文件，返回摘要、位点数、染色体分布及重复情况。

    空文件、列数错误和不可用坐标会使整组校验失败。缺失编号、重名和重复坐标
    分别统计，保留原始位点顺序与数量，供后续检查 PED 每行应有的列数。
    """
    digest = hashlib.sha256()
    chroms = Counter()
    coordinates = set()
    names = set()
    unnamed = repeated = 0
    with path.open("rb") as stream:
        for number, line in enumerate(stream, 1):
            # 按原始字节计算摘要，保留换行符、空白行等源文件差异。
            digest.update(line)
            fields = line.decode("utf-8-sig").split()
            if not fields:
                continue
            if len(fields) != 4:
                raise ValueError(f"MAP 第 {number} 行应有 4 列")
            chrom, name, cm, bp = fields
            try:
                position = int(bp)
                if position <= 0 or not math.isfinite(float(cm)):
                    raise ValueError
            except ValueError as exc:
                raise ValueError(f"MAP 第 {number} 行坐标或遗传距离无效") from exc
            chroms[chrom] += 1
            # 不同染色体可以使用相同的数值坐标，必须用二元组判断重复。
            coordinates.add((chrom, position))
            if name == ".":
                # 点号是缺失标记，不能把所有未命名位点都记作同一个重复编号。
                unnamed += 1
            elif name in names:
                repeated += 1
            else:
                names.add(name)
    count = chroms.total()
    if not count:
        raise ValueError("MAP 为空")
    return dict(map_file=path.name, map_sha256=digest.hexdigest(), variants=count,
                chromosomes=dict(chroms), unnamed=unnamed, duplicate_names=repeated,
                duplicate_positions=count - len(coordinates))


def read_ped_map(group: PedMap) -> tuple[dict, list[Sample], list[str]]:
    """校验配套文件，返回文件组摘要、已映射的样本列表及可继续处理的警告。

    结构异常或 IID 重复会抛出 ValueError。全部行通过结构检查后才返回样本，
    防止文件尾损坏时发布部分引用。指定映射后，无法映射的样本被跳过并报告。
    此处仅检查文件结构与标识，不判定基因型质量或转换染色体编码。
    """
    if group.ped.suffix.lower() != ".ped" or group.map_file.suffix.lower() != ".map":
        raise ValueError("请提供 .ped 和 .map 文件")
    summary = _map_summary(group.map_file)
    warnings = []
    for key, label in (("unnamed", "位点缺少编号"), ("duplicate_names", "位点编号重复"),
                       ("duplicate_positions", "位点坐标重复")):
        if summary[key]:
            warnings.append(f"{summary[key]} 个{label}")
    if not group.assembly:
        warnings.append("参考组装版本待确认")
    # 将项目范围外的编码交给来源方核对，保留原值，避免擅自解释示例中的 23。
    other = [chrom for chrom in summary["chromosomes"] if chrom not in {str(i) for i in range(1, 19)}]
    if other:
        warnings.append(f"请核对 1–18 以外的染色体编码 {other}，保留原始标识")

    digest = hashlib.sha256()
    samples: list[Sample] = []
    seen = set()
    # PED 每个 MAP 位点占两列等位基因，另有六列样本信息。
    expected = 2 * summary["variants"]
    with group.ped.open("rb") as stream:
        for number, line in enumerate(stream, 1):
            digest.update(line)
            # 只解码前六项。最后一段仅核对字段数，不把整行基因型写进样本档案。
            parts = line.split(None, 6)
            if not parts:
                continue
            if len(parts) != 7 or len(parts[6].split()) != expected:
                raise ValueError(f"PED 第 {number} 行与 MAP 不符，应有 {expected + 6} 列")
            # 第六列为 PED 表型，缺少具体性状定义，统一由有明确列义的表格提供观测。
            fid, iid, sire, dam, sex, _ = (x.decode("utf-8-sig") for x in parts[:6])
            # 映射使用 IID 作为唯一键，同组跨家系重号同样无法安全区分。
            if iid in seen or iid in {"0", "."}:
                raise ValueError(f"PED 第 {number} 行样本号重复或无效 {iid}")
            seen.add(iid)
            mapping = group.sample_ids
            animal = iid if mapping is None else mapping.get(iid, "").strip()
            if not animal:
                warnings.append(f"PED 第 {number} 行样本 {iid} 未映射")
                continue
            info: dict[InfoField, str] = {}
            # 只采纳有明确含义的编码，未知性别和缺失亲本不会覆盖表格里的已知信息。
            if sex in {"1", "2"}:
                info["sex"] = "公" if sex == "1" else "母"
            for field, parent in (("sire_id", sire), ("dam_id", dam)):
                if parent in {"0", "-9", "."}:
                    continue
                canonical = parent if mapping is None else mapping.get(parent, "").strip()
                if canonical:
                    info[field] = canonical
                else:
                    warnings.append(f"PED 第 {number} 行亲本 {parent} 未映射")
            ref = GenotypeRef(dataset=group.key, sample_id=iid, family_id=fid, row=number)
            samples.append(Sample(animal_id=animal, info=info, ref=ref))
    if not seen:
        raise ValueError("PED 为空")
    summary.update(ped=group.ped.name, ped_sha256=digest.hexdigest(), assembly=group.assembly,
                   samples=len(seen), linked_samples=len(samples))
    return summary, samples, warnings
