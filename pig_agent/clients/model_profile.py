"""Endpoint capabilities are explicit. Never retry with a different provider."""
from dataclasses import dataclass
from urllib.parse import urlparse
from pig_agent.config import setting


@dataclass(frozen=True)
class ModelProfile:
    strategy: str
    effort: str
    compact: bool

    @classmethod
    def read(cls, config, section, model, url):
        local = urlparse(url).hostname in {"127.0.0.1", "localhost", "::1"}
        qwen = local and model.lower().startswith("qwen4")
        mode = setting(config, section, "structured_output", "auto").strip()
        effort = setting(config, section, "reasoning_effort", "auto").strip()
        if mode not in {"auto", "prompt", "json_object", "json_schema", "tool"}:
            raise ValueError("未知结构化输出策略")
        if effort not in {"auto", "", "off", "low", "medium", "high", "xhigh"}:
            raise ValueError("未知推理强度")
        if effort == "auto":
            effort = "off" if qwen else ""
        return cls("prompt" if mode == "auto" else mode, effort, qwen)

    def options(self, schema):
        options = {}
        if self.effort:
            options["reasoning_effort"] = self.effort
        if self.compact:
            options["temperature"] = 0
        if not schema:
            return options
        spec = {"name": "structured_result", "parameters": schema}
        if self.strategy == "tool":
            options.update(tools=[dict(type="function", function=spec)],
                           tool_choice=dict(type="function", function=dict(name=spec["name"])))
        elif self.strategy == "json_schema":
            options["response_format"] = dict(type="json_schema",
                json_schema=dict(name=spec["name"], schema=schema))
        elif self.strategy == "json_object":
            options["response_format"] = dict(type="json_object")
        return options
