"""Deterministic, serializable threshold rules. No expressions or executable configuration."""
from dataclasses import dataclass
from math import isfinite
from operator import ge, le
from types import MappingProxyType

from pig_agent.platform_core.normalization import normalize_result


@dataclass(frozen=True)
class Threshold:
    key: str
    tool: str
    metric: str
    operator: str
    lower: float
    upper: float
    code: str
    explanation: str
    version: str = "1.0"
    severity: str = "blocked"
    unit: str = "比例"

    def bind(self, limit):
        if self.unit in ("头", "个性状") and type(limit) is not int:
            raise ValueError(f"{self.key} 必须为整数计数")
        if (type(limit) not in (int, float) or not self.lower <= limit <= self.upper
                or not isfinite(limit)):
            raise ValueError(f"{self.key} 必须在 {self.lower} 至 {self.upper} 之间")
        return normalize_result(dict(rule=self.key, version=self.version, tool=self.tool,
                                     metric=self.metric, operator=self.operator, limit=limit,
                                     severity=self.severity, code=self.code, reason=self.explanation))


class RuleEngine:
    def __init__(self, definitions, metrics):
        self.definitions = {}
        self.metrics = MappingProxyType(dict(metrics))
        for rule in definitions:
            if (rule.key in self.definitions or rule.metric not in self.metrics
                    or rule.operator not in {"ge", "le"} or not rule.version
                    or rule.severity not in {"warning", "partial", "blocked"}
                    or not callable(self.metrics[rule.metric])):
                raise ValueError(f"规则重复或定义无效 {rule.key}")
            rule.bind(rule.lower)
            rule.bind(rule.upper)
            self.definitions[rule.key] = rule
        self.definitions = MappingProxyType(self.definitions)

    def compile(self, values, tool):
        compiled = []
        for name, limit in sorted(values.items()):
            rule = self.definitions.get(name)
            if rule is None or rule.tool != tool:
                raise ValueError("未注册的规则或工具不匹配")
            compiled.append(rule.bind(limit))
        return compiled

    def evaluate(self, tool, rules, summary):
        results = []
        for frozen in rules:
            if self.compile({frozen["rule"]: frozen["limit"]}, tool) != [frozen]:
                raise ValueError("规则版本或约束发生变化，请重新预检")
            try:
                value = self.metrics[frozen["metric"]](summary)
                if type(value) not in (int, float) or not isfinite(value):
                    value = None
            except (ArithmeticError, KeyError, ValueError, TypeError):
                value = None
            passed = value is not None and {"ge": ge, "le": le}[frozen["operator"]](value, frozen["limit"])
            results.append(dict(frozen, actual=value, passed=passed,
                                verdict="ok" if passed else frozen["severity"],
                                reason_code="PASS" if passed else "NO_METRIC" if value is None else frozen["code"]))
        return results
