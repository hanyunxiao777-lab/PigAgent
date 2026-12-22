from dataclasses import dataclass
from typing import Callable

from .protocol import Contract
from .lifecycle import Lifecycle


@dataclass(frozen=True)
class ToolSpec:
    id: str
    owner: str
    description: str
    effect: str
    input: type[Contract]
    output: type[Contract] | None
    routes: frozenset[str] = frozenset()
    version: str = "1.0.0"

    def declaration(self, input_schema=None):
        schema = (input_schema or self.input).model_json_schema()
        return {"type": "function", "function": {
            "name": self.id, "description": self.description, "parameters": schema,
        }}


class ToolRegistry:
    def __init__(self, specs):
        self._specs = {}
        for spec in specs:
            if spec.id in self._specs:
                raise ValueError(f"工具重复注册 {spec.id}")
            self._specs[spec.id] = spec

    def __iter__(self):
        return iter(self._specs.values())

    def __getitem__(self, tool):
        return self._specs[tool]

    def validate(self, tool, arguments, *, route=None, schema=None):
        spec = self[tool]
        if route is not None and route not in spec.routes:
            raise ValueError("当前路由无权调用工具")
        return (schema or spec.input).model_validate(arguments).model_dump()

    def invoke(self, tool, arguments, handler: Callable, *, route=None, lifecycle=None, layers=()):
        from .policy import decide
        spec = self[tool]
        values = {}
        def authorize():
            if not decide(tool,layers).allowed:
                raise ValueError("策略禁止调用工具")
        def validate():
            values.update(self.validate(tool,arguments,route=route))
        def verify(result):
            return spec.output.model_validate(result) if spec.output is not None else result
        return (lifecycle or Lifecycle()).call("tool",tool,lambda: handler(**values),
            authorize=authorize,validate=validate,verify=verify)
