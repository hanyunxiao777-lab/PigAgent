"""按配置连接可选服务。关闭的服务既不加载驱动，也不检查账号。"""

import hashlib
import re
import warnings
from configparser import ConfigParser
from contextlib import closing, contextmanager

from ..config import setting


class PersistenceDisabled(RuntimeError):
    """没有启用 MySQL 时阻止业务读写，允许独立的字段识别和知识库命令运行。"""


class DuplicateRecord(RuntimeError):
    """统一表示 MySQL 唯一约束冲突，让上层返回明确的方案版本冲突。"""


def connection_options(config, service):
    """读取启用的服务，校验地址、端口和凭据。返回值仅在进程内使用，禁止写入日志。"""
    value = setting(config, service, "enabled", "false").strip().lower()
    if value not in ConfigParser.BOOLEAN_STATES:
        raise ValueError(f"[{service}] enabled 必须为布尔值")
    if not ConfigParser.BOOLEAN_STATES[value]:
        return None
    fields = {k: setting(config, service, k) for k in ("host", "database", "port")}
    # 本机开发实例可能未启用认证。仅允许显式选择的回环地址使用匿名模式，
    # 认证失败时不重试匿名连接，MySQL 仍强制使用账户和密码。
    anonymous = setting(config, service, "allow_anonymous", "false").lower().strip()
    if anonymous not in ConfigParser.BOOLEAN_STATES:
        raise ValueError(f"[{service}] allow_anonymous 必须为布尔值")
    if ConfigParser.BOOLEAN_STATES[anonymous]:
        if service not in ("redis", "milvus") or fields["host"] != "127.0.0.1":
            raise ValueError("匿名模式仅适用于 127.0.0.1 上的 Redis 或 Milvus")
        if any(setting(config, service, k, "") for k in ("username", "password")):
            raise ValueError(f"[{service}] 已配置凭据，请关闭匿名模式")
        fields.update(username="", password="")
    else:
        fields.update({k: setting(config, service, k) for k in ("username", "password")})
    try:
        fields["port"] = int(fields["port"])
        if not 1 <= fields["port"] <= 65535:
            raise ValueError
    except ValueError:
        raise ValueError(f"[{service}] port 应在 1 至 65535 之间") from None
    if service == "redis":
        try:
            fields["database"] = int(fields["database"])
            if fields["database"] < 0:
                raise ValueError
        except ValueError:
            raise ValueError("[redis] database 必须为非负整数库号") from None
    return fields


def namespace(*parts):
    """为工作空间和目标数据库计算短标识。账号轮换不改变数据位置。"""
    return hashlib.sha256("\0".join(map(str, parts)).encode()).hexdigest()[:24]


def database_target(options):
    """对逻辑业务库地址取摘要，调度器与文件工作区用同一标识核对数据归属。"""
    return namespace(options["host"], options["port"], options["database"])


