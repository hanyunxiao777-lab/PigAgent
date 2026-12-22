import json
import sqlite3
import tempfile
import unittest
from configparser import ConfigParser
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from pig_agent.agent.ingestion.catalog import Catalog
from pig_agent.agent.dialogue.dialogues import Dialogues
from pig_agent.agent.specialists.quality import audit
import subprocess
import sys


class Delivery(unittest.TestCase):
    def test_restart(self):
        script = """
import sys,json
from pathlib import Path
from types import SimpleNamespace as NS
from configparser import ConfigParser
from pig_agent.agent.dialogue.react import Conversation
from pig_agent.agent.orchestration.graph import SPECIALISTS
from pig_agent.agent.ingestion.inspection import inspect
config=ConfigParser()
config.read_dict({'retrieval':{'enabled':'false'},'harness':{'llm_supervisor_enabled':'false'}})
agent=NS(store=NS(config=config,root=Path(sys.argv[1])),catalog=NS(read=inspect))
def chat(messages,tools):
    if sys.argv[2]=='interrupt':
        raise ValueError('stop at aggregate')
    return NS(choices=[NS(message=NS(content=json.dumps(dict(answer='ok',limitations=[],evidence_ids=[])),tool_calls=[]))])
if sys.argv[2]=='resume':
    SPECIALISTS['quality']=lambda job: sys.exit('quality repeated')
inputs=json.loads(Path('examples/scenarios/01_growth/task.json').read_text())['inputs']
session=Conversation(agent,client=NS(chat=chat),request={'inputs':inputs})
session.checkpoint_scope=('demo',0)
try:
    reply=session.ask('只看表型质控')['reply']
except ValueError as e:
    assert str(e)=='stop at aggregate',e
    sys.exit(24)
state=reply['facts']['supervisor']
assert state['resumed'] and state['tasks']['quality']=='checked'
"""
        for mode,code in [('interrupt',24),('resume',0),('resume',0)]:
            result=subprocess.run([sys.executable,'-X','utf8','-c',script,str(self.agent.store.root),mode],
                                  capture_output=True,encoding='utf8')
            self.assertEqual(result.returncode,code,result.stderr)

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        db = sqlite3.connect(root / 'test.db', check_same_thread=False)
        self.addCleanup(db.close)
        db.executescript("""
        CREATE TABLE counters(prefix TEXT PRIMARY KEY,value INTEGER);
        CREATE TABLE dataset_versions(dataset_id TEXT,version INTEGER,snapshot_id TEXT,source_key TEXT,checksum TEXT,created TEXT);
        CREATE TABLE conversations(id TEXT PRIMARY KEY,updated INTEGER,body TEXT);
        CREATE TABLE chat_turns(chat_id TEXT,seq INTEGER,body TEXT,PRIMARY KEY(chat_id,seq));
        """)
        config = ConfigParser()
        config.read_dict({"retrieval":{"enabled":"false"}, "harness":{"llm_supervisor_enabled":"false"}})
        store = SimpleNamespace(root=root,config=config,paths=SimpleNamespace(locks=root),
                                reader=lambda:db,write=lambda:db,user_key="test")
        self.catalog = Catalog(store)
        self.agent = SimpleNamespace(store=store,catalog=self.catalog)
        self.dialogues = Dialogues(self.agent)
        self.source = json.loads(Path("examples/scenarios/01_growth/task.json").read_text())["inputs"]

    def test_publish(self):
        from pig_agent.agent.orchestration.graph import progress
        key = self.dialogues.create(title="progress")["id"]
        progress(SimpleNamespace(agent=self.agent, checkpoint_scope=(key,0)), "running", ["genomics"])
        self.assertEqual(self.dialogues.progress(key)["active"], ["genomics"])
        with self.assertRaises(ValueError):
            self.dialogues.progress("a"*32)
        path = self.agent.store.root / "animals.csv"
        path.write_text(Path(self.source["tables"][0]).read_text(encoding="utf8").replace(",14.7,", ",,",1), encoding="utf8")
        self.source["tables"] = [str(path)]
        meta = self.catalog.import_files(self.source)
        inputs = dict(dataset_id=meta["dataset_id"],version_id="V001")
        data, info = self.catalog.read(inputs)
        examples = audit(data)["examples"]
        issue = next(i for i in examples if i["kind"]=="missing")
        chat = self.dialogues.create(title="approval",**inputs)
        facts = dict(quality_examples=examples,quality_source=inputs)
        with patch("pig_agent.agent.dialogue.react.Conversation.ask", return_value={"reply":{"facts":facts}}):
            self.dialogues.send(chat["id"],0,"质控")
        def send(n,text):
            return self.dialogues.send(chat["id"],n,text)["turn"]["reply"]["facts"]["correction"]
        cmd = f"/correct 1 {examples.index(issue)+1} 14.7"
        first = send(1,cmd)
        self.assertEqual(send(2,"/reject "+first["id"])["status"],"rejected")
        second = send(3,cmd)
        with self.assertRaises(ValueError):
            send(4,"/approve "+first["id"])
        self.assertEqual(send(4,"/approve "+second["id"])["published"],"V002")
        with self.assertRaises(ValueError):
            send(5,"/approve "+second["id"])
        new, _ = self.catalog.read(dict(inputs,version_id="V002"))
        self.assertEqual(new["pigs"]["SIM1-001"]["traits"]["BF_RAW"][0]["value"],14.7)
        self.assertEqual(self.catalog.read(inputs)[1]["dataset_snapshot_id"],info["dataset_snapshot_id"])
        self.assertEqual(len(self.catalog.versions()),2)
