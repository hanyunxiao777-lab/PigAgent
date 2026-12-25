"""Single application entry for model calls and metering."""
from collections.abc import Sequence
import logging
from time import perf_counter

from pig_agent.clients.llm import LLMClient
from pig_agent.agent.harness.governance import Allowance
from pig_agent.agent.harness.ledger import DailyLedger
from pig_agent.agent.harness.context_manager import AgentContext


class ModelGateway:
    def __init__(self, config, root=None, resources=None):
        self.allowance = Allowance(config)
        self.context = AgentContext(config)
        self.resources = resources
        self.ledger = DailyLedger(root,config) if root is not None and resources is None else None

    def call(self, client, messages, tools: Sequence = (), *, stage="react", trace=None, max_tokens=None, schema=None):
        from pig_agent.agent.observability import token_usage

        started = perf_counter()
        response = None
        error = None
        messages = self.context.fit(stage, messages, tools, trace)
        native = isinstance(client, LLMClient) and client.profile.strategy != "prompt" and schema
        charged = [*tools, {"schema": schema}] if native else tools
        if isinstance(client, LLMClient) and client.profile.compact and schema:
            max_tokens = min(max_tokens or 4096, 1536 if stage in ("supervisor", "replan") else 768)
        reservation = self.allowance.reserve(messages, charged, stage=stage, output_cap=max_tokens)
        try:
            day = self.resources.tokens(sum(reservation)) if self.resources else (
                self.ledger.reserve(sum(reservation)) if self.ledger else None)
        except Exception:
            self.allowance.settle(reservation, {"input_tokens":0, "output_tokens":0})
            raise
        try:
            options = {"max_tokens":reservation[1], "schema":schema} if isinstance(client, LLMClient) else {}
            response = client.chat(messages, tools=tools, **options)
            return response
        except Exception as exc:
            error = type(exc).__name__
            raise
        finally:
            usage = token_usage(response)
            self.allowance.settle(reservation, usage)
            if self.ledger or self.resources:
                actual = sum(usage[key] if usage[key] is not None else value
                             for key,value in zip(("input_tokens","output_tokens"),reservation))
                if self.resources:
                    try:
                        self.resources.settle(day,actual)
                    except (RuntimeError,OSError):
                        # Keep the conservative reservation if settlement is unavailable.
                        logging.getLogger(__name__).warning("Model resource settlement failed")
                else:
                    self.ledger.settle(day,sum(reservation),actual)
            if trace is not None:
                span = trace.record("llm", started, stage=stage, tools=[t["function"]["name"] for t in tools],
                                    messages=len(messages), error=error, **usage)
                if stage == "react":
                    trace.last_model = span
            elif self.resources:
                try:
                    from uuid import uuid4
                    from datetime import datetime,timezone
                    self.resources.trace(dict(trace_id=uuid4().hex,kind="model",source=stage,
                        started_at=datetime.now(timezone.utc).isoformat(),ms=round((perf_counter()-started)*1000,3),
                        llm_calls=1,error=error,input_tokens=usage["input_tokens"],output_tokens=usage["output_tokens"]))
                except (RuntimeError,ValueError,OSError):
                    pass
