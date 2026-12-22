"""从项目根目录运行 python -m unittest discover -s tests，或 python tests/benchmark.py。"""
import json
from pathlib import Path
import sys
import unittest
from time import perf_counter
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))


def assess(cases):
    baseline = json.loads((ROOT/"tests/breeding_baseline.json").read_text(encoding="utf8"))
    goals = baseline.pop("cases")
    if {c["scenario"] for c in cases} != set(goals) or len(goals)!=len(cases):
        raise ValueError("基准场景集合不一致")
    checks = failed = 0
    results = []
    for case in cases:
        name = case["scenario"]
        last = case["runs"][-1]
        errors = []
        for path, expected in goals[name].items():
            node, key = path.split(".")
            actual = last["steps"].get(node,{}).get("metrics",{}).get(key)
            checks += 1
            if actual != expected:
                errors.append(dict(path=path,expected=expected,actual=actual))
                failed += 1
        verified = sum(s["fact_status"]=="verified" for s in last["steps"].values())
        results.append(dict(scenario=name, status=last["status"], ms=case["ms"],
            conflicts=sum(len(r["consistency_events"]) for r in case["runs"]),
            steps=len(last["steps"]), verified=verified, deviations=errors))
    return dict(**baseline, total=checks, deviations=failed, cases=results,
        passed=not failed and all(r["status"]=="SUCCEEDED" and not r["conflicts"]
            and r["steps"]==r["verified"] for r in results))


if __name__ == "__main__":
    from pig_agent.agent.evaluate_execution import evaluate
    started = perf_counter()
    with TemporaryDirectory() as tmp:
        report = assess(evaluate(Path(tmp),Path(tmp)/"run.json",False)["cases"])
    groups = {
        "recover": ["test_metric_recovery","test_wrong_training_identity","test_decision_recovery","test_pair_constraint"],
        "isolate": ["test_persistent_index_failure"],
    }
    from test_consistency import Consistency
    from test_evidence import Evidence
    groups["lineage_reference"] = unittest.defaultTestLoader.getTestCaseNames(Evidence)
    for key, names in groups.items():
        cls = Evidence if key == "lineage_reference" else Consistency
        result = unittest.TextTestRunner().run(unittest.TestSuite(cls(n) for n in names))
        report[key] = dict(tests=result.testsRun, failures=len(result.failures)+len(result.errors), skipped=len(result.skipped))
        report["passed"] &= result.wasSuccessful() and not result.skipped
    report["seconds"] = round(perf_counter()-started,2)
    target = Path(sys.argv[1]) if len(sys.argv)>1 else ROOT/"docs/benchmark-results.json"
    target.write_text(json.dumps(report,ensure_ascii=False,indent=2)+"\n",encoding="utf8")
    print(target, report["passed"],report["total"],report["seconds"])
    raise SystemExit(0 if report["passed"] else 1)
