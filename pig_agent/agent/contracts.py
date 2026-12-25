"""模型和业务服务的结构契约。python -m pig_agent.agent.contracts 导出 JSON Schema。"""
import json
from typing import Annotated, Literal

from pydantic import Field, JsonValue, TypeAdapter, model_validator
from pig_agent.agent.planning.modes import GOALS, TECHNICAL

from pig_agent.platform_core.protocol import Contract
from pig_agent.platform_core.registry import ToolRegistry, ToolSpec

from pig_agent.domains.breeding.plugins import CAPABILITIES

Role = Literal[tuple(CAPABILITIES.agents)]
Verdict = Literal["ok", "warning", "partial", "blocked", "replan"]
Text = Annotated[str, Field(min_length=1, pattern=r"\S")]
GOAL_NAMES = {
    "genomics": {"qc", "impute", "pca"},
    "breeding": {"evaluation", "genomic_selection", "mating", "culling", "replacement"},
}


class Task(Contract):
    task_id: Annotated[str, Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")] | None = None
    agent: Role
    goal: Text = Field(max_length=500)
    after: list[Annotated[str, Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")]] = Field(max_length=16)
    goals: list[str] = Field(default_factory=list, max_length=5)

    @model_validator(mode="after")
    def scope(self):
        if not set(self.goals) <= GOAL_NAMES.get(self.agent, set()):
            raise ValueError("工具目标与角色不符")
        if len(set(self.goals)) != len(self.goals) or len(set(self.after)) != len(self.after):
            raise ValueError("重复目标或前置任务")
        return self


class IntentSpec(Contract):
    deliverables: list[Literal["quality", "comparison_draft", "comparison", "plan",
                               "report", "run", "answer"]] = Field(max_length=7)
    operation: Literal["read", "inspect", "draft", "revise"]
    quality_first: bool = False
    # Exact user phrases, never executable instructions or grants.
    constraints: list[Annotated[str, Field(min_length=2, max_length=120)]] = Field(default_factory=list, max_length=8)
    release: list[str] = Field(default_factory=list, max_length=8)


class Plan(Contract):
    specification: IntentSpec | None = None
    intent: Literal["ANSWER", "CLARIFY", "INSPECT", "CREATE", "REVIEW", "EXTEND",
                    "MODIFY", "COMPARE", "REPLAN", "RESUME"] | None = None
    route: Literal["knowledge", "inspect", "planning"]
    tasks: list[Task] = Field(min_length=1, max_length=16)


class ToolAction(Contract):
    action: Literal["run", "verify", "context"]


class InspectAction(Contract):
    action: Literal["tool"]
    name: Text = Field(max_length=64)
    arguments: dict[str, JsonValue] = Field(default_factory=dict, max_length=4)


class NegotiationRequest(Contract):
    action: Literal["negotiate"]
    peer: Role
    evidence_id: str = Field(pattern=r"^e[0-9a-f]{12}$")
    intent: Literal["challenge", "request_evidence", "alternative"]


class PeerReply(Contract):
    position: Literal["agree", "object", "insufficient", "alternative"]
    proposal: Literal["continue", "verify_scope", "verify_units", "verify_coverage", "revise_plan"]


class Arbitration(Contract):
    decision: Literal["retain", "warn", "replan"]


class FollowupAdvice(Contract):
    action: Literal["accept", "supplement", "compare", "revise", "consult"]
    steps: list[Text] = Field(min_length=1, max_length=8)
    option: int | None = Field(default=None, ge=0, le=4)
    peer: Role | None = None


class Finish(Contract):
    followup: FollowupAdvice | None = None
    action: Literal["finish"]
    verdict: Verdict
    summary: Text = Field(max_length=600)
    peer_response: Literal["accept", "dispute"] | None = None


ACTION = TypeAdapter(Annotated[ToolAction | InspectAction | NegotiationRequest | Finish,
                               Field(discriminator="action")])


class Answer(Contract):
    answer: Text
    limitations: list[Text]
    evidence_ids: list[Annotated[int, Field(ge=1)]]


class Query(Contract):
    query: Text = Field(max_length=2000)


class Question(Contract):
    question: Text


class Step(Contract):
    step: Text


class Revision(Step):
    reason: Text
    proposal: Text


class Trait(Contract):
    trait_code: Text


class Requirements(Contract):
    goal: Literal[*GOALS]


class TrialChoice(Contract):
    action: Literal["draft_followup", "request_clarification"]
    option: Literal[0] | None = None
    question: str | None = Field(default=None, max_length=300)

    @model_validator(mode="after")
    def validate_choice(self):
        if self.action == "draft_followup":
            if type(self.option) is not int or self.option != 0 or self.question is not None:
                raise ValueError("试算必须选择当前候选编号")
        elif self.option is not None or not (self.question or "").strip():
            raise ValueError("需要明确的澄清问题")
        return self


class FollowUpDraft(Contract):
    option: Annotated[int, Field(ge=0, le=4, strict=True)]


class Draft(Contract):
    patch: dict[str, JsonValue]

    @model_validator(mode="after")
    def sections(self):
        for key, fields in self.patch.items():
            if key == "goal" and fields in GOALS and not isinstance(self, NewDraft):
                continue
            if key not in TECHNICAL or not isinstance(fields, dict):
                raise ValueError("非法方案字段")
            if key == "models" and any(not isinstance(v, dict) for v in fields.values()):
                raise ValueError("非法模型参数")
            if key == "pca" and "n_components" in fields:
                n = fields["n_components"]
                if type(n) is not int or not 1 <= n <= 100:
                    raise ValueError("主成分数量超出范围")
        return self


class NewDraft(Draft):
    goals: list[Literal[*GOALS]] = Field(min_length=1, max_length=len(GOALS))


READ_ROUTES = frozenset({"inspect", "planning", "review", "diagnosis"})
RUN_ROUTES = frozenset({"review", "diagnosis"})


def dialogue_tool(name, description, schema=Contract, routes=READ_ROUTES, effect="read"):
    return ToolSpec(name, "supervisor", description, effect, schema, None, routes)


DIALOGUE_TOOLS = ToolRegistry((
    dialogue_tool("list_workflows", "列出可用工作流。", routes=READ_ROUTES | {"knowledge"}),
    dialogue_tool("check_requirements", "只读检查目标缺件。", Requirements),
    dialogue_tool("list_available_models", "初筛档案性状的模型。", Trait),
    dialogue_tool("get_diagnostics", "查看技术和业务诊断。", routes=RUN_ROUTES),
    dialogue_tool("get_step_summary", "查看当前运行中指定步骤的摘要。", Step, RUN_ROUTES),
    dialogue_tool("compare_results", "查看核验后的比较结果与父运行差异。", routes=RUN_ROUTES),
    dialogue_tool("propose_revision", "提出供确认的修订建议。", Revision, frozenset({"diagnosis"})),
    dialogue_tool("request_clarification", "请用户澄清一个问题。", Question, READ_ROUTES | {"knowledge"}),
    dialogue_tool("inspect_dataset", "预检绑定档案的覆盖与缺件。"),
    dialogue_tool("retrieve_evidence", "检索授权知识。", Query, READ_ROUTES | {"knowledge"}),
    dialogue_tool("draft_followup", "起草已核验的后续方案。option 为当前 options 中的编号。",
                  FollowUpDraft, frozenset({"diagnosis"}), "draft"),
    dialogue_tool("draft_plan", "创建或修订待确认方案。patch 仅包括用户授权的技术配置。",
                  Draft, frozenset({"planning", "diagnosis"}), "draft"),
    dialogue_tool("get_run", "查询绑定运行。编号由服务端绑定。", routes=RUN_ROUTES),
))

TOOLS = {spec.id: spec.input for spec in DIALOGUE_TOOLS}


def tool_args(name, args, new_analysis, route=None):
    schema = NewDraft if name == "draft_plan" and new_analysis else None
    return DIALOGUE_TOOLS.validate(name, args, route=route, schema=schema)


class Issue(Contract):
    kind: Literal["pending","missing","duplicate","invalid","outlier","pedigree","date_conflict"]
    animal: Text
    trait: Text
    table: int | None = Field(gt=0)
    row: int | None = Field(gt=0)
    column: str | None
    raw: str | None
    advice: Text
    median: float | None = None
    mad: float | None = Field(default=None, gt=0)
    score: float | None = Field(default=None, ge=0)
    group_size: int | None = Field(default=None, ge=10)

    @model_validator(mode="after")
    def evidence(self):
        if self.kind == "outlier" and None in (self.median, self.mad, self.score, self.group_size):
            raise ValueError("离群证据不完整")
        return self


class Binding(Contract):
    dataset_id: Text
    version_id: Text


class Correction(Contract):
    id: str = Field(pattern="^[a-f0-9]{32}$")
    issue: Issue
    value: float
    old: float | None
    base: Binding
    snapshot: str = Field(pattern="^[a-f0-9]{64}$")
    proposed: str = Field(pattern="^[a-f0-9]{64}$")
    review: dict[str, Annotated[int, Field(ge=0)]]

    @model_validator(mode="after")
    def amendable(self):
        if self.issue.kind not in ("missing", "outlier") or not self.issue.table or not self.issue.row:
            raise ValueError("非可校正问题")
        if self.value == self.old or self.snapshot == self.proposed:
            raise ValueError("没有有效变更")
        return self


class Finding(Contract):
    agent: Role
    verdict: Verdict | Literal["unverified"]
    reason: Text
    usable_goals: list[str]
    blocked_goals: list[str]
    evidence_ref: str
    task_id: str | None = None


class DecisionReport(Contract):
    schema_version: Literal[1] = 1
    request_id: Text
    scope: Literal["preflight"] = "preflight"
    findings: list[Finding]
    counts: dict[str, int]


def build_report(request_id, results):
    from collections import Counter
    findings = []
    for task_id, item in sorted(results.items()):
        agent = item.get("agent", task_id)
        verdict = item.get("verdict", "blocked" if item["status"] != "checked" else "unverified")
        fallback = {"needs_input":"需要补充档案", "unavailable":"工具未能返回结果", "blocked":"前置条件未通过"}
        findings.append(Finding(agent=agent, task_id=task_id, verdict=verdict,
            reason=item.get("review") or fallback.get(item["status"], "复核未完成"),
            usable_goals=item.get("usable_goals", []), blocked_goals=item.get("blocked_goals", []),
            evidence_ref=f"supervisor.results.{task_id}" if item["status"] != "blocked" else "supervisor.blocked"))
    return DecisionReport(request_id=request_id, findings=findings,
                          counts=dict(Counter(f.verdict for f in findings))).model_dump()


if __name__ == "__main__":
    models = [Plan, Answer, Issue, Correction, DecisionReport, NewDraft]
    print(json.dumps({**{m.__name__: m.model_json_schema() for m in models},
                      "Tools": {k:v.model_json_schema() for k,v in TOOLS.items()},
                      "Action": ACTION.json_schema()}, ensure_ascii=False, indent=2))
