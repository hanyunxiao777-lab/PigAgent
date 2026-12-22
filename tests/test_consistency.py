from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from pig_agent.agent.evaluate_execution import ExampleAgent
from pig_agent.agent.ingestion.library import scenario
from pig_agent.agent.runtime.adapters import compute
from pig_agent.agent.dialogue.react import safe_run
from pig_agent.agent.workflow.consistency import decision_warning


class Consistency(TestCase):
    def test_evidence_binding(self):
        steps = {"compare": dict(tool_id="compare_models", status="SUCCEEDED",
                 summary={"validation_by_run": {"winner":.8, "other":.3}},
                 review={"min_best_correlation":.5})}
        def warning(run):
            return decision_warning(steps, {"summary":{"decision_models":[run]}})
        self.assertFalse(warning("winner"))
        self.assertIn("低于", warning("other"))
        self.assertIn("未直接", warning("refit"))

    def test_preflight_conflict(self):
        from types import SimpleNamespace
        from pig_agent.agent.orchestration.review import adjudicate, verified_context
        job = SimpleNamespace(info={"summary":{"traits":{"BW":{"valid":10}}}}, text="表型")
        row = dict(counts={}, screened=12, import_checks={}, verdict="ok", review="已通过")
        adjudicate("quality", job, row)
        self.assertEqual(row["verdict"], "replan")
        self.assertNotIn("screened", row)
        self.assertEqual(verified_context({"a":dict(review="警告",model_review="通过")}),
                         {"a":dict(review="警告")})

    def simulate(self, scenario_id, tool, mutate, persistent=False):
        calls = []
        def faulty(name, args):
            calls.append(name)
            result = compute(name, args)
            if name == tool and (persistent or calls.count(name) == 1):
                mutate(result)
            return result
        with TemporaryDirectory() as tmp, patch("pig_agent.agent.runtime.adapters.compute", faulty):
            agent = ExampleAgent(Path(tmp))
            try:
                inputs, sample = scenario(scenario_id)
                plan = agent.draft_plan(dict(sample["settings"], inputs=inputs))
                run = agent.preview(plan["plan_id"])
                self.assertEqual(calls.count(tool), 2)
                events = safe_run(run)["execution_report"]["consistency_events"]
                self.assertEqual(events[0]["action"], "recompute")
                self.assertTrue(events[0]["sources"])
                self.assertTrue(events[0]["rejected"])
                self.assertEqual(len(events), 2 if persistent else 1)
                return run, events, calls
            finally:
                agent.store.db.close()

    def test_metric_recovery(self):
        def wrong(r):
            next(iter(r["comparison"].values()))["mae"] += .01
        run, events, calls = self.simulate("05_meat", "compare_models", wrong)
        self.assertEqual(events[0]["code"], "METRICS")
        self.assertEqual(run["status"], "SUCCEEDED")
        self.assertEqual(calls.count("genotype_qc"), 1)

    def test_wrong_training_identity(self):
        def wrong(r):
            r["train_ids"][0] = "unrelated"
        run, events, calls = self.simulate("03_feed", "fit_model", wrong)
        self.assertEqual(events[0]["code"], "TRAIN_SCOPE")
        self.assertEqual(run["status"], "SUCCEEDED")

    def test_persistent_index_failure(self):
        def wrong(r):
            r["index_scores"][next(iter(r["index_scores"]))] += 1
        run, events, calls = self.simulate("07_index", "compute_index", wrong, True)
        self.assertEqual(events[-1]["action"], "blocked")
        self.assertIn("selection", events[-1]["affected"])
        self.assertNotIn("select_animals", calls)
        self.assertNotIn("artifact", run["steps"]["index"])
        self.assertEqual(run["steps"]["qc"]["status"], "SUCCEEDED")

    def test_decision_recovery(self):
        run, events, calls = self.simulate("08_mating", "match_pairs", lambda r: r["matches"].pop())
        self.assertEqual(events[0]["code"], "DECISION")
        self.assertEqual(run["status"], "SUCCEEDED")
        self.assertEqual(calls.count("score_pairs"), 1)

    def test_pair_constraint(self):
        def bad(r):
            r["matches"][0]["relationship"] = 2
        run, events, _ = self.simulate("08_mating", "match_pairs", bad)
        self.assertEqual(events[0]["code"], "PAIR_RULE")
        self.assertEqual(run["status"], "SUCCEEDED")
