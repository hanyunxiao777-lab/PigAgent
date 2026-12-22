"""Optional isolated MySQL verification using an installed mysqld binary."""
import argparse
from contextlib import closing
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import time
from tempfile import TemporaryDirectory
from configparser import ConfigParser

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))


def main(binary):
    import pymysql
    from pig_agent.clients.database import MySQLStore
    from pig_agent.agent.harness.resources import ResourceLedger, ResourceUnavailable
    from pig_agent.agent.state import Store
    from pig_agent.agent.runtime.outbox import deliver

    with TemporaryDirectory(prefix="pigagent-mysql-") as tmp:
        base=Path(tmp)
        data=base/"db"
        flags={"creationflags":subprocess.CREATE_NO_WINDOW} if sys.platform=="win32" else {}
        subprocess.run([binary,"--no-defaults","--initialize-insecure","--datadir="+str(data)],
                       stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,check=True,timeout=90,**flags)
        with closing(socket.socket()) as probe:
            probe.bind(("127.0.0.1",0))
            port=probe.getsockname()[1]
        proc=subprocess.Popen([binary,"--no-defaults","--datadir="+str(data),"--bind-address=127.0.0.1",
                               "--port="+str(port),"--mysqlx=OFF","--log-error="+str(base/"mysql.log")],
                              stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,**flags)
        password=secrets.token_urlsafe(24)
        try:
            for _ in range(60):
                if proc.poll() is not None:
                    raise RuntimeError("isolated MySQL exited during startup")
                try:
                    con=pymysql.connect(host="127.0.0.1",port=port,user="root",connect_timeout=1)
                    break
                except pymysql.MySQLError:
                    time.sleep(.5)
            else:
                raise RuntimeError("isolated MySQL startup timed out")
            with closing(con),con.cursor() as cursor:
                cursor.execute("ALTER USER 'root'@'localhost' IDENTIFIED BY %s",(password,))
                cursor.execute("CREATE DATABASE pigagent_test")
                con.commit()
            db=MySQLStore("platform-e2e",dict(host="127.0.0.1",port=port,username="root",
                                             password=password,database="pigagent_test"))
            db.initialize()
            config=ConfigParser()
            config["harness"]={"max_daily_model_tokens":"100","max_global_daily_model_tokens":"100"}
            a=ResourceLedger(db,"account1",config)
            b=ResourceLedger(db,"account2",config)
            token=a.tokens(70)
            try:
                b.tokens(40)
            except ResourceUnavailable:
                pass
            else:
                raise AssertionError("global quota bypassed")
            a.settle(token,30)
            b.tokens(40)
            assert b.summary(administrator=True)["resources"]["tokens"]["used"]==70
            from pig_agent.platform_core.protocol import RunEvent
            from pig_agent.agent.runtime.outbox import enqueue
            event=RunEvent(event_id="RUN_000001.1",run_id="RUN_000001",sequence=1,type="run.created",
                           status="QUEUED",steps={"x":"READY"},occurred_at=time.time())
            try:
                with db.connect(write=True) as con:
                    enqueue(con,event)
                    raise RuntimeError("simulated transaction rollback")
            except RuntimeError:
                pass
            with db.connect() as con:
                assert con.execute("SELECT COUNT(*) FROM event_outbox").fetchone()[0]==0
            with db.connect(write=True) as con:
                enqueue(con,event)
            class Adapter:
                resources=None
                def write(self): return db.connect(write=True)
                def read(self,rid): return {"status":"QUEUED"}
            class Queue:
                def add(self,*args): pass
                def remove(self,*args): pass
                def publish_event(self,account,event): self.event=event
            queue=Queue()
            assert deliver(Adapter(),queue,"cli")==1
            assert deliver(Adapter(),queue,"cli")==0
            assert queue.event["event_id"]==event.event_id
            print("Isolated MySQL E2E passed: actual InnoDB DDL, shared quota, settlement, rollback, outbox delivery")
        finally:
            # Shut down only the isolated database whose data directory we created.
            if proc.poll() is None:
                try:
                    with closing(pymysql.connect(host="127.0.0.1",port=port,user="root",
                                                 password=password,connect_timeout=2)) as con,con.cursor() as cursor:
                        cursor.execute("SELECT @@datadir")
                        if Path(cursor.fetchone()[0]).resolve()==data.resolve():
                            cursor.execute("SHUTDOWN")
                except pymysql.MySQLError:
                    pass
            try:
                proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
            time.sleep(1)


if __name__=="__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("--mysqld",required=True)
    main(parser.parse_args().mysqld)
