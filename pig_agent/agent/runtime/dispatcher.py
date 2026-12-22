"""常驻调度器。Redis 决定轮转顺序，MySQL 记录尝试与取消，子进程只写本次临时结果。"""

import json
import logging
import re
from pathlib import Path
from time import monotonic, sleep, time

from filelock import FileLock, Timeout

from pig_agent.config import load_config
from pig_agent.paths import Workspace, directory
from .queue import RedisQueue, SchedulingUnavailable, scheduler_number
from .run_control import advance, finish_cancel
from pig_agent.agent.orchestration.professional import select_ready
from pig_agent.domains.breeding.tool_catalog import CALCULATIONS
from pig_agent.domains.breeding.adaptation import bind_inputs
from pig_agent.agent.state import RunNotFound, Store, TERMINAL, token
from .supervisor import claim_worker, launch, stop_children
from pig_agent.agent.harness.governance import expired, block, resident_mb

logger = logging.getLogger(__name__)


class Dispatcher:
    """每个工作区只运行一个派发进程，网站和命令行均只能提交 Redis 队列成员。"""

    def __init__(self, workspace, config_path):
        """校验调度参数，统一使用管理命令的可信配置，队列消息不能覆盖路径或凭据。"""
        self.path = Path(config_path).resolve()
        config = load_config(self.path)
        self.queue = RedisQueue(workspace, config)
        self.interval = scheduler_number(config, "dispatch_interval_seconds", 1)
        self.heartbeat = scheduler_number(config, "heartbeat_seconds", 10)
        self.lease = scheduler_number(config, "lease_seconds", 45)
        self.scan = scheduler_number(config, "recovery_scan_seconds", 15)
        self.retries = scheduler_number(config, "max_retries", 2, minimum=0)
        if self.lease <= self.heartbeat + self.interval:
            raise ValueError("租约必须长于心跳间隔与派发间隔之和")
        self.active = {}
        self.stores = {}
        self.next_scan = 0

    def store_for(self, account):
        """仅打开业务入口已初始化的本地工作区，拒绝目录重定向和未经验证的账号。"""
        if account not in self.stores:
            self.queue.runs_key(account)
            root = self.queue.workspace
            key = None if account == "cli" else account
            if not Workspace(root, key).matches(self.queue.target):
                raise ValueError("找不到对应的业务工作区")
            self.stores[account] = Store(root, config_path=self.path, user_key=key)
        return self.stores[account]

    def reconcile(self):
        """启动和巡检时补投未结束运行。此方法只写 Redis，绝不直接执行 MySQL 中的任务。"""
        base = self.queue.workspace
        accounts = ["cli"]
        users = base / "users"
        if users.is_dir() and users.resolve() == users:
            accounts.extend(p.name for p in users.iterdir() if re.fullmatch("[a-f0-9]{32}", p.name))
        for account in accounts:
            try:
                key = None if account == "cli" else account
                if not Workspace(base, key).matches(self.queue.target):
                    continue
                store = self.store_for(account)
                from .outbox import deliver
                deliver(store,self.queue,account)
                with store.reader() as con:
                    records = con.execute("SELECT id FROM dispatches ORDER BY id").fetchall()
            except (RuntimeError, ValueError, OSError):
                logger.warning("某工作区对账失败，将在下一轮巡检重试")
                continue
            for (run_id,) in records:
                self.queue.add(account, run_id)

    def retry(self, step, reason):
        """只重试异常退出或失联的本地计算。工具返回的业务错误、缺件和取消不自动重试。"""
        count = step.get("attempt", 1)
        step.update(issues=[reason], ended_at=time())
        if count <= self.retries:
            delay = 10 if count == 1 else 30
            step.update(status="RETRY_WAIT", next_retry_at=time() + delay)
        else:
            step["status"] = "FAILED"

    def monitor(self):
        """即使 Redis 断线，仍回收已领取的子进程并处理 MySQL 取消请求，暂停新派发。"""
        for identity, (proc, slots, attempt) in list(self.active.items()):
            account, run_id, key = identity
            store = self.stores[account]
            try:
                snapshot = store.read(run_id)
                step = snapshot["steps"][key]
                exceeded = expired(snapshot, step)
                if snapshot.get("limits") and proc.poll() is None:
                    rss = resident_mb(proc)
                    if rss is not None and rss > (step.get("limits") or snapshot["limits"])["memory_mb"]:
                        exceeded = "工作进程内存超过配置上限"
                # 先在事务外停止进程。发布时仍需再核对尝试编号与取消标志。
                if (snapshot["status"] != "RUNNING" or step.get("attempt_id") != attempt
                        or exceeded or step["lease_expires_at"] <= time()):
                    stop_children({key: proc})
                code = proc.poll()
                if code is None and time() < step["heartbeat_at"] + self.heartbeat:
                    continue
                if code is None:
                    try:
                        slots.renew()
                    except (RuntimeError,OSError):
                        stop_children({key:proc})
                        code = proc.poll()
                        exceeded = "部署级资源租约续租失败"
                with store.change(run_id) as run:
                    step = run["steps"][key]
                    if (step.get("attempt_id") != attempt or run["status"] in TERMINAL
                            or step["status"] not in ("RUNNING","CANCELLING")):
                        pass  # 已撤销的执行资格不允许提交任何内容。
                    elif run["status"] == "CANCELLING":
                        if code is not None:
                            step.update(status="CANCELLED", ended_at=time())
                            self.finish_stopping(run)
                    elif exceeded:
                        block(run, key, exceeded)
                    elif step["lease_expires_at"] <= time():
                        if code is not None:
                            self.retry(step, "执行租约已过期")
                    elif code is None:
                        now = time()
                        step.update(heartbeat_at=now, lease_expires_at=now + self.lease)
                    else:
                        path = Path(step["attempt_dir"]) / "finished.json"
                        if code == 0 and path.is_file():
                            try:
                                result = json.loads(path.read_text(encoding="utf8"))
                                from pig_agent.agent.tool_gateway import accept_worker_output
                                step.update(accept_worker_output(result, run, key), ended_at=time())
                            except (OSError, ValueError, TypeError):
                                self.retry(step, "执行结果无法读取")
                        else:
                            self.retry(step, f"计算进程异常退出，退出码 {code}")
                    advance(run)
            except (RuntimeError, OSError, ValueError):
                # 即使结果提交的事务失败，也保留进程句柄；下一轮在同一尝试上继续核验。
                logger.warning("暂时无法核验执行状态，等待下次检查")
                continue
            # 仅在本轮已核验退出时回收。若续租期间刚好结束，下一轮仍需读取 finished.json。
            if code is not None:
                if proc.stdin is not None:
                    proc.stdin.close()
                slots.close()
                self.active.pop(identity)

    @staticmethod
    def finish_stopping(run):
        """所有已领取的步骤都确认退出后，才把运行标为已取消。"""
        if not any(s["status"] in ("RUNNING", "CANCELLING") for s in run["steps"].values()):
            finish_cancel(run)

    def recover(self, account, run):
        """重启后等待旧尝试释放文件锁。不能仅凭 PID 终止进程，也不能发布过期尝试的结果。"""
        for key, step in run["steps"].items():
            if step["status"] == "RETRY_WAIT" and time() >= step["next_retry_at"]:
                step["status"] = "READY"
            if step["status"] not in ("RUNNING", "CANCELLING"):
                continue
            if (account, run["run_id"], key) in self.active:
                continue
            if run["status"] != "CANCELLING" and time() < step["lease_expires_at"]:
                continue
            try:
                with FileLock(str(Path(step["attempt_dir"]) / ".active"), timeout=0):
                    if run["status"] == "CANCELLING":
                        step.update(status="CANCELLED", ended_at=time())
                    else:
                        self.retry(step, "调度服务恢复后发现中断的执行尝试")
            except Timeout:
                # 老进程仍持有当前尝试，等待退出后再考虑重跑。
                continue
        if run["status"] == "CANCELLING":
            self.finish_stopping(run)

    def dispatch_one(self, account, run_id):
        """为一个运行最多领取一个步骤。事务提交后再启动，避免子进程读取尚未提交的状态。"""
        if not re.fullmatch(r"RUN_[0-9]{6,}", run_id):
            self.queue.remove(account, run_id)
            return False
        store = self.store_for(account)
        slots = None
        try:
            with store.change(run_id) as run:
                self.recover(account, run)
                advance(run)
                if run["status"] in ("QUEUED", "RUNNING"):
                    if run["status"] == "QUEUED" and expired(run):
                        run["status"] = "RUNNING"
                        advance(run)
                    current = sum(s["status"] == "RUNNING" for s in run["steps"].values())
                    key = select_ready(run)
                    if key is not None:
                        try:
                            ports = bind_inputs(run["steps"][key], run["steps"], run["dataset_snapshot_id"])
                        except (ValueError, KeyError, TypeError):
                            block(run, key, "上游产物绑定无效，请复核计划")
                            run["status"] = "RUNNING"
                            advance(run)
                            key = None
                    if current < run["max_workers"] and key is not None:
                        slots = claim_worker(store,self.lease+15)
                    if slots is not None:
                        # 转到轮转末尾必须得到 Redis 确认。断线时回滚领取，禁止绕过队列。
                        self.queue.add(account, run_id, rotate=True)
                        attempt = token()
                        directory = store.root / "runs" / run_id / attempt
                        directory.mkdir(parents=True)
                        step = run["steps"][key]
                        step["input_ports"] = ports
                        step["dispatch_agent"] = CALCULATIONS[step["tool_id"]].owner
                        now = time()
                        run["status"] = "RUNNING"
                        step.update(status="RUNNING", started_at=now, attempt_dir=str(directory),
                                    attempt_id=attempt, attempt=step.get("attempt", 0) + 1, issues=[],
                                    heartbeat_at=now, lease_expires_at=now + self.lease)
                        step.pop("next_retry_at", None)
                        step.pop("ended_at", None)
            if run["status"] in TERMINAL:
                self.queue.remove(account, run_id)
            if slots is None:
                return False
            try:
                proc = launch(store, run_id, key, attempt)
            except OSError:
                with store.change(run_id) as failed:
                    if failed["status"] == "RUNNING":
                        self.retry(failed["steps"][key], "计算进程未能启动")
                        advance(failed)
                return False
            self.active[account, run_id, key] = proc, slots, attempt
            slots = None  # 完成、停止或退出时由监控逻辑释放这组名额。
            return True
        except RunNotFound:
            # 例如恢复了较早的 MySQL 备份。单个无效引用不能阻塞同一账号后续
            # 全部运行。其他数据库异常仍然向上传播，保留任务等待重试。
            self.queue.remove(account, run_id)
            return False
        finally:
            if slots is not None:
                slots.close()

    def tick(self):
        """按账号、运行两级轮转。完整一圈没有可执行步骤时停止本轮，避免空转。"""
        self.monitor()
        self.queue.call("ping")
        if monotonic() >= self.next_scan:
            self.reconcile()
            self.next_scan = monotonic() + self.scan
        while True:
            progressed = False
            for account in self.queue.members(self.queue.accounts):
                try:
                    store = self.store_for(account)
                    if len(self.active) >= store.worker_slots:
                        return
                    for rid in self.queue.members(self.queue.runs_key(account)):
                        if self.dispatch_one(account, rid):
                            progressed = True
                            break
                except SchedulingUnavailable:
                    raise
                except (RuntimeError, OSError, ValueError):
                    logger.warning("账号调度暂时失败，继续处理其他账号")
            if not progressed:
                return

    def run(self):
        """常驻入口。防止重复启动，Redis 故障时继续照管已有子进程并等待重新连接。"""
        path = directory(self.queue.workspace / "system") / "dispatcher.lock"
        with FileLock(str(path), timeout=0):
            self.queue.call("ping")
            offline = False
            try:
                while True:
                    started = monotonic()
                    try:
                        self.tick()
                        offline = False
                    except SchedulingUnavailable:
                        if not offline:
                            logger.warning("Redis 不可用，暂停派发，恢复后重新对账")
                        offline = True
                        self.next_scan = 0
                    sleep(max(0, self.interval - (monotonic() - started)))
            finally:
                # 退出时只终止本进程启动的计算，留下的未完成引用由下次启动核验。
                stop_children({key: value[0] for key, value in self.active.items()})
                for _, slots, _ in self.active.values():
                    slots.close()
