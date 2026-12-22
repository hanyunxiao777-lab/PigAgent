"""Business value objects shared across request and artifact schemas."""
from typing import Annotated, Literal
from pydantic import ConfigDict, Field, model_validator
from pig_agent.platform_core.protocol import Contract

Count = Annotated[int, Field(ge=0)]
Number = Annotated[float, Field(allow_inf_nan=False)]
Ratio = Annotated[float, Field(ge=0,le=1)]
Names = list[str]
NonEmptyNames = Annotated[Names,Field(min_length=1)]


class CohortFilter(Contract):
    sex: NonEmptyNames | None = None
    breed: NonEmptyNames | None = None
    birth_date: NonEmptyNames | None = None
    farm: NonEmptyNames | None = None
    generation: NonEmptyNames | None = None
    batch: NonEmptyNames | None = None
    family: NonEmptyNames | None = None
    litter_id: NonEmptyNames | None = None
    sire_id: NonEmptyNames | None = None
    dam_id: NonEmptyNames | None = None
    animal_ids: NonEmptyNames | None = None
    has_genotype: bool | None = None
    require_traits: NonEmptyNames | None = None


class Target(Contract):
    op: Literal[">=","<=","=","≥","≤"]
    value: Number
    unit: str


class TraitRule(Contract):
    aggregate: Literal["mean","latest"] | None = None
    target: Target | None = None


class CohortPlan(Contract):
    scope: CohortFilter = Field(default_factory=CohortFilter)
    groups: dict[Literal["reference","candidate","index_base"],CohortFilter] = Field(default_factory=dict)
    cutoff: str | None = None
    traits: dict[str,TraitRule] | None = None


class Rule(Contract):
    field: str
    op: Literal[">=","≤","<=","≥","=",">","<","!="]
    value: str | bool | int | Number
    unit: str | None = None


class QCProfile(Contract):
    version: str = "pig-qc-v1"
    sample_rate: Ratio = .90
    variant_rate: Ratio = .90
    maf: Annotated[float,Field(ge=0,le=.5)] = .01
    hwe_p: Ratio = .000001
    order: Literal["sample_first","variant_first"] = "sample_first"
    duplicates: Literal["exclude_all","keep_first"] = "exclude_all"
    autosomes: NonEmptyNames = Field(default_factory=lambda:list(map(str,range(1,19))))
    min_samples: Annotated[int,Field(ge=1)] = 1
    min_variants: Annotated[int,Field(ge=1)] = 1


class PanelSite(Contract):
    ref: str
    alt: str
    haps: Annotated[list[Literal[0,1]],Field(min_length=2)]
    cm: Number | None = None


class ImputationPanel(Contract):
    version: str
    assembly: str
    species: Literal["pig"]
    sites: dict[str,PanelSite]


class AnimalObservation(Contract):
    valid_indices: list[Count]
    used_indices: list[Count]
    reason: str
    excluded: dict[str,Count]
    value: Number | None
    met: bool | None = None

    @model_validator(mode="after")
    def used_subset(self):
        if not set(self.used_indices) <= set(self.valid_indices):
            raise ValueError("取值观测不属于有效观测")
        if (self.value is None) != (not self.used_indices):
            raise ValueError("观测取值与依据不符")
        return self


class TraitRecords(Contract):
    unit: str | None
    protocol: str | None
    animals: dict[str,AnimalObservation]


class ModelHistory(Contract):
    numpy: str
    cohort_parameters: CohortPlan
    genotypes: str | None = None
    pca: str | None = None
    marker_count: Count | None = None
    variant_order: str | None = None


class ComparisonRow(Contract):
    model_id: str
    covered: Count
    coverage: Ratio
    mae: Annotated[float,Field(ge=0)] | None = None
    rmse: Annotated[float,Field(ge=0)] | None = None
    correlation: Annotated[float,Field(ge=-1.0000000001,le=1.0000000001)] | None = None
    reason: str | None = None


class ScoredPair(Contract):
    male: str
    female: str
    relationship: Number | None
    relationship_verified: bool
    same_litter: bool | None
    score: Number | None
    components: dict[str,Number]
    missing: Names
    features: dict[str,Number | str | bool | None]


class MatchedPair(Contract):
    male: str
    female: str
    litters: Annotated[int,Field(gt=0)]
    score: Number
    relationship: Number


class PairConstraints(Contract):
    total_litters: Count
    max_relationship: Number
    scale: str
    rules: list[Rule] | None
    forbid_same_litter: bool
    male_capacity: dict[str,Count]
    female_capacity: dict[str,Count]


class ReplacementGroup(Contract):
    base: Count
    rate: Ratio
    raw: Number | None
    replacements: Count | None


class ImportSummary(Contract):
    animals: Count
    tabular_animals: Count
    genotyped: Count
    sex: dict[str,Count]
    conflict_fields: Count
    events: Count
    matched: Count
    missing_genotypes: Names
    genotype_only: Names
    multiple_samples: Names
    traits: dict[str,dict[str,Count]]


class QCStep(Contract):
    step: str
    axis: Literal["sample","variant"]
    before: Count
    removed: Count
    after: Count
    denominator: Count | None

    @model_validator(mode="after")
    def counts(self):
        if self.before!=self.after+self.removed:
            raise ValueError("质控剔除计数不守恒")
        return self


class IndexComponent(Contract):
    gebv: Number
    z: Number
    contribution: Number


class BaselineStatistic(Contract):
    n: Count
    missing: Count
    sd: Annotated[float,Field(ge=0)] | None
    unit: str


class LitterObservation(Contract):
    trait: str
    day: str
    parity: str | None
    value: Number


class CoreMetrics(Contract):
    # Trait codes are user-registered, so their scalar values are extension fields.
    model_config = ConfigDict(strict=True,extra="allow",allow_inf_nan=False)
    __pydantic_extra__: dict[str, str | bool | int | Number | None] = Field(init=False)
    litters: list[LitterObservation]
    mating_count: Count | None
    IT: Number | None
    IT_percentile: Annotated[float,Field(ge=0,le=100)] | None
