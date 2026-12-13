"""本地种猪档案快照。只保存结构化记录、来源摘要和文件引用。"""

import hashlib
import json
from datetime import date
from pathlib import Path
from typing import TYPE_CHECKING

# 运行时只需普通字典。仅在静态检查时导入类型，避免命令行入口被再次加载。
if TYPE_CHECKING:
    from pig_agent.tools.ingest import ImportResult


# 该版本描述快照外层结构，性状规则的版本单独保存在 data.registry 中。
FORMAT_VERSION = 1


def _encode(value) -> str:
    """生成用于计算摘要的稳定 JSON 文本，日期统一按 ISO 格式表示。

    字典按键排序并去掉排版空白，列表仍保留原始次序。禁止 NaN 和无穷值，
    避免生成其他 JSON 读取器无法按标准还原的内容。
    """
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False,
                      default=date.isoformat, separators=(",", ":"))


def snapshot_id(value: "ImportResult") -> str:
    """计算规范 JSON 的 SHA-256 十六进制摘要，供写入与回读时核对数据。

    摘要可检测内容变化。它与数据存放在同一文件中，不能独立证明文件来源。
    """
    return hashlib.sha256(_encode(value).encode("utf8")).hexdigest()


def save_snapshot(result: "ImportResult", path: Path | str) -> str:
    """将导入结果写入指定的 UTF-8 JSON 文件，返回该批数据的摘要。

    自动建立缺失的父目录。目标已存在时抛出 FileExistsError，避免覆盖旧结果。
    文件包含个体明细和文件组引用，后续读取原始基因型仍需要配套的源文件。
    """
    # 摘要只覆盖 data，避免把保存格式版本或摘要自身纳入计算。
    identifier = snapshot_id(result)
    payload = {"format_version": FORMAT_VERSION, "snapshot_id": identifier, "data": result}
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    # 使用排他创建模式，即便其他进程同时写同一个路径，也不会截断已有文件。
    with path.open("x", encoding="utf8") as stream:
        json.dump(payload, stream, default=date.isoformat, allow_nan=False, ensure_ascii=False, indent=2)
    return identifier


def load_snapshot(path: Path | str) -> "ImportResult":
    """回读本模块保存的快照，返回可继续按日期筛选的导入结果。

    格式版本不支持或数据摘要不一致时抛出 ValueError。校验只覆盖快照内容，
    不重新读取表格或 PED/MAP，也不根据当前字典重新解释历史观测。
    """
    with Path(path).open(encoding="utf8") as stream:
        payload = json.load(stream)
    if payload.get("format_version") != FORMAT_VERSION:
        raise ValueError("不支持的档案快照版本")
    result = payload["data"]
    if snapshot_id(result) != payload.get("snapshot_id"):
        raise ValueError("档案快照摘要不一致")
    # JSON 没有日期类型。仅还原约定为 date 的字段，出生日期等文本字段保持原样。
    for pig in result["pigs"].values():
        for observations in pig["traits"].values():
            for obs in observations:
                if obs["measured_on"] is not None:
                    obs["measured_on"] = date.fromisoformat(obs["measured_on"])
        for event in pig["events"]:
            if event["occurred_on"] is not None:
                event["occurred_on"] = date.fromisoformat(event["occurred_on"])
    return result
