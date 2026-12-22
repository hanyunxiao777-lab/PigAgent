"""只读样例评测。使用应用实际配置，禁止将预检冒充模型成功。"""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from pig_agent.agent.dialogue.react import Conversation
from pig_agent.agent.ingestion.inspection import inspect
from pig_agent.agent.specialists.quality import audit
from pig_agent.agent.specialists import genomics, modeling, breeding
from pig_agent.agent.workflow.requirements import requirements
from pig_agent.config import load_config, setting
from pig_agent.clients.llm import LLMClient


def evaluate():
    config = load_config()
    missing = [k for k in ("model", "base_url") if not setting(config, "llm", k, "").strip()]
    report = {"model": setting(config, "llm", "model", ""), "missing": missing, "cases": []}
    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        store = SimpleNamespace(root=root, config=config, paths=SimpleNamespace(
            weights_file=root / "weights.json", knowledge=root / "knowledge"))
        agent = SimpleNamespace(store=store, catalog=SimpleNamespace(read=inspect),
                                inspect_dataset=lambda inputs: inspect(inputs)[1])
        for scenario in ("01_growth", "04_quality"):
            inputs = json.loads(Path("examples/scenarios", scenario, "task.json").read_text(encoding="utf8"))["inputs"]
            data, info = inspect(inputs)
            request = {"inputs": inputs}
            job = SimpleNamespace(data=data, info=info, text="PCA、模型筛选、选配",
                check=lambda goal: requirements(agent, request, goal, inspected=(data, info)))
            qc = audit(data)
            case = dict(scenario=scenario, animals=data["summary"]["animals"], snapshot=info["dataset_snapshot_id"],
                        findings=qc["counts"], screened=qc["screened"], matched=genomics.run(job)["matched"],
                        traits=len(modeling.run(job)["traits"]), mating_checks=len(breeding.run(job)["checks"]))
            report["cases"].append(case)
            session = None
            try:
                with LLMClient(config, max_retries=0) as client:
                    session = Conversation(agent, request=request, client=client)
                    session.checkpoint_scope = (scenario, 0)
                    reply = session.ask("只读检查，不起草方案。请并行独立检查五项，即使某项缺数据也分别返回："
                                        "解释遗传力、表型质控、PCA条件、模型筛选、选配条件。")["reply"]
                    state = reply["facts"]["supervisor"]
                    case["trace"] = {k: session.last_trace[k] for k in
                                     ("llm_calls", "ms", "input_tokens", "output_tokens")}
                    expected = {"knowledge","quality","genomics","modeling","breeding"}
                    case.update(planner=state["planner"], waves=state["waves"], tasks=state["tasks"],
                                model_verdicts={k:v.get("model_verdict") for k,v in state["results"].items()},
                                reviews={k:v.get("review") for k,v in state["results"].items()},
                                replans=state["replans"],blocked=state["blocked"],
                                tool_goals=state["tool_goals"],
                                actions={k:v.get("actions") for k,v in state["results"].items()},
                                answer=reply["message"]["answer"], verdicts={k:v.get("verdict") for k,v in state["results"].items()})
                    case["answer_source"] = reply["message_source"]
                    case["model_status"] = "passed" if (state["planner"] == "llm"
                        and set(state["results"]) == expected and reply["message_source"] in ("model","verified_metrics")
                        and all(v.get("verdict") in ("ok","warning","partial","blocked","replan") for v in state["results"].values())) else "partial"
            except Exception as exc:
                import traceback
                case["location"] = [(Path(s.filename).name, s.lineno) for s in traceback.extract_tb(exc.__traceback__)[-5:]]
                if isinstance(exc, AttributeError):
                    case["attribute"] = exc.name
                case.update(model_status="configuration_missing" if missing else "failed", error=type(exc).__name__)
                if not missing and hasattr(session, "last_trace"):
                    case["failures"] = [s["error"] for s in session.last_trace["spans"] if s.get("error")]
    return report


if __name__ == "__main__":
    result = evaluate()
    print(json.dumps(result, ensure_ascii=False, indent=2))
    raise SystemExit(0 if all(c["model_status"] == "passed" for c in result["cases"]) else 1)
