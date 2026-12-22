"""JSON fields accepted by the plan compiler. Managed data ports are resolved by the runtime."""
from inspect import Parameter, signature

from pydantic import create_model, JsonValue
from pig_agent.platform_core.protocol import Contract
from .nested_contracts import CohortPlan, QCProfile, Rule, ImputationPanel

TEXT = str | None
NUM = int | float
MAPPING = dict[str, JsonValue]
NAMES = list[str]
FIELDS = {
    "plan": CohortPlan | None, "group": str, "chip": str, "assembly": str,
    "target_format": str, "preview": bool, "stage": TEXT, "profile": QCProfile | None,
    "population": str | NAMES | None, "reference": MAPPING | NAMES | None,
    "mappings": MAPPING | list[JsonValue] | None, "mode": str, "panel": ImputationPanel | None,
    "chromosomes": list[str | int] | None, "switch_rate": NUM, "error": NUM,
    "min_probability": NUM, "seed": int, "fit_ids": NAMES | None, "project_ids": NAMES | None,
    "n_components": int, "variant_ids": NAMES | None, "ld_window": int,
    "ld_r2": NUM, "missing": str, "outlier_sd": NUM | None,
    "trait_code": str, "model_id": str, "validation_ids": NAMES | None,
    "validation_split_id": TEXT, "parameters": MAPPING | None, "higher_is_better": bool | None,
    "device": TEXT, "targets": MAPPING, "target_name": str, "unit": str, "metrics": NAMES,
    "ddof": int, "weights": MAPPING | None, "cutoff": TEXT, "basis": TEXT,
    "rules": list[Rule] | None, "quotas": dict[str,int] | None, "rates": dict[str,NUM | str] | None,
    "rounding": TEXT, "per_litter": MAPPING | int | None, "litter_tiers": MAPPING | list[JsonValue] | None,
    "tier_limits": MAPPING | None, "males": NAMES | None, "females": NAMES | None,
    "method": str, "confirmed_founders": NAMES | None, "pedigree_depth": int,
    "relationships": MAPPING | list[JsonValue] | None, "scale": TEXT, "features": MAPPING | None,
    "score_version": TEXT, "total_litters": int | None, "max_relationship": NUM | None,
    "forbid_same_litter": bool | None, "male_capacity": MAPPING | int | None,
    "female_capacity": MAPPING | int | None, "members": NAMES, "start": TEXT,
    "farm": TEXT, "statuses": NAMES | None, "mating_complete": bool, "sex": TEXT,
    "group_by": str, "aggregate": TEXT,
}


def plan_parameters(tool, fields):
    """Build a schema for exactly the fields supplied by the plan, preserving existing default semantics."""
    from pig_agent.tools import get_tool
    params = signature(get_tool(tool)).parameters
    unknown = set(fields) - params.keys()
    if unknown:
        raise ValueError(f"未知参数 {sorted(unknown)}")
    return create_model(tool + "_parameters_v1", __base__=Contract,
                        **{name:(FIELDS.get(name,JsonValue),...) for name in fields})


def public_schema(tool):
    from pig_agent.tools import get_tool
    params = signature(get_tool(tool)).parameters
    return plan_parameters(tool,params).model_json_schema() | {
        "required":[name for name,p in params.items() if p.default is Parameter.empty]
    }
