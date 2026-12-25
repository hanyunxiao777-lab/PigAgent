"""使用真实计算产物及确定性的模型响应检查跨轮调度。"""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
from unittest import TestCase

from pig_agent.agent.dialogue.react import Conversation
from pig_agent.agent.evaluate_execution import ExampleAgent, scenario


class Model:
    def __init__(self):
        self.requests = []
        self.tools = []
        self.events = []

    def chat(self, messages, tools):
        prompt = messages[0]["content"]
        calls = []
        if prompt.startswith("你是育种任务主管"):
            self.requests.append(json.loads(messages[1]["content"]))
            obj = dict(intent="COMPARE", route="planning", tasks=[
                dict(agent="quality", goal="检查表型", after=[]),
                dict(agent="modeling", goal="比较模型", after=["quality"])])
        elif "本次允许动作：" in prompt:
            obs = json.loads(messages[1]["content"])
            self.events.append(obs)
            obj = dict(action="finish", verdict="ok", summary="核对完成") if "run" in obs else dict(action="run")
        else:
            names = {t["function"]["name"] for t in tools}
            self.tools.append(names)
            used = {m["tool_call_id"] for m in messages if m["role"] == "tool"}
            for name, params in [("get_run", {}), ("draft_followup", {"option": 0}), ("draft_plan", {"patch": {}})]:
                if name in names and name not in used:
                    calls = [NS(id=name, function=NS(name=name, arguments=json.dumps(params)))]
                    break
            obj = dict(answer="已查询", limitations=[], evidence_ids=[])
        return NS(choices=[NS(message=NS(content=json.dumps(obj), tool_calls=calls))])

    def close(self):
        pass


class FollowUp(TestCase):
    def test_review_boundaries(self):
        from pig_agent.agent.orchestration.followup import resolve, add_checks
        from pig_agent.agent.runtime.run_control import execution_feedback
        step = dict(status="SUCCEEDED", tool_id="fit_model", business={"can_use_downstream": False})
        feedback = execution_feedback(dict(status="PARTIAL", steps={"model": step}))
        turn = NS(feedback=feedback, text="重新试算", intent="REPLAN", roles={"qc":"quality"},
                  dependencies={}, tool_goals={}, session=NS(policy=NS(replan=True, replans=2)))
        tasks = {"qc": "核查"}
        add_checks(turn, tasks)
        add_checks(turn, tasks)
        self.assertEqual(turn.roles, {"qc":"quality", "verify_modeling":"modeling"})
        self.assertEqual(feedback["held"], ["model"])
        feedback["terminal"] = False
        self.assertEqual(resolve(turn, "planning", False), "review")
        feedback["terminal"] = True
        for text in ("不要修改", "如何重新试算", "只对比已有结果", "解释一下"):
            turn.text = text
            self.assertEqual(resolve(turn, "planning", False), "review")

    def test_unavailable_trial_cannot_duplicate_plan(self):
        self.compare("01_growth", False)

    def test_review_then_compare(self):
        self.compare("03_feed", True)

    def test_only_draft_followup(self):
        self.compare("03_feed", True, "只生成模型对比试算草案，不要执行")

    def compare(self, scenario_id, available, prompt="请追加模型试算并对比"):
        with TemporaryDirectory() as tmp:
            agent = ExampleAgent(Path(tmp))
            try:
                agent.store.config["retrieval"]["enabled"] = "false"
                agent.store.config["harness"]["llm_supervisor_enabled"] = "true"
                inputs, sample = scenario(scenario_id)
                plan = agent.draft_plan(dict(sample["settings"], inputs=inputs))
                run = agent.preview(plan["plan_id"])
                self.assertEqual(run["execution_feedback"]["status"], "SUCCEEDED")
                model = Model()
                chat = Conversation(agent, run_id=run["run_id"], client=model)
                chat.checkpoint_scope = ("followup", 0)
                state = chat.ask("只看模型结果，不要重新试算")["reply"]["facts"]["supervisor"]
                self.assertEqual(state["route"], "review")
                self.assertEqual(state["waves"], [["quality"], ["modeling"]])
                self.assertFalse(any({"draft_plan", "draft_followup"} & tools for tools in model.tools))
                self.assertTrue(model.events[0]["execution"]["terminal"])
                self.assertNotIn("animal_ids", json.dumps(model.requests))
                chat.checkpoint_scope = ("followup", 1)
                result = chat.ask(prompt)
                state = result["reply"]["facts"]["supervisor"]
                self.assertEqual(state["route"], "diagnosis", state["tasks"])
                self.assertEqual(model.requests[-1]["prior_decisions"][0]["route"], "review")
                if not available:
                    self.assertNotIn("plan", result)
                    self.assertEqual(agent.store.db.execute("SELECT count(*) FROM plans").fetchone()[0], 1)
                    return
                self.assertEqual(state["status"], "drafted", result["actions"])
                self.assertIn("compare", state["plan_diff"]["add"])
                self.assertIsNone(result["plan"]["run_id"])
                self.assertTrue(state["plan_diff"]["reuse"])
                self.assertGreater(state["ledger"]["calls"], 0)
                resumed = Conversation(agent, run_id=run["run_id"], client=Model())
                resumed.checkpoint_scope = ("followup", 1)
                replay = resumed.ask(prompt)
                self.assertEqual(replay["reply"]["facts"]["model_budget"]["calls"], state["ledger"]["calls"])
                self.assertTrue(replay["reply"]["facts"]["supervisor"]["resumed"])
                self.assertEqual(resumed.plan["plan_id"], result["plan"]["plan_id"])
                self.assertIsNone(resumed.run_id)
                self.assertEqual(agent.store.db.execute("SELECT count(*) FROM plans").fetchone()[0], 2)
                self.assertEqual(agent.get_run(run["run_id"])["status"], "SUCCEEDED")
                self.assertEqual(agent.store.db.execute("SELECT count(*) FROM runs").fetchone()[0], 1)
                trial = agent.preview(result["plan"]["plan_id"])
                self.assertEqual(trial["status"], "SUCCEEDED")
                reviewer = Model()
                follow = Conversation(agent, run_id=trial["run_id"], client=reviewer)
                follow.ask("只比较已有模型，解释评价指标")
                metrics = reviewer.requests[0]["execution"]["trial"]["rows"]
                self.assertGreaterEqual(len(metrics), 2)
                self.assertIn("rmse", metrics[0]["metrics"])
                self.assertFalse(any("draft_plan" in tools for tools in reviewer.tools))
            finally:
                agent.store.db.close()
