"""Integration test for a disposable Redis test service on a supplied URL."""
import argparse
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4
import sys

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))

from pig_agent.agent.evaluate_execution import ExampleAgent, scenario
from pig_agent.agent.runtime.outbox import deliver
from pig_agent.agent.runtime.queue import RedisQueue


def main(url):
    from redis import Redis
    client = Redis.from_url(url,socket_timeout=3)
    prefix = "pigagent:test:"+uuid4().hex
    queue = RedisQueue.__new__(RedisQueue)
    queue.client,queue.prefix,queue.accounts = client,prefix,prefix+":accounts"
    account = "cli"
    try:
        with TemporaryDirectory() as tmp:
            agent = ExampleAgent(Path(tmp))
            try:
                inputs,sample = scenario("01_growth")
                draft = agent.draft_plan(dict(sample["settings"],inputs=inputs))
                plan = agent.store.read(draft["plan_id"], plan=True)
                run_id,_ = agent.store.create_run(plan,agent._prepare(plan))
                sent = deliver(agent.store,queue,account)
                assert sent==1
                assert queue.members(queue.runs_key(account))==[run_id]
                event = agent.store.events(run_id)[0]
                queue.publish_event(account,event)
                assert client.xlen(prefix+":events:"+account)==1

                # The database keeps a pending event if the transport fails before acknowledgement.
                agent.cancel_run(run_id)
                now = [10000000000.]
                original = queue.publish_event
                def fail_after_write(account,event):
                    original(account,event)
                    raise RuntimeError("connection lost before outbox ACK")
                queue.publish_event=fail_after_write
                try:
                    deliver(agent.store,queue,account,clock=lambda:now[0])
                except RuntimeError:
                    pass
                else:
                    raise AssertionError("expected transport failure")
                queue.publish_event=original
                now[0]+=10
                assert deliver(agent.store,queue,account,clock=lambda:now[0])==1
                assert not queue.members(queue.runs_key(account))
                assert client.xlen(prefix+":events:"+account)==2
                assert deliver(agent.store,queue,account)==0
                print("Redis E2E passed: queue, stream, replay deduplication and terminal removal")
            finally:
                agent.store.db.close()
    finally:
        keys = list(client.scan_iter(match=prefix+":*"))
        if keys:
            client.delete(*keys)
        client.close()


if __name__=="__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("--url",default="redis://127.0.0.1:6379/0")
    main(parser.parse_args().url)
