"""将用户明确请求的结果反向展开为有向无环图。这里只检查输入，不执行正式分析。"""

import inspect
import json
import re
from dataclasses import asdict
from graphlib import TopologicalSorter
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

from pig_agent.devices import preference
from pig_agent.domain.genotype_files import sha256
from pig_agent.tools import get_tool
from pig_agent.tools._common import digest
from pig_agent.tools._models import MODELS, model_spec
from pig_agent.paths import PROJECT_ROOT
from pig_agent.agent.workflow.eligibility import exclusion
from pig_agent.agent.workflow.checkpoints import configure_checks
from pig_agent.tools.compute_index import INDEX_TRAITS, resolve_weights
from pig_agent.tools.genotype_qc import QCProfile

# 用户只填写领域参数，输出目录、档案、报告和矩阵路径由调度器绑定。
MANAGED = {
    "dataset",
    "source_dir",
    "output_dir",
    "sources",
    "cohorts",
    "cohort_report",
    "preview",
    "evaluations",
    "pair_report",
    "selection_report",
    "ranking",
    "core",
    "index",
    "pca",
    "group",
}


def implementation_id():
    """源码或计算后端发生变化时使旧缓存失效，避免同名求解器跨版本复用。"""
    root = PROJECT_ROOT / "pig_agent"
    parts = {
        str(p.relative_to(root)): sha256(p)
        for p in root.rglob("*") if p.suffix in {".py", ".json"}
    }
    for lib in (
        "numpy",
        "torch",
        "scikit-learn",
        "lightgbm",
        "xgboost",
        "cuml",
        "cuml-cu12",
        "cuml-cu13",
    ):
        try:
            parts[lib] = version(lib)
        except PackageNotFoundError:
            parts[lib] = None
    return digest(parts)


def references(refs):
    """展开单一输入、有序比较清单和按性状或芯片命名的多输入，去掉重复依赖。"""
    deps = []
    for value in refs.values():
        if isinstance(value, dict):
            deps.extend(value.values())
        elif isinstance(value, list):
            deps.extend(value)
        else:
            deps.append(value)
    return list(dict.fromkeys(deps))


def pending_rules(request):
    """列出可先交付部分结果的业务条件缺口。零容量和用户确认的空规则不得算作缺件。"""
    fields = {
        "selection": ("rules", "stage", "cutoff"),
        "pairs": ("weights", "score_version"),
        "matching": (
            "total_litters",
            "scale",
            "max_relationship",
            "forbid_same_litter",
            "male_capacity",
            "female_capacity",
            "rules",
        ),
        "cull": ("rules",),
        "replacements": ("rates", "basis", "rounding"),
    }
    missing = {}
    for name, keys in fields.items():
        if name not in request:
            continue
        opts = request[name]
        gaps = [k for k in keys if opts.get(k) is None]
        if name == "selection":
            if not any(opts.get(k) for k in ("quotas", "per_litter", "tier_limits", "rates")):
                gaps.append("quotas / per_litter / tier_limits / rates")
            if opts.get("rates") and not opts.get("rounding"):
                gaps.append("rounding")
        if name == "cull" and opts.get("rules") == []:
            gaps.append("rules")
        if gaps:
            missing[name] = gaps
    return missing


