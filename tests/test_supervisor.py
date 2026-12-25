import json
import sqlite3
import unittest
from configparser import ConfigParser
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
from unittest.mock import MagicMock, patch

from pig_agent.agent.dialogue.react import Conversation
from pig_agent.agent.dialogue.dialogues import Dialogues
from pig_agent.agent.harness.access import restrict
from pig_agent.agent.orchestration.graph import decide
from pig_agent.clients.database import Statements


class Client:
    def close(self):
        pass

    def __init__(self):
        self.calls = []

    def chat(self, messages, tools):
        self.calls.append((list(messages), [t["function"]["name"] for t in tools]))
        answer = json.dumps(dict(answer="测试", limitations=[], evidence_ids=[]))
        return NS(choices=[NS(message=NS(content=answer, tool_calls=[]))])


class SupervisorTests(unittest.TestCase):
    def test_scope_is_not_role_description(self):
        from pig_agent.agent.orchestration.reasoning import scoped_goals
        task = {"goals":["impute","pca","qc"]}
        self.assertEqual(scoped_goals("genomics","不要填充，只查PCA条件",task),["pca"])
        self.assertEqual(scoped_goals("breeding","检查选配条件",{"goals":["culling","mating"]}),["mating"])
        self.assertEqual(scoped_goals("genomics","继续",{"goals":["admin"]}),[])

    def test_partial_does_not_block_independent_plan(self):
        plan = {"route":"planning","tasks":[dict(agent="genomics",goal="PCA",after=[]),
                dict(agent="breeding",goal="选配",after=[])]}
        session = self.intelligent_session(plan)
        state = session.ask("做PCA和选配")["reply"]["facts"]["supervisor"]
        from pig_agent.agent.orchestration.review import limited_goals
        self.assertEqual(limited_goals(state["results"]),{"pca"})
        self.assertIn("draft_plan", self.client.calls[-1][1])
        self.assertEqual(state["results"]["breeding"]["verdict"],"blocked")

    def test_partial_allows_downstream_read_only(self):
        plan = {"route":"inspect","tasks":[dict(agent="quality",goal="表型质控",after=[]),
                dict(agent="genomics",goal="PCA",after=["quality"])]}
        session = self.intelligent_session(plan)
        session.request["inputs"] = json.loads(Path("examples/scenarios/04_quality/task.json").read_text())["inputs"]
        facts = session.ask("检查表型，再检查PCA")["reply"]["facts"]
        state = facts["supervisor"]
        report = facts["decision_report"]
        self.assertEqual(report["request_id"], state["request_id"])
        self.assertEqual(report["counts"], {"partial": 1, "ok": 1})
        self.assertEqual(report["findings"][0]["usable_goals"], ["pca"])
        self.assertEqual(state["results"]["quality"]["verdict"], "partial")
        self.assertEqual(state["results"]["genomics"]["verdict"], "ok")
        self.assertEqual(state["waves"], [["quality"],["genomics"]])
        self.assertNotIn("draft_plan", self.client.calls[-1][1])

    def test_parallel_tools_overlap(self):
        from threading import Barrier
        from pig_agent.agent.orchestration.graph import SPECIALISTS
        plan = {"route": "inspect", "tasks": [dict(agent=n, goal=n, after=[])
                                              for n in ("quality", "knowledge")]}
        session = self.intelligent_session(plan)
        barrier = Barrier(2, timeout=4)

        def synchronized(tool):
            def call(job):
                barrier.wait()
                return tool(job)
            return call

        with patch.dict(SPECIALISTS, {k: synchronized(SPECIALISTS[k]) for k in ("quality", "knowledge")}):
            state = session.ask("核对两项")["reply"]["facts"]["supervisor"]
        self.assertFalse(barrier.broken)
        self.assertEqual(set(state["tasks"].values()), {"checked"})

    def test_invalid_action_never_submits(self):
        plan = {"route": "planning", "tasks": [dict(agent="genomics", goal="PCA", after=[])]}
        session = self.intelligent_session(plan)
        original = self.client.chat

        def forged(messages, tools):
            if "本次允许动作：" in messages[0]["content"]:
                return NS(choices=[NS(message=NS(content='{"action":"confirm_plan"}', tool_calls=[]))])
            return original(messages, tools)

        self.client.chat = forged
        state = session.ask("做PCA")["reply"]["facts"]["supervisor"]
        self.assertEqual(state["results"]["genomics"]["actions"], ["run"])
        self.assertIn(state["results"]["genomics"]["verdict"], ("blocked", "unverified"))
        self.assertNotIn("draft_plan", self.client.calls[-1][1])
        self.agent.confirm_plan.assert_not_called()

    def test_invalid_plan_roles(self):
        from pig_agent.agent.orchestration.reasoning import validate
        for name, after in (("admin", []), ("quality", ["absent"]), ("quality", ["quality"])):
            self.assertIsNone(validate(dict(route="planning", tasks=[dict(agent=name, goal="检查", after=after)])))

    def intelligent_session(self, plan, fail=None, replacement=None):
        from pig_agent.agent.ingestion.inspection import inspect
        self.config["harness"]["llm_supervisor_enabled"] = "true"
        self.agent.catalog.read.side_effect = inspect
        request = json.loads(Path("examples/scenarios/01_growth/task.json").read_text(encoding="utf8"))
        base = self.client.chat
        self.events = []

        def chat(messages, tools):
            system = messages[0]["content"]
            if system.startswith("你是育种任务主管"):
                payload = json.loads(messages[1]["content"])
                obj = replacement if payload["completed"] else plan
            elif "本次允许动作：" in system:
                obs = json.loads(messages[1]["content"])
                self.events.append(obs)
                if "context" not in obs:
                    obj = {"action": "context"}
                elif "run" not in obs:
                    obj = {"action": "run"}
                elif "verify" not in obs:
                    obj = {"action": "verify"}
                else:
                    verdict = "replan" if obs["goal"] == fail else "ok"
                    obj = {"action": "finish", "summary": "已检查", "verdict": verdict}
            else:
                return base(messages, tools)
            return NS(choices=[NS(message=NS(content=json.dumps(obj), tool_calls=[]))])
        self.client.chat = chat
        return Conversation(self.agent, client=self.client, request={"inputs": request["inputs"]})

    def test_distinct_tasks_for_one_specialist(self):
        plan = {"route":"inspect","tasks":[
            dict(task_id="growth_a",agent="modeling",goal="筛选生长模型",after=[]),
            dict(task_id="growth_b",agent="modeling",goal="核对另一组模型",after=[]),
            dict(task_id="decision",agent="breeding",goal="判断选配前置条件",
                 after=["growth_a","growth_b"]),
        ]}
        session = self.intelligent_session(plan)
        reply = session.ask("分别核对两组模型，再检查选配条件")["reply"]
        state = reply["facts"]["supervisor"]
        self.assertEqual(state["waves"],[["growth_a","growth_b"],["decision"]])
        self.assertEqual(state["results"]["growth_a"]["agent"],"modeling")
        self.assertTrue(any(set(event["upstream"])=={"growth_a","growth_b"} for event in self.events))
        findings = reply["facts"]["decision_report"]["findings"]
        self.assertEqual({f["task_id"] for f in findings},{"growth_a","growth_b","decision"})

    def test_llm_waves(self):
        plan = {"route": "inspect", "tasks": [
            dict(agent="knowledge", goal="术语", after=[]),
            dict(agent="quality", goal="核查", after=[]),
            dict(agent="genomics", goal="芯片", after=["quality"]),
            dict(agent="modeling", goal="筛选", after=["genomics"]),
            dict(agent="breeding", goal="选配", after=["modeling"])]}
        session = self.intelligent_session(plan)
        session.checkpoint_scope = ("five", 0)
        state = session.ask("按之前讨论的五项工作依次核实")["reply"]["facts"]["supervisor"]
        self.assertEqual(state["planner"], "llm")
        self.assertEqual(state["waves"], [["knowledge", "quality"], ["genomics"], ["modeling"], ["breeding"]])
        for result in state["results"].values():
            self.assertEqual(result["actions"], ["context", "run", "verify"])
            self.assertIn("verification", result)
            self.assertIn("review", result)
        self.assertTrue(any("quality" in e["upstream"] for e in self.events))
        self.assertEqual(len(self.client.calls), 1)

    def test_evidence_replan(self):
        from unittest.mock import patch
        from pig_agent.agent.orchestration.graph import SPECIALISTS
        plan = {"route": "inspect", "tasks": [dict(agent="quality", goal="核查", after=[]),
                dict(agent="modeling", goal="模型", after=["quality"])]}
        session = self.intelligent_session(plan)
        original = SPECIALISTS["quality"]
        attempts = []
        def inconsistent(job):
            result = original(job)
            if not attempts:
                result["screened"] = 999999
            attempts.append(True)
            return result
        with patch.dict(SPECIALISTS, quality=inconsistent):
            state = session.ask("核查后推荐模型")["reply"]["facts"]["supervisor"]
        self.assertEqual(state["waves"], [["quality"], ["quality"], ["modeling"]])
        self.assertEqual(state["replans"], 1)
        self.assertNotEqual(state["results"]["quality"]["screened"], 999999)

    def test_extra_prerequisite(self):
        plan = {"route": "inspect", "tasks": [
            dict(agent="quality", goal="核查", after=[]),
            dict(agent="knowledge", goal="释义", after=[]),
            dict(agent="modeling", goal="模型", after=["quality"])]}
        replacement = {"route": "inspect", "tasks": [
            dict(agent="genomics", goal="基因型检查", after=["quality"]),
            dict(agent="modeling", goal="模型", after=["quality", "genomics"])]}
        session = self.intelligent_session(plan, "释义", replacement)
        state = session.ask("核查后检查基因型并推荐模型")["reply"]["facts"]["supervisor"]
        self.assertEqual(state["waves"], [["knowledge", "quality"], ["genomics"], ["modeling"]])
        self.assertIn("ADD_TASK", [item["op"] for item in state["amendments"]])

    def test_leaf_replan_is_not_empty(self):
        plan = dict(route="inspect", tasks=[dict(agent="quality", goal="核查", after=[])])
        session = self.intelligent_session(plan, "核查")
        facts = session.ask("检查表型质量")["reply"]["facts"]
        self.assertEqual(facts["supervisor"]["waves"], [["quality"], ["quality"]])
        self.assertNotEqual(facts["delivery"]["status"], "COMPLETED")

    def test_dynamic_replan(self):
        plan = {"route": "inspect", "tasks": [
            dict(agent="quality", goal="核查", after=[]),
            dict(agent="knowledge", goal="释义", after=[]),
            dict(agent="genomics", goal="基因型检查", after=["quality"]),
            dict(agent="modeling", goal="模型", after=["quality"])]}
        replacement = {"route": "inspect", "tasks": [
            dict(agent="genomics", goal="基因型检查", after=["quality"]),
            dict(agent="modeling", goal="模型", after=["quality", "genomics"])]}
        session = self.intelligent_session(plan, "释义", replacement)
        state = session.ask("核查后检查基因型并推荐模型")["reply"]["facts"]["supervisor"]
        self.assertEqual(state["waves"], [["knowledge", "quality"], ["genomics"], ["modeling"]])
        self.assertEqual(state["replans"], 1)

    def test_replan_cannot_replace_failed_quality_gate(self):
        plan = {"route": "planning", "tasks": [dict(agent="quality", goal="核查", after=[]),
                dict(agent="modeling", goal="模型", after=["quality"])]}
        replacement = {"route": "planning", "tasks": [dict(agent="knowledge", goal="释义", after=[]),
                       dict(agent="modeling", goal="筛选", after=["knowledge"])]}
        session = self.intelligent_session(plan, "核查", replacement)
        state = session.ask("核查后推荐模型")["reply"]["facts"]["supervisor"]
        self.assertEqual(state["waves"], [["quality"]])
        self.assertEqual(state["blocked"], ["modeling"])
        self.assertEqual(state["replans"], 1)
        self.assertNotIn("draft_plan", self.client.calls[-1][1])

    def test_bad_replan_stops_dependents(self):
        plan = {"route": "planning", "tasks": [dict(agent="quality", goal="核查", after=[]),
                dict(agent="modeling", goal="模型", after=["quality"])]}
        session = self.intelligent_session(plan, "核查", plan)
        state = session.ask("核查后推荐模型")["reply"]["facts"]["supervisor"]
        self.assertEqual(state["blocked"], ["modeling"])
        self.assertEqual(state["waves"], [["quality"]])

    def test_cycle_fallback(self):
        plan = {"route": "planning", "tasks": [dict(agent="quality", goal="核查", after=["quality"])]}
        session = self.intelligent_session(plan)
        state = session.ask("只看数据质量")["reply"]["facts"]["supervisor"]
        self.assertEqual(state["planner"], "fallback")
        self.assertNotIn("draft_plan", self.client.calls[-1][1])

    def test_quality_only_cannot_draft_chip_qc(self):
        self.session().ask("帮我做表型离群检查和智能校正")
        self.assertNotIn("draft_plan", self.client.calls[-1][1])

    def test_example_workflows(self):
        from pig_agent.agent.ingestion.inspection import inspect
        self.agent.catalog.read.side_effect = inspect
        for scenario in ("01_growth", "04_quality"):
            path = Path("examples/scenarios") / scenario / "task.json"
            request = json.loads(path.read_text(encoding="utf8"))
            session = Conversation(self.agent, client=self.client, request={"inputs": request["inputs"]})
            answer = session.ask("做数据质控，做PCA，推荐模型，检查选配")
            results = answer["reply"]["facts"]["supervisor"]["results"]
            for name in ("quality", "genomics", "modeling", "breeding"):
                self.assertEqual(results[name]["status"], "checked", (scenario, name, results[name]))
            self.assertEqual(results["genomics"]["checks"][0]["goal"], "pca")
            self.assertEqual(results["breeding"]["checks"][0]["goal"], "mating")

    def test_five_agents(self):
        summary = dict(animals=1, genotyped=0, matched=0, sex={}, events={}, traits={"ADG": {"valid": 0}})
        pig = dict(info={}, traits={"ADG": [dict(status="missing", source={"row": 12})]})
        data = dict(summary=summary, pigs={"PRIVATE001": pig}, genotype_sets={})
        info = dict(summary=summary, issues=[], incomplete=False)
        self.agent.catalog.read.return_value = (data, info)
        session = self.session()
        session.kb = MagicMock()
        session.kb.search.return_value = dict(hits=[], index_version="v1")
        with patch("pig_agent.agent.workflow.requirements.requirements", side_effect=lambda a,r,g,**kw: {"goal":g,"blockers":[]}) as check:
            result = session.ask("解释遗传力，然后做表型质控，做PCA，推荐模型，做选配")
        facts = result["reply"]["facts"]
        self.assertEqual(facts["supervisor"]["tasks"], dict.fromkeys(
            ["quality", "knowledge", "modeling", "breeding", "genomics"], "checked"))
        self.assertEqual({c.args[2] for c in check.call_args_list}, {"pca", "mating"})
        self.assertEqual(facts["quality_examples"][0]["row"], 12)
        self.assertNotIn("PRIVATE001", str(self.client.calls))
        self.assertEqual(len(self.client.calls), 1)
        self.agent.catalog.read.assert_called_once()
        session.kb.search.assert_called_once_with("解释遗传力", for_llm=True)

    def test_audit(self):
        from pig_agent.agent.specialists.quality import audit
        pigs = {}
        for i in range(12):
            item = dict(status="valid", unit="kg", value=i if i < 10 else 500, measured_on="2024-01-01")
            pigs[str(i)] = dict(info={"batch": "a"}, traits={"weight": [item]})
        pigs["11"]["info"].update(sire_id="11", birth_date="2025-01-01")
        report = audit({"pigs": pigs})
        self.assertEqual(report["counts"], {"outlier": 1, "date_conflict": 1, "pedigree": 1})
        self.assertEqual(pigs["10"]["traits"]["weight"][0]["value"], 500)

    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.agent = MagicMock()
        self.agent.store.root = temp.name
        self.config = ConfigParser()
        self.config.read_dict({"retrieval": {"enabled": "false"}, "agent": {"trace_enabled": "false"},
                               "harness": {"task_state_enabled": "false", "llm_supervisor_enabled": "false"}})
        self.agent.store.config = self.config
        self.client = Client()
        self.agent.inspect_dataset.side_effect = ValueError
        self.agent.store.reader.return_value.__enter__.return_value.execute.return_value.fetchone.return_value = None

    def session(self, bound=True):
        request = {"inputs": {"dataset_id": "secret-id"}} if bound else None
        return Conversation(self.agent, client=self.client, request=request)

    def test_knowledge_isolated(self):
        session = self.session()
        result = session.ask("什么是PCA？")
        self.assertEqual(result["reply"]["facts"]["supervisor"]["route"], "knowledge")
        self.agent.inspect_dataset.assert_not_called()
        messages, tools = self.client.calls[0]
        self.assertNotIn("secret-id", str(messages))
        self.assertNotIn("draft_plan", tools)
        self.assertNotIn("retrieve_evidence", tools)

    def test_multiple_domains_and_budget(self):
        session = self.session()
        result = session.ask("做质控和PCA，再推荐模型并出报告")
        state = result["reply"]["facts"]["supervisor"]
        self.assertEqual(state["domains"], ["quality", "genomics", "modeling", "report"])
        self.assertEqual(state["route"], "planning")
        self.assertEqual(session.last_trace["llm_calls"], 1)
        self.assertIn("draft_plan", self.client.calls[0][1])

    def test_read_only(self):
        self.session().ask("只看这批数据的缺失")
        tools = self.client.calls[0][1]
        self.assertIn("inspect_dataset", tools)
        self.assertNotIn("draft_plan", tools)

    def test_forged_action(self):
        session = self.session()
        chat = self.client.chat
        def forge(messages, tools):
            response = chat(messages, tools)
            if len(self.client.calls) == 1:
                response.choices[0].message.tool_calls = [
                    NS(id="x", function=NS(name="draft_plan", arguments='{"goals":["pca"],"patch":{}}'))]
            return response
        self.client.chat = forge
        with patch.object(session, "_draft") as draft:
            session.ask("什么是PCA")
            draft.assert_not_called()

    def test_default_deny(self):
        self.assertEqual(restrict([{"function": {"name": "new_tool"}}], "diagnosis"), [])
        self.assertEqual(decide("修复失败", bound=True, run=True)["route"], "diagnosis")
        self.assertEqual(decide("只看失败原因", bound=True, run=True)["route"], "review")

    def test_legacy_switch(self):
        self.config["harness"]["supervisor_enabled"] = "false"
        result = self.session(False).ask("你好")
        self.assertNotIn("supervisor", result["reply"]["facts"])

    def test_memory_commands(self):
        session = self.session()
        session.ask("/memory pca 3")
        con = self.agent.store.write.return_value.__enter__.return_value
        self.assertEqual(con.execute.call_args.args[1], ("pca", 3, 3))
        session.ask("/memory clear")
        self.assertIn("DELETE", con.execute.call_args.args[0])
        with self.assertRaises(ValueError):
            session.ask("/memory pca 3; confirm")
        self.assertFalse(self.client.calls)

    def test_preference_scoped(self):
        self.agent.store.reader.return_value.__enter__.return_value.execute.return_value.fetchone.return_value = (3,)
        self.session().ask("做PCA")
        self.assertIn("pca_preference", str(self.client.calls[-1]))
        self.session().ask("做质控")
        self.assertNotIn("pca_preference", str(self.client.calls[-1]))
        self.config["harness"]["memory_enabled"] = "false"
        self.session().ask("做PCA")
        self.assertNotIn("pca_preference", str(self.client.calls[-1]))

    def test_sql_namespace(self):
        cursor = MagicMock()
        Statements(cursor, "account_a_").execute("SELECT value FROM agent_preferences WHERE id=?", ("pca",))
        cursor.execute.assert_called_once_with("SELECT value FROM account_a_agent_preferences WHERE id=%s", ("pca",))

    def test_missing_input_is_local(self):
        result = self.session(False).ask("帮我做PCA")
        self.assertEqual(result["reply"]["facts"]["supervisor"]["status"], "needs_input")
        self.assertFalse(self.client.calls)

    def test_history_boundaries(self):
        session = self.session()
        session.ask("什么是亲缘矩阵")
        session.ask("举个例子")
        self.assertIn("亲缘矩阵", str(self.client.calls[-1]))
        session.ask("做PCA")
        self.assertNotIn("亲缘矩阵", str(self.client.calls[-1]))
        session.ask("什么是遗传力")
        session.ask("检查一下本批数据")
        self.assertEqual(list(session.history_numbers), [3, 5])

    def test_explicit_parameter(self):
        self.session().ask("做PCA，保留五个主成分")
        self.agent.store.reader.assert_not_called()

    def test_no_shared_state(self):
        first = self.session(False)
        second = self.session(False)
        a = first.ask("什么是亲缘矩阵")["reply"]["facts"]["supervisor"]
        b = second.ask("你好")["reply"]["facts"]["supervisor"]
        self.assertNotEqual(a["request_id"], b["request_id"])
        self.assertNotIn("亲缘矩阵", str(self.client.calls[-1]))

    def test_web_turn_restore(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.executescript("""
            CREATE TABLE conversations(id TEXT PRIMARY KEY, updated INTEGER, body TEXT);
            CREATE TABLE chat_turns(chat_id TEXT, seq INTEGER, body TEXT, PRIMARY KEY(chat_id,seq));
            CREATE TABLE agent_preferences(id TEXT PRIMARY KEY, value INTEGER);
            INSERT INTO agent_preferences VALUES ('pca', 7);
        """)
        store = self.agent.store
        store.paths.locks = Path(store.root)
        store.reader.return_value = store.write.return_value = db
        chats = Dialogues(self.agent)
        key = chats.create(title="测试")["id"]
        with patch("pig_agent.clients.LLMClient", return_value=self.client):
            chats.send(key, 0, "什么是亲缘矩阵")
            chats.send(key, 1, "/memory")
            chats.send(key, 2, "举个例子")
            self.assertIn("亲缘矩阵", str(self.client.calls[-1]))
            self.assertNotIn("默认 PCA 主成分数为 7", str(self.client.calls[-1]))
            chats.send(key, 3, "/memory clear")
            another = chats.create(title="新会话")["id"]
            answer = chats.send(another, 0, "/memory")["turn"]["reply"]["message"]["answer"]
            self.assertIn("未设置", answer)
            with self.assertRaises(ValueError):
                chats.send(key, 1, "旧请求")
        stored = chats.history(key, 10, 0)["turns"]
        self.assertEqual(stored[2]["reply"]["facts"]["supervisor"]["route"], "knowledge")
