import unittest

from pig_agent.agent.execution import feedback, grounded_interpretation, Interpretation
from pig_agent.agent.facts import cited_text, fraction, statement, preflight


class Facts(unittest.TestCase):
    def test_ratio(self):
        self.assertEqual(fraction(2, 3), "2/3（66.67%）")
        for args in [(1, 0), (3, 2), (True, 2), (-1, 1), (2, 3, .6)]:
            with self.subTest(args=args), self.assertRaises(ValueError):
                fraction(*args)

    def test_units(self):
        m = dict(matches_count=2, allocated_litters=5, remaining=1, target_litters=6,
                 used_males=1, used_females=2)
        self.assertIn("匹配 2 对，分配 5 窝", statement("match_pairs", m))
        with self.assertRaises(ValueError):
            statement("match_pairs", dict(m, remaining=2))
        with self.assertRaises(ValueError):
            statement("select_animals", dict(selected_count=8, 公_selected=2, 母_selected=5))

    def test_models(self):
        row = dict(model_id="A", covered=8, coverage=.8, mae=.4, rmse=.5, correlation=-.3)
        def compare(**changes):
            return statement("compare_models", dict(common_count=6, validation_count=10,
                             trait_code="BW", unit="kg", metrics=[dict(row, **changes)]))
        for part in ("6 头", "8/10", "MAE 0.4 kg", "相关系数 -0.3"):
            self.assertIn(part, compare())
        self.assertIn("相关系数不可用", compare(correlation=None))
        for change in [dict(covered=5, coverage=.5), dict(coverage=.6), dict(correlation=1.1),
                       dict(mae=-1), dict(rmse=.2), dict(rmse=float("nan"))]:
            with self.subTest(change=change), self.assertRaises(ValueError):
                compare(**change)

    def test_isolated_failure(self):
        run = dict(run_id="test", preview=True, status="SUCCEEDED", steps={
            name: dict(status="SUCCEEDED", tool_id=name) for name in ("ingest", "genotype_qc")})
        brief = dict(diagnostics=[], steps=dict(ingest=dict(summary=dict(animals=20)),
            genotype_qc=dict(summary=dict(samples=21, input_samples=20, variants=4, input_variants=8))))
        report = feedback(run, brief)
        self.assertEqual(report["review_steps"], ["genotype_qc"])
        self.assertEqual(report["steps"]["genotype_qc"]["fact_status"], "invalid")
        decision = Interpretation(summary="保留率105%，21头", evidence=[1], next_action="review")
        text = grounded_interpretation(decision, list(run["steps"]), report["steps"])["summary"]
        self.assertIn("20 头", text)
        self.assertNotIn("105", text)
        self.assertIn("隐藏", text)

    def test_knowledge(self):
        evidence = {1: "样本共 2100 头。"}
        self.assertTrue(cited_text("样本共 2100 头[1]。", evidence))
        for text in ("100 头[1]", "样本共 2100 窝[1]", "样本共 2100 头", "九头[1]"):
            self.assertFalse(cited_text(text, evidence))

    def test_preflight(self):
        text = preflight({"quality": dict(screened=80, counts={"missing":20}, model_review="25%")})
        self.assertIn("20 条观测", text)
        self.assertNotIn("%", text)
