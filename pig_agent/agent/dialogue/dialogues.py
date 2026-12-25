"""持久化对话。每个用户使用自己的业务库，进程重启后按方案或档案版本恢复上下文。"""

import json
import re
from dataclasses import asdict
from time import time_ns

from filelock import FileLock

from pig_agent.agent.state import encode, token
from pig_agent.agent.harness.task_state import TaskState
from .react import Conversation
from pig_agent.agent.planning.modes import MODES, validate_grant


class Dialogues:
    """将短期模型上下文与可分页的完整网站对话分开，防止历史长度直接扩大模型请求。"""

    def __init__(self, agent):
        """绑定已经完成用户隔离的控制器，聊天编号无权选择其他工作目录。"""
        self.agent = agent
        self.store = agent.store

    def create(self, *, title, dataset_id=None, version_id=None, plan_id=None, mode=None, settings=None):
        """可创建纯知识问答，也可固定一个档案版本或已有方案，防止后续轮次自动切换材料。"""
        settings = {} if settings is None else settings
        if not isinstance(settings, dict) or {"inputs", "mode", "authorization"} & settings.keys():
            raise ValueError("请通过专用字段绑定档案、模式和授权")
        if mode is not None and mode not in MODES:
            raise ValueError("不支持的模式")
        if plan_id:
            if dataset_id or version_id or settings:
                raise ValueError("方案和档案只能选择一种")
            plan = self.agent.get_plan(plan_id)
            dataset_id, version_id = plan["dataset_id"], plan["version_id"]
            stored = plan["request"].get("mode", "recommended")
            if mode and mode != stored:
                raise ValueError("已有方案请先修订模式")
            mode = stored
        elif dataset_id:
            version_id = self.agent.catalog.metadata(dataset_id, version_id)["version_id"]
        elif version_id:
            raise ValueError("指定档案版本需要数据集编号")
        if settings and not dataset_id:
            raise ValueError("请先选择档案")
        chat = dict(id=token(), title=title, dataset_id=dataset_id, version_id=version_id,
                    mode=mode or "recommended", settings=settings,
                    plan_id=plan_id, revision=0, updated=time_ns() // 1_000_000)
        with self.store.write() as con:
            con.execute("INSERT INTO conversations VALUES (?,?,?)", (chat["id"], chat["updated"], encode(chat)))
        return chat

    def list(self, limit, offset):
        """按最近活动时间列出会话，无需加载用户消息和模型内容。"""
        with self.store.reader() as con:
            rows = con.execute("SELECT body FROM conversations ORDER BY updated DESC,id LIMIT ? OFFSET ?",
                               (limit, offset))
            return [self._public(json.loads(row[0])) for row in rows]

    @staticmethod
    def _public(chat):
        """结构化记忆只供服务端恢复，列表、历史及发送响应均沿用原有公开字段。"""
        return {k: v for k, v in chat.items() if k not in {"_task_state", "_pending", "_decisions", "_replans", "_constraints"}}

    def _read(self, con, key):
        """从当前用户库按精确编号读取对话。编号不能用作任意文件名。"""
        row = con.execute("SELECT body FROM conversations WHERE id=?", (key,)).fetchone()
        if not row:
            raise ValueError("未找到会话")
        return json.loads(row[0])

    def progress(self, key):
        from pathlib import Path
        if not re.fullmatch("[a-f0-9]{32}", key):
            raise ValueError("未找到会话")
        with self.store.reader() as con:
            revision = self._read(con, key)["revision"]
        path = Path(self.store.root) / "checkpoints" / (key + ".json")
        if path.is_file():
            state = json.loads(path.read_text(encoding="utf8"))
            if state["revision"] == revision:
                return state
        return dict(revision=revision, phase="idle", active=[], done=[], replans=0)

    def history(self, key, limit, offset):
        """从最新消息向前分页，页面内部恢复发送顺序，返回当前修订供下一轮提交。"""
        chat, turns = self._load(key, limit, offset)
        return {"chat": self._public(chat), "turns": turns}

    def _load(self, key, limit, offset):
        """同一读取事务内取回对话状态、修订和对应分页，避免跨轮拼装上下文。"""
        with self.store.reader() as con:
            chat = self._read(con, key)
            rows = con.execute(
                "SELECT body FROM chat_turns WHERE chat_id=? AND seq<=? ORDER BY seq DESC LIMIT ? OFFSET ?",
                (key, chat["revision"], limit, offset),
            )
            return chat, [json.loads(row[0]) for row in rows][::-1]

    def send(self, key, revision, text, authorization=None):
        """串行处理同一会话的新消息。数据库写锁仅覆盖最终提交，不跨越 LLM 请求。"""
        if not re.fullmatch("[a-f0-9]{32}", key):
            raise ValueError("未找到会话")
        # 先查归属再建锁，防止对不存在的会话遗留大量锁文件。
        with self.store.reader() as con:
            self._read(con, key)
        with FileLock(str(self.store.paths.locks / f"chat-{key}.lock"), timeout=0):
            # 仅加载本会话内最多 100 轮，实际下发前由上下文模块裁剪。
            chat, turns = self._load(key, 100, 0)
            if chat["revision"] != revision:
                raise ValueError("会话已更新，请刷新后再发送")
            request = None
            if chat["dataset_id"] and not chat["plan_id"]:
                request = dict(chat.get("settings", {}), mode=chat.get("mode", "recommended"),
                               inputs={k: chat[k] for k in ("dataset_id", "version_id")})
            if authorization is not None:
                if not request or text.startswith("/") and text != "/plan":
                    raise ValueError("仅首次起草可预授权，不能沿用到其他修订")
                validate_grant(request, authorization)
            session = Conversation(self.agent, request=request, plan_id=chat["plan_id"])
            session.authorization = authorization
            session.checkpoint_scope = (key, revision)
            try:
                session.turn_number = revision
                session.prior_decisions = chat.get("_decisions", []) if session.policy.memory else []
                session.working_constraints = chat.get("_constraints", []) if session.policy.memory else []
                session.session_replans = chat.get("_replans", 0)
                memory = chat.pop("_task_state", None)
                if session.policy.task_state and session.new_analysis and memory:
                    session.task_state = TaskState(**memory)
                # 只恢复用户文本和最终回答，完整方案、内部工具响应与文件清单不回传给模型。
                for turn in turns:
                    message = turn["reply"].get("message")
                    if message and turn["reply"].get("message_source") not in {"local_preference", "local_review"}:
                        route = turn["reply"].get("facts", {}).get("supervisor", {}).get("route")
                        if route == "missing_input":
                            continue
                        session.last_route = route
                        target = session.history
                        if route == "knowledge" and session.policy.supervisor:
                            target = session.knowledge_history
                        else:
                            session.history_numbers.append(turn["seq"])
                        target.extend([{"role": "user", "content": turn["text"]},
                                       {"role": "assistant", "content": message["answer"]}])
                if text.split()[:1] in (["/correct"], ["/approve"], ["/reject"]):
                    from pig_agent.agent.ingestion.corrections import review
                    reply = review(session, chat, turns, text)
                else:
                    if chat.get("_pending"):
                        raise ValueError("请先批准或驳回校正预览")
                    reply = session.ask(text)["reply"]
                    chat["_decisions"] = session.prior_decisions
                    chat["_replans"] = session.session_replans
                    chat["_constraints"] = session.working_constraints
                    if reply["facts"].get("quality_examples") and request:
                        reply["facts"]["quality_source"] = request["inputs"]
                if session.plan:
                    chat["plan_id"] = session.plan["plan_id"]
                elif session.new_analysis and session.policy.task_state and session.task_state.cursor:
                    # 和这一轮对话原子提交。绑定方案后以不可变修订为准，不再保留起草记忆。
                    chat["_task_state"] = asdict(session.task_state)
            finally:
                session.close()
            chat.update(revision=revision + 1, updated=time_ns() // 1_000_000)
            turn = dict(seq=revision + 1, text=text, reply=reply)
            with self.store.write() as con:
                if self._read(con, key)["revision"] != revision:
                    raise ValueError("会话已更新，请刷新后再发送")
                con.execute("INSERT INTO chat_turns VALUES (?,?,?)", (key, revision + 1, encode(turn)))
                con.execute("UPDATE conversations SET updated=?, body=? WHERE id=?",
                            (chat["updated"], encode(chat), key))
            return {"chat": self._public(chat), "turn": turn}
