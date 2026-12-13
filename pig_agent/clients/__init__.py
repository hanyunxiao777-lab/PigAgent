"""公开 LLM 对话客户端。业务持久化使用 MySQL，任务队列使用 Redis。"""

from importlib import import_module

__all__ = ["LLMClient"]


def __getattr__(name):
    """仅在首次发起对话时加载模型 SDK，离线计算无需初始化网络客户端。"""
    if name not in __all__:
        raise AttributeError(name)
    return getattr(import_module(".llm", __name__), name)
