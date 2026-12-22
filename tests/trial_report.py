"""本地三个预览场景的并行候选评测，不连接在线业务队列。"""
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))

from pig_agent.agent.evaluate_execution import ExampleAgent, scenario


def evaluate():
    rows = []
    with TemporaryDirectory() as tmp:
        agent = ExampleAgent(Path(tmp))
        try:
            for key in ("03_feed","05_meat","10_full_chain"):
                inputs, sample = scenario(key)
                if key == "10_full_chain":
                    sample["settings"]["replacements"].update(sample["supplement"]["replacements"])
                plan = agent.draft_plan(dict(sample["settings"],inputs=inputs))
                base = agent.preview(plan["plan_id"])
                initial = agent.evidence(base["run_id"])
                trial = agent.trial_plan(base["run_id"], initial["id"], "rmse")
                run = agent.preview(trial["plan_id"])
                result = agent.evidence(run["run_id"])
                if run["status"]!="SUCCEEDED" or len(result["trial"]["rows"])!=5:
                    raise RuntimeError(key)
                rows.append(dict(case=key, preview=True, supplement=key=="10_full_chain",
                    waves=run["waves"],status=run["status"], trial=result["trial"]))
        finally:
            agent.store.db.close()
    return rows


if __name__=="__main__":
    output = evaluate()
    (ROOT/"docs/trial-results.json").write_text(json.dumps(output,ensure_ascii=False,indent=2)+"\n",encoding="utf8")
    for item in output:
        trial=item["trial"]
        top=trial["rows"][0]
        print(item["case"],trial["common"],trial["unit"],trial["winner"],top["metrics"],trial["warnings"])
