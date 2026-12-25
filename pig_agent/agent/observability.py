"""对话级可观测性。只记录白名单元数据，不持有用户原文、参数值、工具正文或模型推理。"""

import json
import logging
from collections import Counter
from datetime import datetime, timezone
from functools import wraps
from pathlib import Path
from time import perf_counter
from uuid import uuid4

from filelock import FileLock, Timeout

from pig_agent.config import setting


def _milliseconds(start):
    """使用单调时钟测量耗时，避免系统时钟校准使区间变为负值。"""
    return round((perf_counter() - start) * 1000, 2)


def _count(obj, *names):
    """兼容不同服务商的统计字段。缺失值保留为 None，真实零值单独计入。"""
    for name in names:
        value = obj.get(name) if isinstance(obj, dict) else getattr(obj, name, None)
        if type(value) is int and value >= 0:
            return value
    return None


def token_usage(response):
    """缓存命中属于输入用量的子集，不能再次加到消耗总数中。"""
    usage = getattr(response, "usage", None)
    details = usage.get("prompt_tokens_details") if isinstance(usage, dict) else getattr(usage, "prompt_tokens_details", None)
    cached = _count(details, "cached_tokens")
    return dict(input_tokens=_count(usage, "prompt_tokens", "input_tokens"),
                output_tokens=_count(usage, "completion_tokens", "output_tokens"),
                cached_tokens=cached if cached is not None else _count(usage, "prompt_cache_hit_tokens"))


from threading import Lock


class TurnTrace:
    """一个会话回合独享一份追踪。只在发起线程追加事件，检索线程通过 Future 返回耗时。"""

    def __init__(self, owner):
        """绑定账号所属日志目录，按配置决定是否落盘，创建独立追踪编号。"""
        self.start = perf_counter()
        self.path = Path(owner.agent.store.root) / "logs" / "traces.jsonl"
        self.enabled = setting(owner.config, "agent", "trace_enabled", "true").lower().strip() in {"true", "yes", "1", "on"}
        self.spans = []
        from .model_gateway import ModelGateway
        self.resources = getattr(owner.agent.store,"resources",None)
        self.gateway = ModelGateway(owner.config, owner.agent.store.root,self.resources)
        self.allowance = self.gateway.allowance
        self.context = self.gateway.context
        self._span_lock = Lock()
        self.trace_id = uuid4().hex
        self.started_at = datetime.now(timezone.utc).isoformat()
        self.last_model = None

    def record(self, kind, start, **fields):
        """同一条追踪中按序编号，子动作关联到提出它的模型请求。"""
        with self._span_lock:
            self.spans.append(dict(span=len(self.spans) + 1, kind=kind, ms=_milliseconds(start), **fields))
            return len(self.spans)

    def chat(self, client, messages, tools, *, stage="react", schema=None):
        """通过统一网关执行并记录一次逻辑请求。"""
        return self.gateway.call(client, messages, tools, stage=stage, trace=self, schema=schema)

    def finish(self, result, error):
        """生成有覆盖率的回合统计。缺少任一次用量时，总量置空，同时保留原始跨度。"""
        calls = [s for s in self.spans if s["kind"] == "llm"]
        tools = [s for s in self.spans if s["kind"] == "tool"]
        counts = Counter(s["status"] for s in tools)
        usage = {}
        for key in ("input_tokens", "output_tokens", "cached_tokens"):
            known = [s[key] for s in calls if s[key] is not None]
            usage[key] = sum(known) if len(known) == len(calls) else None
            usage[key + "_reported"] = len(known)
        reply = (result or {}).get("reply", {})
        row = dict(schema=1, architecture=reply.get("facts", {}).get("architecture", {}), trace_id=self.trace_id, started_at=self.started_at, budget=self.allowance.report(),
                   ms=_milliseconds(self.start), error=error, kind=reply.get("kind"),
                   source=reply.get("message_source"), retrieval=reply.get("retrieval"),
                   llm_calls=len(calls), tool_calls=len(tools), invalid=counts["INVALID"],
                   denied=counts["DENIED"], repeated=counts["REPEATED"], spans=self.spans, **usage)
        if self.enabled:
            if self.resources:
                try:
                    self.resources.trace(row)
                except (RuntimeError, ValueError, OSError):
                    logging.getLogger(__name__).warning("无法写入部署级追踪")
            # 多个 Web 进程可能同时为同一账号写入。追踪失败不得影响业务结果。
            try:
                self.path.parent.mkdir(exist_ok=True, parents=True)
                with FileLock(str(self.path) + ".lock", timeout=1):
                    with self.path.open("a", encoding="utf8") as stream:
                        stream.write(json.dumps(row, ensure_ascii=False, allow_nan=False) + "\n")
            except (Timeout, OSError, ValueError, TypeError):
                logging.getLogger(__name__).warning("无法写入本轮 Agent 追踪")
        return row


def trace_turn(method):
    """包围完整的 ask 调用，包括控制命令、异常与提前返回。保持原有返回契约。"""
    @wraps(method)
    def wrapped(self, text):
        """即使一次请求失败也保留脱敏事件。对话对象仅保留最近一轮以便本地诊断。"""
        trace = self._trace = TurnTrace(self)
        result = error = None
        try:
            result = method(self, text)
            if isinstance(result,dict) and "reply" in result:
                result["reply"].setdefault("facts",{})["model_budget"] = trace.allowance.report()
            return result
        except Exception as exc:
            error = type(exc).__name__
            raise
        finally:
            self.last_trace = trace.finish(result, error)
    return wrapped
