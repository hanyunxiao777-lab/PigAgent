"""Account-bound MCP and A2A services. All operations call the same application services as the UI."""
import json
from hashlib import sha256
from time import time
from uuid import uuid4
from typing import Literal
import re

from pydantic import JsonValue
from pig_agent.platform_core.protocol import Contract
from pig_agent.platform_core.registry import ToolRegistry, ToolSpec
from pig_agent.platform_core.lifecycle import Lifecycle
from pig_agent.platform_core.rpc import RpcError, respond


class DatasetInput(Contract):
    dataset_id: str
    version_id: str | None = None


class RunInput(Contract):
    run_id: str


class ToolOutput(Contract):
    data: dict[str,JsonValue]


def external_registry():
    return ToolRegistry([
        ToolSpec("list_workflows","supervisor","List registered breeding workflows","read",Contract,ToolOutput),
        ToolSpec("inspect_dataset","quality","Inspect an account-owned dataset version","read",DatasetInput,ToolOutput),
        ToolSpec("get_run","supervisor","Read an account-owned run","read",RunInput,ToolOutput),
    ])


class MCP:
    versions = ("2025-11-25","2025-06-18")
    def __init__(self,agent):
        self.agent = agent
        self.registry = external_registry()

    def dispatch(self,method,params):
        if method=="initialize":
            version = params.get("protocolVersion")
            if not isinstance(version,str) or not isinstance(params.get("clientInfo"),dict) or not isinstance(params.get("capabilities"),dict):
                raise RpcError(-32602,"Invalid initialization")
            return dict(protocolVersion=version if version in self.versions else self.versions[0],
                        capabilities={"tools":{"listChanged":False}},
                        serverInfo={"name":"PigAgent","version":"1.0.0"})
        if method in ("notifications/initialized","ping"):
            return {}
        if method=="tools/list":
            if params.get("cursor"):
                raise RpcError(-32602,"Invalid cursor")
            return {"tools":[dict(name=s.id,description=s.description,inputSchema=s.input.model_json_schema(),
                                   outputSchema=s.output.model_json_schema(),annotations={"readOnlyHint":True})
                              for s in self.registry]}
        if method=="tools/call":
            name = params.get("name")
            from pig_agent.agent.workflow.registry import catalog
            handlers = {"list_workflows":catalog,"inspect_dataset":self.agent.inspect,"get_run":self.agent.status}
            if not isinstance(name,str) or name not in handlers:
                raise RpcError(-32602,"Unknown tool")
            try:
                output = self.registry.invoke(name,params.get("arguments",{}),
                    lambda **kwargs:{"data":handlers[name](**kwargs)})
            except (ValueError,KeyError,RuntimeError,OSError,TypeError):
                return {"isError":True,"content":[{"type":"text","text":"Tool failed or account resource unavailable"}]}
            data = output.model_dump(mode="json")
            return {"isError":False,"structuredContent":data,
                    "content":[{"type":"text","text":json.dumps(data,ensure_ascii=False)}]}
        raise RpcError(-32601,"Method not found")

    def request(self,document):
        return respond(document,self.dispatch,notifications=True)


class A2ACommand(Contract):
    operation: Literal["inspect_dataset","track_run","draft_preview"]
    dataset_id: str | None = None
    version_id: str | None = None
    run_id: str | None = None
    settings: dict[str,JsonValue] | None = None