class MySQLStore:
    """为 Agent 提供独立的 InnoDB 表。每个工作空间使用自己的表前缀和计数器。"""

    def __init__(self, workspace, options, user_key=None):
        """根据可信工作目录生成固定表名，隔离共用同一 MySQL 库的不同项目目录。"""
        self.options = dict(options)
        self.prefix = "pig_" + namespace(workspace) + "_"
        self.scoped = user_key is not None
        if self.scoped:
            # 用户库标识由服务端生成。只接受安全的数据库前缀和哈希，不拼入登录名。
            base = options["database"]
            if not re.fullmatch("[A-Za-z_][A-Za-z0-9_]{0,28}", base) or not re.fullmatch("[a-f0-9]{32}", user_key):
                raise ValueError("用户数据库前缀需为 1 至 29 位英文字母、数字或下划线，不能以数字开头")
            self.options["database"] = f"{base}_u_{user_key}"
        self.target = database_target(options)

    def _open(self):
        """直接连接用户库。仅在该库确实不存在时按固定名称建库，权限不足立即报告。"""
        import pymysql

        options = dict(host=self.options["host"], port=self.options["port"], user=self.options["username"],
                       password=self.options["password"], charset="utf8mb4", connect_timeout=5,
                       read_timeout=30, write_timeout=30, autocommit=False)
        name = self.options["database"]
        try:
            return pymysql.connect(database=name, **options)
        except pymysql.OperationalError as exc:
            if not self.scoped or not exc.args or exc.args[0] != 1049:
                raise
        # 预建库时不会走到这里，因此部署也可不给应用账号授予建库权限。
        with closing(pymysql.connect(**options)) as server, server.cursor() as cursor:
            cursor.execute(f"CREATE DATABASE IF NOT EXISTS `{name}` CHARACTER SET utf8mb4 COLLATE utf8mb4_bin")
        return pymysql.connect(database=name, **options)

    @contextmanager
    def connect(self, *, write=False):
        """短事务使用独立连接。写入前锁住同一工作空间的保护行，串行化编号、确认和取消。"""
        import pymysql

        try:
            with closing(self._open()) as db:
                try:
                    with db.cursor() as cursor:
                        con = Statements(cursor, self.prefix)
                        if write:
                            con.execute("SELECT value FROM counters WHERE prefix=? FOR UPDATE", ("LOCK",)).fetchone()
                        yield con
                    db.commit()
                except BaseException:
                    db.rollback()
                    raise
        except pymysql.IntegrityError:
            # 让方案修订逻辑处理并发写冲突，不暴露驱动原始异常。
            raise DuplicateRecord("MySQL 唯一约束冲突") from None
        except pymysql.MySQLError as exc:
            code = exc.args[0] if exc.args and isinstance(exc.args[0], int) else "unknown"
            raise RuntimeError(f"MySQL 操作失败（{code}），请核对连接、数据库和权限") from None

    def initialize(self):
        """在既有数据库内建表。DDL 独立执行，避免 MySQL 隐式提交业务事务。"""
        schemas = {
            "breeding_policies": "policy_id VARCHAR(64), revision INT, body LONGTEXT NOT NULL, PRIMARY KEY(policy_id,revision)",
            "agent_preferences": "id VARCHAR(64) PRIMARY KEY, value INT NOT NULL",
            "conversations": "id VARCHAR(64) PRIMARY KEY, updated BIGINT, body LONGTEXT",
            "chat_turns": "chat_id VARCHAR(64), seq BIGINT, body LONGTEXT, PRIMARY KEY(chat_id,seq)",
            "import_receipts": "id VARCHAR(64) PRIMARY KEY, fingerprint VARCHAR(64), dataset_id VARCHAR(64), version VARCHAR(64)",
            "field_reviews": "id VARCHAR(64) PRIMARY KEY, expires BIGINT, body LONGTEXT, INDEX(expires)",
            "counters": "prefix VARCHAR(32) PRIMARY KEY, value BIGINT NOT NULL",
            "dataset_versions": """dataset_id VARCHAR(64), version BIGINT, snapshot_id VARCHAR(128),
                source_key VARCHAR(128), checksum VARCHAR(128), created VARCHAR(64),
                PRIMARY KEY(dataset_id,version), INDEX(source_key)""",
            "plans": """id VARCHAR(64) PRIMARY KEY, family VARCHAR(64), revision BIGINT, body LONGTEXT,
                run_id VARCHAR(64) UNIQUE, UNIQUE(family,revision)""",
            "runs": "id VARCHAR(64) PRIMARY KEY, plan_id VARCHAR(64) UNIQUE, body LONGTEXT",
            # 只保存尚未结束的运行引用。Redis 恢复后由调度器对账，防止跨服务提交中断丢单。
            "dispatches": "id VARCHAR(64) PRIMARY KEY, waiting TINYINT NOT NULL, INDEX(waiting)",
            "run_events": "run_id VARCHAR(64) NOT NULL, sequence BIGINT NOT NULL, body LONGTEXT NOT NULL, PRIMARY KEY(run_id,sequence)",
            "event_outbox": "id VARCHAR(160) PRIMARY KEY,run_id VARCHAR(64),body LONGTEXT,attempts INT,available_at DOUBLE,owner VARCHAR(32),lease_until DOUBLE,delivered_at DOUBLE, INDEX(delivered_at,available_at)",
            "external_tasks": "id VARCHAR(64) PRIMARY KEY, context_id VARCHAR(64), fingerprint VARCHAR(64),body LONGTEXT",
            "resource_ledger": "id VARCHAR(64) PRIMARY KEY, account VARCHAR(64),kind VARCHAR(24),period VARCHAR(24),reserved BIGINT,used BIGINT,expires DOUBLE,settled DOUBLE, INDEX(kind,period,account)",
            "platform_traces": "id VARCHAR(64) PRIMARY KEY,account VARCHAR(64),created DOUBLE,body LONGTEXT,INDEX(account,created)",
        }
        with self.connect() as con:
            for table, columns in schemas.items():
                con.execute(f"CREATE TABLE IF NOT EXISTS {table} ({columns}) ENGINE=InnoDB "
                            "DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin")
            con.execute("INSERT INTO counters VALUES (?,0) ON DUPLICATE KEY UPDATE value=value", ("LOCK",))


