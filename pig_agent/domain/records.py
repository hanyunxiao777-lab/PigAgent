"""定义单猪档案、原始观测、事件及外部样本引用。

TypedDict 描述字典中的键和值，便于 IDE 提示和静态检查。运行时由导入模块
执行数据校验。模型估计和业务判断另行保存，导入的表型可供不同模型复用。
"""

from datetime import date
from typing import Literal, TypedDict

TraitCode = str  # 合法代码由该快照的 TraitRegistry 校验
# 这些字段在单个快照内应各有一个确定值。随时间变化的健康和生产信息进入事件列表。
InfoField = Literal[
    "sex", "breed", "birth_date", "farm", "generation", "batch", "family",
    "litter_id", "sire_id", "dam_id",
]


class Source(TypedDict):
    """定位上传文件中的原始记录，便于从规范个体号追溯到不同来源的编号。"""

    file: str           # 来源文件名，可与导入清单中的摘要一同核对。
    sheet: str | None   # Excel 工作表名，CSV 和 PED 文件没有工作表。
    row: int            # 从 1 开始的行号，CSV 跨行记录使用读取结束时的物理行号。
    raw_id: str         # 身份映射前的个体号或 PED 样本号，例如 0007。


class Observation(TypedDict):
    """某头猪的一次性状测定，性状代码保存在外层 traits 的键中。

    valid 可用于默认分析，pending 已读到数值但单位或口径待确认，missing 为空值，
    invalid 表示日期或数值校验失败，duplicate 表示记录键重复。重复项可保留数值，
    因此调用方应检查状态，不能仅按 value 是否为空来判断可用性。
    """

    value: float | None       # 数值零是有效输入，None 表示没有可解析且合规的值。
    unit: str                 # 来源声明的单位，未确认时可为空。
    protocol: str             # 测定区间、校正方法或其他口径说明。
    measured_on: date | None  # 测定日，用于截止日筛选。
    stage: str | None         # 测定阶段，区分同日不同阶段的观测。
    parity: str | None        # 胎次按文本保留，避免导入时强行改写标记。
    record_id: str | None     # 区分同一阶段、同一日期和胎次下的多次测定。
    source: Source            # 与 column 一起定位原表单元格。
    column: str               # 实际来源列名，可能是字典登记的别名。
    raw_value: str            # 解析器读到的值转为文本，便于核查失败原因。
    status: Literal["valid", "pending", "missing", "invalid", "duplicate"]


class PigEvent(TypedDict):
    """一条健康、配种或生产事件，按个体、事件类型、日期与记录号检查重复。

    details 存放 event_fields 指定的非空字段，值按文本保留。统计次数前应筛选
    valid 事件，同日同类的不同事件需提供可区分的记录号。
    """

    kind: str
    status: Literal["valid", "duplicate"]
    occurred_on: date | None
    record_id: str | None
    details: dict[str, str]
    source: Source


class GenotypeRef(TypedDict):
    """定位基因型文件组中的一份样本。通过 dataset 可回查文件名、摘要及位点数。"""

    dataset: str    # ImportResult.genotype_sets 的键。
    sample_id: str  # 原始 IID，经映射后可能与档案中的规范个体号不同。
    family_id: str  # 原始 FID，来源可能用 IID 占位，不据此推断实际家系。
    row: int        # PED 原文件中的行号，从 1 开始。


class PigRecord(TypedDict):
    """一个快照内以 animal_id 唯一标识的种猪档案。

    info 保存已确认的个体和系谱字段，sources 记录所有合并来源。traits 按代码
    分组保留历次观测。genotype_refs 允许没有样本或关联多份样本，events 按导入
    顺序保留历史事件。缺少某一种数据时，对应容器可为空。
    """

    animal_id: str
    info: dict[InfoField, str]
    sources: list[Source]
    traits: dict[TraitCode, list[Observation]]
    genotype_refs: list[GenotypeRef]
    events: list[PigEvent]


def new_pig(animal_id: str) -> PigRecord:
    """以去除首尾空白的规范号创建空档案。空编号会触发 ValueError。

    每次调用都创建独立的列表和字典，向一头猪追加记录不会改变其他个体的档案。
    """
    if not animal_id.strip():
        raise ValueError("规范个体号不能为空")
    return PigRecord(
        animal_id=animal_id.strip(), info={}, sources=[], traits={}, genotype_refs=[], events=[]
    )


def exclusion_reason(obs: Observation, cutoff: date | None = None) -> str | None:
    """给单次观测分配一个排除原因，返回 None 表示可用。

    先保留导入时的质量判定，再检查时间窗口。这样不同工具既能共用取数条件，
    也能把各类排除条数加总核对，不会把一条无日期的待确认观测重复计入两类。
    """
    if obs["status"] != "valid":
        return obs["status"]
    if cutoff is not None:
        measured = obs["measured_on"]
        if measured is None:
            return "undated"
        if measured > cutoff:
            return "after_cutoff"
    return None


def observations_for(
    pig: PigRecord, code: TraitCode, *, cutoff: date | None = None
) -> list[Observation]:
    """按性状和可选截止日选取有效观测，保持导入顺序。

    未找到性状时返回空列表。指定 cutoff 时包含截止当日，排除日期未知的记录。
    返回的新列表引用原观测，调用方应只读使用。取最新值或均值由分析方案决定。
    """
    return [obs for obs in pig["traits"].get(code, []) if exclusion_reason(obs, cutoff) is None]
