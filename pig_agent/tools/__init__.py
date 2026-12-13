"""16 个工具共用的注册表，供 Python 调用和命令行按工具编号顺序查找。"""

from importlib import import_module

TOOL_IDS = (
    "ingest",
    "define_cohorts",
    "convert_genotypes",
    "genotype_qc",
    "harmonize_genotypes",
    "impute",
    "run_pca",
    "fit_model",
    "compare_models",
    "compute_index",
    "select_animals",
    "score_pairs",
    "match_pairs",
    "summarize_core",
    "cull_animals",
    "compute_replacements",
)


def _tool_module(name: str):
    """只加载注册过的包内模块，让命令行与 Python 接口共用同一份名称映射。"""
    if name not in TOOL_IDS:
        raise ValueError(f"未注册的工具 {name}")
    module = "cohorts" if name == "define_cohorts" else name
    return import_module(f".{module}", __name__)


def get_tool(name: str):
    """按工具 ID 延迟加载分析函数。统一导入沿用 ingest_pigs 函数名。"""
    function = "ingest_pigs" if name == "ingest" else name
    return getattr(_tool_module(name), function)
