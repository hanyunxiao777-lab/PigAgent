"""工作流描述用于发现能力与解释方案。实际步骤和依赖只由 planner 编译。"""

from pig_agent.domains.breeding.tool_catalog import CALCULATIONS, GROUPS

FLOWS = {key: (title, tools) for key, (title, _, tools) in GROUPS.items()}
OWNER = {name: spec.domain for name, spec in CALCULATIONS.items()}

# 按业务目标列出用户可预授权的参数节，防止附带执行其他独立任务。
CHIPS = frozenset({"qc", "convert", "impute", "harmonize"})
EVALUATION = CHIPS | {"pca", "models", "compare"}
SECTIONS = {
    "overview": set(), "pca": CHIPS | {"pca"}, "evaluation": EVALUATION,
    "genomic_selection": EVALUATION | {"index", "selection", "pairs", "matching"},
    "mating": CHIPS | {"pairs", "matching"}, "core": {"core"}, "qc": CHIPS, "impute": CHIPS,
    "culling": {"core", "cull"}, "replacement": {"core", "replacements"},
    "core_management": {"core", "cull", "replacements"},
}
GOALS = tuple(SECTIONS)


def catalog():
    """返回可组合能力及用户目标。工具名仅供说明，不授予模型直接执行权。"""
    from pig_agent.domains.breeding.plugins import CAPABILITIES
    from pig_agent.domains.breeding.decision_rules import ENGINE
    return dict(goals=list(GOALS), capabilities=CAPABILITIES.describe(),
                rules=[dict(vars(r)) for r in ENGINE.definitions.values()], workflows=[
        dict(id=key, title=title, tools=list(tools)) for key, (title, tools) in FLOWS.items()
    ])


def describe(steps):
    """以实际节点为准归类，保留同一工具多次执行的独立步骤编号。"""
    groups = {}
    for name, node in steps.items():
        group = OWNER[node["tool_id"]]
        groups.setdefault(group, []).append(name)
    return [dict(id=key, title=FLOWS[key][0], steps=names) for key, names in groups.items()]
