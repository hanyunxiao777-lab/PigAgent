import json
import sqlite3
import unittest
from contextlib import contextmanager, closing
from pathlib import Path
from tempfile import TemporaryDirectory
from concurrent.futures import ThreadPoolExecutor
from configparser import ConfigParser
from unittest.mock import patch

from pig_agent.agent.evaluate_execution import ExampleAgent, scenario
from pig_agent.agent.accounts import UserAgent
from pig_agent.agent.external import A2A, MCP
from pig_agent.agent.runtime.outbox import deliver
from pig_agent.agent.harness.resources import ResourceLedger, ResourceUnavailable
from pig_agent.platform_core.lifecycle import Lifecycle
from pig_agent.platform_core.protocol import Contract
from pig_agent.platform_core.registry import ToolRegistry, ToolSpec
from pig_agent.domains.breeding.nested_contracts import QCProfile, MatchedPair, AnimalObservation
from pydantic import ValidationError


class LedgerDB:
    def __init__(self, path):
        self.path = path
        with self.connect(write=True) as con:
            con.execute("CREATE TABLE resource_ledger(id TEXT PRIMARY KEY,account TEXT,kind TEXT,period TEXT,reserved INTEGER,used INTEGER,expires REAL,settled REAL)")
            con.execute("CREATE TABLE platform_traces(id TEXT PRIMARY KEY,account TEXT,created REAL,body TEXT)")

    @contextmanager
    def connect(self,write=False):
        with closing(sqlite3.connect(self.path,timeout=5)) as con, con:
            if write:
                con.execute("BEGIN IMMEDIATE")
            yield con


def rpc(method,params=None,identity=1):
    return dict(jsonrpc="2.0",id=identity,method=method,params=params or {})


