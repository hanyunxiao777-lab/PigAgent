import unittest

from pydantic import ValidationError

from pig_agent.agent.contracts import ACTION, Correction, Issue, TOOLS, build_report, tool_args
from pig_agent.agent.dialogue.react import TOOLS as EXPOSED, parse_answer
from pig_agent.agent.orchestration.reasoning import validate


class Contracts(unittest.TestCase):
    def test_scope(self):
        task = dict(agent="genomics", goal="PCA", goals=["pca"], after=[])
        self.assertIsNotNone(validate(dict(route="inspect", tasks=[task])))
        for extra in (dict(goals=["mating"]),dict(authorization=True),dict(goals=["pca","pca"])):
            self.assertIsNone(validate(dict(route="inspect", tasks=[task | extra])))

    def test_action(self):
        for action in (dict(action="run", name="confirm_plan"),dict(action="finish", verdict="ok"),
                       dict(action="finish", verdict="ok", summary="  ")):
            with self.assertRaises(ValidationError):
                ACTION.validate_python(action)

    def test_every_tool_registered(self):
        self.assertEqual(set(TOOLS), {t["function"]["name"] for t in EXPOSED})
        for name, args in (("get_run", {"run_id":"other"}),("check_requirements",{"goal":"publish"}),
                           ("draft_plan",{"goals":["pca"],"patch":{"authorization":{}}}),
                           ("draft_plan",{"goals":["pca"],"patch":{"pca":{"n_components":True}}})):
            with self.assertRaises(ValidationError):
                tool_args(name,args,True)
        valid = dict(goals=["pca"],patch={"pca":{"n_components":3}})
        self.assertEqual(tool_args("draft_plan",valid,True),valid)

    def test_evidence(self):
        with self.assertRaises(ValueError):
            parse_answer('{"answer":"[1]","limitations":[],"evidence_ids":[true]}',1)
        with self.assertRaises(ValueError):
            parse_answer('{"answer":"[2]","limitations":[],"evidence_ids":[1]}',2)

    def test_correction(self):
        issue = dict(kind="missing",animal="001",trait="BW",table=1,row=2,column="BW",raw="",advice="核实")
        with self.assertRaises(ValidationError):
            Issue.model_validate(issue | {"kind":"outlier"})
        patch = dict(id="a"*32,issue=issue,value=1.2,old=None,base=dict(dataset_id="DS",version_id="V001"),
                     snapshot="a"*64,proposed="b"*64,review={})
        Correction.model_validate(patch)
        for extra in (dict(value=float("nan")),dict(approved=True),dict(proposed="a"*64)):
            with self.assertRaises(ValidationError):
                Correction.model_validate(patch | extra)

    def test_report(self):
        result = build_report("abc", dict(genomics=dict(status="checked",verdict="ok",review="可用",
                              usable_goals=["pca"],model_review="未核验的文本"),breeding=dict(status="blocked")))
        self.assertEqual(result["counts"], {"ok":1,"blocked":1})
        self.assertNotIn("未核验的文本",str(result))
        self.assertEqual(result["findings"][0]["evidence_ref"], "supervisor.blocked")
