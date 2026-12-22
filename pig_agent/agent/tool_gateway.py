"""Shared validation around resolved worker inputs and report contracts."""
from inspect import signature
from typing import Annotated, Literal

from pydantic import Field
from pig_agent.domains.breeding.tool_catalog import CALCULATIONS
from pig_agent.platform_core.policy import PolicyLayer, decide
from pig_agent.platform_core.protocol import ArtifactRef, Contract
from pig_agent.domains.breeding.adaptation import bind_inputs
from pig_agent.platform_core.normalization import normalize_result


class ReportHeader(Contract):
    tool_id: str
    status: Literal["SUCCEEDED", "BLOCKED"]
    dataset_snapshot_id: str | None = None
    preview: bool | None = None
    issues: list[str] = Field(default_factory=list)
    artifacts: dict[str, Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]] = Field(default_factory=dict)


class WorkerOutput(Contract):
    status: Literal["SUCCEEDED", "BLOCKED", "FAILED"]
    artifact: dict[str, str] | None = None
    artifact_ports: dict[str, ArtifactRef] | None = None
    business: dict | None = None
    deliverable: bool = False
    summary: dict = Field(default_factory=dict)
    issues: list[str] = Field(default_factory=list)
    verified_inputs: dict[str, str] = Field(default_factory=dict)
    conflict: dict | None = None
    compute_ms: float
    receipt: str | None = None


def accept_worker_output(raw, run, key):
    output = WorkerOutput.model_validate(raw)
    # Preserve the strict input contract before inspecting nested business metrics.
    normalize_result(output.model_dump(exclude_unset=True))
    step = run["steps"][key]
    if run.get("protocol_version") == "1.0" and output.receipt != step["attempt_id"]:
        raise ValueError("计算回执与当前尝试不符")
    accepted = output.model_dump(exclude_unset=True, exclude={"receipt"})
    if output.artifact is not None:
        from pathlib import Path
        from pig_agent.agent.runtime.adapters import publication
        path = Path(output.artifact["path"]).resolve()
        folder = (Path(step["attempt_dir"]) / "result").resolve()
        if path != folder / "report.json":
            raise ValueError("产物位置与本次尝试不符")
        node = dict(tool_id=step["tool_id"], review=step.get("review"), params={})
        if "relationship_scale" in step:
            node["params"]["scale"] = step["relationship_scale"]
        published = publication(Path(output.artifact["path"]), node, run["dataset_snapshot_id"])
        for field in ("artifact","status","summary","business","deliverable"):
            if getattr(output, field) != published[field]:
                raise ValueError("计算回执与重新核验的产物不符")
        if output.artifact_ports is not None and accepted["artifact_ports"] != published["artifact_ports"]:
            raise ValueError("计算回执端口不符")
        accepted["artifact_ports"] = published["artifact_ports"]
        if step.get("adaptive") and output.status == "SUCCEEDED":
            from pig_agent.domains.breeding.adaptation import verified_parameters
            accepted["effective_parameters"] = verified_parameters(step, run["steps"], output.summary)
        if "input_ports" in step:
            inputs = bind_inputs(step, run["steps"], run["dataset_snapshot_id"])
            if inputs != step["input_ports"] or output.verified_inputs != {k:v["sha256"] for k,v in inputs.items()}:
                raise ValueError("计算输入与领取时的端口不符")
    elif output.status == "SUCCEEDED" or output.deliverable or output.artifact_ports is not None:
        raise ValueError("缺少计算产物")
    for parent, checksum in output.verified_inputs.items():
        if parent not in step["needs"] or checksum != (run["steps"][parent].get("artifact") or {}).get("sha256"):
            raise ValueError("前置产物摘要与回执不符")
    return accepted


def bind_calculation(tool, kwargs, *, stage):
    from pig_agent.tools import get_tool
    registered = {name for name, spec in CALCULATIONS.items() if spec.stage == stage}
    decision = decide(tool, [PolicyLayer(stage, allowed=frozenset(registered))])
    if not decision.allowed:
        raise ValueError("工具未登记或当前阶段无调用权限")
    try:
        return signature(get_tool(tool)).bind(**kwargs)
    except TypeError as exc:
        raise ValueError("计算参数不符合工具签名") from exc


def verify_report(node, report, snapshot):
    header = ReportHeader.model_validate({name: value for name,value in report.items()
                                          if name in ReportHeader.model_fields})
    if header.tool_id != node["tool_id"]:
        raise ValueError("工具返回的身份不一致")
    if header.status == "SUCCEEDED":
        if header.dataset_snapshot_id != snapshot:
            raise ValueError("产物所属快照不匹配")
        if "preview" in node["params"] and header.preview != node["params"]["preview"]:
            raise ValueError("产物预览状态不一致")
        from pig_agent.domains.breeding.report_contracts import validate_result
        validate_result(header.tool_id,report)
    return header
