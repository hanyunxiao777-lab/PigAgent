"""从表格单元格提取个体信息和性状观测。

rows 统一各文件格式的行输出，bind_columns 在读表头时确定字段映射，
observation 按行解析单个性状。跨文件的身份合并和重复检查由 ingest.py 负责。
"""

import csv
import re
import unicodedata
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Mapping

from .records import InfoField, Observation, Source
from .traits import TraitColumn, TraitDefinition, TraitRegistry, normalize


@dataclass(frozen=True)
class PigTable:
    """描述一个输入表及其映射规则，一个 Excel 工作表对应一个实例。

    只传 path 时自动识别表头。传入 id_column 后默认使用显式配置，也可用
    auto=True 补充识别其余列。info 和 event_fields 按“目标字段名 → 原列名”
    配置，traits 按“性状代码 → TraitColumn”配置。

    animal_ids 将本表个体号和亲本号映射到统一编号。省略映射意味着两者已经
    使用规范编号。event_kind 和 event_fields 配对使用，用于把一行另存为历史事件。
    """

    path: Path
    id_column: str | None = None
    traits: Mapping[str, TraitColumn] = field(default_factory=dict)
    info: Mapping[InfoField, str] = field(default_factory=dict)
    date_column: str | None = None  # 一行同时有表型与事件时，两者共用此日期。
    parity_column: str | None = None
    record_column: str | None = None  # 来源流水号，可区分同一天发生的多条记录。
    sheet: str | None = None  # 多工作表文件必须指定工作表名，CSV 留空。
    animal_ids: Mapping[str, str] | None = None
    auto: bool | None = None  # 未提供 id_column 时默认自动识别，兼容旧的显式映射
    event_kind: str | None = None
    event_fields: Mapping[str, str] = field(default_factory=dict)
    stage_column: str | None = None
    # 由用户复核后提供“原列名 → 标准键”。不改写原始表头和观测来源。
    column_map: Mapping[str, str] = field(default_factory=dict)
    ignore_columns: tuple[str, ...] = ()


# 键与 PigRecord.info 的规范字段对应，值仅列附加别名。规范字段名自身也可用作表头。
INFO = {
    "sex": ("性别", "gender", "公母", "公母标记", "sex code"), "breed": ("品种", "品系"),
    "birth_date": ("出生日期", "生日", "出生年月日", "date of birth", "DOB"), "farm": ("场区", "猪场"),
    "generation": ("世代",), "batch": ("批次",), "family": ("家系", "家系编号"),
    "litter_id": ("窝号", "出生窝号"), "sire_id": ("父本号", "父本编号", "父号"),
    "dam_id": ("母本号", "母本编号", "母号"),
}
# 个体号、日期、阶段等用于定位和区分记录，不作为数值性状处理。
LABELS = {
    **INFO, "animal_id": ("ID", "个体号", "个体编号", "耳号", "猪号", "IID", "耳标", "耳标号", "电子耳标编号", "种猪编号", "猪只编号", "pig id", "ear tag"),
    "measured_on": ("测定日期", "测定时间", "事件日期", "measurement date"),
    "parity": ("胎次",), "record_id": ("记录号", "测定编号"), "stage": ("阶段", "测定阶段"),
}
# 固定字段的反向索引只需构造一次。可扩展性状的索引由每次导入所选的字典提供。
BUILTINS = {normalize(label): key for key, aliases in LABELS.items() for label in (key, *aliases)}


