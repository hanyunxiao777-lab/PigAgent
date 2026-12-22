import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from types import SimpleNamespace

from pig_agent.agent.evaluate_execution import evaluate, ExampleAgent
from pig_agent.agent.execution import amendment, interpret
from pig_agent.agent.ingestion.library import scenario
from pig_agent.agent.specialists import genomics, modeling, breeding, quality


class Execution(unittest.TestCase):
    def test_no_inferred_denominator(self):
        from pig_agent.agent.execution import Interpretation, grounded_interpretation
        decision = Interpretation(summary="80头中20头缺测", evidence=[2], next_action="review")
        rows = {"ingest":{"tool":"ingest","metrics":{"animals":100}},
                "cohorts":{"tool":"define_cohorts","metrics":{"phenotype_review":{"screened":80,"counts":{"missing":20}}}}}
        result = grounded_interpretation(decision,list(rows),rows)
        self.assertEqual(result["source"], "verified_metrics")
        self.assertIn("100 头",result["summary"])
        self.assertNotIn("80头中",result["summary"])
    def test_ten_examples(self):
        with TemporaryDirectory() as tmp:
            cases = evaluate(Path(tmp), Path(tmp)/"summary.json", False)["cases"]
        self.assertEqual(len(cases),10)
        from benchmark import assess
        benchmark = assess(cases)
        self.assertTrue(benchmark["passed"], benchmark)
        for case in cases:
            runs = case["runs"]
            self.assertEqual(runs[-1]["status"],"SUCCEEDED")
            self.assertFalse(any(r["consistency_events"] for r in runs), case["scenario"])
            self.assertTrue(all(s["evidence"] for s in runs[-1]["steps"].values()))
            for name, step in runs[-1]["steps"].items():
                self.assertEqual(step["fact_status"], "verified", (case["scenario"], name, step))
                self.assertTrue(step["conclusion"], name)
            if case["scenario"] in ("02_sows","10_full_chain"):
                self.assertEqual(runs[0]["status"],"PARTIAL")
                self.assertEqual([s["step"] for s in case["revision"]["changed"]],["replacements"])
                self.assertEqual(case["patch"]["replacements"]["rounding"],"up")
        final = cases[-1]["runs"][-1]["steps"]
        self.assertEqual(final["matching"]["metrics"]["allocated_litters"],8)
        self.assertEqual(final["selection"]["metrics"]["selected_count"],12)
        self.assertEqual(final["compare"]["metrics"]["common_count"],16)
        self.assertIn("验证覆盖", final["compare"]["conclusion"])
        self.assertNotIn("单位未记录", final["compare"]["conclusion"])
        self.assertEqual(final["cohorts"]["verdict"],"warning")

    def test_tool_roles(self):
        for module in (genomics, modeling, breeding, quality):
            with self.assertRaises(ValueError):
                module.execute("ingest",{})

    def test_no_implicit_adjustment(self):
        run = dict(run_id="a",plan_id="b",preview=True,steps={"replacements":{}})
        plan = dict(plan_id="b",request={"replacements":{}},steps={"replacements":{"needs":[]}})
        report = dict(run_id="a",review_steps=["replacements"])
        self.assertFalse(amendment(run,plan,report)["patch"])
        sample = {"settings":{"replacements":{}},"supplement":{"replacements":{"rounding":"up","aggregate":"sum_rounded"}}}
        run["preview"]=False
        self.assertFalse(amendment(run,plan,report,sample)["patch"])

    def test_invalid_evidence_and_tampering(self):
        with TemporaryDirectory() as tmp:
            agent = ExampleAgent(Path(tmp))
            try:
                inputs,sample = scenario("01_growth")
                plan = agent.draft_plan(dict(sample["settings"],inputs=inputs))
                run = agent.preview(plan["plan_id"])
                session = SimpleNamespace(config=agent.store.config)
                with patch("pig_agent.agent.execution.ask", return_value=dict(summary="无依据",evidence=[999],next_action="complete")):
                    self.assertNotIn("interpretation",interpret(session,run))
                Path(run["steps"]["pca"]["artifact"]["path"]).write_text("{}", encoding="utf8")
                with self.assertRaises(ValueError):
                    agent.review_execution(run["run_id"])
            finally:
                agent.store.db.close()
