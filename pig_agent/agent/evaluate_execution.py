"""从仓库根目录执行十组固定的预览任务，不接入在线业务队列。"""
import json
import sqlite3
import argparse
from pathlib import Path
from time import time, perf_counter
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from pig_agent.agent.controller import LocalAgent
from pig_agent.agent.ingestion.catalog import Catalog
from pig_agent.agent.runtime.worker import run_attempt
from concurrent.futures import ThreadPoolExecutor
from pig_agent.agent.harness.governance import expired, block
from pig_agent.agent.runtime.run_control import advance
from pig_agent.agent.state import Store, TERMINAL, token
from pig_agent.config import load_config
from pig_agent.agent.dialogue.react import safe_run
from pig_agent.agent.ingestion.library import LIBRARY, scenario
from pig_agent.config import setting
from pig_agent.agent.runtime.adapters import read_artifact
from pig_agent.agent.diagnostics.observations import revision_diff
from pig_agent.agent.state import write_json


class ExampleStore(Store):
    resources = None
    def __init__(self, root):
        self.root = root
        self.user_key = None
        self.config = load_config()
        self.paths = SimpleNamespace(weights_file=root/"weights.json",knowledge=root/"knowledge")
        self.db = sqlite3.connect(root/"examples.sqlite")
        self.db.executescript("""
        CREATE TABLE counters(prefix TEXT PRIMARY KEY,value INTEGER);
        CREATE TABLE dataset_versions(dataset_id TEXT,version INTEGER,snapshot_id TEXT,source_key TEXT,checksum TEXT,created TEXT);
        CREATE TABLE plans(id TEXT PRIMARY KEY,family TEXT,revision INTEGER,body TEXT,run_id TEXT UNIQUE, UNIQUE(family,revision));
        CREATE TABLE runs(id TEXT PRIMARY KEY,plan_id TEXT UNIQUE,body TEXT);
        CREATE TABLE dispatches(id TEXT PRIMARY KEY,waiting INTEGER);
        CREATE TABLE run_events(run_id TEXT,sequence INTEGER,body TEXT,PRIMARY KEY(run_id,sequence));
        CREATE TABLE event_outbox(id TEXT PRIMARY KEY,run_id TEXT,body TEXT,attempts INTEGER,available_at REAL,owner TEXT,lease_until REAL,delivered_at REAL);
        CREATE TABLE external_tasks(id TEXT PRIMARY KEY,context_id TEXT,fingerprint TEXT,body TEXT);
        """)

    def reader(self):
        return self.db

    def write(self):
        return self.db


class ExampleAgent(LocalAgent):
    def __init__(self, root):
        self.store = ExampleStore(root)
        self.catalog = Catalog(self.store)
        self.max_workers = 3
        self.report_cache = None

    def preview(self, plan_id):
        plan = self.store.read(plan_id, plan=True)
        if plan["request"].get("preview") is not True:
            raise ValueError("仅支持示例预览")
        rid, fresh = self.store.create_run(plan, self._prepare(plan))
        if not fresh:
            return self.get_run(rid)
        while self.store.read(rid)["status"] not in TERMINAL:
            with self.store.change(rid) as run:
                run["status"] = "RUNNING"
                advance(run)
                ready = [k for k,s in run["steps"].items() if s["status"] == "READY"]
                if run["status"] in TERMINAL:
                    break
                if not ready:
                    raise RuntimeError("无就绪步骤")
                remaining = run["limits"]["attempts"] - sum(s.get("attempt",0) for s in run["steps"].values())
                batch = ready[:min(run["max_workers"],remaining)]
                run.setdefault("waves",[]).append(batch)
                for key in batch:
                    attempt = token()
                    path = self.store.root/"runs"/rid/attempt
                    path.mkdir(parents=True)
                    step = run["steps"][key]
                    step.update(status="RUNNING",attempt_dir=str(path),attempt_id=attempt,
                                started_at=time(),attempt=step.get("attempt",0)+1,lease_expires_at=time()+3600)
            with ThreadPoolExecutor(max_workers=len(batch)) as pool:
                jobs = [pool.submit(run_attempt,plan,run,k,run["steps"][k]["attempt_id"]) for k in batch]
                for job in jobs:
                    job.result()
            with self.store.change(rid) as run:
                for key in batch:
                    step = run["steps"][key]
                    reason = expired(run,step)
                    if reason:
                        block(run,key,reason)
                    else:
                        from pig_agent.agent.tool_gateway import accept_worker_output
                        output = json.loads((Path(step["attempt_dir"])/"finished.json").read_text(encoding="utf8"))
                        step.update(accept_worker_output(output, run, key))
                advance(run)
        return self.get_run(rid)


def evaluate(root, output, live):
    agent = ExampleAgent(root)
    report = dict(model=setting(agent.store.config, "llm", "model") if live else None, cases=[])

    def assess(run):
        for step in run["steps"].values():
            if step.get("artifact"):
                read_artifact(step["artifact"])
        if not live:
            result = safe_run(run)["execution_report"]
            evidence = agent.evidence(run["run_id"])
            result.update(evidence_id=evidence["id"], lineage=evidence["lineage"], strategies=evidence["strategies"])
            return result
        return agent.review_execution(run["run_id"])

    try:
        for key in LIBRARY["scenarios"]:
            started = perf_counter()
            inputs, sample = scenario(key)
            from pig_agent.agent.ingestion.inspection import inspect
            data, info = inspect(inputs)
            meta = agent.catalog.publish(data, info, inputs, sample=sample)
            request = dict(sample["settings"], inputs={k:meta[k] for k in ("dataset_id","version_id")})
            plan = agent.draft_plan(request)
            run = agent.preview(plan["plan_id"])
            before = assess(run)
            case = dict(scenario=key, snapshot=run["dataset_snapshot_id"], runs=[before])
            if not live:
                from pig_agent.agent.execution import amendment
                before["amendment"] = amendment(run, plan, before, sample)
            if before["amendment"]["patch"]:
                case["patch"] = before["amendment"]["patch"]
                revised = agent.resume_run(run["run_id"],case["patch"])
                run = agent.preview(revised["plan_id"])
                case["revision"] = revision_diff(agent, run)
                case["runs"].append(assess(run))
            case["ms"] = round(1000*(perf_counter()-started),2)
            report["cases"].append(case)
            write_json(output,report)
            print(key,run["status"],run["progress"],["interpretation" in r for r in case["runs"]],flush=True)
    finally:
        agent.store.db.close()
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--live",action="store_true")
    parser.add_argument("--output",type=Path,required=True)
    args = parser.parse_args()
    with TemporaryDirectory() as tmp:
        summary = evaluate(Path(tmp),args.output,args.live)
        if any(c["runs"][-1]["status"] != "SUCCEEDED" or
               (args.live and any("interpretation" not in r for r in c["runs"])) for c in summary["cases"]):
            raise SystemExit(1)
