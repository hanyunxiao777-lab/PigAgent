"""Minimal SDK for an agent that accepts typed tasks and uses injected tools."""
from dataclasses import dataclass
from typing import Callable

from .protocol import TaskRequest, TaskResult
from .policy import PolicyLayer, decide
from .lifecycle import Lifecycle


@dataclass(frozen=True)
class AgentSpec:
    id: str
    description: str
    capabilities: frozenset[str]
    tools: frozenset[str]
    version: str = "1.0.0"


class AgentRegistry:
    def __init__(self, agents):
        self._agents = {}
        for spec, handler in agents:
            if spec.id in self._agents:
                raise ValueError(f"Agent 重复注册 {spec.id}")
            self._agents[spec.id] = (spec,handler)

    @property
    def descriptions(self):
        return {key: spec.description for key,(spec,_) in self._agents.items()}

    def spec(self, name):
        return self._agents[name][0]

    def bind(self, task: TaskRequest) -> Callable:
        spec, handler = self._agents[task.agent]
        if not decide(task.capability,[PolicyLayer(spec.id,allowed=spec.capabilities)]).allowed:
            raise ValueError("Agent 未登记该能力")
        return handler

    def handle(self, task: TaskRequest, context, *, lifecycle=None, layers=()):
        return self.invoke(task, lambda handler: handler(task,context),
                           lifecycle=lifecycle,layers=layers,verify=TaskResult.model_validate)

    def invoke(self, task, execute, *, lifecycle=None, layers=(), verify=lambda value:value):
        task = TaskRequest.model_validate(task)
        handler = None
        def authorize():
            nonlocal handler
            if not decide(task.capability,layers).allowed:
                raise ValueError("策略禁止委派任务")
            handler = self.bind(task)
        return (lifecycle or Lifecycle()).call("agent",task.agent,lambda:execute(handler),
            authorize=authorize,verify=verify)
