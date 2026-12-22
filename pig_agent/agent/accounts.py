"""网站服务层。登录身份由可信后端提供，文件、字段核对、任务和产物均在用户边界内解析。"""

import json
import re
from pathlib import Path
from time import time

from ..paths import account_key
from pig_agent.agent.ingestion.columns import begin_review, confirm_review, review_card, revise_review
from .controller import LocalAgent
from .state import DEFAULT_WORKSPACE, encode, token


class UserAgent:
    """按登录主体建立独立业务库和工作空间，无需填写姓名、猪场或其他业务属性。

    此类用于已完成身份认证的网站后端。不要允许浏览器指定 user_id、工作目录或配置文件。
    前端只接收字段卡、批次号、运行摘要等白名单字段，原始控制器仅供服务端内部使用。
    """

    def __init__(self, user_id, *, workspace=DEFAULT_WORKSPACE, config_path=None, max_workers=2):
        """使用认证系统的稳定主体标识创建目录。多租户网站应传入带租户命名空间的账号标识。"""
        key = account_key(user_id)
        self._agent = LocalAgent(workspace, config_path=config_path, max_workers=max_workers, _user_key=key)
        self._store = self._agent.store
        self.policies = self._agent.policies

    def upload(self, filename, data):
        """单次接收一份文件的字节，丢弃原始文件名，仅保留类型与随机编号。网站负责请求限额。"""
        if not isinstance(data, bytes):
            raise ValueError("上传内容必须为字节")
        return self.upload_stream(filename, [data], max_bytes=len(data))

    def _file(self, file_id, allowed):
        """只解析本用户的服务端文件编号。拒绝绝对路径、目录跳转、软链接和其他用户编号。"""
        path = self._store.paths.upload_path(file_id)
        if path.suffix not in allowed or path.resolve() != path or not path.is_file():
            raise ValueError("未找到当前用户的对应文件")
        return str(path)

    def _read(self, review_id, connection=None):
        """从当前用户库恢复同一份上传的短期核对记录。过期记录不可作为新上传的映射来源。"""
        if not isinstance(review_id, str) or not re.fullmatch("[a-f0-9]{32}", review_id):
            raise ValueError("核对编号无效")
        if connection is None:
            with self._store.reader() as con:
                return self._read(review_id, con)
        row = connection.execute("SELECT body FROM field_reviews WHERE id=? AND expires>?",
                                 (review_id, int(time()))).fetchone()
        if not row:
            raise ValueError("字段核对不存在或已过期")
        return json.loads(row[0])

    def _save(self, state, previous=None):
        """只在短写事务内校验修订并提交。模型请求在事务外结束，防止慢请求覆盖其他窗口的修改。"""
        with self._store.write() as con:
            now = int(time())
            con.execute("DELETE FROM field_reviews WHERE expires<=?", (now,))
            if previous is None:
                con.execute("INSERT INTO field_reviews VALUES (?,?,?)",
                            (state["review_id"], now + 86400, encode(state)))
            else:
                saved = self._read(state["review_id"], con)
                if saved["revision"] != previous:
                    raise ValueError("字段表已更新，请重新获取")
                con.execute("UPDATE field_reviews SET body=? WHERE id=?", (encode(state), state["review_id"]))
        return review_card(state)

    def start_review(self, file_id, *, sheet=None, registry_id=None, use_llm=True):
        """用户同意发送表头后调用。每次重新识别，核对记录仅绑定本次文件、工作表和性状字典。"""
        path = self._file(file_id, {".csv", ".xlsx", ".xls"})
        registry = self._file(registry_id, {".json"}) if registry_id is not None else None
        state = begin_review(path, sheet=sheet, registry=registry, use_llm=use_llm, config=self._store.config,
                             workspace=self._store.root,resources=self._store.resources if use_llm else None)
        return self._save(state)

    def get_review(self, review_id):
        """跨请求或重启后重新显示本次字段表及剩余问题。"""
        return review_card(self._read(review_id))

    def answer_review(self, review_id, revision, *, answers=None, edits=None, definitions=None, event_kind=None):
        """回答指定列的追问，或提交手动修改。只有 answers 文本需要回传 LLM。"""
        current = self._read(review_id)
        if type(revision) is not int or revision != current["revision"]:
            raise ValueError("请按最新字段表提交修改")
        state = revise_review(current, answers=answers, edits=edits, definitions=definitions,
                              event_kind=event_kind, config=self._store.config, workspace=self._store.root,
                              resources=self._store.resources if answers else None)
        return self._save(state, revision)

    def confirm_fields(self, review_id, revision):
        """由用户确认按钮调用。确认与导入、运行分开，模型不能代替用户通过这一关。"""
        return self._save(confirm_review(self._read(review_id), revision), revision)

    def import_confirmed(self, reviews=(), **options):
        """核对账号内资料，预检或发布版本。上传文件的实际路径只能由服务端解析。"""
        from pig_agent.agent.ingestion.imports import submit

        return submit(self, reviews, **options)

    def datasets(self):
        """只列出登录用户已经发布的版本。编号可以在不同用户库中独立递增。"""
        from pig_agent.agent.ingestion.library import annotate_samples

        return annotate_samples(self, self._agent.catalog.versions())

    def sample(self, key, preflight_id=None):
        """为当前账号预检或导入明确选择的合成样例，不启动任何计算。"""
        from pig_agent.agent.ingestion.library import import_sample

        return import_sample(self, key, preflight_id)

    def build_knowledge(self, file_ids, *, knowledge_ids=(), allow_llm=False):
        """仅用当前账号的 Markdown 或纯文本文件重建知识库。上传到检索服务前须核对授权。"""
        from pig_agent.agent.dialogue.rag import KnowledgeBase

        from pig_agent.agent.ingestion.library import knowledge_files

        if not isinstance(file_ids, list) or not (file_ids or knowledge_ids) or len(file_ids) + len(knowledge_ids) > 100:
            raise ValueError("请提供本账号的知识文件编号")
        paths = knowledge_files(knowledge_ids) + [self._file(fid, {".md", ".txt"}) for fid in file_ids]
        from filelock import FileLock

        # 同账号同时重建时只接收第一份请求，避免较慢的旧请求覆盖新索引及其外发授权。
        # 查询仍可读取上一个原子发布的版本，不必等本次嵌入计算完成。
        with FileLock(str(self._store.paths.locks / "knowledge-build.lock"), timeout=0):
            kb = KnowledgeBase(self._store.paths.knowledge, self._store.config,resources=self._store.resources)
            return kb.build(paths, allow_llm=allow_llm)

    @property
    def chats(self):
        """返回本账号的持久化会话入口，按需加载对话及模型依赖。"""
        from pig_agent.agent.dialogue.dialogues import Dialogues

        return Dialogues(self._agent)

    def check_plan(self, dataset_id, settings, mode, version_id):
        """仅接受已登记的档案引用。只读预检不保存计划、不消耗授权、不向模型发送档案。"""
        from pig_agent.agent.workflow.requirements import requirements

        if "inputs" in settings or "mode" in settings:
            raise ValueError("请通过档案选择器和模式选择器指定分析范围")
        ref = dict(dataset_id=dataset_id, version_id=version_id)
        task = dict(settings, inputs=ref, mode=mode)
        return requirements(self._agent, task, task.get("goal"), form=True)

    def draft(self, dataset_id, settings, *, version_id=None, mode=None, authorization=None,reserved_plan_id=None):
        """按用户已归档版本起草结构化任务，只返回方案卡，不允许覆盖服务端输入位置。"""
        from pig_agent.agent.dialogue.react import reply_card

        if not isinstance(settings, dict) or "inputs" in settings:
            raise ValueError("分析参数不能替换数据集输入")
        meta = self._agent.catalog.metadata(dataset_id, version_id)
        request = dict(settings, inputs={k: meta[k] for k in ("dataset_id", "version_id")})
        if mode is not None:
            if request.get("mode", mode) != mode:
                raise ValueError("模式冲突")
            request["mode"] = mode
        return reply_card(plan=self._agent.draft_plan(request,authorization=authorization,
                                                     reserved_plan_id=reserved_plan_id))

    def confirm_plan(self, plan_id):
        """只启动用户所在库中已登记的方案。重复确认由业务库保证幂等。"""
        from pig_agent.agent.dialogue.react import reply_card

        return reply_card(run=self._agent.confirm_plan(plan_id))

    def review_execution(self, run_id):
        return self._agent.review_execution(run_id)

    def evidence(self, run_id):
        from .harness.policy import Policy
        from .harness.professional import recall
        data = self._agent.evidence(run_id)
        if Policy(self._agent.store.config).memory:
            data["preferred_metric"] = next((r["value"] for r in recall(self._agent.store,{})
                                             if r["key"]=="metric"),None)
            data["memory_enabled"] = True
        return data

    def timeline(self, run_id, after=0):
        return self._agent.store.events(run_id, after=after)

    def observability(self, *, administrator=False):
        return self._store.resources.summary(administrator=administrator)

    def remember(self, run_id):
        from .harness.policy import Policy
        from .harness.professional import learn
        if not Policy(self._agent.store.config).memory:
            raise ValueError("记忆功能已关闭")
        return learn(self._agent,run_id)

    def trial_plan(self, run_id, evidence_id, objective):
        return self.plan(self._agent.trial_plan(run_id, evidence_id, objective)["plan_id"])

    def strategy(self, run_id, evidence_id, strategy_id):
        draft = self._agent.propose_strategy(run_id, evidence_id, strategy_id)
        return self.plan(draft["plan_id"])

    def status(self, run_id, *, cancel=False):
        """查询当前用户的任务摘要。停止必须由网站经过授权的显式操作触发。"""
        from pig_agent.agent.dialogue.react import reply_card

        if type(cancel) is not bool:
            raise ValueError("cancel 必须是布尔值")
        run = self._agent.cancel_run(run_id) if cancel else self._agent.get_run(run_id)
        card = reply_card(run=run)
        card.update(version=run["version"], dataset_id=run["dataset_id"], version_id=run["version_id"])
        return card

    def branch(self, run_id, step, action, version):
        """仅用户接口可改变待执行分支的暂停状态，返回与 SSE 相同的最新进度卡。"""
        from pig_agent.agent.runtime.run_control import control_branch

        control_branch(self._store, run_id, step, action, version)
        return self.status(run_id)

    def result(self, run_id, step):
        """按当前用户的运行号和节点查询报告，供后端按网站权限进一步筛选可返回的字段。"""
        result = self._agent.query_results(run_id, step)
        # 缺少业务校验信息的结果只供查阅，不允许继续用于决策。
        if result.get("tool_id") in ("select_animals", "match_pairs", "cull_animals") and "business" not in result:
            result["business"] = dict(business_status="UNREVIEWED", can_release=False, can_use_downstream=False)
        return result

    def upload_stream(self, filename, chunks, *, max_bytes):
        """流式写入当前账号的随机文件。限额以实际收到的字节数为准，失败时清理临时文件。"""
        suffix = Path(filename).suffix.lower()
        path = self._store.paths.upload_path(token() + suffix, create=True)
        partial = path.with_suffix(".part")
        size = 0
        try:
            with partial.open("xb") as stream:
                for chunk in chunks:
                    size += len(chunk)
                    if size > max_bytes:
                        raise ValueError("上传文件超过大小限制")
                    stream.write(chunk)
            if not size:
                raise ValueError("不接受空文件")
            partial.rename(path)
        finally:
            partial.unlink(missing_ok=True)
        return path.name

    def inspect(self, dataset_id, version_id=None):
        """按业务库的已登记版本回读档案。提供给网站的结果中不包括服务器文件、路径和来源目录。"""
        meta = self._agent.catalog.metadata(dataset_id, version_id)
        ref = {key: meta[key] for key in ("dataset_id", "version_id")}
        info = self._agent.inspect_dataset(ref)
        from pig_agent.agent.ingestion.imports import source_list

        return dict(**ref, sample=meta.get("sample"), summary=info["summary"], issues=info["issues"], incomplete=info["incomplete"],
                    quality=info["quality"], sources=source_list(meta), parent_version=meta.get("parent_version"))

    def plan(self, plan_id):
        """展示实际待确认参数、依赖变化和规则缺项，内部来源路径、硬件信息和缓存位置保留在服务端。"""
        from pig_agent.agent.dialogue.react import reply_card

        plan = self._agent.get_plan(plan_id)
        card = reply_card(plan=plan)
        card["dataset_id"] = plan["dataset_id"]
        card["version_id"] = plan["version_id"]
        card["settings"] = {k: v for k, v in plan["request"].items() if k != "inputs"}
        return card

    def amend(self, patch, *, plan_id=None, run_id=None, version_id=None):
        """修改待确认方案或给已结束的运行补规则。切换输入必须重新执行字段确认与建档。"""
        if (plan_id is None) == (run_id is None) or not isinstance(patch, dict) or "inputs" in patch:
            raise ValueError("仅可补充当前任务参数，不能改写输入")
        if plan_id is not None:
            plan = self._agent.revise_plan(plan_id, patch)
        else:
            if version_id is not None:
                # 只允许沿同一账号同一数据集的版本链前进。旧的质量确认对新范围失效。
                old = self._agent.get_run(run_id)
                ref = dict(dataset_id=old["dataset_id"], version_id=version_id)
                self._agent.catalog.metadata(**ref)
                if int(version_id[1:]) <= int(old["version_id"][1:]):
                    raise ValueError("请指定该档案较新的补件版本")
                patch = dict(patch, inputs=ref, quality_ack=None)
            plan = self._agent.resume_run(run_id, patch)
        return self.plan(plan["plan_id"])

    def reviews(self, limit, offset):
        """按创建时间倒序列出未过期的字段核对摘要。前端刷新后可从编号恢复，不读取其他账号。"""
        with self._store.reader() as con:
            rows = con.execute(
                "SELECT expires,body FROM field_reviews WHERE expires>? ORDER BY expires DESC,id LIMIT ? OFFSET ?",
                (int(time()), limit, offset),
            )
            items = []
            for expires, body in rows:
                state = json.loads(body)
                items.append(dict(review_id=state["review_id"], revision=state["revision"],
                                  status=state["status"], expires=expires, columns=len(state["columns"])))
            return items

    def plans(self, limit, offset):
        """列出每个方案族的最新修订，保留尚未确认的计划，供网站恢复待办操作。"""
        with self._store.reader() as con:
            rows = con.execute(
                """SELECT p.id,p.revision,p.run_id,p.body FROM plans p
                   WHERE NOT EXISTS (SELECT 1 FROM plans newer
                       WHERE newer.family=p.family AND newer.revision>p.revision)
                   ORDER BY p.id LIMIT ? OFFSET ?""", (limit, offset))
            items = []
            for key, revision, run, body in rows:
                plan = json.loads(body)
                items.append(dict(plan_id=key, revision=revision, run_id=run, dataset_id=plan["dataset_id"],
                                  version_id=plan["version_id"], status="CONFIRMED" if run else "AWAITING_CONFIRMATION"))
            return items

    def runs(self, limit, offset):
        """分页读取本账号运行历史，按递增编号降序排列，避免将计算进程细节与文件路径交给浏览器。"""
        with self._store.reader() as con:
            rows = con.execute("SELECT body FROM runs ORDER BY length(id) DESC,id DESC LIMIT ? OFFSET ?",
                               (limit, offset))
            return [{k: run[k] for k in ("run_id", "plan_id", "status", "dataset_id", "version_id",
                                         "parent_run_id", "confirmed_at", "preview")}
                    for run in (json.loads(row[0]) for row in rows)]

    def search(self, query):
        """检索当前用户已发布的知识库。仅交付命中内容和索引版本，不返回本地模型目录。"""
        from pig_agent.agent.dialogue.rag import KnowledgeBase

        result = KnowledgeBase(self._store.paths.knowledge, self._store.config,resources=self._store.resources).search(query)
        return {k: result[k] for k in ("index_version", "hits")}
