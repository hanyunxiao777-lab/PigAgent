"""Small JSON-RPC 2.0 request dispatcher for stateless transports."""
from pydantic import ValidationError


class RpcError(Exception):
    def __init__(self,code,message):
        self.code,self.message = code,message
        super().__init__(message)


def respond(request, handler, *, notifications=False):
    """Return None for accepted notifications. Never expose internal exception details."""
    identity = request.get("id") if isinstance(request,dict) else None
    def error(code,message):
        return {"jsonrpc":"2.0","id":identity,"error":{"code":code,"message":message}}
    if (not isinstance(request,dict) or request.get("jsonrpc")!="2.0"
            or not isinstance(request.get("method"),str)
            or type(identity) not in (str,int,type(None))):
        return error(-32600,"Invalid Request")
    silent = "id" not in request and notifications
    if silent and not request["method"].startswith("notifications/"):
        return None
    if "id" not in request and not notifications:
        return error(-32600,"Request ID required")
    try:
        params = request.get("params",{})
        if not isinstance(params,dict):
            raise RpcError(-32602,"Invalid params")
        result = handler(request["method"],params)
        return None if silent else {"jsonrpc":"2.0","id":identity,"result":result}
    except RpcError as exc:
        return None if silent else error(exc.code,exc.message)
    except (ValidationError,ValueError,KeyError,TypeError):
        return None if silent else error(-32602,"Invalid params or unavailable account resource")
    except (RuntimeError,OSError):
        return None if silent else error(-32603,"Service temporarily unavailable")
