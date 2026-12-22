from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from pig_agent.agent.evaluate_execution import ExampleAgent, scenario
from pig_agent.agent.workflow.reference import rounded, index_check


class Evidence(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.agent = ExampleAgent(Path(tmp.name))
        self.addCleanup(self.agent.store.db.close)

    def start(self, key):
        inputs, sample = scenario(key)
        plan = self.agent.draft_plan(dict(sample["settings"], inputs=inputs), request_id="test-turn")
        run = self.agent.preview(plan["plan_id"])
        return run, self.agent.evidence(run["run_id"])

    def test_refit(self):
        inputs, sample = scenario("10_full_chain")
        request = dict(sample["settings"], inputs=inputs)
        request["replacements"] = dict(request["replacements"], **sample["supplement"]["replacements"])
        plan = self.agent.draft_plan(request, request_id="test-turn")
        run = self.agent.preview(plan["plan_id"])
        e = self.agent.evidence(run["run_id"])
        self.assertEqual(e["request_id"], "test-turn")
        self.assertEqual(e["lineage"]["model_FCR"]["status"],"unvalidated")
        self.assertTrue(e["lineage"]["model_gblup"]["pca"])
        choice = next(i for i in e["strategies"] if "index" in i["patch"])
        with self.assertRaises(ValueError):
            self.agent.propose_strategy(run["run_id"],"stale",choice["id"])
        plan = self.agent.propose_strategy(run["run_id"],e["id"],choice["id"])
        self.assertIsNone(plan["run_id"])
        self.assertIn("compare",plan["changes"]["reuse"])
        revised = self.agent.preview(plan["plan_id"])
        self.assertEqual(revised["status"],"SUCCEEDED")
        after = self.agent.evidence(revised["run_id"])
        self.assertEqual(after["strategy"]["evidence"], e["id"])
        self.assertEqual(after["nodes"]["matching"]["status"], "SUCCEEDED")
        self.assertEqual(after["nodes"]["compare"]["artifact"],e["nodes"]["compare"]["artifact"])
        refit = next(k for k,v in after["lineage"].items() if v["status"]=="refit")
        self.assertEqual(after["lineage"][refit]["links"][0]["added"],16)
        self.assertNotIn("metrics",after["lineage"][refit])
        self.assertIn(refit,after["nodes"]["selection"]["models"])

    def test_unexpanded_and_tamper(self):
        run, e = self.start("05_meat")
        item = e["strategies"][0]
        p = self.agent.propose_strategy(run["run_id"], e["id"], item["id"])
        after = self.agent.evidence(self.agent.preview(p["plan_id"])["run_id"])
        self.assertIn("same_protocol", [v["status"] for v in after["lineage"].values()])
        with self.agent.store.change(run["run_id"]) as current:
            current["steps"]["compare"]["summary"]["common_count"] += 1
        with self.assertRaises(ValueError):
            self.agent.evidence(run["run_id"])

    def test_hand_calculated(self):
        self.assertEqual(rounded(25, "10%", "nearest"),3)
        self.assertEqual(rounded(100, .07, "up"),7)
        self.assertEqual(rounded(9, "30%", "down"),2)
        args = dict(cohorts={"cohorts":{"index_base":["a","b","c"],"candidate":["a","b"]}},
                    evaluations={"T":{"estimates":{"a":1,"b":2,"c":3}}},weights={"T":-2})
        row = dict(index_scores={"a":-2,"b":-4}, ranks={"a":1,"b":2})
        self.assertTrue(index_check(row,args))
        row["ranks"]={"a":2,"b":1}
        self.assertFalse(index_check(row,args))

    def test_no_winner(self):
        from pig_agent.agent.evidence import strategies
        plan = dict(request={},steps={"compare":{"needs":[]}}, plan_hash="test")
        run = dict(steps={"compare":{"tool_id":"compare_models"}}, run_id="test")
        for scores in ((.7,.7),(-.3,-.1),(.9,None)):
            models = {str(i):dict(trait="BW",metrics=dict(correlation=r)) for i,r in enumerate(scores)}
            choices = strategies(plan,run,models,{},dict(patch={}))
            self.assertEqual(len(choices),1)
            self.assertFalse(choices[0]["patch"])

    def test_approval_rechecks_original(self):
        run, e = self.start("05_meat")
        p = self.agent.propose_strategy(run["run_id"],e["id"],e["strategies"][0]["id"])
        Path(run["steps"]["compare"]["artifact"]["path"]).write_text("{}",encoding="utf8")
        with self.assertRaises(ValueError):
            self.agent.preview(p["plan_id"])
        self.assertIsNone(self.agent.get_plan(p["plan_id"])["run_id"])
