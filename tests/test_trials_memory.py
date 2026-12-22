from concurrent.futures import ThreadPoolExecutor
from configparser import ConfigParser
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from time import time
from unittest import TestCase
from unittest.mock import patch

from pig_agent.agent.evaluate_execution import ExampleAgent, scenario
from pig_agent.agent.harness.governance import Allowance, expired, police
from pig_agent.agent.harness.professional import recall, save, learn, command, hints
from pig_agent.agent.trials import rank


class Integration(TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.agent = ExampleAgent(Path(temp.name))
        self.store = self.agent.store
        self.addCleanup(self.store.db.close)
        self.bound = dict(dataset="DS_000001",version="V001",preview=True)

    def test_parallel(self):
        inputs, sample = scenario("05_meat")
        plan = self.agent.draft_plan(dict(sample["settings"],inputs=inputs))
        run = self.agent.preview(plan["plan_id"])
        evidence = self.agent.evidence(run["run_id"])
        with self.assertRaises(ValueError):
            self.agent.trial_plan(run["run_id"],"stale")
        trial = self.agent.trial_plan(run["run_id"],evidence["id"],"rmse")
        self.assertIsNone(trial["run_id"])
        self.assertIn("qc",trial["changes"]["reuse"])
        result = self.agent.preview(trial["plan_id"])
        self.assertEqual(result["status"],"SUCCEEDED")
        self.assertEqual(len(result["waves"][0]),3)
        self.assertEqual(result["waves"][-1],["compare"])
        data = self.agent.evidence(result["run_id"])
        contest = data["trial"]
        self.assertEqual(contest["common"],24)
        self.assertEqual(len(contest["rows"]),5)
        self.assertEqual(contest["winner"],contest["rows"][0]["step"])
        self.assertEqual(contest["rows"][0]["metrics"]["rmse"], min(r["metrics"]["rmse"] for r in contest["rows"]))
        self.assertIn("rmse",data["strategies"][0]["reason"])
        item = learn(self.agent,result["run_id"])
        context = dict(dataset=data["dataset"],version=data["version"],preview=True)
        self.assertEqual(item["value"]["objective"],"rmse")
        self.assertEqual({r["kind"] for r in recall(self.store,context)},{"decision","experience"})
        self.assertFalse(recall(self.store,dict(context,preview=False)))
        self.assertFalse(recall(self.store,dict(context,version="V002")))
        session = SimpleNamespace(agent=self.agent, request=trial["request"],plan=trial,
                                  policy=SimpleNamespace(memory=True))
        self.assertEqual(len(hints(session)),2)
        Path(result["steps"]["compare"]["artifact"]["path"]).write_text("{}",encoding="utf8")
        self.assertFalse(hints(session))

    def test_memory(self):
        s = SimpleNamespace(agent=self.agent,plan=None,request=None)
        command(s,"/memory metric mae")
        command(s,"/memory metric rmse")
        self.assertEqual(len(recall(self.store,{},True)),2)
        current=recall(self.store,{})[0]
        self.assertEqual(current["revision"],2)
        self.assertEqual(current["value"],"rmse")
        command(s,"/memory forget "+current["id"])
        self.assertFalse(recall(self.store,{}))
        item=save(self.store,self.bound,"farm","trait","FCR")
        self.assertTrue(recall(self.store,dict(self.bound,version="V002")))
        self.assertFalse(recall(self.store,dict(self.bound,dataset="DS_000002")))
        with patch("pig_agent.agent.harness.professional.time",return_value=item["expires"]+1):
            self.assertFalse(recall(self.store,self.bound))
        self.assertFalse(recall(SimpleNamespace(root=self.store.root/"other"), self.bound))
        with self.assertRaises(ValueError):
            command(s,"/memory metric rmse; confirm")

    def test_single_preview(self):
        inputs,sample = scenario("03_feed")
        plan = self.agent.draft_plan(dict(sample["settings"],inputs=inputs))
        run = self.agent.preview(plan["plan_id"])
        start = self.agent.evidence(run["run_id"])
        self.assertEqual(start["trial"]["holdout"],16)
        draft = self.agent.trial_plan(run["run_id"], start["id"],"mae")
        from statistics import fmean
        animals = self.agent.query_results(run["run_id"],"cohorts")["trait_records"]["FCR"]["animals"]
        held = draft["request"]["compare"]["targets"]
        train = set(self.agent.query_results(run["run_id"],"model_feed")["train_ids"])-set(held)
        center = fmean(animals[k]["value"] for k in train)
        for k,v in held.items():
            self.assertAlmostEqual(v,animals[k]["value"]-center)
        run = self.agent.preview(draft["plan_id"])
        final = self.agent.evidence(run["run_id"])
        self.assertEqual(final["trial"]["common"],16)
        self.assertEqual(final["trial"]["objective"],"mae")
        self.assertEqual(len(final["trial"]["rows"]),5)
        self.assertTrue(all(len(w)<=3 for w in run["waves"]))

    def test_candidate_budget(self):
        inputs,sample=scenario("05_meat")
        with patch.dict("os.environ",PIGAGENT_HARNESS_MAX_CANDIDATES="1"):
            with self.assertRaisesRegex(ValueError,"候选"):
                self.agent.draft_plan(dict(sample["settings"],inputs=inputs))

    def test_concurrent_budget(self):
        cfg=ConfigParser()
        cfg["harness"]={"max_llm_calls":"3","max_turn_tokens":"10000","max_response_tokens":"100"}
        budget=Allowance(cfg)
        def reserve(i):
            try:
                return budget.reserve([],[])
            except RuntimeError:
                return None
        with ThreadPoolExecutor(max_workers=8) as pool:
            entries=[r for r in pool.map(reserve,range(8)) if r]
        self.assertEqual(len(entries),3)
        for r in entries:
            budget.settle(r,dict(input_tokens=24,output_tokens=28))
        self.assertEqual(budget.report()["tokens"],156)
        self.assertEqual(budget.report()["reserved"],0)
        with self.assertRaises(RuntimeError):
            Allowance(cfg).reserve(["x"*12000],[])

    def test_compute_limits(self):
        run=dict(limits=dict(seconds=200,step_seconds=10,attempts=1),confirmed_at=time(),
                 steps=dict(a=dict(status="SUCCEEDED",attempt=1),b=dict(status="READY")))
        self.assertTrue(expired(run,dict(started_at=time()-20)))
        police(run)
        self.assertEqual(run["steps"]["b"]["status"],"BLOCKED")
        self.assertEqual(run["steps"]["a"]["status"],"SUCCEEDED")
        self.assertEqual(len(run["budget_events"]),1)
