"""16 个工具共用的注册表，供 Python 调用和命令行按工具编号顺序查找。"""

from pig_agent.domains.breeding.plugins import CAPABILITIES

from pig_agent.domains.breeding.tool_catalog import CALCULATIONS

TOOL_IDS = tuple(CALCULATIONS)


def get_tool(name: str):
    """按已注册的工具 ID 延迟加载专业函数。"""
    return CAPABILITIES.calculation(name)
