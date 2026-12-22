"""Run actual Django API routing/authentication with a temporary DB and local example agents."""
import os
import sys
from tempfile import TemporaryDirectory
from pathlib import Path
from unittest.mock import patch
import secrets

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))

from django.conf import settings


def main():
    with TemporaryDirectory() as directory:
        base=Path(directory)
        settings.configure(
            SECRET_KEY=secrets.token_urlsafe(48),DEBUG=False,ALLOWED_HOSTS=["testserver"],
            ROOT_URLCONF="backend.urls",USE_TZ=True,
            INSTALLED_APPS=["django.contrib.admin","django.contrib.auth","django.contrib.contenttypes",
                            "django.contrib.sessions","django.contrib.messages","django.contrib.staticfiles",
                            "rest_framework","drf_spectacular","backend.api"],
            DATABASES={"default":{"ENGINE":"django.db.backends.sqlite3","NAME":str(base/"auth.sqlite")}},
            AUTH_USER_MODEL="api.Account",DEFAULT_AUTO_FIELD="django.db.models.BigAutoField",
            MIDDLEWARE=["django.contrib.sessions.middleware.SessionMiddleware","django.middleware.csrf.CsrfViewMiddleware",
                        "django.contrib.auth.middleware.AuthenticationMiddleware"],
            REST_FRAMEWORK={"DEFAULT_AUTHENTICATION_CLASSES":["rest_framework.authentication.SessionAuthentication"],
                            "DEFAULT_PERMISSION_CLASSES":["rest_framework.permissions.IsAuthenticated"],
                            "EXCEPTION_HANDLER":"backend.api.common.api_error",
                            "DEFAULT_SCHEMA_CLASS":"drf_spectacular.openapi.AutoSchema"},
            WORKSPACE=base,AGENT_CONFIG=Path("config.example.ini"),
        )
        import django
        django.setup()
        from django.core.management import call_command
        call_command("migrate",verbosity=0,interactive=False)
        from django.contrib.auth import get_user_model
        from rest_framework.test import APIClient
        from pig_agent.agent.accounts import UserAgent
        from pig_agent.agent.evaluate_execution import ExampleAgent,scenario
        from pig_agent.agent.harness.resources import ResourceLedger
        from test_platform_completion import LedgerDB
        from configparser import ConfigParser

        user=get_user_model().objects.create_user("producer",password=secrets.token_urlsafe(30))
        other=get_user_model().objects.create_user("other",password=secrets.token_urlsafe(30))
        cfg=ConfigParser()
        ledgerdb=LedgerDB(base/"resources.sqlite")
        local={}
        for i,person in enumerate((user,other)):
            root=base/str(i)
            root.mkdir()
            engine=ExampleAgent(root)
            facade=UserAgent.__new__(UserAgent)
            facade._agent,facade._store=engine,engine.store
            facade._store.resources=ResourceLedger(ledgerdb,str(person.subject),cfg)
            local[str(person.subject)]=facade
        client=APIClient()
        origin="http://testserver"
        def send(endpoint,method,params,token,identity=1):
            response=client.post("/api/v1/"+endpoint+"/",{"jsonrpc":"2.0","id":identity,"method":method,"params":params},
                                 format="json",HTTP_AUTHORIZATION="Bearer "+token,
                                 HTTP_ORIGIN=origin,HTTP_MCP_PROTOCOL_VERSION="2025-11-25")
            assert response.status_code==200,response.status_code
            return response.json()
        try:
            with patch.dict(os.environ,{"PIGAGENT_INTEROP_ENABLED":"true"}),patch("backend.api.common.UserAgent",side_effect=lambda uid,**_:local[uid]):
                assert client.get("/.well-known/agent-card.json").json()["protocolVersion"]=="0.3.0"
                client.force_login(user)
                tokens={}
                for scope in ("mcp","a2a"):
                    response=client.post("/api/v1/protocol/credentials/",{"scope":scope},format="json")
                    assert response.status_code==200,response.content
                    tokens[scope]=response.json()["token"]
                client.logout()
                assert client.post("/api/v1/mcp/",{},format="json").status_code in (401,403)
                assert client.post("/api/v1/mcp/",{},format="json",HTTP_AUTHORIZATION="Bearer "+tokens["a2a"]).status_code==403
                assert client.post("/api/v1/mcp/",{},format="json",HTTP_AUTHORIZATION="Bearer "+tokens["mcp"],HTTP_ORIGIN="https://invalid.example").status_code==403
                assert send("mcp","initialize",{"protocolVersion":"2025-11-25","clientInfo":{"name":"test","version":"1"},"capabilities":{}},tokens["mcp"])["result"]["protocolVersion"]=="2025-11-25"
                engine=local[str(user.subject)]._agent
                inputs,sample=scenario("01_growth")
                plan=engine.draft_plan(dict(sample["settings"],inputs=inputs))
                command={"message":{"kind":"message","role":"user","messageId":"e2e-01","parts":[{"kind":"data","data":{
                    "operation":"draft_preview","dataset_id":plan["dataset_id"],"version_id":plan["version_id"],
                    "settings":sample["settings"]}}]}}
                task=send("a2a","message/send",command,tokens["a2a"])["result"]
                assert task["status"]["state"]=="input-required",task
                assert send("a2a","message/send",command,tokens["a2a"])["result"]==task
                draft=task["artifacts"][0]["parts"][0]["data"]["plan_id"]
                run=engine.preview(draft)
                assert run["status"]=="SUCCEEDED"
                result=send("a2a","tasks/get",{"id":task["id"]},tokens["a2a"])["result"]
                assert result["status"]["state"]=="completed"
                result=send("mcp","tools/call",{"name":"get_run","arguments":{"run_id":run["run_id"]}},tokens["mcp"])
                assert result["result"]["structuredContent"]["data"]["status"]=="SUCCEEDED"
                client.force_login(other)
                token_other=client.post("/api/v1/protocol/credentials/",{"scope":"a2a"},format="json").json()["token"]
                client.logout()
                assert send("a2a","tasks/get",{"id":task["id"]},token_other)["error"]["code"]==-32001
                client.force_login(user)
                assert client.get("/api/v1/observability/?scope=deployment").status_code==403
                assert client.get("/api/v1/observability/").status_code==200
                user.is_superuser=True
                user.save(update_fields=["is_superuser"])
                assert client.get("/api/v1/observability/?scope=deployment").status_code==200
                user.set_password(secrets.token_urlsafe(30))
                user.save(update_fields=["password"])
                client.logout()
                assert client.post("/api/v1/mcp/",{},format="json",
                                   HTTP_AUTHORIZATION="Bearer "+tokens["mcp"]).status_code==401
                print("HTTP E2E passed: authentication, origin, scoped MCP, A2A preview, real computation, isolation, observability")
        finally:
            for facade in local.values():
                facade._store.db.close()
            from django.db import connections
            connections.close_all()


if __name__=="__main__":
    main()
