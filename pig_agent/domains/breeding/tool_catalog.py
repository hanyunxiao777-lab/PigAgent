"""Professional tool names, loading and ownership."""
from dataclasses import dataclass


@dataclass(frozen=True)
class Calculation:
    name: str
    domain: str
    owner: str
    module: str
    function: str
    publishes_files: bool = False
    stage: str = "worker"
    version: str = "1.0.0"


GROUPS = {
    "records": ("档案与分群", "quality", ("ingest", "define_cohorts")),
    "genotypes": ("基因型处理", "genomics", ("convert_genotypes", "genotype_qc", "harmonize_genotypes", "impute")),
    "structure": ("群体结构", "genomics", ("run_pca",)),
    "evaluation": ("评估与模型比较", "modeling", ("fit_model", "compare_models", "compute_index")),
    "breeding": ("选种与选配", "breeding", ("select_animals", "score_pairs", "match_pairs")),
    "core": ("核心群与更新", "breeding", ("summarize_core", "cull_animals", "compute_replacements")),
}

CALCULATIONS = {
    name: Calculation(name, domain, "breeding" if name == "compute_index" else owner,
        "cohorts" if name == "define_cohorts" else name,
        "ingest_pigs" if name == "ingest" else name,
        domain in ("genotypes", "structure"),
        "archive" if name == "ingest" else "worker")
    for domain, (_, owner, names) in GROUPS.items()
    for name in names
}