def compile_steps(request, info, implementation, *, weights_file=None):
    """把本次请求编译为白名单工具调用。目标、补件提示和复用键在确认前一并交付。"""
    known = {
        "inputs",
        "mode",
        "goal",
        "quality_ack",
        "review",
        "preview",
        "cohorts",
        "convert",
        "qc",
        "harmonize",
        "impute",
        "pca",
        "models",
        "compare",
        "index",
        "selection",
        "pairs",
        "matching",
        "core",
        "cull",
        "replacements",
    }
    if not isinstance(request, dict):
        raise TypeError("方案应为 JSON 对象")
    if set(request) - known:
        raise ValueError(f"未知方案字段 {sorted(set(request) - known)}")
    for key, opts in request.items():
        if key not in ("preview", "mode", "goal", "quality_ack") and not isinstance(opts, dict):
            raise TypeError(f"{key} 应为配置对象")
    for name in ("models", "convert"):
        if not all(isinstance(item, dict) for item in request.get(name, {}).values()):
            raise TypeError(f"{name} 中每项需要独立的参数对象")
    preview = request.get("preview", False)
    if type(preview) is not bool:
        raise TypeError("preview 必须为布尔值")
    from pig_agent.agent.ingestion.quality import guard

    if request.get("mode", "recommended") not in ("manual", "recommended", "auto"):
        raise ValueError("请选择手动、智能推荐或自动分析模式")
    quality = info["quality"]
    acknowledged = request.get("quality_ack") == quality["quality_id"]
    if "quality_ack" in request and not acknowledged:
        raise ValueError("质量确认已过期，请核对最新数据版本")
    steps = {}
    models = request.get("models", {})
    if "models" in request and not models:
        raise ValueError("models 需要指定至少一个评估任务")

    def add(key, tool, params, refs=None, *, goal=False, reason=None, internal=None):
        """创建单个节点。提前发现缺件，但仅阻塞该分支，避免覆盖受管参数。"""
        if not isinstance(params, dict) or MANAGED.intersection(params):
            raise ValueError(f"{key} 需要参数对象，不能传入调度器管理的字段")
        refs = refs or {}
        args = {**params, **(internal or {})}
        signature = inspect.signature(get_tool(tool))
        if "preview" in signature.parameters:
            args["preview"] = preview
        # 只校验参数结构。实际文件及上游报告在计算子进程中加载。
        if key != "ingest":
            bound = {**args, **refs}
            if "output_dir" in signature.parameters:
                bound["output_dir"] = None
            unknown = set(bound) - signature.parameters.keys()
            if unknown:
                raise ValueError(f"{key} 未知参数 {sorted(unknown)}")
            from pig_agent.domains.breeding.request_contracts import plan_parameters
            plan_parameters(tool, args).model_validate_json(json.dumps(args, allow_nan=False))
            absent = [
                k for k, p in signature.parameters.items() if p.default is p.empty and k not in bound
            ]
            if absent:
                reason = reason or f"{key} 缺少参数 {absent}"
        reason = reason or guard(tool, args, quality, acknowledged, preview)
        steps[key] = dict(
            tool_id=tool, params=args, refs=refs, needs=references(refs), goal=goal, blocked=reason
        )

    add("ingest", "ingest", {})
    population = request.get("qc", {}).get("population")
    role = isinstance(population, str) and population != "all"
    # 决策日向上游传播。无关的核心群统计保留自己的统计日期。
    cohort_plan = dict(request.get("cohorts", {}))
    dates = {request.get("selection", {}).get("cutoff")}
    core = request.get("core", {})
    if core.get("use_index") or any(r.get("field") in ("IT", "IT_percentile")
                                    for r in request.get("cull", {}).get("rules") or []):
        dates.add(core.get("cutoff"))
    dates.discard(None)
    if dates:
        from datetime import date
        earliest = min(date.fromisoformat(day) for day in dates)
        if len(dates) > 1 and not cohort_plan.get("cutoff"):
            raise ValueError("多个决策日共用评估，请明确共同的较早分群截止日或拆分计划")
        if cohort_plan.get("cutoff") and date.fromisoformat(cohort_plan["cutoff"]) > earliest:
            raise ValueError("分群截止日晚于决策日，请调整日期或拆分计划")
        cohort_plan.setdefault("cutoff", earliest.isoformat())
    if "cohorts" in request or models or "index" in request or role:
        add(
            "cohorts",
            "define_cohorts",
            {"plan": cohort_plan},
            {"dataset": "ingest"},
            goal="cohorts" in request,
        )

    # 纯系谱模型及核心群统计可以完全绕过基因型处理。
    need_pca = "pca" in request or any(m.get("use_pca") for m in models.values())
    need_qc = (
        need_pca
        or "qc" in request
        or request.get("pairs", {}).get("method") == "G"
        or any(m.get("model_id") != "ablup" for m in models.values())
    )
    need_align = "harmonize" in request or "impute" in request
    if need_qc or need_align or "convert" in request:
        sets = info["genotype_sets"]
        configs = request.get("convert", {k: {} for k in sets})
        multi = len(configs) > 1
        upstream = {}
        for i, (group, options) in enumerate(configs.items(), 1):
            meta = sets.get(group)
            folder = info["sources"].get(group)
            reason = None
            if not meta or not folder:
                reason = f"{group} 缺少已登记的 PED/MAP 或 inputs.source_dir"
            elif any(
                info["files"].get(str(Path(folder) / meta[k])) != meta[sha]
                for k, sha in (("ped", "ped_sha256"), ("map_file", "map_sha256"))
            ):
                reason = f"{group} 原件缺失或与快照摘要不一致"
            elif not preview and not (
                options.get("chip") and (options.get("assembly") or meta["assembly"])
            ):
                reason = f"{group} 正式转换需明确 chip 和 assembly"
            key = f"convert_{i}"
            add(
                key,
                "convert_genotypes",
                options,
                {"dataset": "ingest"},
                reason=reason,
                goal="convert" in request,
                internal={"group": group, "source_dir": folder},
            )
            if multi and (need_align or need_qc):
                add(f"chip_{i}", "genotype_qc", {"stage": "chip"}, {"source_dir": key})
                key = f"chip_{i}"
            upstream[group] = key
        if not upstream:
            add(
                "convert",
                "convert_genotypes",
                {},
                goal="convert" in request,
                reason="缺少 PED/MAP 文件组",
            )
        parent = next(iter(upstream.values()), "convert")
        if need_align or multi and need_qc:
            opts = request.get("harmonize", {})
            add(
                "harmonize",
                "harmonize_genotypes",
                opts,
                {"sources": upstream},
                goal="harmonize" in request,
                reason=None
                if upstream and opts.get("reference") and opts.get("assembly")
                else "请提供芯片文件组、目标参考等位基因和组装版本",
            )
            parent = "harmonize"
        if "impute" in request:
            add(
                "impute",
                "impute",
                request["impute"],
                {"source_dir": parent},
                goal=True,
                reason=None if request["impute"].get("panel") else "缺少已定相猪参考面板",
            )
            parent = "impute"
        if need_qc:
            qc = dict(request.get("qc", {}))
            if "stage" in qc:
                raise ValueError("qc 只配置最终质控参数，stage 由流程确定")
            qc["profile"] = asdict(QCProfile(**qc.get("profile", {})))
            refs = {"source_dir": parent}
            if role:
                refs["cohort_report"] = "cohorts"
            add(
                "qc",
                "genotype_qc",
                qc,
                refs,
                goal="qc" in request,
                internal={"stage": "final"},
                reason=None if population else "请明确 qc.population 统计群",
            )
        if need_pca:
            add("pca", "run_pca", request.get("pca", {}), {"source_dir": "qc"}, goal="pca" in request)
            # Freeze the adaptive rule in the node signature before publishing a draft.
            if request.get("mode") == "auto" and not {"n_components", "fit_ids", "variant_ids"}.intersection(
                    steps["pca"]["params"]):
                steps["pca"]["adaptive"] = "qc_bounded_pca_v1"

    for name, spec in models.items():
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", name):
            raise ValueError("评估名称应为 1 至 64 位字母、数字、下划线或短横线")
        params = dict(spec)
        params["device"] = preference(params.get("device"))
        model, code = params.get("model_id"), params.get("trait_code")
        refs = {"dataset": "ingest", "cohorts": "cohorts"}
        if model != "ablup":
            refs["source_dir"] = "qc"
        use_pca = params.pop("use_pca", False)
        refit_pca = params.pop("refit_pca", False)
        if type(refit_pca) is not bool or (refit_pca and (not use_pca or params.get("validation_ids")
                or model == "ablup" or "cohorts" not in steps or not code)):
            raise ValueError("独立重拟合 PCA 仅适用于有分群的分型重训模型")
        if type(use_pca) is not bool:
            raise TypeError("use_pca 必须为布尔值")
        if use_pca:
            refs["pca"] = "pca"
        if refit_pca:
            key = "refit_pca_" + name
            settings = {k:v for k,v in request.get("pca",{}).items() if k not in ("fit_ids","project_ids")}
            add(key, "run_pca", settings, {"source_dir":"qc"})
            steps[key]["refit_trait"] = code
            steps[key]["needs"] = ["qc", "cohorts"]
            refs["pca"] = key
        reason = exclusion(info, model, code)
        if not reason and "reference" not in request.get("cohorts", {}).get("groups", {}):
            reason = "请明确 cohorts.groups.reference 参考群"
        elif not reason and not params.get("validation_ids") and not {"candidate", "index_base"}.intersection(
            request["cohorts"]["groups"]
        ):
            reason = "请明确候选群、指数基准群或验证名单"
        add("model_" + name, "fit_model", params, refs, goal=True, reason=reason)
        if request.get("mode") == "auto" and not reason:
            node = steps["model_" + name]
            node["training_gate"] = dict(trait=code, minimum=model_spec(model)["min_training"],
                                         typed=model not in ("ablup", "ssgblup"))
            if model == "kaml" and "top" not in (params.get("parameters") or {}):
                node["adaptive"] = "qc_bounded_kaml_v1"
    if "compare" in request:
        opts = dict(request["compare"])
        labels = opts.pop("runs", [])
        if len(set(labels)) != len(labels):
            raise ValueError("同一模型步骤不能重复参加比较")
        minimum = opts.pop("min_success", None)
        if minimum is not None and (type(minimum) is not int or not 2 <= minimum <= len(set(labels))):
            raise ValueError("compare.min_success 必须介于 2 和候选数量之间")
        add(
            "compare",
            "compare_models",
            opts,
            {"evaluations": ["model_" + k for k in labels]},
            goal=True,
            reason=None if len(set(labels)) >= 2 else "请绑定至少两个验证运行",
        )
        if minimum is not None:
            steps["compare"]["min_success"] = minimum
            if request.get("mode") == "auto":
                steps["compare"]["input_policy"] = "common_training_v1"
    if "index" in request:
        opts = dict(request["index"])
        bindings = opts.pop("bindings", {})
        reason = None
        if set(bindings) != INDEX_TRAITS:
            reason = "指数需绑定 TNB、CV、AGE、FCR、BF、LMT 六项正式 GEBV"
        else:
            # 在签名计算前固定权重。未提供权重时，只阻塞指数及其下游步骤。
            try:
                # 网站用户需要明确提供指数权重，只有命令行任务可以读取个人权重文件。
                if weights_file is None and opts.get("weights") is None:
                    raise ValueError("请为当前账号的任务明确提供 index.weights")
                opts["weights"] = resolve_weights(opts.get("weights"), weights_file=weights_file)
            except (OSError, ValueError) as exc:
                reason = str(exc)
        for code, label in bindings.items():
            if label in models:
                m = models[label]
                if (
                    m.get("validation_ids")
                    or m.get("trait_code") != code
                    or m.get("model_id") not in MODELS
                    or model_spec(m["model_id"])["estimate_type"] != "GEBV"
                ):
                    reason = f"{code} 必须绑定同一性状的正式 GEBV"
        add(
            "index",
            "compute_index",
            opts,
            {"cohorts": "cohorts", "evaluations": {c: "model_" + m for c, m in bindings.items()}},
            goal=True,
            reason=reason,
        )
    if "selection" in request:
        opts = dict(request["selection"])
        label = opts.pop("model", None)
        refs = {"dataset": "ingest", "ranking": "model_" + label if label else "index"}
        if label:
            opts.setdefault("basis", "GEBV")
        # 使用上游实际入群名单，避免将完整个体号列表写入模型请求。
        if opts.pop("use_candidates", False):
            if "candidates" in opts:
                raise ValueError("请在候选群引用与显式选留名单之间二选一")
            refs["candidates"] = "cohorts"
        direction = models.get(label, {}).get("higher_is_better") if label else True
        reason = None
        method = models.get(label, {}).get("model_id") if label else None
        if label and (opts.get("basis") != "GEBV" or method not in MODELS
                      or model_spec(method)["estimate_type"] != "GEBV"):
            reason = "选留依据需要同一模型的 GEBV，不能替换为 EBV 或一般预测值"
        elif direction is not None and opts.get("higher_is_better") not in (None, direction):
            reason = "选留与上游排序方向冲突，请重新确认"
        elif direction is None and opts.get("higher_is_better") is None:
            reason = "请确认排序方向"
        elif opts.get("higher_is_better") is None:
            opts["higher_is_better"] = direction
        add("selection", "select_animals", opts, refs, goal=True, reason=reason)
    if "pairs" in request:
        refs = {"dataset": "ingest"}
        opts = dict(request["pairs"])
        # 仅在任务明确指定时使用选留名单，旧任务仍可自行绑定两组候选及特征。
        from_selection = opts.pop("from_selection", False)
        if type(from_selection) is not bool:
            raise ValueError("pairs.from_selection 必须是布尔值")
        reason = None
        if from_selection:
            if {"males", "females", "features"} & opts.keys():
                raise ValueError("使用选留结果时不能同时指定公母清单或外部评分特征")
            refs["selection_report"] = "selection"
        elif "males" not in opts or "females" not in opts:
            reason = "请提供公母清单，或启用 pairs.from_selection"
        if opts.get("method") == "G":
            refs["source_dir"] = "qc"
        add("pairs", "score_pairs", opts, refs, goal=True, reason=reason)
    if "matching" in request:
        add("matching", "match_pairs", request["matching"], {"pair_report": "pairs"}, goal=True)
    if "core" in request:
        opts = dict(request["core"])
        enrich = opts.pop("use_index", False) or any(
            r["field"] in ("IT", "IT_percentile") for r in request.get("cull", {}).get("rules") or []
        )
        add("core", "summarize_core", opts, {"dataset": "ingest"}, goal=True)
        if enrich:
            add("core_index", "summarize_core", opts, {"dataset": "ingest", "index": "index"}, goal=True)
    if "cull" in request:
        field = (
            "core_index"
            if any(r["field"] in ("IT", "IT_percentile") for r in request["cull"].get("rules") or [])
            else "core"
        )
        add("cull", "cull_animals", request["cull"], {"core": field}, goal=True)
    if "replacements" in request:
        add("replacements", "compute_replacements", request["replacements"], {"core": "core"}, goal=True)
    if len(steps) == 1:
        steps["ingest"]["goal"] = True
    from pig_agent.domains.breeding.plugins import CAPABILITIES
    configure_checks(steps, request.get("review", {}))
    # 用上游签名递推失效范围。输入变化后不伪造旧报告中的档案 ID。
    graph = TopologicalSorter({k: s["needs"] for k, s in steps.items()})
    for key in graph.static_order():
        if key not in steps:
            continue
        node = steps[key]
        node["capability"] = CAPABILITIES.binding(node["tool_id"])
        missing = [k for k in node["needs"] if k not in steps]
        if missing:
            node["blocked"] = node["blocked"] or f"缺少前置配置 {missing}"
        node["key"] = digest(
            [
                implementation,
                info["dataset_snapshot_id"],
                preview,
                node,
                [steps[k]["key"] for k in node["needs"] if k in steps],
            ]
        )
    return steps
