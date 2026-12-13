"""工作流描述用于发现能力与解释方案。实际步骤和依赖只由 planner 编译。"""

from pig_agent.tools import TOOL_IDS

# 工具只归入一个责任域，目标可组合多个域，例如综合选择还会用到评估与选配。
FLOWS = {
    "records": ("档案与分群", ("ingest", "define_cohorts")),
    "genotypes": ("基因型处理", ("convert_genotypes", "genotype_qc", "harmonize_genotypes", "impute")),
    "structure": ("群体结构", ("run_pca",)),
    "evaluation": ("评估与模型比较", ("fit_model", "compare_models", "compute_index")),
    "breeding": ("选种与选配", ("select_animals", "score_pairs", "match_pairs")),
    "core": ("核心群与更新", ("summarize_core", "cull_animals", "compute_replacements")),
}
OWNER = {tool: key for key, (_, tools) in FLOWS.items() for tool in tools}
if set(OWNER) != set(TOOL_IDS) or sum(len(tools) for _, tools in FLOWS.values()) != len(TOOL_IDS):
    raise RuntimeError("每个专业工具必须且只能属于一个工作流")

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
    return dict(goals=list(GOALS), workflows=[
        dict(id=key, title=title, tools=list(tools)) for key, (title, tools) in FLOWS.items()
    ])


def describe(steps):
    """以实际节点为准归类，保留同一工具多次执行的独立步骤编号。"""
    groups = {}
    for name, node in steps.items():
        group = OWNER[node["tool_id"]]
        groups.setdefault(group, []).append(name)
    return [dict(id=key, title=FLOWS[key][0], steps=names) for key, names in groups.items()]
