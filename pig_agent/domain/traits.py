"""管理性状定义，供不同来源的表格使用同一套代码。

TraitDefinition 描述性状及其校验规则，TraitColumn 描述某份表格里的具体列。
TraitRegistry 负责把表头解析为代码。实际单元格的读取和状态判定在 tables.py 中完成。
"""

import json
import math
import re
import unicodedata
from dataclasses import asdict, dataclass
from pathlib import Path


def normalize(label: str) -> str:
    """生成表头或别名的查找键，保留原始表头供来源追溯。

    例如 “Loin_Eye  Muscle Area” 和 “loin eye muscle area” 得到同一个键。
    此规则只用于字段匹配。个体号、样本号须保留原始大小写和前导零。
    """
    # NFKC 统一全角英数等兼容字符，casefold 使英文大小写不影响匹配。
    value = unicodedata.normalize("NFKC", label).casefold()
    # 先把下划线视作分词符，再折叠首尾及连续空白。保留其他标点以免混淆列义。
    return " ".join(value.replace("_", " ").split())


@dataclass(frozen=True)
class TraitColumn:
    """把一个性状绑定到一列数据，性状代码由 PigTable.traits 的键提供。

    column 须与读取到的表头相符。unit 和 protocol 描述这份数据的量纲和测定条件。
    自动识别时空字符串表示尚待确认，显式映射则要求调用方同时给出两项。
    """

    column: str
    unit: str = ""
    protocol: str = ""


@dataclass(frozen=True)
class TraitDefinition:
    """性状字典中的一条规则，一个实例对应一个跨文件使用的代码。

    code、name、aliases 都参与表头识别。unit 和 protocol 是该字典适用范围内
    已确认的约定。integer 控制是否仅接受整数，minimum 和 maximum 均包含边界，
    None 表示省略该侧限制。冻结定义可防止注册后修改名称造成索引与规则不一致。
    """

    code: str
    name: str
    aliases: tuple[str, ...] = ()
    unit: str = ""
    protocol: str = ""
    integer: bool = False
    minimum: float | None = None
    maximum: float | None = None

    def __post_init__(self):
        """在对象构造时检查字典配置，配置无效即抛出 ValueError。

        JSON 数组会被解析为列表，这里将合法别名转为元组。校验只针对规则自身，
        不同定义之间的代码和别名冲突由 TraitRegistry 统一检查。
        """
        if not isinstance(self.code, str) or not re.fullmatch(r"[A-Z][A-Z0-9_]*", self.code):
            raise ValueError(f"非法性状代码 {self.code}")
        if not isinstance(self.aliases, (list, tuple)) or any(
            not isinstance(v, str) or not normalize(v) for v in (self.name, *self.aliases)
        ):
            raise ValueError(f"{self.code} 名称和别名必须为非空文本")
        object.__setattr__(self, "aliases", tuple(self.aliases))
        if not isinstance(self.unit, str) or not isinstance(self.protocol, str):
            raise ValueError(f"{self.code} 单位和口径须为文本")
        # Python 的 bool 是 int 的子类，直接检查类型可防止把 true 当作数值上限 1。
        if type(self.integer) is not bool or any(
            type(v) not in (float, int) or not math.isfinite(v)
            for v in (self.minimum, self.maximum) if v is not None
        ):
            raise ValueError(f"{self.code} 数值规则无效")
        if self.minimum is not None and self.maximum is not None and self.minimum > self.maximum:
            raise ValueError(f"{self.code} 下限大于上限")

    def accepts(self, value: float) -> bool:
        """检查已转换为 float 的观测值，返回它是否满足数值规则。

        拒绝 NaN 和无穷值。整数性状可接受 12.0 这样的浮点表示。
        此处不判断单位、日期或重复测定，数值通过后仍可能需要人工确认口径。
        """
        return (
            math.isfinite(value)
            and (not self.integer or value.is_integer())
            and (self.minimum is None or value >= self.minimum)
            and (self.maximum is None or value <= self.maximum)
        )


class TraitRegistry:
    """同一次导入使用的版本化性状字典。

    按代码查定义，按规范化后的列名查代码。两份索引在加载时建立一次，
    后续各工作表复用。可用 load 读取项目字典，也可传入一组自定义定义。
    """

    def __init__(self, version: str, traits: list[TraitDefinition]):
        """建立索引，拒绝空版本、空字典、重复代码和跨性状的同名别名。"""
        if not isinstance(version, str) or not version.strip() or not traits:
            raise ValueError("性状字典必须包含版本和定义")
        self.version = version
        self._definitions: dict[str, TraitDefinition] = {}
        self._aliases: dict[str, str] = {}
        for trait in traits:
            if trait.code in self._definitions:
                raise ValueError(f"性状代码重复 {trait.code}")
            self._definitions[trait.code] = trait
            for label in (trait.code, trait.name, *trait.aliases):
                # 同一性状的名称和别名允许规范化后重合。保留首次绑定以发现跨性状冲突。
                other = self._aliases.setdefault(normalize(label), trait.code)
                if other != trait.code:
                    raise ValueError(f"别名冲突 {label} 同时指向 {other} 和 {trait.code}")

    @classmethod
    def load(cls, path: Path | str = Path(__file__).with_name("traits.json")):
        """从一份完整的 JSON 字典创建注册表，默认读取本模块旁的 traits.json。

        支持带 BOM 的 UTF-8 文件。结构错误转换为 ValueError 并保留原始异常，
        文件不存在或没有权限时由调用方处理相应的文件系统异常。
        """
        data = json.loads(Path(path).read_text(encoding="utf-8-sig"))
        try:
            return cls(data["version"], [TraitDefinition(**t) for t in data["traits"]])
        except (KeyError, TypeError) as exc:
            raise ValueError(f"性状字典结构有误 {exc}") from exc

    def resolve(self, label: str) -> str | None:
        """用原始表头查规范性状代码。未命中时返回 None，交给调用方报告未知列。"""
        return self._aliases.get(normalize(label))

    def get(self, code: str) -> TraitDefinition | None:
        """按规范代码精确查找规则。未知代码返回 None，原始列名应先交给 resolve。"""
        return self._definitions.get(code)

    def snapshot(self) -> dict:
        """导出可直接写入 JSON 的版本与定义副本，记录本批次实际采用的规则。

        元组转回数组，索引可由定义重建。后续更新本地字典不会改变已保存的快照。
        """
        return {"version": self.version, "traits": [
            {**asdict(t), "aliases": list(t.aliases)} for t in self._definitions.values()
        ]}
