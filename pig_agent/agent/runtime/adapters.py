"""在本地计算子进程中装配参数，按摘要读取上游，统一结果的发布格式。"""

import json
from collections import Counter
from pathlib import Path

from pig_agent.platform_core.artifacts import manifest, read_artifact, resolve as resolve_artifact
from pig_agent.domain.genotype_files import sha256
from pig_agent.domain.snapshot import load_snapshot, snapshot_id
from pig_agent.agent.execution import compute
from pig_agent.tools.genotype_qc import QCProfile
from pig_agent.agent.state import encode
from pig_agent.agent.tool_gateway import bind_calculation, verify_report

from pig_agent.domains.breeding.tool_catalog import CALCULATIONS
from pig_agent.domains.breeding.semantics import COHORTS, comparison_intent, comparison_scope, validate_metrics

FILE_TOOLS = {name for name, spec in CALCULATIONS.items() if spec.publishes_files}


def publication(path, node, sid):
    """核对工具身份、状态及快照，返回轻量索引。受阻报告只开放明确的部分结果。"""
    artifact = {"path": str(path), "sha256": sha256(path)}
    result = read_artifact(artifact)
    status = verify_report(node,result,sid).status
    # 部分工具即使无法交付名单或整数，也能交付排名、存栏或可用观测。
    partial = any(
        result.get(k) for k in ("ranks", "cohorts", "baseline_stats", "bases", "counts", "core_metrics")
    )
    summary = {
        k: result[k]
        for k in (
            "input_samples",
            "phenotype_review",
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
            "unit",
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
    if node["tool_id"] == "run_pca" and "n_components" in result:
        summary["n_components"] = result["n_components"]
    if node["tool_id"] == "define_cohorts":
        # 分群只汇总各角色头数，不向对话模型传递个体名单。
        for role in COHORTS:
            if role in result.get("cohorts", {}):
                summary[role + "_count"] = len(result["cohorts"][role])
        reference = result.get("cohorts", {}).get("reference", [])
        summary["label_heads"] = {
            code: sum(trait["animals"][animal]["value"] is not None for animal in reference)
            for code, trait in result.get("trait_records", {}).items()}
    if node["tool_id"] == "compute_replacements":
        if result.get("group_by", "sex") != "sex":
            summary["group_heads"] = sum(v["replacements"] for v in result.get("groups",{}).values()
                                         if v.get("replacements") is not None)
        # 允许汇报未取整的原始乘积，缺少取整条件时仍保留正式结果为空。
        for sex in ("公", "母"):
            group = result.get("groups", {}).get(sex, {})
            if group.get("raw") is not None:
                summary[sex + "_raw"] = group["raw"]
            if group.get("replacements") is not None:
                summary[sex + "_heads"] = group["replacements"]
    review = node.get("review") or {}
    if node["tool_id"] == "compute_index" and "candidate_ids" in result:
        if "min_trait_count" in review:
            summary["bound_trait_count"] = len(result["bindings"])
        summary["candidate_count"] = len(result["candidate_ids"])
        summary["decision_models"] = list(result["bindings"].values())
    if node["tool_id"] == "select_animals" and status == "SUCCEEDED":
        if "max_selection_rate" in review:
            summary["selection_candidates"] = len(result["candidate_ids"])
        if "min_selection_fulfillment" in review and result.get("targets"):
            summary["selection_target"] = sum(result["targets"].values())
    if node["tool_id"] == "select_animals" and result.get("ranking_id"):
        binding = result["ranking_id"]
        summary["decision_models"] = list(binding.values()) if isinstance(binding, dict) else [binding]
    if node["tool_id"] == "match_pairs":
        # 分配的窝数和参与的公、母猪头数是三个独立量，不能用配对行数推断。
        matches = result.get("matches", [])
        if status == "SUCCEEDED":
            if sum(row["litters"] for row in matches) != result["allocated"]:
                raise ValueError("配对明细与分配窝数不符")
            if result.get("constraints"):
                summary["target_litters"] = result["constraints"]["total_litters"]
        summary["allocated_litters"] = result.get("allocated", 0)
        summary["used_males"] = len({row["male"] for row in matches})
        summary["used_females"] = len({row["female"] for row in matches})
        if "max_sire_share" in review:
            totals = Counter()
            for row in matches:
                totals[row["male"]] += row["litters"]
            summary["max_sire_litters"] = max(totals.values(), default=0)
        scale = (result.get("constraints") or {}).get("scale")
        if matches and scale in ("A", "A/2") and "max_expected_inbreeding" in review:
            from pig_agent.domains.breeding.semantics import number
            coefficients = [number(row["relationship"]) / (2 if scale == "A" else 1) for row in matches]
            if min(coefficients) < 0 or max(coefficients) > 1 or scale != node["params"].get("scale"):
                raise ValueError("系谱亲缘值或尺度异常")
            summary["max_expected_inbreeding"] = max(coefficients)
    if node["tool_id"] == "select_animals" and result.get("targets"):
        for sex, target in result["targets"].items():
            if sex in ("公", "母"):
                summary[sex + "_selected"] = target - result["unfilled"][sex]
    if node["tool_id"] == "fit_model":
        # 只发布人数，避免模型把训练群人数误报成预测数，名单保留在本地报告。
        summary["train_count"] = len(result.get("train_ids", []))
        if status == "SUCCEEDED":
            if result.get("validation_ids") and len(set(result["validation_ids"])) != len(result["validation_ids"]):
                raise ValueError("验证名单存在重复个体")
            summary["comparison_intent"] = comparison_intent(result)
            summary["comparison_scope"] = comparison_scope(result)
            if result["model_id"] == "kaml" and "top" in result["parameters"]:
                summary["top"] = result["parameters"]["top"]
    if node["tool_id"] == "compare_models":
        # 提取每种模型的汇总指标，舍弃个体号、验证标签和模型运行哈希。
        if status == "SUCCEEDED":
            validation = set(result["validation_ids"])
            common = set(result["common_ids"])
            if len(common) != result["common_count"] or not common <= validation:
                raise ValueError("共同验证集与验证名单不符")
            summary["validation_count"] = len(validation)
            for row in result["comparison"].values():
                validate_metrics(row, len(common), len(validation))
            summary["validation_by_run"] = {
                key: row.get("correlation") for key,row in result["comparison"].items()
            }
        fields = ("model_id", "covered", "coverage", "correlation", "mae", "rmse")
        summary["metrics"] = [
            {field: row[field] for field in fields if field in row}
            for row in result.get("comparison", {}).values()
        ]
    return dict(
        status=status,
        artifact=artifact,
        artifact_ports=manifest(node["tool_id"], sid, artifact, result),
        business=result.get("business"),
        deliverable=status == "SUCCEEDED" or partial,
        summary=summary,
        issues=result.get("issues", [])[:15],
    )


def execute(node, steps, directory, sid, *, lifecycle=None, input_ports=None):
    """把已确认的依赖转成专业工具所需的对象。子进程只写私有暂存目录，不自行发布。"""
    tool = node["tool_id"]
    kwargs = dict(node["params"])
    reports = {}
    if input_ports is not None:
        for parent, expected in input_ports.items():
            reports[parent] = resolve_artifact(steps[parent], sid, requested=expected, downstream=True)
            if reports[parent].get("preview") is True and node["params"].get("preview") is False:
                raise ValueError("正式计算不能使用预览产物")

    def resolve(key, ref):
        """按参数角色分别加载档案、文件目录、单份报告或按名称绑定的报告集合。"""
        if isinstance(ref, list):
            return [resolve(key, item) for item in ref]
        if isinstance(ref, dict):
            return {name: resolve(key, item) for name, item in ref.items()}
        if ref not in node["needs"] or (input_ports is not None and ref not in input_ports):
            raise ValueError("引用超出已批准的依赖范围")
        artifact = steps[ref]["artifact"]
        if ref not in reports:
            reports[ref] = resolve_artifact(steps[ref], sid, downstream=True)
        if reports[ref].get("preview") is True and node["params"].get("preview") is False:
            raise ValueError("正式计算不能使用预览产物")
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
    if node.get("adaptive"):
        from pig_agent.domains.breeding.adaptation import runtime_parameters
        computed = runtime_parameters(node, reports["qc"])
        target = kwargs
        if node["adaptive"] == "qc_bounded_kaml_v1":
            if kwargs.get("model_id") != "kaml":
                raise ValueError("动态规则与模型不符")
            target = kwargs["parameters"] = dict(kwargs.get("parameters") or {})
        if computed.keys() & target.keys():
            raise ValueError("动态参数不能覆盖已指定的参数")
        target.update(computed)
    if node.get("refit_trait"):
        from pig_agent.tools._common import matrix
        cohorts = resolve("cohorts", "cohorts")
        trait = cohorts["trait_records"][node["refit_trait"]]["animals"]
        _, data = matrix(kwargs["source_dir"], kwargs["preview"])
        typed = {s.animal_id for s in data.samples}
        fit = [a for a in cohorts["cohorts"]["reference"] if a in typed and trait[a]["value"] is not None]
        kwargs.update(fit_ids=fit, project_ids=sorted(typed-set(fit)))
        del data
    if tool == "genotype_qc" and "profile" in kwargs:
        kwargs["profile"] = QCProfile(**kwargs["profile"])
    if tool in FILE_TOOLS:
        kwargs["output_dir"] = directory
    # 文件类工具自行发布到不存在的新目录。其余函数的字典只写一次，最后由监督进程核对。
    from pig_agent.platform_core.lifecycle import Lifecycle
    result = (lifecycle or Lifecycle()).call("tool",tool,lambda:compute(tool,kwargs),
        validate=lambda:bind_calculation(tool,kwargs,stage="worker"),
        verify=lambda value:verify_report(node,value,sid) and value)
    report = directory / "report.json"
    if tool not in FILE_TOOLS:
        directory.mkdir()
        report.write_text(encode(result), encoding="utf8")
    from pig_agent.agent.workflow.consistency import Conflict, verify
    hashes = {k: steps[k]["artifact"]["sha256"] for k in reports}
    if result["status"] == "SUCCEEDED":
        persisted = json.loads(report.read_bytes())
        try:
            verify(tool, persisted, kwargs, reports, hashes)
        except (Conflict, KeyError, TypeError, ArithmeticError, ValueError) as exc:
            message = str(exc) if isinstance(exc, Conflict) else "跨步骤证据缺失或格式异常"
            return dict(status="BLOCKED", issues=[message], conflict=dict(
                code=getattr(exc, "code", "EVIDENCE"), message=message,
                sources=hashes, rejected=sha256(report)))
    return dict(publication(report, node, sid), verified_inputs=hashes)
