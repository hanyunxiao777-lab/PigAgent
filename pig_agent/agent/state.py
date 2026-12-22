"""工作空间与任务状态管理。业务库只保存计划、状态和结果引用，大文件留在独立目录。"""

import json
import os
import warnings
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from time import time
from uuid import uuid4

from filelock import FileLock, Timeout

from ..config import concurrency_limit, load_config
from ..paths import DEFAULT_CONFIG, DEFAULT_WORKSPACE, Workspace
from ..clients.database import DuplicateRecord, MySQLStore, PersistenceDisabled, connection_options

TERMINAL = {"SUCCEEDED", "PARTIAL", "BLOCKED", "FAILED", "CANCELLED"}


def encode(value):
    """严格序列化本地消息，拒绝 NaN 等无法稳定复核的值。"""
    return json.dumps(value, ensure_ascii=False, allow_nan=False)


def token():
    """为方案和单步尝试生成内部标识，数据集和运行使用单独的递增编号。"""
    return uuid4().hex


def next_id(con, prefix):
    """在调用者的业务库写事务中分配编号。删除文件或进程并发不会使已提交的编号回退。"""
    if not con.execute("SELECT value FROM counters WHERE prefix=?", (prefix,)).fetchone():
        con.execute("INSERT INTO counters VALUES (?,0)", (prefix,))
    con.execute("UPDATE counters SET value=value+1 WHERE prefix=?", (prefix,))
    number = con.execute("SELECT value FROM counters WHERE prefix=?", (prefix,)).fetchone()[0]
    return f"{prefix}_{number:06d}"


def write_json(path, body):
    """先在相同目录写完临时文件再原子替换，避免读者看到截断的元数据。"""
    tmp = path.with_name(token() + ".tmp")
    try:
        tmp.write_text(encode(body), encoding="utf8")
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def log_event(root, event, **fields):
    """按行追加 UTF-8 JSON 事件。只记录调用方挑选的编号、状态与计数，禁止提交原始输入。"""
    try:
        folder = Path(root) / "logs"
        folder.mkdir(parents=True, exist_ok=True)
        # 多个监督进程和直接导入进程共享一份日志。记录失败不能让已提交的任务被重复执行。
        with FileLock(str(folder / ".writer.lock"), timeout=5):
            record = dict(time=datetime.now(timezone.utc).isoformat(), event=event, **fields)
            with (folder / "agent.log").open("a", encoding="utf8") as stream:
                stream.write(encode(record) + "\n")
    except (OSError, Timeout) as exc:
        warnings.warn(f"日志写入失败（{type(exc).__name__}）", RuntimeWarning)


class PlanNotFound(ValueError):
    """当前账号下没有此修订。读库故障不能转换为未提交。"""


class RunNotFound(ValueError):
    """账户库中缺少运行。调度器可移除失效的队列引用，连接故障须保留引用。"""