class A2A:
    """A2A 0.3 JSON-RPC polling profile. A preview draft requires the existing UI confirmation."""
    def __init__(self,agent):
        self.agent,self.store = agent,agent._store

    def _read(self,tid,con=None):
        if con is None:
            with self.store.reader() as db:
                return self._read(tid,db)
        row = con.execute("SELECT body FROM external_tasks WHERE id=?",(tid,)).fetchone()
        if row is None:
            raise RpcError(-32001,"Task not found")
        return json.loads(row[0])

    def _save(self,task):
        with self.store.write() as con:
            con.execute("UPDATE external_tasks SET body=? WHERE id=?",(json.dumps(task,ensure_ascii=False),task["id"]))

    def _status(self,task):
        state = task["state"]
        if state not in ("completed","failed","canceled","rejected"):
            if state=="submitted" and task.get("reserved_plan_id"):
                from pig_agent.agent.state import PlanNotFound
                try:
                    plan = self.agent._agent.get_plan(task["reserved_plan_id"])
                except PlanNotFound:
                    pass
                else:
                    task["plan_id"] = plan["plan_id"]
                    task["data"] = {"plan_id":plan["plan_id"],"approval":"Confirm the preview in PigAgent"}
                    state = "input-required"
            if task.get("plan_id"):
                plan = self.agent._agent.get_plan(task["plan_id"])
                if plan.get("run_id"):
                    task["run_id"] = plan["run_id"]
                elif plan.get("status")=="SUPERSEDED":
                    state = "rejected"
                    task["data"] = {"reason":"The draft was superseded in PigAgent"}
            if task.get("run_id"):
                run = self.agent._agent.get_run(task["run_id"])
                state = {"QUEUED":"submitted","RUNNING":"working","CANCELLING":"working","SUCCEEDED":"completed",
                         "PARTIAL":"completed","CANCELLED":"canceled","FAILED":"failed","BLOCKED":"failed"}.get(run["status"],"working")
                task["data"] = self.agent.status(task["run_id"])
            elif state=="submitted" and time()-task["created"] > 300:
                state = "failed"
                task["data"] = {"reason":"Task interrupted before completion; submit a new message"}
        return dict(task,state=state)

    def project(self,task):
        result = {"kind":"task","id":task["id"],"contextId":task["context_id"],"status":{"state":task["state"]}}
        if task.get("data") is not None:
            result["artifacts"] = [{"artifactId":task["id"],"name":"PigAgent result",
                  "parts":[{"kind":"data","data":task["data"]}]}]
        return result

    def send(self,params):
        msg = params.get("message")
        if not isinstance(msg,dict) or msg.get("kind")!="message" or msg.get("role")!="user":
            raise RpcError(-32602,"Expected a user message")
        message_id = msg.get("messageId")
        if not isinstance(message_id,str) or not 1<=len(message_id)<=128:
            raise RpcError(-32602,"messageId required")
        if msg.get("taskId"):
            raise RpcError(-32002,"Continuations use the bound PigAgent plan or tasks/get")
        context = msg.get("contextId")
        if context is not None and (not isinstance(context,str) or len(context)>64):
            raise RpcError(-32602,"Invalid context ID")
        parts = msg.get("parts")
        if not isinstance(parts,list) or len(parts)!=1 or not isinstance(parts[0],dict) or parts[0].get("kind")!="data":
            raise RpcError(-32602,"Expected a single DataPart")
        command = A2ACommand.model_validate(parts[0].get("data"))
        if command.operation=="track_run":
            if not command.run_id or command.dataset_id or command.version_id or command.settings is not None:
                raise RpcError(-32602,"Expected run_id only")
        elif not command.dataset_id or command.run_id or (command.operation=="inspect_dataset" and command.settings is not None):
            raise RpcError(-32602,"Expected a dataset reference")
        digest = sha256(json.dumps(command.model_dump(),sort_keys=True,ensure_ascii=False).encode()).hexdigest()
        tid = sha256(message_id.encode()).hexdigest()
        with self.store.write() as con:
            row = con.execute("SELECT fingerprint,body FROM external_tasks WHERE id=?",(tid,)).fetchone()
            if row:
                if row[0]!=digest:
                    raise RpcError(-32602,"messageId already used with different parameters")
                existing = json.loads(row[1])
                if context and context!=existing["context_id"]:
                    raise RpcError(-32602,"Context mismatch")
            else:
                if context:
                    known = con.execute("SELECT id FROM external_tasks WHERE context_id=? LIMIT 1",(context,)).fetchone()
                    if not known:
                        raise RpcError(-32001,"Context not found")
                task = dict(id=tid,context_id=context or uuid4().hex,state="submitted",created=time())
                if command.operation=="draft_preview":
                    task["reserved_plan_id"] = uuid4().hex
                con.execute("INSERT INTO external_tasks VALUES (?,?,?,?)",
                            (tid,task["context_id"],digest,json.dumps(task)))
                existing = None
        if existing:
            return self.project(self._status(existing))
        try:
            def execute():
                if command.operation=="inspect_dataset":
                    return dict(state="completed",data=self.agent.inspect(command.dataset_id,command.version_id))
                if command.operation=="track_run":
                    data = self.agent.status(command.run_id)
                    return dict(state="working",run_id=command.run_id,data=data)
                settings = dict(command.settings or {})
                if (settings.get("preview",True) is not True or "authorization" in settings
                        or settings.get("mode")=="auto"):
                    raise ValueError("External tasks can only draft previews")
                settings["preview"] = True
                card = self.agent.draft(command.dataset_id,settings,version_id=command.version_id,
                                        reserved_plan_id=task["reserved_plan_id"])
                return dict(state="input-required",plan_id=card["plan_id"],
                            data={"plan_id":card["plan_id"],"approval":"Confirm the preview in PigAgent"})
            task.update(Lifecycle().call("agent",command.operation,execute))
        except (ValueError,RuntimeError,KeyError,TypeError,OSError):
            task.update(state="failed",data={"reason":"Request failed or resource unavailable"})
        self._save(task)
        return self.project(self._status(task))

    def dispatch(self,method,params):
        if method=="message/send":
            return self.send(params)
        if method in ("tasks/get","tasks/cancel"):
            tid = params.get("id")
            if not isinstance(tid,str) or not re.fullmatch("[a-f0-9]{64}",tid):
                raise RpcError(-32001,"Task not found")
            task = self._status(self._read(tid))
            if method=="tasks/cancel":
                if task["state"] in ("completed","failed","canceled","rejected") or (
                        task["state"]=="submitted" and not task.get("run_id")):
                    raise RpcError(-32002,"Task cannot be canceled")
                if task.get("run_id"):
                    self.agent.status(task["run_id"],cancel=True)
                    task = self._status(task)
                else:
                    # Cancel the external task, not an unconfirmed plan already visible in the UI.
                    task.update(state="canceled")
                self._save(task)
            return self.project(task)
        raise RpcError(-32601,"Method not found")

    def request(self,document):
        return respond(document,self.dispatch)
