"""调度器专用的进程启动、回收与资源名额管理。此模块没有独立派发入口。"""

import os
import subprocess
import sys
from contextlib import ExitStack
from time import monotonic

from pig_agent.paths import PROJECT_ROOT
from pig_agent.devices import try_slot


def launch(store, run_id, key_name, attempt_id):
    """用当前解释器无 shell 地启动固定的包内模块，并限制每个计算进程的内部线程数。"""
    env = os.environ.copy()
    if store.user_key:
        env["PIGAGENT_WORKER_USER"] = store.user_key
    env["PIGAGENT_WORKER_CONFIG"] = str(store.config_path)
    env["PIGAGENT_WORKER_ROOT"] = str(store.root)
    for key in ("OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS", "OMP_NUM_THREADS", "NUMEXPR_NUM_THREADS"):
        env[key] = "1"
    return subprocess.Popen(
        [
            sys.executable,
            "-B",
            "-X",
            "utf8",
            "-m",
            "pig_agent.agent.runtime.worker",
            str(store.workspace),
            run_id,
            key_name,
            attempt_id,
        ],
        cwd=PROJECT_ROOT,
        env=env,
        # 只保留一条空管道作为父进程存活信号。调度器崩溃时系统自动关闭写端，
        # 子进程可以立即发现失联，无需依赖 PID 或等待下一次数据库巡检。
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        start_new_session=os.name != "nt",
    )


def stop_children(active):
    """回收本监督进程启动的专属计算进程，不按进程名结束其他作业。

    首版本地工具均在进程内计算，未发布文件永远不会被当作有效报告。先让已完成的
    子进程退出，再回收仍在执行的进程。此处不会使用已失效或从用户输入得到的 PID。
    """
    for proc in active.values():
        if proc.poll() is None:
            proc.terminate()
    deadline = monotonic() + 3
    for proc in active.values():
        try:
            proc.wait(timeout=max(0, deadline - monotonic()))
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
    active.clear()


class WorkerLease:
    def __init__(self, locks,ledger,reservation,lease):
        self.locks,self.ledger,self.reservation,self.lease = locks,ledger,reservation,lease

    def renew(self):
        if self.ledger:
            self.ledger.renew(self.reservation,self.lease)

    def close(self):
        try:
            if self.ledger:
                self.ledger.settle(self.reservation)
        except (RuntimeError,OSError):
            # The reservation remains active until its lease expires.
            pass
        finally:
            self.locks.close()


def claim_worker(store, lease=60):
    """一次尝试领取账号和全局名额。任一不足即释放已取得的锁，避免持锁等待。"""
    with ExitStack() as held:
        # 网站同一账号的多个运行共用上限。没有网站身份的命令行运行仍受全局名额限制。
        if store.user_key:
            personal = try_slot("worker", account=store.user_key, limit=store.user_slots)
            if personal is None:
                return None
            held.callback(personal.release)
        shared = try_slot("worker", limit=store.worker_slots)
        if shared is None:
            return None
        held.callback(shared.release)
        ledger = getattr(store,"resources",None)
        reservation = None
        if ledger:
            from pig_agent.agent.harness.resources import ResourceUnavailable
            try:
                reservation = ledger.reserve("worker",1,account_limit=store.user_slots,
                                             global_limit=store.worker_slots,lease=lease)
            except ResourceUnavailable:
                return None
        # 将两把锁的释放责任转交给现有的完成、停止和异常清理路径。
        return WorkerLease(held.pop_all(),ledger,reservation,lease)