class CompletionTests(unittest.TestCase):
    def test_confirmation_survives_queue_disconnect(self):
        from pig_agent.agent.runtime.queue import SchedulingUnavailable
        from types import SimpleNamespace
        with TemporaryDirectory() as tmp:
            local=ExampleAgent(Path(tmp))
            try:
                inputs,sample=scenario("01_growth")
                plan=local.draft_plan(dict(sample["settings"],inputs=inputs))
                def broken(*args):
                    raise SchedulingUnavailable("offline")
                with patch("pig_agent.agent.controller.queue_for",return_value=SimpleNamespace(add=broken)):
                    run=local.confirm_plan(plan["plan_id"])
                    self.assertEqual(run["status"],"QUEUED")
                    self.assertEqual(local.confirm_plan(plan["plan_id"])["run_id"],run["run_id"])
                self.assertEqual(len(local.store.events(run["run_id"])),1)
                with self.assertRaises(RuntimeError):
                    with local.store.change(run["run_id"]) as current:
                        current["status"]="FAILED"
                        raise RuntimeError("rollback")
                self.assertEqual(local.get_run(run["run_id"])["status"],"QUEUED")
                self.assertEqual(len(local.store.events(run["run_id"])),1)
                self.assertEqual(local.store.db.execute("SELECT COUNT(*) FROM event_outbox").fetchone()[0],1)
            finally:
                local.store.db.close()

    def test_lifecycle_order_and_denial(self):
        class Input(Contract):
            count:int
        class Output(Contract):
            value:int
        from pig_agent.platform_core.policy import PolicyLayer
        registry=ToolRegistry([ToolSpec("calculate","worker","counter","read",Input,Output)])
        events=[]
        handler=lambda count:{"value":count+1}
        self.assertEqual(registry.invoke("calculate",{"count":3},handler,
                         lifecycle=Lifecycle(events.append)).value,4)
        self.assertEqual([e["phase"] for e in events],
                         ["requested","authorized","validated","started","verified","completed","settled"])
        events.clear()
        with self.assertRaises(ValueError):
            registry.invoke("calculate",{"count":1},lambda **_:self.fail("unauthorized execution"),
                            lifecycle=Lifecycle(events.append),layers=[PolicyLayer("global",denied=frozenset({"calculate"}))])
        self.assertEqual([e["phase"] for e in events],["requested","failed","settled"])
        from pig_agent.platform_core.lifecycle import Hooks
        seen=[]
        with self.assertRaises(ValueError):
            Lifecycle(hooks=[Hooks(before=lambda _:seen.append("before"),
                                  verify=lambda *_:(_ for _ in ()).throw(ValueError("invalid")),
                                  on_error=lambda *_:seen.append("error"),
                                  on_finish=lambda _:seen.append("finish"))]).call("tool","x",lambda:1)
        self.assertEqual(seen,["before","error","finish"])

    def test_deep_schema(self):
        for cls,content in [
            (QCProfile,{"sample_rate":1.3}),
            (MatchedPair,{"male":"a","female":"b","litters":True,"score":1,"relationship":0}),
            (AnimalObservation,{"valid_indices":[0],"used_indices":[1],"reason":"single","excluded":{},"value":1})
        ]:
            with self.assertRaises(ValidationError):
                cls.model_validate(content)

    def test_shared_ledger(self):
        with TemporaryDirectory() as tmp:
            db=LedgerDB(Path(tmp)/"shared.sqlite")
            cfg=ConfigParser()
            cfg["harness"]={"max_daily_model_tokens":"100","max_global_daily_model_tokens":"150"}
            a=ResourceLedger(db,"a",cfg)
            b=ResourceLedger(db,"b",cfg)
            def request(ledger):
                try: return ledger.tokens(60)
                except ResourceUnavailable: return None
            with ThreadPoolExecutor(4) as pool:
                tokens=list(pool.map(request,[a,a,b,b]))
            accepted=[(ledger,rid) for ledger,rid in zip([a,a,b,b],tokens) if rid]
            self.assertEqual(len(accepted),2)
            for ledger,rid in accepted:
                ledger.settle(rid,30)
                ledger.settle(rid,10)
            self.assertEqual(a.summary(administrator=True)["resources"]["tokens"]["used"],60)
            self.assertEqual(a.summary()["resources"]["tokens"]["used"],30)
            t=[100.]
            c=ResourceLedger(db,"a",cfg,clock=lambda:t[0])
            d=ResourceLedger(db,"b",cfg,clock=lambda:t[0])
            lease=c.reserve("worker",1,global_limit=1,lease=10)
            with self.assertRaises(ResourceUnavailable):
                d.reserve("worker",1,global_limit=1,lease=10)
            t[0]=105
            c.renew(lease,10)
            t[0]=111
            with self.assertRaises(ResourceUnavailable):
                d.reserve("worker",1,global_limit=1,lease=10)
            t[0]=116
            d.reserve("worker",1,global_limit=1,lease=10)
            with self.assertRaises(ResourceUnavailable):
                c.renew(lease,10)

    def test_protocols_outbox_and_actual_preview(self):
        with TemporaryDirectory() as tmp:
            local=ExampleAgent(Path(tmp))
            try:
                inputs,sample=scenario("01_growth")
                initial=local.draft_plan(dict(sample["settings"],inputs=inputs))
                agent=UserAgent.__new__(UserAgent)
                agent._agent,agent._store=local,local.store
                mcp=MCP(agent)
                initialized=mcp.request(rpc("initialize",{"protocolVersion":"2025-11-25","clientInfo":{"name":"test","version":"1"},"capabilities":{}}))
                self.assertEqual(initialized["result"]["protocolVersion"],"2025-11-25")
                self.assertIsNone(mcp.request(dict(jsonrpc="2.0",method="notifications/initialized")))
                names={t["name"] for t in mcp.request(rpc("tools/list"))["result"]["tools"]}
                self.assertIn("inspect_dataset",names)
                self.assertNotIn("draft_plan",names)
                dataset,version=initial["dataset_id"],initial["version_id"]
                result=mcp.request(rpc("tools/call",{"name":"inspect_dataset","arguments":{"dataset_id":dataset,"version_id":version}}))
                self.assertFalse(result["result"]["isError"])
                a2a=A2A(agent)
                params={"message":{"kind":"message","role":"user","messageId":"preview-001","parts":[
                    {"kind":"data","data":{"operation":"draft_preview","dataset_id":dataset,
                                            "version_id":version,"settings":sample["settings"]}}]}}
                task=a2a.request(rpc("message/send",params))["result"]
                self.assertEqual(task["status"]["state"],"input-required")
                self.assertEqual(a2a.request(rpc("message/send",params))["result"],task)
                plan_id=task["artifacts"][0]["parts"][0]["data"]["plan_id"]
                run=local.preview(plan_id)
                self.assertEqual(run["status"],"SUCCEEDED")
                final=a2a.request(rpc("tasks/get",{"id":task["id"]}))["result"]
                self.assertEqual(final["status"]["state"],"completed")
                inspect=mcp.request(rpc("tools/call",{"name":"get_run","arguments":{"run_id":run["run_id"]}}))["result"]
                self.assertFalse(inspect["isError"])
                self.assertEqual(inspect["structuredContent"]["data"]["status"],"SUCCEEDED")
                track={"message":{"kind":"message","role":"user","messageId":"track-waiting","parts":[
                    {"kind":"data","data":{"operation":"track_run","run_id":run["run_id"]}}]}}
                self.assertEqual(a2a.request(rpc("message/send",track))["result"]["status"]["state"],"completed")
                cancel_params=json.loads(json.dumps(params))
                cancel_params["message"]["messageId"]="cancel-preview"
                pending=a2a.request(rpc("message/send",cancel_params))["result"]
                canceled=a2a.request(rpc("tasks/cancel",{"id":pending["id"]}))["result"]
                self.assertEqual(canceled["status"]["state"],"canceled")
                self.assertEqual(a2a.request(rpc("tasks/get",{"id":pending["id"]}))["result"],canceled)
                # Simulate a consumer failure after the first notification and retry with the same event ID.
                class Queue:
                    def __init__(self):
                        self.events=set()
                        self.fail=True
                    def add(self,*args): pass
                    def remove(self,*args): pass
                    def publish_event(self,account,event):
                        self.events.add(event["event_id"])
                        if self.fail:
                            self.fail=False
                            raise RuntimeError("disconnect")
                queue=Queue()
                clock=[10000000000.]
                with self.assertRaises(RuntimeError):
                    deliver(local.store,queue,"cli",clock=lambda:clock[0])
                clock[0]+=10
                deliver(local.store,queue,"cli",clock=lambda:clock[0])
                self.assertEqual(queue.events,{e["event_id"] for e in local.store.events(run["run_id"])})
                self.assertEqual(deliver(local.store,queue,"cli",clock=lambda:clock[0]),0)
                self.assertEqual(len(local.store.db.execute("SELECT id FROM event_outbox WHERE delivered_at IS NULL").fetchall()),0)
            finally:
                local.store.db.close()
