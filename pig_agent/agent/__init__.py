"""本地种猪分析 Agent。按需加载控制器，进程入口不预先加载模型及远端 SDK。"""

__all__ = ["UserAgent", "LocalAgent", "Conversation", "KnowledgeBase"]


def __getattr__(name):
    """延迟导入控制器，避免以模块方式启动监督器时重复执行其顶层代码。"""
    if name == "UserAgent":
        from .accounts import UserAgent

        return UserAgent
    if name == "LocalAgent":
        from .controller import LocalAgent

        return LocalAgent
    if name == "Conversation":
        from pig_agent.agent.dialogue.react import Conversation

        return Conversation
    if name == "KnowledgeBase":
        from pig_agent.agent.dialogue.rag import KnowledgeBase

        return KnowledgeBase
    raise AttributeError(name)
