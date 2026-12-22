"""Durable, at-least-once delivery of committed run events."""
import json
from time import time
from uuid import uuid4


def enqueue(con,event):
    con.execute("INSERT INTO event_outbox VALUES (?,?,?,?,?,?,?,?)",
                (event.event_id,event.run_id,event.model_dump_json(),0,0,None,0,None))


def deliver(store, queue, account, *, maximum=100, clock=time):
    """Claim one message per short transaction, deliver outside the transaction, then acknowledge."""
    delivered = 0
    for _ in range(maximum):
        owner = uuid4().hex
        now = clock()
        with store.write() as con:
            row = con.execute(
                "SELECT id,run_id,body,attempts FROM event_outbox WHERE delivered_at IS NULL "
                "AND available_at<=? AND lease_until<=? ORDER BY available_at,id LIMIT 1",
                (now,now)).fetchone()
            if row is None:
                break
            eid, rid, body, attempts = row
            con.execute("UPDATE event_outbox SET owner=?,lease_until=?,attempts=? WHERE id=?",
                        (owner,now+60,attempts+1,eid))
        try:
            from pig_agent.agent.state import TERMINAL, RunNotFound
            try:
                current = store.read(rid)
            except RunNotFound:
                current = None
            # Queue reconciliation uses current state, never the historical event status.
            if current is None or current["status"] in TERMINAL:
                queue.remove(account,rid)
            else:
                queue.add(account,rid)
            queue.publish_event(account,json.loads(body))
            ledger = getattr(store,"resources",None)
            if ledger:
                from collections import Counter
                from hashlib import sha256
                event = json.loads(body)
                ledger.trace(dict(trace_id=sha256(f"{account}:{eid}".encode()).hexdigest(),
                                  kind="run_event",run_id=rid,status=event["status"],
                                  revision=event["sequence"],step_counts=dict(Counter(event["steps"].values())),
                                  started_at=event["occurred_at"]))
        except Exception:
            with store.write() as con:
                con.execute("UPDATE event_outbox SET owner=NULL,lease_until=0,available_at=? "
                            "WHERE id=? AND owner=?",
                            (clock()+min(300,2**min(attempts+1,8)),eid,owner))
            raise
        with store.write() as con:
            con.execute("UPDATE event_outbox SET delivered_at=?,owner=NULL,lease_until=0 "
                        "WHERE id=? AND owner=?",(clock(),eid,owner))
        delivered += 1
    return delivered