class Store:
    """每个目录对应一个可信本地用户，以短写事务串行化确认、取消和发布。"""

    def __init__(self, root=DEFAULT_WORKSPACE, *, config_path=None, user_key=None):
        """初始化独立的计划和运行记录表。每个计划修订只允许有一次确认。"""
        # 后台进程继承配置路径和工作空间，凭据不进入命令行、方案或日志。
        self.workspace = Path(root).expanduser().resolve()
        source = config_path or os.getenv("PIGAGENT_WORKER_CONFIG") or os.getenv("PIGAGENT_CONFIG")
        self.config_path = Path(source or DEFAULT_CONFIG).expanduser().resolve()
        self.config = load_config(self.config_path)
        # 在创建任务前检查配置，避免已确认的任务因子进程读到无效名额而无法启动。
        self.worker_slots = concurrency_limit(self.config, "worker_slots")
        self.user_slots = concurrency_limit(self.config, "max_active_steps_per_user")
        concurrency_limit(self.config, "gpu_slots")
        options = connection_options(self.config, "mysql")
        self.user_key = user_key or os.environ.get("PIGAGENT_WORKER_USER")
        self.paths = Workspace(self.workspace, self.user_key)
        if options is None:
            raise PersistenceDisabled("MySQL 未启用，账号、档案、会话和运行持久化已关闭。可独立使用 map-columns、kb-build 和 search。")
        self.root = self.paths.root
        # 保持账号和命令行的表命名空间独立，文件位置由 Workspace 统一解析。
        self.mysql = MySQLStore(self.root if self.user_key else self.workspace, options, self.user_key)
        expected = os.environ.get("PIGAGENT_WORKER_ROOT")
        if expected and self.root != Path(expected):
            raise RuntimeError("业务库配置已改变，请停止运行后再切换数据库")
        self.paths.bind(self.mysql.target)
        self.mysql.initialize()
        self._resources = None

    @property
    def resources(self):
        """All hosts in the same logical deployment share a base database namespace."""
        if self._resources is None:
            from pig_agent.config import setting
            from pig_agent.agent.harness.resources import ResourceLedger
            deployment = setting(self.config,"harness","resource_namespace","default")
            shared = MySQLStore("pigagent-resource:"+deployment,self.mysql.options if not self.user_key
                                else connection_options(self.config,"mysql"))
            shared.initialize()
            self._resources = ResourceLedger(shared,self.user_key or "cli",self.config)
        return self._resources

    def reader(self):
        """使用当前工作空间绑定的 MySQL 业务库读取记录。"""
        return self.mysql.connect()

    def write(self):
        """由 MySQL 适配器先锁定保护行，再执行当前账号的写事务。"""
        return self.mysql.connect(write=True)

    def read(self, key, *, plan=False, con=None):
        """按精确 ID 读取快照。查询只使用内部表名，标识符通过参数绑定。"""
        if con is None:
            with self.reader() as reader:
                return self.read(key, plan=plan, con=reader)
        table = "plans" if plan else "runs"
        row = con.execute(f"SELECT body FROM {table} WHERE id=?", (key,)).fetchone()
        if not row:
            if plan:
                raise PlanNotFound(f"工作空间内找不到方案 {key}")
            raise RunNotFound(f"工作空间内找不到运行 {key}")
        return json.loads(row[0])

    def save_plan(self, body, previous=None):
        """以只追加方式保存草案。并发编辑要求调用者基于最新修订。"""
        family = previous["family"] if previous else body["plan_id"]
        rev = previous["revision"] + 1 if previous else 1
        body.update(family=family, revision=rev)
        with self.write() as con:
            if (
                previous
                and con.execute(
                    "SELECT run_id FROM plans WHERE id=?", (previous["plan_id"],)
                ).fetchone()[0]
            ):
                raise ValueError("该修订已经启动，请改用续跑")
            try:
                con.execute(
                    "INSERT INTO plans(id,family,revision,body) VALUES(?,?,?,?)",
                    (body["plan_id"], family, rev, encode(body)),
                )
            except DuplicateRecord as exc:
                raise ValueError("方案已产生新修订，请从最新版本修改") from exc
        log_event(self.root, "plan.saved", plan_id=body["plan_id"], revision=rev,
                  dataset_id=body["dataset_id"], version_id=body["version_id"])

    def confirmed(self, plan_id):
        """重复确认即使原始文件随后变动，也直接返回第一次确认的运行号。"""
        with self.reader() as con:
            row = con.execute("SELECT run_id FROM plans WHERE id=?", (plan_id,)).fetchone()
            return row[0] if row else None

    def latest(self, family):
        """查找最新修订，避免仍把已经由其他窗口修改的方案展示为可确认。"""
        with self.reader() as con:
            return con.execute(
                "SELECT id FROM plans WHERE family=? ORDER BY revision DESC LIMIT 1", (family,)
            ).fetchone()[0]

    def create_run(self, plan, steps):
        """在同一账号写事务中去重、检查等待上限并冻结运行。任何 Redis 补投都复用同一编号。"""
        from pig_agent.agent.runtime.queue import QueueFull, scheduler_number
        from pig_agent.agent.runtime.run_control import advance
        from pig_agent.agent.harness.governance import limits

        limit = scheduler_number(self.config, "max_queued_runs_per_user", 5)
        key = plan["plan_id"]
        current = limits(self.config)
        frozen = plan.get("limits") or current
        quota = {key:min(value,current[key]) for key,value in frozen.items()}
        with self.write() as con:
            run_id, latest = con.execute(
                "SELECT run_id, (SELECT MAX(revision) FROM plans WHERE family=?) FROM plans WHERE id=?",
                (plan["family"], key),
            ).fetchone()
            if run_id:
                return run_id, False
            if latest != plan["revision"]:
                raise ValueError("不能确认过期方案，请使用最新修订")
            if "policy" in plan["request"]:
                from .planning.policies import resolve
                if resolve(con, plan["request"]) != plan.get("business_policy"):
                    raise ValueError("策略快照发生变化，请重新预检")
            run_id = next_id(con, "RUN")
            run = dict(
                run_id=run_id,
                protocol_version=plan.get("protocol_version"),
                dataset_id=plan["dataset_id"],
                version_id=plan["version_id"],
                plan_id=key,
                revision=latest,
                parent_run_id=plan["parent_run_id"],
                max_workers=min(plan["max_workers"],quota["parallel"]),
                limits=quota,
                incomplete=plan["inspection"]["incomplete"],
                plan_hash=plan["plan_hash"],
                business_policy=plan.get("business_policy"),
                dataset_snapshot_id=plan["dataset_snapshot_id"],
                status="RUNNING",
                version=1,
                confirmed_at=time(),
                mode=plan["request"].get("mode", "recommended"),
                confirmation="authorized" if plan.get("authorization") else "explicit",
                quality=plan["inspection"].get("quality"),
                steps=steps,
                preview=plan["request"].get("preview", False),
            )
            # 预先解决依赖，全部可复用或阻塞的方案不占用队列名额。
            advance(run)
            if run["status"] not in TERMINAL:
                waiting = con.execute("SELECT COUNT(*) FROM dispatches WHERE waiting=1").fetchone()[0]
                if waiting >= limit:
                    raise QueueFull("等待首次执行的任务已达上限，请稍后重试。")
                run.update(status="QUEUED", queued_at=time())
                con.execute("INSERT INTO dispatches VALUES (?,1)", (run_id,))
            con.execute("INSERT INTO runs VALUES (?,?,?)", (run_id, key, encode(run)))
            con.execute("UPDATE plans SET run_id=? WHERE id=?", (run_id, key))
            self._event(con, run, "run.created")
        self.publish_run(run, "run.created")
        return run_id, True

    @staticmethod
    def _event(con, run, event_type):
        from pig_agent.platform_core.protocol import RunEvent
        event = RunEvent(event_id=f"{run['run_id']}.{run['version']}", run_id=run["run_id"],
            sequence=run["version"], type=event_type, status=run["status"], occurred_at=time(),
            steps={k:step["status"] for k,step in run["steps"].items()})
        con.execute("INSERT INTO run_events VALUES (?,?,?)",
                    (event.run_id,event.sequence,event.model_dump_json()))
        from pig_agent.agent.runtime.outbox import enqueue
        enqueue(con,event)

    def events(self, run_id, after=0, limit=100):
        with self.reader() as con:
            self.read(run_id, con=con)
            rows = con.execute("SELECT body FROM run_events WHERE run_id=? AND sequence>? "
                               "ORDER BY sequence LIMIT ?",(run_id,after,limit)).fetchall()
        return [json.loads(row[0]) for row in rows]

    def publish_run(self, run, event):
        """输出可浏览的运行清单与状态日志。以业务库为准，禁止慢写入覆盖较新的清单。"""
        rid = run["run_id"]
        folder = self.root / "runs" / rid
        try:
            folder.mkdir(parents=True, exist_ok=True)
            with FileLock(str(folder / ".writer.lock"), timeout=5):
                if self.read(rid)["version"] == run["version"]:
                    write_json(folder / "run.json", run)
        except (OSError, Timeout) as exc:
            warnings.warn(f"运行清单写入失败（{type(exc).__name__}）", RuntimeWarning)
        # 只记工具名和状态。步骤键可能是用户输入的命名，原始报错也可能含文件路径。
        log_event(self.root, event, run_id=rid, plan_id=run["plan_id"],
                  dataset_id=run.get("dataset_id"), version_id=run.get("version_id"),
                  status=run["status"], revision=run["version"],
                  steps=[[s["tool_id"], s["status"]] for s in run["steps"].values()])

    @contextmanager
    def change(self, run_id):
        """在同一个写事务内核对最新状态并更新。无变更时不增加版本号。"""
        with self.write() as con:
            run = self.read(run_id, con=con)
            before = encode(run)
            prior_status = (run["status"], {key:s["status"] for key,s in run["steps"].items()})
            yield run
            changed = encode(run) != before
            if changed:
                # 与运行状态同步归还等待名额，终态清除补投引用。Redis 的迟到消息无法重新执行。
                if run["status"] in TERMINAL:
                    con.execute("DELETE FROM dispatches WHERE id=?", (run_id,))
                elif run["status"] != "QUEUED":
                    con.execute("UPDATE dispatches SET waiting=0 WHERE id=?", (run_id,))
                run["version"] += 1
                con.execute("UPDATE runs SET body=? WHERE id=?", (encode(run), run_id))
                if prior_status != (run["status"], {key:s["status"] for key,s in run["steps"].items()}):
                    self._event(con, run, "run.updated")
        if changed:
            self.publish_run(run, "run.updated")
