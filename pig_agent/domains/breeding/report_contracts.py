"""Fields consumed by other breeding tools. Original report metadata is preserved."""
from typing import Annotated
from pydantic import Field, create_model
from pig_agent.platform_core.protocol import Contract
from .nested_contracts import (CohortPlan, TraitRecords, ModelHistory, ComparisonRow,
                               ScoredPair, MatchedPair, PairConstraints, ReplacementGroup,
                               ImportSummary, QCStep, IndexComponent, BaselineStatistic, CoreMetrics)

Count = Annotated[int, Field(ge=0)]
Number = Annotated[float, Field(allow_inf_nan=False)]
Names = list[str]
Counts = dict[str, Count]
Scores = dict[str, Number]
Object = dict

MATRIX = {"samples": Count, "variants": Count}
FIELDS = {
    "ingest": {"summary": ImportSummary},
    "define_cohorts": {"parameters": CohortPlan, "cohorts": dict[str,Names], "trait_records": dict[str,TraitRecords]},
    "convert_genotypes": MATRIX,
    "genotype_qc": {**MATRIX, "input_samples":Count,"input_variants":Count,"input_sha256":str,"steps":list[QCStep]},
    "harmonize_genotypes": MATRIX,
    "impute": {**MATRIX,"imputed":Count,"unresolved":Count},
    "run_pca": {"fit_ids":Names,"project_ids":Names,"pc_scores":dict[str,list[Number]],
                "variance_explained":list[Number],"input_sha256":str},
    "fit_model": {"trait_code":str,"model_id":str,"unit":str,"model_run_id":str,
                  "train_ids":Names,"validation_ids":Names,"estimates":Scores,
                  "candidate_ids":Names,"history":ModelHistory},
    "compare_models": {"common_ids":Names,"common_count":Count,"comparison":dict[str,ComparisonRow],
                       "validation_ids":Names,"validation_split_id":str,"unit":str},
    "compute_index": {"bindings":dict[str,str],"index_scores":Scores,"ranks":Counts,
                      "candidate_ids":Names,"coverage":Number,"index_components":dict[str,dict[str,IndexComponent]],
                      "baseline_stats":dict[str,BaselineStatistic]},
    "select_animals": {"selected":Names,"candidate_ids":Names,"scores":Scores,
                       "targets":Counts,"unfilled":Counts},
    "score_pairs": {"pairs":list[ScoredPair],"scale":str},
    "match_pairs": {"matches":list[MatchedPair],"allocated":Count,"remaining":Count,"constraints":PairConstraints},
    "summarize_core": {"core_metrics":dict[str,CoreMetrics],"counts":Counts,"units":dict[str,str]},
    "cull_animals": {"total":Count,"matched_count":Count,"matched":Names,
                     "unmatched":Names,"insufficient":Names},
    "compute_replacements": {"groups":dict[str,ReplacementGroup],"total":Count | None},
}


REPORTS = {
    name: create_model(name + "_result_v1", __base__=Contract,
                       **{key:(annotation,...) for key,annotation in fields.items()})
    for name,fields in FIELDS.items()
}


def validate_result(tool, report):
    schema = REPORTS[tool]
    schema.model_validate({key:report[key] for key in schema.model_fields if key in report})
