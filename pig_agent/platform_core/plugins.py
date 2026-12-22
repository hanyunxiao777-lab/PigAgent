"""Trusted code registers capabilities once. Requests can only reference public ids."""
from dataclasses import dataclass
from importlib import import_module
from types import MappingProxyType
from functools import lru_cache
import re


@dataclass(frozen=True)
class AgentPlugin:
    name: str
    module: str
    description: str
    check: str
    version: str = "1.0.0"
    custom_review: bool = True


@dataclass(frozen=True)
class InspectionPlugin:
    name: str
    description: str
    schema: str
    roles: tuple[str, ...]
    handler: object
    version: str = "1.0.0"
    peers: tuple[str, ...] = ()
    peer_check: bool = False


def index(entries):
    result = {}
    for entry in entries:
        if (not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", entry.name) or entry.name in result
                or not re.fullmatch(r"\d+\.\d+\.\d+", entry.version)):
            raise ValueError(f"插件名称重复、格式或版本无效 {entry.name}")
        result[entry.name] = entry
    return MappingProxyType(result)


class Capabilities:
    def __init__(self, agents, calculations, inspections):
        self.agents = index(agents)
        self.calculations = index(calculations)
        self.inspections = index(inspections)
        if self.inspections.keys() & (self.calculations.keys() | {"consult_domain", "run", "verify", "context",
                                                                  "finish", "negotiate", "tool"}):
            raise ValueError("插件能力名称冲突")
        for tool in self.calculations.values():
            if tool.owner not in self.agents or tool.stage not in {"worker", "archive"}:
                raise ValueError("计算能力归属或阶段无效")
        for tool in self.inspections.values():
            if (not tool.roles or not set(tool.roles) <= self.agents.keys()
                    or not set(tool.peers) <= self.agents.keys()
                    or tool.schema not in {"empty", "trait", "goal"} or not callable(tool.handler)):
                raise ValueError("补查插件的角色、输入或实现无效")

    @lru_cache(maxsize=None)
    def agent(self, name):
        module = import_module(self.agents[name].module)
        required = ["run"]
        if self.agents[name].custom_review:
            required.extend(("secondary", "assess", "contradiction"))
        if any(t.owner == name and t.stage == "worker" for t in self.calculations.values()):
            required.extend(("execute", "review_result"))
        if any(not callable(getattr(module, attr, None)) for attr in required):
            raise ValueError(f"专业插件接口不完整 {name}")
        return module

    @lru_cache(maxsize=None)
    def calculation(self, name):
        if name not in self.calculations:
            raise ValueError(f"未注册的工具 {name}")
        tool = self.calculations[name]
        handler = getattr(import_module("pig_agent.tools." + tool.module), tool.function)
        if not callable(handler):
            raise ValueError("专业工具没有可调用实现")
        return handler

    def binding(self, name):
        tool = self.calculations[name]
        return dict(tool=name, tool_version=tool.version, owner=tool.owner,
                    agent_version=self.agents[tool.owner].version)

    def check_binding(self, node):
        if "capability" in node and node["capability"] != self.binding(node["tool_id"]):
            raise ValueError("计算工具或专业角色版本已变化，请重新生成并确认方案。")

    def describe(self):
        return dict(agents=[dict(id=a.name, version=a.version, description=a.description) for a in self.agents.values()],
                    tools=[dict(id=t.name, version=t.version, stage=t.stage, owner=t.owner)
                           for t in self.calculations.values()],
                    inspections=[dict(id=t.name, version=t.version, roles=list(t.roles), schema=t.schema,
                                      peers=list(t.peers), peer_check=t.peer_check,
                                      description=t.description) for t in self.inspections.values()])
