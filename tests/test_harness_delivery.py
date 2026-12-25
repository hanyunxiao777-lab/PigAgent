from configparser import ConfigParser
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace as NS
from unittest import TestCase
from unittest.mock import Mock

from pig_agent.agent.contracts import TrialChoice
from pig_agent.agent.harness.delivery import TaskContract
from pig_agent.agent.harness.policy import Policy, Budget
from pig_agent.clients.structured_output import decode
from pig_agent.clients.model_profile import ModelProfile


class DeliveryTests(TestCase):
    def setUp(self):
        cfg = ConfigParser()
        self.session = NS(run_id="bound", policy=Policy(cfg))
        self.contract = TaskContract.build(self.session, "先检查表型质量，再追加模型对比试算，生成草案")

    def test_transitive_quality_gate(self):
        roles = dict(q="quality", g="genomics", m="modeling")
        self.assertTrue(self.contract.valid_order(roles, dict(q=[], g=["q"], m=["g"])))
        self.assertNotIn("quality",TaskContract.build(self.session,"先做芯片质控，再做 PCA").required)

    def test_disagreement_is_not_passed_as_warning(self):
        from pig_agent.agent.orchestration.review import adjudicate
        result = dict(verdict="blocked", hits=1, verification={"sections":["a"]})
        adjudicate("knowledge",NS(text="检查"),result)
        self.assertEqual(result["verdict"],"replan")
        self.assertTrue(result["disagreement"]["checked"])

    def test_replan_preserves_quality_order(self):
        from pig_agent.agent.orchestration.replanning import amend
        turn = NS(session=NS(harness=NS(contract=self.contract)), requests={"q":"检查","m":"比较"},
                  roles={"q":"quality","m":"modeling"}, dependencies={"q":[],"m":["q"]}, tool_goals={})
        plan = ("planning", {"q":"检查","m":"比较","x":"提前比较"},
                {"q":["x"],"x":[],"m":["q"]}, {**turn.roles,"x":"modeling"}, {})
        self.assertFalse(amend(turn, {"q","m"}, plan, set(), {"quality","modeling"}))
        self.assertNotIn("x",turn.requests)

    def test_authorized_replay(self):
        from pig_agent.agent.dialogue.react import Conversation
        from pig_agent.agent.state import PlanNotFound
        ctx = NS(run_id=None, policy=self.session.policy, authorization={"goal":"pca"},
                 agent=Mock(), checkpoint_scope=("chat",1), request={"goal":"pca"})
        ctx.agent.get_plan.side_effect = PlanNotFound()
        self.assertIsNone(Conversation._authorized_receipt(ctx,"/plan"))
        ctx.agent.get_plan.side_effect = None
        ctx.agent.get_plan.return_value = dict(request_id=ctx.draft_identity["request_id"],
                                              request=ctx.request,run_id="run")
        with self.assertRaises(ValueError):
            Conversation._authorized_receipt(ctx,"不同的内容")
        from unittest.mock import patch
        with patch("pig_agent.agent.dialogue.react.reply_card"):
            self.assertIn("run", Conversation._authorized_receipt(ctx,"/plan"))
        ctx.agent.draft_plan.assert_not_called()
        ctx.agent.confirm_plan.assert_not_called()

    def test_prohibition_is_scoped(self):
        self.assertTrue(TaskContract.build(self.session,"请只给我一份 PCA 草案").draft_only)
        for text in ("只生成模型对比试算草案，不要执行", "帮我把两种方法都算一遍，等我确认"):
            contract = TaskContract.build(self.session, text)
            self.assertTrue(contract.draft_only)
            self.assertFalse(contract.read_only)
            self.assertEqual(contract.required, ("comparison_draft",))
        contract = TaskContract.build(self.session,"请先质控再比较两个模型，给我一份草案")
        self.assertTrue(contract.quality_first)
        self.assertEqual(contract.required, ("quality","comparison_draft"))
        self.assertTrue(TaskContract.build(self.session,"不要生成比较草案").read_only)

    def test_missing_objectives_never_mask_block(self):
        unknown = TaskContract((), False, "standard")
        result = dict(reply=dict(facts={}))
        self.assertEqual(unknown.evaluate(result,{})["status"], "NEEDS_ACTION")
        self.assertEqual(unknown.evaluate(result,{"a":dict(status="blocked")})["status"], "BLOCKED")
        self.assertEqual(unknown.evaluate(result,{"a":dict(status="blocked"),
            "b":dict(status="checked",verdict="ok")})["status"], "PARTIAL")

    def test_semantic_constraints_are_grounded(self):
        base = TaskContract((), False, "standard")
        plan = dict(route="planning",specification=dict(operation="draft",
                    deliverables=["comparison_draft"],constraints=["固定验证集","伪造的授权"]))
        updated = base.semantic(plan,"固定验证集，给个备选")
        self.assertEqual(updated.constraints, ("固定验证集",))
        self.assertEqual(updated.required, ("comparison_draft",))
        plan["specification"] = dict(operation="read", release=["固定验证集"])
        self.assertEqual(updated.semantic(plan,"继续").constraints,updated.constraints)
        self.assertFalse(updated.semantic(plan,"解除固定验证集").constraints)

    def test_atomic_quota(self):
        budget = Budget(self.session.policy, Mock())
        prior = budget.policy.session_replans - 1
        with ThreadPoolExecutor(4) as pool:
            granted = list(pool.map(lambda n: budget.claim_replan(prior), range(10)))
        self.assertEqual(sum(granted),1)

    def test_tool_budget_is_shared(self):
        from pig_agent.agent.harness.governance import Allowance
        config = ConfigParser()
        config.read_dict({"harness":{"max_turn_tool_calls":"2","max_calls_per_tool":"1"}})
        meter = Allowance(config)
        self.assertTrue(meter.take_tool("get_run"))
        self.assertFalse(meter.take_tool("get_run"))
        self.assertTrue(meter.take_inspection("phenotype"))
        self.assertFalse(meter.take_tool("draft_plan"))

    def test_parallel_ledger(self):
        from pig_agent.agent.harness.turn_ledger import merge
        a = dict(calls=1, stages={"quality":1}, repairs={})
        b = dict(calls=2, stages={"quality":1,"modeling":1}, repairs={"decision":1})
        self.assertEqual(merge(a,b),b)
        self.assertEqual(merge(b,a),b)
        self.assertEqual(merge(b,b),b)

    def test_advice_scope(self):
        from pig_agent.agent.orchestration.followup import advice
        execution = dict(owned=["t"],held=["t"], options={"0":"compare"})
        self.assertIsNone(advice("modeling",dict(action="accept",steps=["t"]),execution))
        self.assertIsNone(advice("modeling",dict(action="compare",option=0,steps=["other"]),execution))
        self.assertIsNone(advice("modeling",dict(action="revise",option=0,steps=["t"]),execution))
        self.assertTrue(advice("modeling",dict(action="compare",option=0,steps=["t"]),execution))

    def test_only_unambiguous_json(self):
        def read(s):
            return decode(NS(content=s, tool_calls=[]))
        self.assertEqual(read("</think>\x60\x60\x60json\n{\"a\":1}\n\x60\x60\x60"), {"a":1})
        for raw in ('{}{}', '{"action":"run","action":"finish"}', '{}\\n理由', '<tool_call>{}'):
            with self.assertRaises(ValueError):
                read(raw)

    def test_unknown_endpoint(self):
        cfg = ConfigParser()
        profile = ModelProfile.read(cfg, "llm", "qwen4-35b", "https://example.org")
        self.assertEqual(profile.options({"type":"object"}), {})
        for mode in ("json_object", "json_schema", "tool"):
            profile = ModelProfile(mode,"",False)
            self.assertTrue(profile.options({"type":"object"}))
            self.assertFalse(profile.options(None))

    def test_plan_conflict(self):
        plan = dict(intent="CREATE",route="planning",tasks=[dict(agent="modeling")])
        self.assertTrue(self.contract.check_plan(plan))
        plan["intent"] = "COMPARE"
        self.assertTrue(self.contract.check_plan(plan))
        plan["tasks"].append(dict(agent="quality"))
        self.assertTrue(self.contract.check_plan(plan))
        plan["tasks"][0]["after"] = ["quality"]
        self.assertFalse(self.contract.check_plan(plan))

    def test_no_read_escalation(self):
        for text in ["只比较已有试算结果", "不要追加试算，只看结果", "如何重新比较模型？"]:
            contract = TaskContract.build(self.session, text)
            self.assertTrue(contract.read_only)
            self.assertNotIn("comparison_draft", contract.required)

    def test_completion_requires_receipt(self):
        result = dict(reply=dict(facts={},plan_id="p",status="AWAITING_CONFIRMATION"))
        tasks = dict(qc=dict(agent="quality",status="checked",verdict="warning"))
        self.assertEqual(self.contract.evaluate(result, tasks)["status"], "PARTIAL")
        result["plan"] = dict(plan_id="p", changes=dict(compute=["qc"]))
        self.assertEqual(self.contract.evaluate(result, tasks)["missing"], ["comparison_draft"])
        result["plan"]["changes"]["compute"].append("compare")
        self.assertEqual(self.contract.evaluate(result, tasks)["status"], "WAITING_APPROVAL")

    def test_budget_denial_is_not_success(self):
        contract = TaskContract((), True, "review")
        result = dict(reply=dict(facts={}), budget_exhausted=True)
        self.assertEqual(contract.evaluate(result, {}, denied=True)["status"], "BUDGET_EXHAUSTED")

    def test_parallel_repair_limits(self):
        budget = Budget(self.session.policy, Mock())
        with ThreadPoolExecutor(5) as pool:
            granted = list(pool.map(lambda n: budget.repair("output", "quality", "JSON"), range(10)))
        self.assertEqual(sum(granted), 2)
        self.assertTrue(budget.repair("decision", "supervisor", "INTENT"))
        self.assertFalse(budget.repair("completion", "react", "MISSING"))

    def test_choice_is_not_authorization(self):
        with self.assertRaises(ValueError):
            TrialChoice.model_validate(dict(action="draft_followup",option=0,authorize=True))
        with self.assertRaises(ValueError):
            TrialChoice.model_validate(dict(action="draft_followup",option=1))
