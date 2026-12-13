"""在本地计算子进程中装配参数，按摘要读取上游，统一结果的发布格式。"""

import json
import hashlib
from pathlib import Path

from pig_agent.domain.genotype_files import sha256
from pig_agent.domain.snapshot import load_snapshot, snapshot_id
from pig_agent.tools import get_tool
from pig_agent.tools.genotype_qc import QCProfile
from pig_agent.agent.state import encode

FILE_TOOLS = {"convert_genotypes", "genotype_qc", "harmonize_genotypes", "impute", "run_pca"}


def read_artifact(artifact, *, cache=None):
    """验证报告和报告中登记的全部文件。损坏的缓存不能继续输入模型或用于续跑。"""
    path = Path(artifact["path"])
    if sha256(path) != artifact["sha256"]:
        raise ValueError("产物报告摘要不一致，请重算")
    # 缓存仅用于网站查询。文件摘要仍须核验，缓存命中也不能掩盖原件损坏。
    checksum = artifact["sha256"]
    raw = cache.request(checksum) if cache is not None else None
    if raw is None:
        raw = path.read_bytes()
        if hashlib.sha256(raw).hexdigest() != checksum:
            raise ValueError("报告在读取期间发生变化")
        if cache is not None:
            cache.request(checksum, raw)
    result = json.loads(raw)
    for name, checksum in result.get("artifacts", {}).items():
        if Path(name).name != name or sha256(path.parent / name) != checksum:
            raise ValueError(f"上游文件 {name} 摘要不一致，请重算")
    return result


def publication(path, node, sid):
    """核对工具身份、状态及快照，返回轻量索引。受阻报告只开放明确的部分结果。"""
    artifact = {"path": str(path), "sha256": sha256(path)}
    result = read_artifact(artifact)
    status = result["status"]
    if result["tool_id"] != node["tool_id"] or status not in ("BLOCKED", "SUCCEEDED"):
        raise ValueError("工具返回的名称或状态不一致")
    if status == "SUCCEEDED" and result["dataset_snapshot_id"] != sid:
        raise ValueError("产物所属快照不匹配")
    if (
        status == "SUCCEEDED"
        and "preview" in node["params"]
        and result.get("preview") != node["params"]["preview"]
    ):
        raise ValueError("预览状态不一致")
    # 部分工具即使无法交付名单或整数，也能交付排名、存栏或可用观测。
    partial = any(
        result.get(k) for k in ("ranks", "cohorts", "baseline_stats", "bases", "counts", "core_metrics")
    )
    summary = {
        k: result[k]
        for k in (
            "input_samples",
            "input_variants",
            "samples",
            "variants",
            "imputed",
            "unresolved",
            "uncovered",
            "variance_explained",
            "model_id",
            "device",
            "device_fallback",
            "trait_code",
            "estimate_type",
            "coverage",
            "matched_count",
            "allocated",
            "remaining",
            "total",
            "counts",
            "common_count",
            "model_run_id",
        )
        if k in result
    }
    for key in ("estimates", "index_scores", "selected", "pairs", "matches", "ranks", "pc_scores"):
        if key in result:
            summary[key + "_count"] = len(result[key])
    if node["tool_id"] == "ingest":
        summary["animals"] = result["summary"]["animals"]
    if node["tool_id"] == "define_cohorts":
        # 分群只汇总各角色头数，不向对话模型传递个体名单。
        for role in ("scope", "reference", "candidate", "index_base"):
            if role in result.get("cohorts", {}):
                summary[role + "_count"] = len(result["cohorts"][role])
    if node["tool_id"] == "compute_replacements":
        # 允许汇报未取整的原始乘积，缺少取整条件时仍保留正式结果为空。
        for sex in ("公", "母"):
            group = result.get("groups", {}).get(sex, {})
            if group.get("raw") is not None:
                summary[sex + "_raw"] = group["raw"]
            if group.get("replacements") is not None:
                summary[sex + "_heads"] = group["replacements"]
    if node["tool_id"] == "match_pairs":
        # 分配的窝数和参与的公、母猪头数是三个独立量，不能用配对行数推断。
        matches = result.get("matches", [])
        summary["allocated_litters"] = result.get("allocated", 0)
        summary["used_males"] = len({row["male"] for row in matches})
        summary["used_females"] = len({row["female"] for row in matches})
    if node["tool_id"] == "select_animals" and result.get("targets"):
        for sex, target in result["targets"].items():
            if sex in ("公", "母"):
                summary[sex + "_selected"] = target - result["unfilled"][sex]
    if node["tool_id"] == "fit_model":
        # 只发布人数，避免模型把训练群人数误报成预测数，名单保留在本地报告。
        summary["train_count"] = len(result.get("train_ids", []))
    if node["tool_id"] == "compare_models":
        # 提取每种模型的汇总指标，舍弃个体号、验证标签和模型运行哈希。
        fields = ("model_id", "covered", "correlation", "mae", "rmse")
        summary["metrics"] = [
            {field: row[field] for field in fields if field in row}
            for row in result.get("comparison", {}).values()
        ]
    return dict(
        status=status,
        artifact=artifact,
        business=result.get("business"),
        deliverable=status == "SUCCEEDED" or partial,
        summary=summary,
        issues=result.get("issues", [])[:15],
    )


def execute(node, steps, directory, sid):
    """把已确认的依赖转成专业工具所需的对象。子进程只写私有暂存目录，不自行发布。"""
    tool = node["tool_id"]
    kwargs = dict(node["params"])
    reports = {}

    def resolve(key, ref):
        """按参数角色分别加载档案、文件目录、单份报告或按名称绑定的报告集合。"""
        if isinstance(ref, list):
            return [resolve(key, item) for item in ref]
        if isinstance(ref, dict):
            return {name: resolve(key, item) for name, item in ref.items()}
        if (steps[ref].get("business") or {}).get("can_use_downstream") is False:
            raise ValueError("前置业务证据不足，暂停下游计算")
        artifact = steps[ref]["artifact"]
        if ref not in reports:
            reports[ref] = read_artifact(artifact)
        folder = Path(artifact["path"]).parent
        if key == "candidates":
            return reports[ref]["cohorts"].get("candidate", [])
        if key == "dataset":
            # 通过已核验的导入报告读取对应版本，也能读取旧工作空间的 snapshot.json。
            name = "pig_records.json" if "pig_records.json" in reports[ref]["artifacts"] else "snapshot.json"
            data = load_snapshot(folder / name)
            if snapshot_id(data) != sid:
                raise ValueError("档案版本不一致")
            return data
        if key in ("source_dir", "sources"):
            return folder
        return reports[ref]

    for param, ref in node["refs"].items():
        kwargs[param] = resolve(param, ref)
    if tool == "genotype_qc" and "profile" in kwargs:
        kwargs["profile"] = QCProfile(**kwargs["profile"])
    if tool in FILE_TOOLS:
        kwargs["output_dir"] = directory
    # 文件类工具自行发布到不存在的新目录。其余函数的字典只写一次，最后由监督进程核对。
    result = get_tool(tool)(**kwargs)
    report = directory / "report.json"
    if tool not in FILE_TOOLS:
        directory.mkdir()
        report.write_text(encode(result), encoding="utf8")
    return publication(report, node, sid)
