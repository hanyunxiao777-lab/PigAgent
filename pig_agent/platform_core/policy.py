from dataclasses import dataclass, field
from collections.abc import Mapping


@dataclass(frozen=True)
class PolicyLayer:
    name: str
    allowed: frozenset[str] | None = None
    denied: frozenset[str] = frozenset()
    ceilings: Mapping[str, int] = field(default_factory=dict)
    obligations: frozenset[str] = frozenset()


@dataclass(frozen=True)
class Decision:
    blockers: tuple[str, ...]
    ceilings: dict[str, int]
    obligations: frozenset[str]

    @property
    def allowed(self):
        return not self.blockers


def decide(capability, layers):
    ceilings = {}
    obligations = set()
    blockers = []
    for layer in layers:
        if capability in layer.denied or (layer.allowed is not None and capability not in layer.allowed):
            blockers.append(layer.name)
        obligations.update(layer.obligations)
        for metric, value in layer.ceilings.items():
            if type(value) is not int or value < 0:
                raise ValueError(f"无效策略额度 {layer.name}/{metric}")
            ceilings[metric] = min(ceilings.get(metric, value), value)
    return Decision(tuple(blockers), ceilings, frozenset(obligations))
