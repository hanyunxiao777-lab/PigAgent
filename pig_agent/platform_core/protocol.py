from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue, TypeAdapter, model_validator


class Contract(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", allow_inf_nan=False)


Identifier = Annotated[str, Field(pattern=r"^[A-Za-z0-9_.:@-]{1,160}$")]
Execution = Literal["pending", "ready", "running", "waiting_input", "waiting_approval",
                    "succeeded", "failed", "cancelled", "blocked"]
Verdict = Literal["ok", "warning", "partial", "blocked"]
Fact = Literal["verified", "invalid", "unavailable"]


class ArtifactRef(Contract):
    artifact_id: Identifier
    contract: Identifier
    snapshot: Identifier
    sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class InputPort(Contract):
    from_task: Identifier
    port: Identifier


class TaskRequest(Contract):
    capability: Identifier
    agent: Identifier
    goal: Annotated[str, Field(min_length=1, max_length=500)]
    depends_on: list[Identifier] = Field(default_factory=list)
    inputs: dict[str, InputPort] = Field(default_factory=dict)
    parameters: dict[str, JsonValue] = Field(default_factory=dict)
    output_contract: Identifier
    mode: Literal["preview", "formal", "read_only"]

    @model_validator(mode="after")
    def validate_dependencies(self):
        if len(self.depends_on) != len(set(self.depends_on)):
            raise ValueError("重复依赖")
        if any(ref.from_task not in self.depends_on for ref in self.inputs.values()):
            raise ValueError("输入端口未声明任务依赖")
        return self


class Problem(Contract):
    code: Identifier
    category: Literal["validation", "authorization", "resource", "tool", "evidence", "transport"]
    safe_message: str
    retryable: bool = False


class TaskResult(Contract):
    execution: Execution
    fact: Fact
    verdict: Verdict
    next_action: Literal["continue", "retry", "replan", "ask_user", "stop"]
    can_release: bool = False
    ports: dict[str, ArtifactRef] = Field(default_factory=dict)
    findings: list[Problem] = Field(default_factory=list)
    summary: dict[str, JsonValue] = Field(default_factory=dict)

    @model_validator(mode="after")
    def validate_release(self):
        if self.ports and (self.fact != "verified" or self.verdict == "blocked"):
            raise ValueError("未核验或已阻断的结果不能开放端口")
        if self.can_release and (self.execution != "succeeded" or self.fact != "verified"
                                 or self.verdict not in ("ok", "warning")):
            raise ValueError("结果不满足发布条件")
        return self


class ToolCall(Contract):
    tool: Identifier
    arguments: dict[str, JsonValue]
    attempt_id: Identifier


class ToolResult(Contract):
    attempt_id: Identifier
    result: TaskResult


class Envelope(Contract):
    schema_version: Literal["1.0"] = "1.0"
    message_id: Identifier
    context_id: Identifier
    request_id: Identifier
    trace_id: Identifier
    task_id: Identifier
    causation_id: Identifier | None = None
    policy_ref: Identifier | None = None
    budget_ref: Identifier | None = None


class TaskRequestMessage(Envelope):
    type: Literal["task.request"] = "task.request"
    payload: TaskRequest


class TaskResultMessage(Envelope):
    type: Literal["task.result"] = "task.result"
    payload: TaskResult


class ToolCallMessage(Envelope):
    type: Literal["tool.call"] = "tool.call"
    payload: ToolCall


class ToolResultMessage(Envelope):
    type: Literal["tool.result"] = "tool.result"
    payload: ToolResult


class RunEvent(Contract):
    schema_version: Literal["1.0"] = "1.0"
    event_id: Identifier
    run_id: Identifier
    sequence: Annotated[int, Field(ge=1)]
    type: Literal["run.created", "run.updated"]
    status: Identifier
    steps: dict[str, Identifier]
    occurred_at: float


MESSAGE = TypeAdapter(Annotated[
    TaskRequestMessage | TaskResultMessage | ToolCallMessage | ToolResultMessage,
    Field(discriminator="type"),
])
