"""PigAgent 的本地档案工具与服务接入模块。

全部分析工具从 pig_agent.tools 调用，domain 提供个体记录、性状定义与档案快照。
服务客户端由 clients 子包单独提供，本地建档时不需要初始化外部连接。
"""

import sys

# 文件摘要依赖 Python 3.11 引入的 hashlib.file_digest。完整依赖的解释器要求见根目录 README。
# 在任何工具加载第三方依赖前检查解释器，避免旧环境在分析中途才因缺少标准库接口而失败。
if sys.version_info < (3, 11):
    raise RuntimeError(
        f"PigAgent 需要 Python 3.11 或更高版本，当前为 {sys.version.split()[0]}。"
        "请切换到符合版本要求的 Python 环境，再按 README 安装依赖。"
    )
