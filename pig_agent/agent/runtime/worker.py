"""单次工具调用的进程入口。仅接受运行号和内部步骤名，不接受可执行脚本。"""

import os
import sys
from threading import Thread
from pathlib import Path
from time import time
from filelock import FileLock

from .adapters import execute
from pig_agent.agent.state import Store, encode
from pig_agent.tools._common import digest


def work(root, run_id, key, attempt_id):
    """独占本次尝试的存活锁。调度器重启后通过这把锁区分在途计算和孤立记录。"""
    store = Store(root)
    directory = store.root / "runs" / run_id / attempt_id
    with FileLock(str(directory / ".active"), timeout=0):
        execute_attempt(store, run_id, key, attempt_id)


def execute_attempt(store, run_id, key, attempt_id):
    """重新检查领取状态，再装配输入。异常仅影响这个步骤，取消时不写发布记录。"""
    run = store.read(run_id)
    step = run["steps"][key]
    attempt = Path(step["attempt_dir"])
    if run["status"] != "RUNNING" or step["status"] != "RUNNING" or step.get("attempt_id") != attempt_id:
        return
    plan = store.read(run["plan_id"], plan=True)
    from pig_agent.devices import resource_scope
    ledger = getattr(store,"resources",None)
    with resource_scope(ledger):
        run_attempt(plan, run, key, attempt_id, ledger=ledger)


def run_attempt(plan, run, key, attempt_id, *, ledger=None):
    step = run["steps"][key]
    attempt = Path(step["attempt_dir"])
    if step["status"] != "RUNNING" or step["attempt_id"] != attempt_id:
        return
    # 子进程加载依赖、等待数据库或准备输入时可能已错过租期。过期后由调度器
    # 回收本次尝试并安排重试，禁止再开始一次无法发布的长计算。
    if step["lease_expires_at"] <= time():
        return
    started = time()
    from pig_agent.platform_core.lifecycle import Lifecycle
    spans = []
    lifecycle = Lifecycle(emit=lambda event:spans.append({"kind":"lifecycle","event":event}))
    try:
        node = plan["steps"][key]
        from pig_agent.domains.breeding.plugins import CAPABILITIES
        CAPABILITIES.check_binding(node)
        expected_owner = CAPABILITIES.calculations[node["tool_id"]].owner
        if (step.get("dispatch_agent", expected_owner) != expected_owner
                or any(node.get(field) != step.get(field)
                       for field in ("adaptive", "input_policy", "training_gate", "min_success", "decision_rules", "review", "capability"))
                or step.get("agent_priority") != plan.get("agent_order", {}).get(key)):
            raise ValueError("计算任务归属、调度优先级或动态规则与确认计划不符")
        if (run["plan_hash"] != plan["plan_hash"] or
                digest({k:v for k,v in plan.items() if k not in ("family","revision","plan_hash")}) != run["plan_hash"]
                or plan["dataset_snapshot_id"] != run["dataset_snapshot_id"]
                or any(node[field] != step[field] for field in ("tool_id","key","needs"))):
            raise ValueError("领取的计算步骤与已确认计划不符")
        if node.get("min_success"):
            accepted = step.get("accepted_dependencies", [])
            from pig_agent.domains.breeding.adaptation import select_inputs
            usable = select_inputs(step, run["steps"])
            if (len(set(accepted)) < node["min_success"] or len(set(accepted)) != len(accepted)
                    or set(accepted) != set(usable)):
                raise ValueError("模型比较的可用依赖不足或不符")
            node = {**node, "refs": {"evaluations":[k for k in node["refs"]["evaluations"] if k in accepted]}}
        from pig_agent.domains.breeding.adaptation import bind_inputs
        inputs = bind_inputs(step, run["steps"], run["dataset_snapshot_id"])
        if step.get("input_ports", inputs) != inputs:
            raise ValueError("领取后上游产物已变化")
        output = execute(
            node, run["steps"], attempt / "result", run["dataset_snapshot_id"], lifecycle=lifecycle,
            input_ports=inputs,
        )
    except (ValueError, FileNotFoundError, ImportError) as exc:
        output = dict(status="BLOCKED", issues=[str(exc)])
    except Exception as exc:  # noqa: BLE001 - 进程边界隔离第三方求解器异常，保留失败类型。
        output = dict(status="FAILED", issues=[f"{type(exc).__name__}: {exc}"])
    # 只有进程正常退出且监督进程仍持有该尝试，才会把此文件中的索引提交给业务库。
    output["compute_ms"] = round(1000*(time()-started), 3)
    if run.get("protocol_version") == "1.0":
        output["receipt"] = attempt_id
    (attempt / "finished.json").write_text(encode(output), encoding="utf8")
    if ledger:
        try:
            ledger.trace(dict(trace_id=attempt_id,kind="worker",run_id=run["run_id"],started_at=started,
                              ms=output["compute_ms"],status=output["status"],spans=spans))
        except (OSError,ValueError,RuntimeError):
            pass  # Do not invalidate a completed calculation when telemetry is offline.


def watch_dispatcher():
    """在专用线程等待调度器管道关闭，防止失联计算继续占用资源或写入过期产物。"""
    # 调度器从不发送输入。阻塞读不会轮询数据库。父进程意外退出产生 EOF，
    # 操作系统将回收子进程的锁，未提交的尝试由下次巡检按租约核验。
    try:
        os.read(sys.stdin.fileno(), 1)
    except OSError:
        pass
    os._exit(75)


if __name__ == "__main__":
    # 该模块只由 supervisor.launch 创建，普通导入和直接调用工具不启用存活监控。
    Thread(target=watch_dispatcher, daemon=True).start()
    work(*sys.argv[1:])
