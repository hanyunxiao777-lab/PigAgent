"""A task-local tool registry and evidence store. Never cache these with the graph."""
import json
from functools import partial
from pig_agent.domains.breeding.plugins import CAPABILITIES
from collections import Counter
from time import perf_counter
from typing import Annotated
from uuid import uuid4

from openai import OpenAIError
from pydantic import Field

from pig_agent.agent.harness.governance import limit
from pig_agent.clients.llm import LLMClient
from pig_agent.config import setting
from pig_agent.domains.breeding.semantics import canonical_trait
from pig_agent.platform_core.normalization import normalize_result
from pig_agent.platform_core.policy import PolicyLayer, decide
from pig_agent.platform_core.protocol import Contract
from pig_agent.platform_core.registry import ToolRegistry, ToolSpec
from .inspection_data import InspectionData


class Empty(Contract):
    pass


class Trait(Contract):
    trait: str = Field(min_length=1, max_length=128)


class Goal(Contract):
    goal: str = Field(min_length=1, max_length=32)


class References(Contract):
    evidence_ids: list[Annotated[str, Field(pattern=r"^e[0-9a-f]{12}$")]] = Field(min_length=1, max_length=4)


class Advice(Contract):
    advice: str = Field(pattern=r"\S", max_length=500)


class Aggregate(Contract):
    metrics: dict[str, Annotated[int, Field(ge=0)] | bool | None]
    missing: list[str]


SCHEMAS = {"empty": Empty, "goal": Goal, "trait": Trait}


class Inspections:
    def __init__(self, role, ctx, ask):
        self.ctx, self.role, self.ask = ctx, role, ask
        config = ctx.session.config
        maximum = limit(config, "max_task_inspections", 4, 8)
        self.remaining = min(maximum, limit(config, f"max_task_inspections_{role}", maximum, 8))
        self.calls = Counter()
        self.seen = set()
        self.evidence = {}
        data = InspectionData(ctx)
        self.handlers = {}
        specs = []
        for plugin in CAPABILITIES.inspections.values():
            schema = SCHEMAS[plugin.schema]
            if role not in plugin.roles or (schema is Goal and not getattr(ctx.job, "goals", ())):
                continue
            specs.append(ToolSpec(plugin.name, role, plugin.description, "read", schema, Aggregate,
                                  frozenset(plugin.roles), version=plugin.version))
            self.handlers[plugin.name] = partial(plugin.handler, data)
        if (setting(config, "domain_llm", "enabled", "false").strip().lower() in {"1", "true", "yes", "on"}
                and all(setting(config, "domain_llm", key, "").strip() for key in ("base_url", "model", "key"))):
            specs.append(ToolSpec("consult_domain", role, "仅引用本任务证据编号咨询复核建议",
                                  "read", References, Advice, frozenset({role})))
            self.handlers["consult_domain"] = self.consult
        self.registry = ToolRegistry(specs)
        def denied(key):
            return frozenset(s.strip() for s in setting(config, "harness", key, "").split(",") if s.strip())
        self.layers = (PolicyLayer("global", denied=denied("deny_inspections")),
                       PolicyLayer(role, allowed=frozenset(self.handlers), denied=denied(f"deny_inspections_{role}")))

    def menu(self):
        return {s.id: dict(description=s.description, arguments=s.input.model_json_schema()["properties"])
                for s in self.registry if self.remaining and decide(s.id, self.layers).allowed
                and self.calls[s.id] < (1 if s.input in (Empty, References) else 2)
                and (s.input is not References or self.evidence)}

    def consult(self, evidence_ids):
        if len(set(evidence_ids)) != len(evidence_ids) or not set(evidence_ids) <= self.evidence.keys():
            raise ValueError("引用无效")
        # Never forward user prompts, source text, free-form arguments or identifiers.
        facts = {key: {k: self.evidence[key][k] for k in ("tool", "metrics")} for key in evidence_ids}
        with LLMClient(self.ctx.session.config, section="domain_llm", max_retries=0) as client:
            return self.ask(self.ctx.session, self.role + ".consult",
                            '你是育种复核顾问。各编号可能属于不同性状或目标，禁止合并分母。'
                            '仅根据聚合结果指出限制和下一步检查，禁止推断正式结论。仅返回 {"advice":"建议"}。',
                            {"role": self.role, "facts": facts}, client=client)

    def invoke(self, name, arguments):
        started = perf_counter()
        trace = self.ctx.session._trace
        allowed = name in self.menu()
        label = name if allowed else "unknown"
        status = "DENIED"
        self.remaining = max(0, self.remaining - 1)
        try:
            if not allowed or not trace.allowance.take_inspection(name):
                if allowed:
                    self.remaining = 0
                return label, {"error": "工具不可用或额度不足"}
            self.calls[name] += 1
            status = "INVALID"
            if self.registry[name].input is Trait and isinstance(arguments.get("trait"), str):
                Trait.model_validate(arguments)
                arguments = dict(arguments, trait=canonical_trait(self.ctx.job.info, arguments["trait"]))
            def execute(**values):
                nonlocal status
                key = (name, json.dumps(values, sort_keys=True))
                if key in self.seen:
                    status = "REPEATED"
                    raise ValueError("重复补查")
                self.seen.add(key)
                result = self.handlers[name](**values)
                if name == "consult_domain":
                    return result
                missing = []
                return dict(metrics=normalize_result(result, missing=missing), missing=missing)

            output = self.registry.invoke(name, arguments, execute, route=self.role,
                                          lifecycle=self.ctx.lifecycle, layers=self.layers)
            status = "OK"
            if isinstance(output, Advice):
                advice = dict(model_advice=output.advice, evidence_ids=arguments["evidence_ids"])
                self.ctx.result["model_consultation"] = advice
                return label, advice
            record = dict(tool=name, version=self.registry[name].version, arguments=arguments, **output.model_dump())
            if output.missing:
                status = "PARTIAL"
                return label, record
            ref = "e" + uuid4().hex[:12]
            self.evidence[ref] = record
            self.ctx.result["inspection_evidence"] = dict(
                task_id=self.ctx.task_id, snapshot=getattr(self.ctx.job, "info", {}).get("dataset_snapshot_id"),
                records=self.evidence)
            return label, dict(evidence_id=ref, **record)
        except (ValueError, KeyError, TypeError, RuntimeError, OSError, ArithmeticError, OpenAIError):
            return label, {"error": "补查或咨询失败，请核对参数或依据已有结果收束"}
        finally:
            trace.record("tool", started, task_id=self.ctx.task_id, tool=label, status=status)