def header_target(column, registry, proposed=None):
    """根据列名和性状字典匹配标准键。末尾单位仅在字典明确一致时允许自动识别。

    返回 None 表示需要人工复核。不进行单位换算，也不能用映射把已经识别的列改成其他含义。
    """
    label = unicodedata.normalize("NFKC", column).strip()
    suffix = re.fullmatch(r"(.+?)\s*[\[(]([^()\[\]]+)[\])]", label)
    key = BUILTINS.get(normalize(label))
    code = registry.resolve(label)
    if suffix and not code and not key:
        code = registry.resolve(suffix[1])
    if key and code:
        raise ValueError(f"列 {column} 同时匹配基础字段和性状")
    known = key or code
    if proposed is not None:
        if not isinstance(proposed, str) or (proposed not in LABELS and not registry.get(proposed)):
            raise ValueError(f"{column} 的映射目标未登记")
        if known and known != proposed:
            raise ValueError(f"{column} 已登记为 {known}，不能映射到 {proposed}")
    target = proposed or known
    if target and target in LABELS and registry.get(target):
        raise ValueError(f"标准键 {target} 同时属于基础字段和性状")
    if suffix and target and target not in LABELS:
        unit = registry.get(target).unit
        # 字典已明确登记整个表头时，括号也可能是测定阶段。对明确单位仍检查冲突。
        if not registry.resolve(label) or normalize(suffix[2]) in {"mm", "cm", "cm2", "mm2", "g", "kg", "%", "天", "头"}:
            if not unit or normalize(unit) != normalize(suffix[2]):
                if proposed is not None:
                    raise ValueError(f"{column} 单位与字典不符或待确认，请核实后再导入")
                return None
    return target


def rows(table: PigTable):
    """依次产生三元组（工作表名或 None、从 1 开始的行号、单元格列表）。

    包含表头和空行，交给调用方决定哪些行有效。保留 Excel 原生日期与数值类型，
    便于后续识别数字型个体号。迭代结束或生成器关闭时释放文件资源。
    读取失败时报告格式、依赖或工作表错误，供上层隔离该表。
    """
    path = table.path
    suffix = path.suffix.lower()
    if suffix == ".csv" and table.sheet is None:
        # utf-8-sig 可去掉 Windows 导出表头前的 BOM，newline="" 让 csv 处理引号内换行。
        with path.open(encoding="utf-8-sig", newline="") as stream:
            reader = csv.reader(stream, strict=True)
            for row in reader:
                yield None, reader.line_num, row
    elif suffix in {".xls", ".xlsx"}:
        # 延迟导入 Excel 依赖，单独处理 CSV 的环境可只用标准库。
        try:
            from python_calamine import CalamineError, CalamineWorkbook
        except ImportError as exc:
            raise ValueError("读取 Excel 需要安装 python-calamine") from exc
        try:
            with CalamineWorkbook.from_path(path) as book:
                # 多表文件可能同时含原始数据和汇总，不能默认第一张就是所需来源。
                if not table.sheet and len(book.sheet_names) != 1:
                    raise ValueError(f"请指定工作表，可选 {book.sheet_names}")
                sheet_name = table.sheet or book.sheet_names[0]
                sheet = book.get_sheet_by_name(sheet_name)
                if sheet.start is not None:
                    for number, cells in enumerate(sheet.iter_rows(), 1):
                        yield sheet_name, number, cells
        except CalamineError as exc:
            raise ValueError(f"无法读取工作表 {table.sheet}") from exc
    else:
        raise ValueError("仅支持 CSV、XLSX、XLS，CSV 不能指定工作表")


def text(value: object) -> str:
    """把普通单元格转成去除首尾空白的文本，None 变为空串，数值 0 保留为 '0'。

    Excel 常把整数读成浮点数，去掉多余的 .0 可统一胎次等字段的表示。
    个体号有独立的文本类型检查，已经丢失的前导零无法通过此函数恢复。
    """
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return "" if value is None else str(value).strip()


def parse_date(value: object) -> date | None:
    """将 Excel 日期时间或 ISO 日期转换为日历日期，忽略时分秒。

    空单元格返回 None。非空且无法按 ISO 格式解析的日期抛出 ValueError，
    以便上层分别处理无效的出生日期、测定日期和事件日期。
    """
    if isinstance(value, datetime):
        return value.date()
    return date.fromisoformat(text(value)) if text(value) else None


