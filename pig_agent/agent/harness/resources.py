"""Deployment-wide reservations. The business database supplies the transaction lock."""
from datetime import datetime, timezone
from time import time
from uuid import uuid4
import json

from pig_agent.config import setting


class ResourceUnavailable(RuntimeError):
    pass


class ResourceLedger:
    def __init__(self, database, account, config, clock=time):
        self.db, self.account, self.config, self.clock = database, account, config, clock

    def maximum(self,key):
        value = setting(self.config,"harness",key,"0").strip()
        if not value.isascii() or not value.isdecimal() or int(value)>10**12:
            raise ValueError("资源账本额度无效")
        return int(value)

    def reserve(self, kind, amount, *, account_limit=0, global_limit=0, lease=0):
        if type(amount) is not int or amount<=0:
            raise ValueError("资源预留量无效")
        if kind not in ("tokens","worker","gpu"):
            raise ValueError("未知资源")
        if kind!="tokens" and lease<=0:
            raise ValueError("并发资源必须设置有效租约")
        now = self.clock()
        period = datetime.fromtimestamp(now,timezone.utc).date().isoformat() if kind=="tokens" else "active"
        rid = uuid4().hex
        with self.db.connect(write=True) as con:
            condition = "kind=? AND period=?"
            args = [kind,period]
            if kind!="tokens":
                condition += " AND settled IS NULL AND expires>?"
                args.append(now)
            global_used = con.execute("SELECT COALESCE(SUM(used),0) FROM resource_ledger WHERE "+condition,tuple(args)).fetchone()[0]
            personal = con.execute("SELECT COALESCE(SUM(used),0) FROM resource_ledger WHERE "+condition+" AND account=?",
                                    tuple(args+[self.account])).fetchone()[0]
            if ((global_limit and global_used+amount>global_limit) or
                    (account_limit and personal+amount>account_limit)):
                raise ResourceUnavailable("共享资源预算不足")
            con.execute("INSERT INTO resource_ledger VALUES (?,?,?,?,?,?,?,?)",
                        (rid,self.account,kind,period,amount,amount,now+lease if lease else 0,None))
        return rid

    def tokens(self,amount):
        return self.reserve("tokens",amount,account_limit=self.maximum("max_daily_model_tokens"),
                            global_limit=self.maximum("max_global_daily_model_tokens"))

    def renew(self,rid,lease):
        now = self.clock()
        with self.db.connect(write=True) as con:
            result = con.execute("UPDATE resource_ledger SET expires=? WHERE id=? AND account=? "
                                 "AND settled IS NULL AND expires>?",(now+lease,rid,self.account,now))
            if result.rowcount!=1:
                raise ResourceUnavailable("资源租约失效")

    def settle(self,rid,used=0):
        if type(used) is not int or used<0:
            raise ValueError("资源结算量无效")
        with self.db.connect(write=True) as con:
            con.execute("UPDATE resource_ledger SET used=?,settled=? WHERE id=? AND account=? AND settled IS NULL",
                        (used,self.clock(),rid,self.account))

    def summary(self, *, administrator=False):
        period = datetime.fromtimestamp(self.clock(),timezone.utc).date().isoformat()
        account_filter = "" if administrator else " AND account=?"
        args = () if administrator else (self.account,)
        with self.db.connect() as con:
            rows = con.execute(
                "SELECT kind,COUNT(*),COALESCE(SUM(used),0) FROM resource_ledger WHERE "
                "((kind='tokens' AND period=?) OR (kind!='tokens' AND settled IS NULL AND expires>?))"
                +account_filter+" GROUP BY kind",(period,self.clock(),*args)).fetchall()
            traces = con.execute("SELECT body FROM platform_traces WHERE 1=1"+account_filter+
                                 " ORDER BY created DESC LIMIT 50",args).fetchall()
        return dict(scope="deployment" if administrator else "account",period=period,
                    resources={kind:dict(records=count,used=int(used)) for kind,count,used in rows},
                    token_limit=self.maximum("max_global_daily_model_tokens" if administrator else "max_daily_model_tokens"),
                    traces=[json.loads(row[0]) for row in traces])

    def trace(self, row):
        # Persist only bounded aggregate measurements and trace identifiers across accounts.
        fields = ("trace_id","started_at","ms","error","llm_calls","tool_calls","input_tokens",
                  "output_tokens","denied","invalid","kind","source","run_id","status","step_counts","revision")
        safe = {key:row.get(key) for key in fields}
        safe["lifecycle"] = [span["event"] for span in row.get("spans",[]) if span.get("kind")=="lifecycle"][-100:]
        with self.db.connect(write=True) as con:
            if con.execute("SELECT id FROM platform_traces WHERE id=?",(row["trace_id"],)).fetchone():
                return
            con.execute("INSERT INTO platform_traces VALUES (?,?,?,?)",
                        (row["trace_id"],self.account,self.clock(),json.dumps(safe,allow_nan=False)))
