"""Redis 是唯一的就绪队列。MySQL 的未结束运行表仅用于故障后的重新投递。"""

from pathlib import Path
import re

from pig_agent.clients.database import database_target, connection_options, namespace, redis_client
from pig_agent.config import setting


class SchedulingUnavailable(RuntimeError):
    """Redis 已关闭、连接失败或拒绝队列写入，调用方不得直接启动计算进程。"""


class QueueFull(RuntimeError):
    """当前用户等待首次执行的运行数量已满，重复确认原方案不受影响。"""


def scheduler_number(config, name, default, minimum=1):
    """解析调度参数的整数值。只有允许关闭的功能才接受零值。"""
    raw = setting(config, "scheduler", name, str(default)).strip()
    if not raw.isdecimal() or int(raw) < minimum:
        raise ValueError(f"[scheduler] {name} 必须是大于等于 {minimum} 的整数")
    return int(raw)


def queue_for(store):
    """网站账号和命令行任务共用同一数据根目录的调度队列。"""
    return RedisQueue(store.workspace, store.config)


class RedisQueue:
    """用两个有序集合分别保存账号顺序和账号内运行顺序，成功派发后才移动到末尾。"""

    def __init__(self, workspace, config):
        """按工作区及 MySQL 目标隔离队列。Redis 中仅存匿名标识和运行编号。"""
        self.workspace = Path(workspace).expanduser().resolve()
        options = connection_options(config, "mysql")
        if not options:
            raise SchedulingUnavailable("调度服务需要先启用 MySQL 持久化。")
        self.target = database_target(options)
        self.client = redis_client(config)
        if self.client is None:
            raise SchedulingUnavailable("Redis 未开启，任务调度已关闭。")
        self.prefix = "pigagent:dispatch:" + namespace(self.workspace, self.target)
        self.accounts = self.prefix + ":accounts"

    def call(self, command, *args, **kwargs):
        """将网络和 Redis 命令错误转为明确的服务状态，不对外暴露连接细节。"""
        from redis.exceptions import RedisError

        try:
            return getattr(self.client, command)(*args, **kwargs)
        except RedisError as exc:
            raise SchedulingUnavailable("Redis 队列不可用，已暂停派发。恢复后请用原方案号查询或重试。") from exc

    def runs_key(self, account):
        """只接受内部生成的账号摘要，禁止从队列数据拼接任意工作路径。"""
        if account != "cli" and not re.fullmatch("[0-9a-f]{32}", account):
            raise ValueError("无效调度账号")
        return self.prefix + ":runs:" + account

    def add(self, account, run_id, *, rotate=False):
        """入队时不改变已有位置。轮转时仅更新仍存在的成员，防止复活已取消任务。"""
        if not re.fullmatch(r"RUN_[0-9]{6,}", run_id):
            raise ValueError("无效运行编号")
        # 原子写入两级队列，使用服务端递增序号处理同一时刻到达的请求。
        seq = self.call("eval", """
            if ARGV[3] == 'XX' and (not redis.call('ZSCORE', KEYS[1], ARGV[1])
                    or not redis.call('ZSCORE', KEYS[2], ARGV[2])) then
                return 0
            end
            local seq = redis.call('INCR', KEYS[3])
            redis.call('ZADD', KEYS[1], ARGV[3], seq, ARGV[1])
            redis.call('ZADD', KEYS[2], ARGV[3], seq, ARGV[2])
            return seq
        """, 3, self.accounts, self.runs_key(account), self.prefix + ":seq",
                  account, run_id, "XX" if rotate else "NX")
        if not seq:
            raise SchedulingUnavailable("Redis 队列成员已失效，等待调度器重新核对。")

    def remove(self, account, run_id):
        """删除一个终态运行。清空账号与并发入队互斥，避免遗漏新任务。"""
        self.call("eval", """
            redis.call('ZREM', KEYS[2], ARGV[2])
            if redis.call('ZCARD', KEYS[2]) == 0 then
                redis.call('ZREM', KEYS[1], ARGV[1])
            end
            return 1
        """, 2, self.accounts, self.runs_key(account), account, run_id)

    def members(self, key):
        """按队列顺序读取标识。调用者仍需通过 MySQL 核实状态和取消标志。"""
        return [value.decode("ascii") for value in self.call("zrange", key, 0, -1)]

    def publish_event(self, account, event):
        """Append to an account-scoped stream. Duplicate delivery is idempotent during retention."""
        import json
        self.runs_key(account)
        self.call("eval", """
            if redis.call('EXISTS', KEYS[2]) == 1 then return 0 end
            redis.call('XADD', KEYS[1], 'MAXLEN', '~', 10000, '*', 'event', ARGV[1])
            redis.call('SET', KEYS[2], '1', 'EX', 86400)
            return 1
        """,2,self.prefix+":events:"+account,self.prefix+":event-seen:"+account+":"+event["event_id"],
                  json.dumps(event,ensure_ascii=False))
