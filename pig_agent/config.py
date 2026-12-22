"""读取项目 INI 文件，按统一规则解析环境变量与配置项。"""

import os
from configparser import ConfigParser
from pathlib import Path

from .paths import DEFAULT_CONFIG, LOCAL_CONFIG


def load_config(path: str | Path | None = None) -> ConfigParser:
    """项目配置提供公共参数。显式指定的部署配置与默认个人配置互斥，防止串用凭据。"""
    config = ConfigParser(interpolation=None)
    source = Path(path or os.getenv("PIGAGENT_CONFIG") or DEFAULT_CONFIG).expanduser().resolve()
    files = [DEFAULT_CONFIG]
    if source != DEFAULT_CONFIG:
        files.append(source)
    elif not os.getenv("PIGAGENT_CONFIG"):
        # 兼容旧版根目录配置，个人配置优先。
        for candidate in (DEFAULT_CONFIG.with_name("config.ini"), LOCAL_CONFIG):
            if candidate.is_file() and candidate not in files:
                files.append(candidate)
    for file in files:
        # 关闭插值以保留连接密码中的百分号，并兼容带 BOM 的 UTF-8 文件。
        with file.open(encoding="utf-8-sig") as stream:
            config.read_file(stream)
    return config


def setting(
    config: ConfigParser,
    section: str,
    key: str,
    default: str | None = None,
) -> str:
    """按环境变量、INI 配置、默认值的顺序取得指定配置项。

    环境变量命名为 PIGAGENT_<SECTION>_<KEY>。default 为 None 时该项必填，
    缺失或仅含空白会抛出 ValueError。返回字符串，由调用方按用途转换类型。
    例如读取 [agent] max_turns 时会先查 PIGAGENT_AGENT_MAX_TURNS，由会话再转为整数。
    """
    env_name = f"PIGAGENT_{section.upper()}_{key.upper()}"
    value = os.getenv(env_name)
    # 仅在变量未设置时读取 INI，显式空字符串可覆盖可选项。
    if value is None:
        value = config.get(section, key, fallback=default)
    # 错误信息只描述配置项的位置，便于定位且保护凭据内容。
    if value is None or (default is None and not value.strip()):
        raise ValueError(f"Missing setting [{section}] {key} ({env_name})")
    return value


def concurrency_limit(config: ConfigParser, option: str) -> int:
    """校验调度器和子进程共享的并发上限。"""
    defaults = {"worker_slots": 4, "gpu_slots": 1, "max_active_steps_per_user": 2}
    fallback = str(defaults[option])
    value = setting(config, "scheduler", option, fallback).strip()
    if not value.isdecimal() or not 1 <= int(value) <= 16:
        raise ValueError(f"[scheduler] {option} 应为 1 至 16 的整数")
    return int(value)


def retrieval_enabled(config: ConfigParser) -> bool:
    """读取 RAG 总开关，环境变量 PIGAGENT_RETRIEVAL_ENABLED 优先。"""
    # 复用 INI 的布尔值规则，避免直接对非空字符串 "false" 求值得到 True。
    value = setting(config, "retrieval", "enabled", "true").strip().lower()
    if value not in ConfigParser.BOOLEAN_STATES:
        raise ValueError("[retrieval] enabled 请填写 true 或 false，也请检查 PIGAGENT_RETRIEVAL_ENABLED")
    return ConfigParser.BOOLEAN_STATES[value]
