"""跨子图共享的对话配额，以及确认后冻结的运行配额。"""
from threading import Lock
from collections import Counter
from pig_agent.platform_core.policy import PolicyLayer, decide
import json
from time import time
from pig_agent.config import setting


def limit(config, key, default, maximum):
    raw = setting(config, "harness", key, str(default)).strip()
    if not raw.isdecimal() or not 1 <= int(raw) <= maximum:
        raise ValueError(f"[harness] {key} 需要 1 到 {maximum} 之间的整数")
    return int(raw)


def limits(config):
    return dict(candidates=limit(config,"max_candidates",5,16),
                attempts=limit(config,"max_compute_attempts",128,4096),
                parallel=limit(config,"max_parallel_steps",4,64),
                seconds=limit(config,"max_run_seconds",14400,604800),
                step_seconds=limit(config,"max_step_seconds",3600,604800),
                memory_mb=limit(config,"max_worker_memory_mb",8192,1048576))


def worker_limits(config, tool, global_limits):
    local = {"step_seconds":limit(config,f"max_step_seconds_{tool}",global_limits["step_seconds"],604800),
             "memory_mb":limit(config,f"max_worker_memory_mb_{tool}",global_limits["memory_mb"],1048576)}
    return decide(tool,[PolicyLayer("run",ceilings=global_limits),
                        PolicyLayer(tool,ceilings=local)]).ceilings


class BudgetExhausted(RuntimeError):
    """A local reservation failed before contacting the provider."""


class Allowance:
    def __init__(self, config):
        self.calls = limit(config,"max_llm_calls",64,512)
        self.tokens = limit(config,"max_turn_tokens",500000,10000000)
        self.output = limit(config,"max_response_tokens",4096,65536)
        self.local_calls = Counter()
        self.tools = Counter()
        self.tool_limit = limit(config, "max_turn_tool_calls", 64, 1024)
        self.per_tool = limit(config, "max_calls_per_tool", 16, 256)
        self.inspections = 0
        self.max_inspections = limit(config, "max_turn_inspections", 16, 128)
        self.stages = {}
        for stage in ("supervisor","knowledge","quality","genomics","modeling","breeding",
                      "react","memory","execution_review","field_review"):
            local = limit(config,f"max_llm_calls_{stage}",self.calls,512)
            self.stages[stage] = decide("model.generate", [
                PolicyLayer("request",ceilings={"calls":self.calls}),
                PolicyLayer(stage,ceilings={"calls":local}),
            ]).ceilings["calls"]
        self.used = self.booked = self.count = 0
        self.denied = []
        self.lock = Lock()

    def take_tool(self, name):
        with self.lock:
            if sum(self.tools.values()) >= self.tool_limit or self.tools[name] >= self.per_tool:
                self.denied.append("tool")
                return False
            self.tools[name] += 1
            return True

    def take_inspection(self, name="inspection"):
        with self.lock:
            if self.inspections >= self.max_inspections:
                self.denied.append("inspection")
                return False
            if sum(self.tools.values()) >= self.tool_limit or self.tools[name] >= self.per_tool:
                self.denied.append("tool")
                return False
            self.tools[name] += 1
            self.inspections += 1
            return True

    def reserve(self, messages, tools, *, stage="react", output_cap=None):
        # 按 UTF-8 字节数预留输入，额外计入消息封装。结算优先使用服务端用量。
        size = len(json.dumps([messages,tools],ensure_ascii=False,default=str).encode()) + 32*(len(messages)+1)
        bucket = "supervisor" if stage == "replan" else stage.split(".",1)[0]
        with self.lock:
            if self.local_calls[bucket] >= self.stages.get(bucket,self.calls):
                self.denied.append(bucket)
                raise BudgetExhausted(f"本轮 {bucket} 模型调用预算不足")
            available = self.tokens-self.used-self.booked-size
            if self.count >= self.calls or available <= 0:
                reason = "调用次数" if self.count >= self.calls else "Token"
                self.denied.append(reason)
                raise BudgetExhausted(f"本轮模型{reason}预算不足")
            self.count += 1
            self.local_calls[bucket] += 1
            output = min(self.output, available, output_cap or self.output)
            self.booked += size + output
            return size, output

    def settle(self, reservation, usage):
        with self.lock:
            self.booked -= sum(reservation)
            self.used += sum(usage.get(k) if usage.get(k) is not None else n for k,n in
                             zip(("input_tokens","output_tokens"),reservation))

    def report(self):
        with self.lock:
            return dict(calls=self.count, max_calls=self.calls, tokens=self.used,
                        reserved=self.booked, max_tokens=self.tokens, denied=list(self.denied),
                        stage_calls=dict(self.local_calls), inspections=self.inspections,
                        tool_calls=dict(self.tools), max_tool_calls=self.tool_limit,
                        max_inspections=self.max_inspections)


def expired(run, step=None):
    policy = run.get("limits")
    if not policy:
        return None
    now = time()
    if now-run["confirmed_at"] >= policy["seconds"]:
        return "已达到运行总时限"
    if step and now-step["started_at"] >= (step.get("limits") or policy)["step_seconds"]:
        return "已达到单步计算时限"
    return None


def block(run, name, reason):
    run["steps"][name].update(status="BLOCKED", issues=[reason], deliverable=False, ended_at=time())
    run.setdefault("budget_events", []).append(dict(step=name,reason=reason))


def police(run):
    if not run.get("limits"):
        return
    reason = expired(run)
    if not reason and sum(s.get("attempt",0) for s in run["steps"].values()) >= run["limits"]["attempts"]:
        reason = "已达到总计算尝试次数"
    if reason:
        for name, step in run["steps"].items():
            if step["status"] in ("PENDING","PAUSED","READY","RETRY_WAIT"):
                block(run,name,reason)


def resident_mb(proc):
    """只采样调度器持有的工作进程。系统权限不足则返回未知。"""
    import os
    from pathlib import Path
    try:
        if os.name == "nt":
            import ctypes as c
            class Memory(c.Structure):
                _fields_ = [("size",c.c_ulong),("faults",c.c_ulong),("peak",c.c_size_t),
                            ("working",c.c_size_t),("other",c.c_size_t*6)]
            info = Memory()
            info.size = c.sizeof(info)
            handle = c.c_void_p(int(proc._handle))
            if c.windll.psapi.GetProcessMemoryInfo(handle,c.byref(info),info.size):
                return info.working / 1048576
        else:
            pages = Path(f"/proc/{proc.pid}/statm").read_text().split()
            return int(pages[1])*os.sysconf("SC_PAGE_SIZE") / 1048576
    except (OSError, AttributeError, ValueError, IndexError):
        return None