def bind_columns(table: PigTable, columns: list[str], registry: TraitRegistry,
                 issues: list[str]) -> tuple[dict[str, str], dict[str, TraitColumn]]:
    """从表头生成两张映射表，分别用于读取基础字段和数值性状。

    columns 是源表头，registry 提供性状定义。返回值的键均为规范字段名或代码。
    无法确定身份或记录粒度时抛出 ValueError，单列缺项等可隔离问题追加到 issues，
    其余列继续处理。该函数只做列级判断，单元格合法性由逐行解析负责。
    """
    if not columns or "" in columns or len(set(columns)) != len(columns):
        raise ValueError("缺少表头、列名为空或重复")
    if table.info.keys() - INFO.keys():
        raise ValueError("未知个体字段")
    if bool(table.event_kind) != bool(table.event_fields):
        raise ValueError("事件类型与事件字段须同时提供")
    # 复制显式映射，避免删除缺失列时意外修改调用方复用的配置。
    fields = dict(table.info)
    if not isinstance(table.column_map, Mapping) or not isinstance(table.ignore_columns, (tuple, list)):
        raise ValueError("column_map 必须为对象，ignore_columns 必须为数组")
    if not all(isinstance(c, str) for c in table.ignore_columns):
        raise ValueError("ignore_columns 只能包含原始列名")
    ignored = set(table.ignore_columns)
    if (set(table.column_map) | ignored) - set(columns):
        raise ValueError("确认过的映射或忽略列已不在当前表头，请重新核对")
    if ignored & set(table.column_map) or len(ignored) != len(table.ignore_columns):
        raise ValueError("同一列不能重复忽略或既映射又忽略")
    for key, column in (("animal_id", table.id_column), ("measured_on", table.date_column),
                        ("record_id", table.record_column), ("parity", table.parity_column),
                        ("stage", table.stage_column)):
        if column is not None:
            fields[key] = column
    # 一列若同时承担身份、事件或性状等角色，可能把编号当成测量值。
    reserved = [*fields.values(), *table.event_fields.values()]
    if (set(reserved) | {s.column for s in table.traits.values()}) & (ignored | set(table.column_map)):
        raise ValueError("显式配置、column_map 和 ignore_columns 不能重复使用同一列")
    if len(set(reserved)) < len(reserved):
        raise ValueError("个体或事件字段重复使用同一列")
    for key, column in list(fields.items()):
        if column not in columns:
            # 可选个体属性可以缺失。指定的记录号、日期等失踪则可能导致多条测定错误合并。
            if key not in INFO:
                raise ValueError(f"缺少标识或记录列 {column}")
            issues.append(f"缺少个体列 {column}")
            del fields[key]
    if set(table.event_fields.values()) - set(columns):
        raise ValueError("缺少指定的事件列")

    traits = {}
    # 先统计所有源列的使用次数，遇到一列绑定两个性状时两者都跳过，避免先到先得。
    counts = Counter(spec.column for spec in table.traits.values())
    for code, spec in table.traits.items():
        definition = registry.get(code)
        recognized = registry.resolve(spec.column)
        if not definition or spec.column not in columns:
            issues.append(f"未知性状或缺列 {code} {spec.column}")
        elif counts[spec.column] > 1 or spec.column in reserved:
            issues.append(f"{code} 源列 {spec.column} 有多个用途")
        # 已登记的别名不能通过手写映射改变含义，例如眼肌面积 LMA 不能当作眼肌厚 LMT。
        elif recognized and recognized != code:
            issues.append(f"{spec.column} 已登记为 {recognized}，不能映射到 {code}")
        elif not spec.unit.strip() or not spec.protocol.strip():
            issues.append(f"{code} 单位或测定口径缺失")
        elif (definition.unit and definition.unit != spec.unit) or (
            definition.protocol and definition.protocol != spec.protocol
        ):
            issues.append(f"{code} 单位或口径与字典不一致")
        else:
            traits[code] = spec

    # 未指定 auto 时仅导入显式选择的列，避免意外导入额外的表格列。
    auto = table.auto if table.auto is not None else table.id_column is None
    if auto or table.column_map:
        candidates = defaultdict(list)
        for column in columns:
            # 显式指定过的列即使校验未通过，也不能再经自动匹配绕过前面的检查。
            if column in reserved or column in counts or column in ignored:
                continue
            if column in table.column_map:
                if not isinstance(table.column_map[column], str):
                    raise ValueError("column_map 中的目标必须是标准键字符串")
                key = header_target(column, registry, table.column_map[column])
                if key in fields or key in table.traits:
                    raise ValueError(f"{key} 已有显式配置，不能重复映射")
            elif auto:
                key = header_target(column, registry)
            else:
                continue
            if key:
                candidates[key].append(column)
            else:
                issues.append(f"未映射列 {column}")
        for key, matches in candidates.items():
            # 两列都能表示同一性状时只隔离该性状。基础字段歧义则影响整行的归属。
            if len(matches) != 1:
                if any(c in table.column_map for c in matches):
                    raise ValueError(f"{key} 匹配多列 {matches}，请用 ignore_columns 明确排除多余列")
                if key not in LABELS:
                    issues.append(f"{key} 匹配多列 {matches}，请明确选择性状列")
                    continue
                raise ValueError(f"{key} 匹配多列 {matches}，请显式指定")
            column = matches[0]
            if key in fields or key in table.traits:
                issues.append(f"已有显式映射，跳过 {column}")
            elif key in LABELS:
                fields[key] = column
            else:
                definition = registry.get(key)
                # 自动匹配仅说明列名对应哪项性状，单位和口径必须来自已确认的定义。
                traits[key] = TraitColumn(column, definition.unit, definition.protocol)
                if not definition.unit.strip() or not definition.protocol.strip():
                    issues.append(f"{key} 的单位或测定口径待确认，保留原始观测")
    if "animal_id" not in fields:
        raise ValueError("缺少个体号列，请用 map-columns 核对表头或提供 id_column")
    # 允许纯 ID 名册。有其他列但一项业务字段也未识别时，阻止创建看似成功的空档案。
    if auto and len(fields) == 1 and not traits and not table.event_fields and len(columns) > 1 + len(ignored):
        raise ValueError("仅识别到个体号，请用 map-columns 核对字段，或明确指定 ignore_columns")
    return fields, traits