class Statements:
    """将项目固定 SQL 中的逻辑表名、占位符映射到当前 MySQL 工作空间。"""

    def __init__(self, cursor, prefix):
        """持有事务内的游标及程序生成的安全表前缀，不接收用户自定义 SQL。"""
        self.cursor = cursor
        self.prefix = prefix

    def execute(self, sql, args=()):
        """仅转换固定语句。条件值、JSON、中文和包含问号的实际内容始终交给驱动绑定。"""
        sql = re.sub(r"\b(breeding_policies|counters|dataset_versions|plans|runs|dispatches|run_events|event_outbox|external_tasks|resource_ledger|platform_traces|field_reviews|import_receipts|conversations|chat_turns|agent_preferences)\b", self.prefix + r"\1", sql)
        self.cursor.execute(sql.replace("?", "%s"), args)
        return self.cursor


def redis_client(config):
    """为队列和缓存使用相同的 Redis 配置与短超时。具体的故障处理由各自调用方决定。"""
    options = connection_options(config, "redis")
    if options is None:
        return None
    from redis import Redis
    from redis.backoff import NoBackoff
    from redis.retry import Retry

    return Redis(host=options["host"], port=options["port"], username=options["username"] or None,
                 password=options["password"] or None, db=options["database"], socket_timeout=2,
                 socket_connect_timeout=2, retry=Retry(NoBackoff(), 0))


class ReportCache:
    """此适配器只缓存已发布报告的原始字节。业务状态、审批、停止和续跑永远查业务库。"""

    def __init__(self, config, root):
        """按工作空间隔离键，禁用时无需 Redis 依赖。短超时避免拖慢查询。"""
        self.client = redis_client(config)
        if self.client is None:
            return
        self.ttl = int(setting(config, "redis", "ttl", "300"))
        if not 1 <= self.ttl <= 86400:
            raise ValueError("[redis] ttl 应在 1 至 86400 秒之间")
        self.prefix = "pigagent:" + namespace(root) + ":report:"

    def request(self, checksum, data=None):
        """按内容摘要读取或写入缓存。网络异常时只影响加速，不影响原始交付物。"""
        if self.client is None:
            return None
        from redis.exceptions import RedisError

        key = self.prefix + checksum
        try:
            if data is None:
                cached = self.client.get(key)
                if cached is not None and hashlib.sha256(cached).hexdigest() == checksum:
                    return cached
            elif len(data) <= 4 * 1024 * 1024:
                self.client.set(key, data, ex=self.ttl)
        except RedisError:
            warnings.warn("Redis 不可用，直接读取本地报告", RuntimeWarning)
        return None
