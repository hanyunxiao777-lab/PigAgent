"""Opt-in protocol transport and deployment monitoring endpoints."""
import os
from hmac import compare_digest
from hashlib import sha256
from urllib.parse import urlsplit

from django.contrib.auth import get_user_model
from django.core import signing
from rest_framework.authentication import BaseAuthentication, SessionAuthentication
from rest_framework.exceptions import AuthenticationFailed, NotFound, PermissionDenied, ParseError
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework import serializers

from .common import AccountView, StrictSerializer, endpoint
from pig_agent.agent.external import MCP, A2A

SALT = "pigagent.external.v1"


def enabled():
    return os.environ.get("PIGAGENT_INTEROP_ENABLED","").lower() in ("1","true","yes")


class CredentialBody(StrictSerializer):
    scope = serializers.ChoiceField(choices=["mcp","a2a"])


class Credential(AccountView):
    authentication_classes = [SessionAuthentication]

    @endpoint(CredentialBody)
    def post(self,request,data):
        if not enabled():
            raise NotFound()
        user = request.user
        value = signing.dumps({"subject":str(user.subject),"scope":data["scope"],
                               "auth":sha256(user.get_session_auth_hash().encode()).hexdigest()},salt=SALT)
        return {"token":value,"expires_in":3600,"token_type":"Bearer"}


class ScopedBearer(BaseAuthentication):
    def authenticate(self,request):
        header = request.headers.get("Authorization","")
        if not header:
            return None
        try:
            prefix,value = header.split(" ",1)
            if prefix.lower()!="bearer" or len(value)>4096:
                raise ValueError()
            claims = signing.loads(value,salt=SALT,max_age=3600)
            user = get_user_model().objects.get(subject=claims["subject"],is_active=True)
            if not compare_digest(sha256(user.get_session_auth_hash().encode()).hexdigest(),claims["auth"]):
                raise ValueError()
        except (ValueError,KeyError,TypeError,signing.BadSignature,get_user_model().DoesNotExist):
            raise AuthenticationFailed("Invalid or expired protocol credential") from None
        return user,claims["scope"]

    def authenticate_header(self,request):
        return "Bearer"


class ProtocolView(AccountView):
    authentication_classes = [ScopedBearer,SessionAuthentication]
    throttle_scope = "run"
    protocol = ""

    def initial(self,request,*args,**kwargs):
        if not enabled():
            raise NotFound()
        # A browser from an unrelated origin cannot reach the streamable endpoint.
        origin = request.headers.get("Origin")
        if origin:
            parsed = urlsplit(origin)
            if parsed.scheme!=request.scheme or parsed.netloc!=request.get_host():
                raise PermissionDenied("Origin denied")
        super().initial(request,*args,**kwargs)
        if request.auth is not None and request.auth!=self.protocol:
            raise PermissionDenied("Credential scope mismatch")

    def post(self,request):
        try:
            document = request.data
        except ParseError:
            return Response({"jsonrpc":"2.0","id":None,"error":{"code":-32700,"message":"Parse error"}},status=400)
        if self.protocol=="mcp":
            version = request.headers.get("MCP-Protocol-Version")
            if (isinstance(document,dict) and document.get("method")!="initialize" and version not in MCP.versions
                    or version and version not in MCP.versions):
                return Response({"jsonrpc":"2.0","id":None,"error":{"code":-32600,"message":"Unsupported protocol version"}},status=400)
        handler = MCP(self.agent) if self.protocol=="mcp" else A2A(self.agent)
        response = handler.request(document)
        return Response(status=202) if response is None else Response(response)


class MCPView(ProtocolView):
    protocol = "mcp"


class A2AView(ProtocolView):
    protocol = "a2a"


class AgentCard(APIView):
    authentication_classes = []
    permission_classes = [AllowAny]

    def get(self,request):
        if not enabled():
            raise NotFound()
        return Response({
            "protocolVersion":"0.3.0","name":"PigAgent","description":"Account-scoped breeding analysis",
            "url":request.build_absolute_uri("/api/v1/a2a/"),
            "preferredTransport":"JSONRPC","version":"1.0.0",
            "capabilities":{"streaming":False,"pushNotifications":False,"stateTransitionHistory":False},
            "defaultInputModes":["application/json"],"defaultOutputModes":["application/json"],
            "securitySchemes":{"bearer":{"type":"http","scheme":"bearer"}},"security":[{"bearer":[]}],
            "skills":[{"id":"breeding","name":"Breeding preview workflow","description":"Inspect, draft or track a preview",
                      "tags":["breeding","preview"],"inputModes":["application/json"],"outputModes":["application/json"]}]
        })


class Observability(AccountView):
    @endpoint()
    def get(self,request):
        deployment = request.query_params.get("scope")=="deployment"
        if deployment and not request.user.is_superuser:
            raise PermissionDenied("部署级指标需要管理员权限")
        return self.agent.observability(administrator=deployment)
