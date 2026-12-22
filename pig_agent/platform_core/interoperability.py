"""Opt-in transport projections. Authentication and task submission belong to the host adapter."""
from .protocol import TaskResultMessage


def a2a_status(message: TaskResultMessage, *, enabled=False):
    if not enabled:
        raise ValueError("外部 Agent 适配未启用")
    state = {
        "pending":"submitted", "ready":"submitted", "running":"working",
        "waiting_input":"input-required", "waiting_approval":"auth-required",
        "succeeded":"completed", "failed":"failed", "cancelled":"canceled", "blocked":"failed",
    }[message.payload.execution]
    return {"id":message.task_id,"contextId":message.context_id,"kind":"task",
            "status":{"state":state}}


def mcp_tools(registry, *, allowed, enabled=False):
    if not enabled:
        return {"tools":[]}
    return {"tools":[{"name":spec.id,"description":spec.description,
                      "inputSchema":spec.input.model_json_schema()}
                     for spec in registry if spec.effect=="read" and spec.id in allowed]}
