"""每轮独立的 Harness 预算。开关只控制纠错和优化，不改变授权边界。"""
from collections import Counter
from threading import Lock
from configparser import ConfigParser
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import random
from time import sleep, perf_counter

from pig_agent.config import setting


class Policy:
    """从已有配置与环境变量读取有界参数，非法配置在产生副作用前报错。"""

    def __init__(self, config):
        """每个会话冻结一次参数，各能力可以单独关闭以复现实验。"""
        def flag(key):
            """兼容 INI 布尔值，防止 false 被字符串真值误判。"""
            value = setting(config, "harness", key, "true").strip().lower()
            if value not in ConfigParser.BOOLEAN_STATES:
                raise ValueError(f"[harness] {key} 必须为布尔值")
            return ConfigParser.BOOLEAN_STATES[value]

        def number(key, default, maximum):
            """限制重试与延迟，避免配置错误导致循环失控。"""
            value = setting(config, "harness", key, str(default)).strip()
            if not value.isdecimal() or int(value) > maximum:
                raise ValueError(f"[harness] {key} 应在 0 到 {maximum} 之间")
            return int(value)

        self.enabled = flag("enabled")
        self.supervisor = flag("supervisor_enabled")
        self.llm_supervisor = self.supervisor and flag("llm_supervisor_enabled")
        self.professional_dispatch = self.llm_supervisor and self.enabled and flag("professional_dispatch_enabled")
        self.negotiation = self.llm_supervisor and self.enabled and flag("negotiation_enabled")
        self.peer_rounds = number("max_peer_rounds", 2, 2) if self.negotiation else 0
        self.memory = flag("memory_enabled")
        self.task_state = self.memory and flag("task_state_enabled")
        self.focused = self.enabled and flag("focused_planning_enabled")
        self.feedback = self.enabled and flag("feedback_enabled")
        self.correct = self.feedback and flag("self_correction_enabled")
        self.loop_guard = self.enabled and flag("loop_guard_enabled")
        self.replan = self.enabled and flag("replanning_enabled")
        self.reconcile = self.enabled and flag("state_reconciliation_enabled")
        self.attempts = number("max_correction_attempts", 2, 5)
        self.total = number("max_total_corrections", 4, 10)
        self.retries = number("max_retry_attempts", 3, 5) if self.enabled else 0
        self.delay = number("retry_initial_delay", 1, 10)
        self.cap = number("retry_max_delay", 8, 60)
        self.stalls = max(1, number("max_no_progress", 3, 8))
        self.fast_review = self.enabled and flag("fast_review_enabled")
        self.repairs = number("max_turn_repairs", 3, 10) if self.correct else 0
        self.output_repairs = number("max_output_repairs", 2, 4)
        self.completion_repairs = number("max_completion_repairs", 2, 4)
        self.session_replans = number("max_session_replans", 10, 1000)
        self.replans = number("max_replanning_attempts", 2, 5)


def transient(error):
    """只重试明确的暂时性连接、锁和服务异常；拒绝权限、参数和业务规则错误。"""
    from openai import APIConnectionError
    return (isinstance(error, (TimeoutError, ConnectionError, BlockingIOError, APIConnectionError))
            or getattr(error, "status_code", None) in {408, 429, 500, 502, 503, 504, 522, 524}
            or (type(error).__name__ == "OperationalError" and error.args
                and error.args[0] in (1205, 1213, 2006, 2013)))


class Budget:
    """技术重试共享一个轮次上限，模型改参和局部重规划独立计数。"""

    def __init__(self, policy, trace):
        """每次 ask 重新创建，避免把过往失败带到新请求。"""
        self.policy, self.trace = policy, trace
        self.remaining = policy.retries
        self.corrections = Counter()
        self.repairs = Counter()
        self.repair_lock = Lock()
        self.replans = 0
        self.stalled = 0

    def claim_replan(self, prior, *, schedule=False):
        with self.repair_lock:
            p = self.policy
            if (not p.replan or self.replans >= p.replans or prior + self.replans >= p.session_replans):
                return False
            if schedule:
                if sum(self.repairs.values()) >= p.repairs or self.stalled >= p.stalls:
                    return False
                self.repairs["replan"] += 1
            self.replans += 1
            self.trace.record("replan", perf_counter(), source="graph" if schedule else "tool",
                              attempt=self.replans)
            return True

    def wait(self, error, stage):
        """指数退避并加入抖动。服务端要求超过等待上限时放弃本轮重试。"""
        p = self.policy
        if not self.remaining or not transient(error):
            return False
        delay = min(p.cap, p.delay * 2 ** (p.retries - self.remaining) * random.uniform(1, 1.2))
        response = getattr(error, "response", None)
        header = getattr(response, "headers", {}).get("retry-after")
        if header:
            try:
                minimum = (int(header) if header.isdigit() else
                           (parsedate_to_datetime(header) - datetime.now(timezone.utc)).total_seconds())
                delay = max(delay, minimum)
            except (TypeError, ValueError, OverflowError):
                return False
        if delay > p.cap:
            return False
        with self.repair_lock:
            if self.remaining <= 0:
                return False
            self.remaining -= 1
        start = perf_counter()
        sleep(delay)
        self.trace.record("retry", start, stage=stage, error=type(error).__name__, remaining=self.remaining)
        return True

    def retry(self, operation, stage):
        """仅用于可重复读取的调用。草案写入走独立的提交核对。"""
        while True:
            try:
                return operation()
            except Exception as error:
                if not self.wait(error, stage):
                    raise

    def repair(self, kind, stage, code):
        p = self.policy
        maximum = {"output": p.output_repairs, "completion": p.completion_repairs,
                   "decision": 1, "tool": p.total, "replan":p.replans, "review":1}[kind]
        with self.repair_lock:
            if (sum(self.repairs.values()) >= p.repairs or self.repairs[kind] >= maximum
                    or self.stalled >= p.stalls):
                return False
            self.repairs[kind] += 1
            self.trace.record("repair", perf_counter(), level=kind, stage=stage, code=code,
                              attempt=self.repairs[kind])
            return True

    def correction(self, name):
        """按动作及本轮两个维度限制重试，不允许未知工具通过换名规避限制。"""
        p = self.policy
        if (not p.correct or self.corrections[name] >= p.attempts
                or sum(self.corrections.values()) >= p.total or self.stalled >= p.stalls):
            return False
        if not self.repair("tool", "react", name):
            return False
        self.corrections[name] += 1
        self.trace.record("correction", perf_counter(), name=name, attempt=self.corrections[name])
        return True
