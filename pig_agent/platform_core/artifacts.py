"""Content-addressed ports. Locators stay in the owning account's run store."""
import hashlib
import json
from contextlib import contextmanager
from pathlib import Path, PureWindowsPath

from .protocol import ArtifactRef


def checksum(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def read_artifact(artifact, *, cache=None):
    path = Path(artifact["path"])
    expected = artifact["sha256"]
    if path.is_symlink() or checksum(path) != expected:
        raise ValueError("报告摘要不一致，请重新计算")
    raw = cache.request(expected) if cache is not None else None
    if raw is None:
        raw = path.read_bytes()
        if hashlib.sha256(raw).hexdigest() != expected:
            raise ValueError("读取期间报告发生变化")
        if cache is not None:
            cache.request(expected, raw)
    if hashlib.sha256(raw).hexdigest() != expected:
        raise ValueError("报告缓存摘要不一致")
    result = json.loads(raw)
    if not isinstance(result, dict) or not isinstance(result.get("artifacts", {}), dict):
        raise ValueError("报告清单无效")
    for name, digest in result.get("artifacts", {}).items():
        file = path.parent / name
        if (not name or name in {".", ".."} or ":" in name or PureWindowsPath(name).name != name
                or file.is_symlink() or file.resolve().parent != path.parent.resolve()
                or not file.is_file() or checksum(file) != digest):
            raise ValueError("附属文件位置或摘要不匹配")
    return result


def reference(tool, snapshot, digest, kind="report"):
    return ArtifactRef(artifact_id=f"sha256:{digest}", contract=f"{tool}.{kind}@1",
                       snapshot=snapshot, sha256=digest).model_dump()


def inline_reference(role, snapshot, payload):
    """Small JSON facts travel in the checkpoint. The port records their content digest."""
    body = json.dumps(payload, sort_keys=True, allow_nan=False, ensure_ascii=False, separators=(",", ":"))
    return reference(role, snapshot, hashlib.sha256(body.encode("utf8")).hexdigest(), "facts")


def manifest(tool, snapshot, artifact, report):
    if report.get("tool_id") != tool or report.get("dataset_snapshot_id") not in (None, snapshot):
        raise ValueError("报告与工具或快照不匹配")
    ports = {"report": reference(tool, snapshot, artifact["sha256"])}
    for i, (_, digest) in enumerate(sorted(report.get("artifacts", {}).items())):
        ports[f"file_{i}"] = reference(tool, snapshot, digest, "file")
    return ports


def resolve(step, snapshot, *, requested=None, cache=None, downstream=False):
    """Resolve only within a caller-selected step. Old runs rebuild ports from verified files."""
    if downstream and not usable(step):
        raise ValueError("当前步骤未通过下游使用门槛")
    artifact = step["artifact"]
    report = read_artifact(artifact, cache=cache)
    ports = manifest(step["tool_id"], snapshot, artifact, report)
    if step.get("artifact_ports", ports) != ports or report.get("status") != step["status"]:
        raise ValueError("报告端口或状态与登记记录不符")
    if downstream and report.get("dataset_snapshot_id") != snapshot:
        raise ValueError("上游报告缺少当前快照")
    if requested is not None and ArtifactRef.model_validate(requested).model_dump() != ports["report"]:
        raise ValueError("输入引用与当前报告不一致")
    return report


def usable(step):
    if (step.get("business") or {}).get("can_use_downstream") is False:
        return False
    if (step.get("professional_review") or {}).get("verdict") == "blocked":
        return False
    return step["status"] == "SUCCEEDED" or (
        step["tool_id"] == "define_cohorts" and step["status"] == "BLOCKED" and bool(step.get("deliverable")))


def bind_inputs(step, steps, snapshot, *, eligible=None):
    """Bind both data dependencies and policy-only dependencies to the approved attempt."""
    selected = step.get("accepted_dependencies", step["needs"])
    if not set(selected) <= set(step["needs"]) or len(set(selected)) != len(selected):
        raise ValueError("未授权或重复的输入端口")
    if not step.get("min_success") and set(selected) != set(step["needs"]):
        raise ValueError("缺少必需输入端口")
    if step.get("min_success"):
        expected = eligible(step, steps) if eligible else [k for k in step["needs"] if usable(steps[k])]
        if len(selected) < step["min_success"] or set(selected) != set(expected):
            raise ValueError("未按规则选择可比较的前置结果")
    ports = {}
    for name in selected:
        parent = steps[name]
        if not usable(parent) or not parent.get("artifact"):
            raise ValueError("上游产物不可用")
        ref = reference(parent["tool_id"], snapshot, parent["artifact"]["sha256"])
        if parent.get("artifact_ports", {"report": ref}).get("report") != ref:
            raise ValueError("上游端口与摘要不匹配")
        ports[name] = ref
    return ports


class ArtifactStore:
    """Resolve an account-owned run and step, never a caller-supplied filesystem path."""
    def __init__(self, store):
        self.store = store

    def _resolve(self, run_id, key):
        run = self.store.read(run_id)
        step = run["steps"].get(key)
        if not step or not step.get("artifact") or not step.get("deliverable"):
            raise ValueError("没有已交付的产物")
        sid = run["dataset_snapshot_id"]
        report = resolve(step, sid, downstream=True)
        ports = manifest(step["tool_id"], sid, step["artifact"], report)
        return step, report, ports

    def ports(self, run_id, key):
        return self._resolve(run_id, key)[2]

    @contextmanager
    def open(self, run_id, key, port, requested):
        step, report, ports = self._resolve(run_id, key)
        ref = ArtifactRef.model_validate(requested)
        if ports.get(port) != ref.model_dump():
            raise ValueError("产物不属于所请求的端口")
        path = Path(step["artifact"]["path"])
        if port != "report":
            path = path.parent / sorted(report["artifacts"])[int(port.removeprefix("file_"))]
        with path.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != ref.sha256:
                raise ValueError("打开产物时内容已变化")
            stream.seek(0)
            yield stream