def observation(row: dict, fields: dict, spec: TraitColumn, definition: TraitDefinition,
                source: Source, issues: list[str]) -> Observation:
    """从一行中读取一条测定，返回带来源、原值和校验状态的 Observation。

    row 按原始列名取值，fields 定位共享记录信息，spec 定位性状列并给出量纲，
    definition 限定数值类型和范围。日期或数值无效时保留原值并向 issues 报告，
    避免一项测定失败导致其他性状一并丢失。
    """
    raw = row[spec.column]
    # 先建带来源的空观测。即使解析失败，也能按文件、行、列回查原始单元格。
    obs = Observation(
        value=None, unit=spec.unit, protocol=spec.protocol, measured_on=None,
        stage=text(row.get(fields.get("stage"))) or None,
        parity=text(row.get(fields.get("parity"))) or None,
        record_id=text(row.get(fields.get("record_id"))) or None,
        source=source, column=spec.column, raw_value="" if raw is None else str(raw),
        status="missing",
    )
    try:
        obs["measured_on"] = parse_date(row.get(fields.get("measured_on")))
        # 用文本判空以保留 0。只有数值和来源口径都已确认的观测才进入默认分析。
        if text(raw):
            number = float(text(raw))
            if not definition.accepts(number):
                raise ValueError
            obs["value"] = number
            obs["status"] = "valid" if spec.unit.strip() and spec.protocol.strip() else "pending"
    except ValueError:
        obs["status"] = "invalid"
        issues.append(f"{source} {spec.column} 日期或性状值无效")
    return obs
