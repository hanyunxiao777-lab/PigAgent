import unittest
from configparser import ConfigParser
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from pydantic import ValidationError
from pig_agent.agent.evaluate_execution import ExampleAgent, scenario
from pig_agent.agent.harness.ledger import DailyLedger
from pig_agent.agent.platform_schema import schemas
from pig_agent.agent.runtime.adapters import compute
from pig_agent.platform_core.policy import PolicyLayer, decide
from pig_agent.platform_core.protocol import MESSAGE, RunEvent, TaskResult


class PlatformTests(unittest.TestCase):
    def test_protocol_and_catalog(self):
        source = dict(type="task.request", message_id="m", request_id="r", trace_id="r",
                      task_id="q", context_id="c",payload=dict(capability="quality@1",agent="quality",
                      goal="核查", output_contract="summary@1", mode="read_only"))
        self.assertEqual(MESSAGE.validate_python(source).task_id, "q")
        for extra in (dict(schema_version="2.0"), dict(grant="user")):
            with self.assertRaises(ValidationError):
                MESSAGE.validate_python(source | extra)
        with self.assertRaises(ValidationError):
            TaskResult(execution="succeeded", fact="invalid", verdict="ok",
                       next_action="continue", can_release=True)
        index = schemas()
        self.assertEqual(len(index["calculations"]), 16)
        self.assertEqual(index["calculations"]["compute_index"]["owner"], "breeding")
        self.assertIn("draft_plan", index["tools"])
        self.assertIn("estimates",index["calculations"]["fit_model"]["success_result"]["required"])
        self.assertEqual(index["calculations"]["fit_model"]["input"]["properties"]["seed"]["type"],"integer")
        from pig_agent.domains.breeding.request_contracts import plan_parameters
        with self.assertRaises(ValidationError):
            plan_parameters("match_pairs",["total_litters"]).model_validate({"total_litters":True})

    def test_policy_no_escalation(self):
        verdict = decide("write", [
            PolicyLayer("global", allowed=frozenset({"read"}), ceilings={"calls":2},
                        obligations=frozenset({"audit"})),
            PolicyLayer("agent", allowed=frozenset({"write"}), ceilings={"calls":4},
                        obligations=frozenset({"review"})),
        ])
        self.assertFalse(verdict.allowed)
        self.assertEqual(verdict.blockers, ("global",))
        self.assertEqual(verdict.ceilings["calls"],2)
        self.assertEqual(verdict.obligations,{"audit","review"})

    def test_generic_tool_sdk(self):
        from pig_agent.platform_core.protocol import Contract
        from pig_agent.platform_core.registry import ToolRegistry, ToolSpec
        class Numbers(Contract):
            values: list[int]
        class Total(Contract):
            total: int
        registry = ToolRegistry([ToolSpec("sum","statistics","合计","read",
                                          Numbers,Total,frozenset({"inspect"}))])
        result = registry.invoke("sum", {"values":[1,2,3]}, lambda values: {"total":sum(values)},route="inspect")
        self.assertEqual(result.total,6)
        with self.assertRaises(ValueError):
            registry.invoke("sum", {"values":[1]}, lambda values: {"total":1},route="write")
        from pig_agent.platform_core.interoperability import mcp_tools
        self.assertFalse(mcp_tools(registry,allowed={"sum"})["tools"])
        self.assertEqual(mcp_tools(registry,allowed={"sum"},enabled=True)["tools"][0]["name"],"sum")

    def test_worker_rejects_stale_receipt(self):
        from pig_agent.agent.tool_gateway import accept_worker_output
        run = {"protocol_version":"1.0","steps":{"foo":{"attempt_id":"current","needs":[]}}}
        with self.assertRaises(ValueError):
            accept_worker_output({"receipt":"old","status":"FAILED","compute_ms":1.0},run,"foo")
        with self.assertRaises(ValueError):
            accept_worker_output({"receipt":"current","status":"FAILED","compute_ms":1.0,"key":"changed"},run,"foo")

    def test_concurrent_persistent_quota(self):
        config = ConfigParser()
        config["harness"] = {"max_daily_model_tokens":"100"}
        with TemporaryDirectory() as tmp:
            def call(_):
                ledger = DailyLedger(tmp,config)
                try:
                    day = ledger.reserve(40)
                except RuntimeError:
                    return False
                ledger.settle(day,40,40)
                return True
            with ThreadPoolExecutor(max_workers=4) as pool:
                self.assertEqual(sum(pool.map(call, range(8))),2)

    def test_quorum_recomputes_comparison_and_events(self):
        def fault(tool, args):
            result = compute(tool,args)
            if tool == "fit_model" and args["model_id"] == "kaml":
                return dict(tool_id=tool,status="BLOCKED", issues=["试算失败"],
                            dataset_snapshot_id=result["dataset_snapshot_id"])
            return result

        with TemporaryDirectory() as tmp, patch("pig_agent.agent.runtime.adapters.compute", fault):
            agent = ExampleAgent(Path(tmp))
            try:
                inputs, sample = scenario("05_meat")
                request = dict(sample["settings"],inputs=inputs)
                request["models"]["third"] = dict(request["models"]["gblup"],model_id="kaml")
                request["compare"]["runs"] += ["third"]
                run_all = agent.preview(agent.draft_plan(request)["plan_id"])
                self.assertEqual(run_all["steps"]["compare"]["status"],"BLOCKED")
                request["compare"]["min_success"] = 2
                plan = agent.draft_plan(request)
                run = agent.preview(plan["plan_id"])
                self.assertEqual(run["status"],"PARTIAL")
                self.assertEqual(run["steps"]["compare"]["status"],"SUCCEEDED")
                self.assertEqual(run["steps"]["compare"]["excluded_dependencies"],["model_third"])
                result = agent.evidence(run["run_id"])["trial"]
                self.assertEqual(len(result["rows"]),2)
                self.assertEqual(result["common"],24)
                self.assertEqual(result["excluded"],["model_third"])
                events = agent.store.events(run["run_id"])
                self.assertEqual([e["sequence"] for e in events],sorted({e["sequence"] for e in events}))
                for event in events:
                    RunEvent.model_validate(event)
                self.assertEqual(agent.store.events(run["run_id"],after=events[-2]["sequence"]),events[-1:])
                self.assertEqual(agent.preview(plan["plan_id"])["run_id"],run["run_id"])
                self.assertEqual(len(agent.store.events(run["run_id"])),len(events))
            finally:
                agent.store.db.close()
