"""通过 OpenAI 兼容的 Chat Completions 接口调用配置的 LLM。"""

import os
from collections.abc import Sequence
from configparser import ConfigParser
from typing import Self

from openai import OpenAI, omit
from openai.types.chat import (
    ChatCompletion,
    ChatCompletionMessageParam,
    ChatCompletionToolParam,
)

from ..config import setting


class LLMClient:
    """按配置调用 LLM，支持结构化回答和工具调用请求。

    实例复用同一个 HTTP 客户端。调用方管理对话历史、校验工具参数并执行工具，
    使用 with 或 close 释放连接资源。
    """

    def __init__(self, config: ConfigParser, *, max_retries: int = 2, section: str = "llm") -> None:
        """从指定配置节读取模型、地址和超时设置，解析凭据并初始化 SDK。

        只有主模型使用 LLM_API_KEY，其他配置节独立读取凭据。凭据缺失或仅含空白时抛出 ValueError，
        避免在发送聊天请求后才发现配置缺失。创建实例本身不会提交消息。
        """
        base_url = setting(config, section, "base_url").strip()
        # 环境变量优先，密钥仅交给 SDK，不写入模型消息或日志。
        primary = os.getenv("LLM_API_KEY", "").strip() if section == "llm" else ""
        api_key = primary or setting(config, section, "key", "").strip()
        if not api_key:
            if section == "llm":
                raise ValueError("请在 config.ini 的 [llm] 填写 key，或设置 LLM_API_KEY 后再使用自然语言对话")
            raise ValueError(f"缺少 [{section}] 的模型凭据")
        self.model = setting(config, section, "model").strip()
        from .model_profile import ModelProfile
        self.profile = ModelProfile.read(config, section, self.model, base_url)
        self.thinking = setting(config, section, "thinking", "").strip()
        if self.thinking not in ("", "enabled", "disabled"):
            raise ValueError("thinking 只能为 enabled、disabled 或空")
        self._client = OpenAI(
            # 会话自行管理共享重试预算，其余客户端保留原有两次 SDK 重试。
            max_retries=max_retries,
            api_key=api_key,
            base_url=base_url,
            timeout=float(setting(config, section, "timeout", "60")),
        )

    def chat(
        self,
        messages: Sequence[ChatCompletionMessageParam],
        *,
        tools: Sequence[ChatCompletionToolParam] = (),
        max_tokens: int | None = None,
        schema: dict | None = None,
    ) -> ChatCompletion:
        """发送对话历史并等待完整响应。

        messages 按对话顺序提供消息，tools 可附上工具定义，max_tokens 可限制生成长度。
        返回 SDK 的完整响应。调用方从 choices 中读取文本或工具请求的 ID 和参数。
        """
        # 只发送标准对话参数，兼容不同服务端的工具调用接口。
        options = self.profile.options(schema)
        if tools and schema:
            raise ValueError("结构化输出不能与业务工具混用")
        return self._client.chat.completions.create(
            model=self.model,
            extra_body={"thinking": {"type": self.thinking}} if self.thinking else None,
            messages=messages,
            # 缺省的可选参数由 SDK 省略，使用服务端默认配置。
            tools=options.pop("tools", tools or omit),
            **options,
            max_tokens=max_tokens if max_tokens is not None else omit,
        )

    def close(self) -> None:
        """关闭底层 HTTP 客户端及连接池。手动管理实例时，在最后一个响应读完后调用。"""
        self._client.close()

    def __enter__(self) -> Self:
        """将当前实例交给 with 块，块内多轮对话共享同一个底层客户端。"""
        return self

    def __exit__(self, *_: object) -> None:
        """退出 with 块时关闭连接。忽略上下文传入的异常信息，保留原异常供调用方处理。"""
        self.close()
