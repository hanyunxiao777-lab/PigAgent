"""分析模式与任务展开。网站授权和标准由用户输入，模型只能提出受限的技术建议。"""

import re
from copy import deepcopy

from pig_agent.agent.workflow.registry import GOALS, SECTIONS
from pig_agent.agent.workflow.eligibility import baseline
from pig_agent.tools._common import digest
from pig_agent.tools._models import MODELS
from pig_agent.tools.compute_index import INDEX_TRAITS

MODES = ("manual", "recommended", "auto")
# 模型可建议技术方案。名额、业务规则、群体清单等只保留为待用户填写的建议。
TECHNICAL = {
    "models": {"model_id", "trait_code", "use_pca"},
    "pca": {"n_components"}, "qc": {"population"},
    "selection": {"model"}, "index": {"bindings"},
    "pairs": {"from_selection"}, "compare": {"runs"},
    "core": set(), "cohorts": set(), "cull": set(), "matching": set(),
    "replacements": set(), "harmonize": set(), "impute": set(),
}


def combine_goals(goals, patch, text):
    """合并一次工具调用中明确列出的多个目标，保留各独立分支，避免第二次起草覆盖第一次。"""
    if not isinstance(goals, list) or not goals or any(g not in GOALS for g in goals):
        raise ValueError("请列出本次所有分析目标")
    if not isinstance(patch, dict):
        raise ValueError("技术配置应为对象")
    changes = deepcopy(patch)
    requested = set(goals)
    # 用户明确限定为评估时，只保留评估所需模块，不扩成名单和配种。
    if "genomic_selection" in requested and re.search("性状评估|基因组评估|育种值评估", text) and not re.search(
        "基因组选择|选留|选配|配种|综合指数", text
    ):
        requested.discard("genomic_selection")
        requested.add("evaluation")
        for extra in ("index", "selection", "pairs", "matching"):
            changes.pop(extra, None)
    # 防止“核心群管理”自动附带未请求的淘汰或更新。只对初始自然语言草案收窄范围，
    # 不影响表单已有的规则，也不把用户文本解析成阈值、容量或可执行的参数。
    if requested & {"core", "culling", "replacement", "core_management"} or changes.keys() & {"cull", "replacements"}:
        if requested & {"core", "culling", "replacement", "core_management"}:
            requested.add("core")
        requested.difference_update({"culling", "replacement", "core_management"})
        positive = re.sub(r"(?:不需要|不做|不要|不含|排除|无需|暂缓)[^，。；,]*", "", text)
        for term, goal, key in (("淘汰|剔除|去留|cull", "culling", "cull"),
                                ("更新|补充后备|替换|replacement", "replacement", "replacements")):
            if re.search(term, positive, re.I):
                requested.add(goal)
            else:
                changes.pop(key, None)
        if {"culling", "replacement"} <= requested:
            requested.add("core_management")
    goals = sorted(requested)
    # 选用依赖最完整的目标作为骨架，其他目标作为独立步骤，缺件时仍能计算可行部分。
    for goal in ("genomic_selection", "evaluation", "core_management", "replacement", "culling",
                 "core", "mating", "impute", "pca", "qc", "overview"):
        if goal in requested:
            changes["goal"] = goal
            break
    sections = {
        "core_management": ("core", "cull", "replacements"), "core": ("core",),
        "replacement": ("core", "replacements"), "culling": ("core", "cull"),
        "mating": ("pairs", "matching"), "impute": ("impute", "qc"), "pca": ("pca", "qc"), "qc": ("qc",),
    }
    for goal in goals:
        for step in sections.get(goal, ()):
            if changes["goal"] == "genomic_selection" and step == "pairs":
                continue
            changes.setdefault(step, {})
    return changes


def model_changes(patch, request):
    """剥离未获批准的参数。模型不能改变已配置参数，候选业务值留在用户确认卡内。"""
    if not isinstance(patch, dict) or patch.keys() - TECHNICAL.keys() - {"goal"}:
        raise ValueError("模型只能起草技术方案")
    if request.get("mode") == "manual" and patch:
        raise ValueError("手动模式请通过参数表指定方法")
    if request.get("mode") == "auto":
        # 自动授权只允许服务端根据已授权的目标展开技术依赖，不采纳本轮模型新增的范围。
        if not request.get("goal") or patch.get("goal", request["goal"]) != request["goal"]:
            raise ValueError("自动模式需要用户指定分析目标")
        return {}, {}
    safe, proposed = {}, {}
    for section, fields in patch.items():
        if section == "goal":
            if fields not in GOALS:
                raise ValueError("未知分析目标")
            if "goal" not in request:
                safe["goal"] = fields
            continue
        if not isinstance(fields, dict):
            raise ValueError("每个步骤应为参数对象")
        entries = fields if section == "models" else {"": fields}
        for name, values in entries.items():
            if not isinstance(values, dict):
                raise ValueError("模型参数应为对象")
            existing = request.get(section, {})
            if section == "models":
                existing = existing.get(name, {})
            chosen = {}
            for key, value in values.items():
                if key in existing and existing[key] == value:
                    continue
                allowed = key in TECHNICAL[section] and key not in existing and value is not None
                if section == "qc":
                    allowed = allowed and value in ("all", "reference", "candidate", "index_base")
                if section == "pca":
                    allowed = allowed and type(value) is int and 1 <= value <= 100
                if key == "model_id":
                    allowed = allowed and value in MODELS
                if key in ("trait_code", "model"):
                    allowed = allowed and isinstance(value, str)
                if allowed:
                    chosen[key] = value
                else:
                    path = ".".join(x for x in (section, name, key) if x)
                    proposed[path] = value
            if section == "models":
                if chosen:
                    safe.setdefault(section, {})[name] = chosen
            else:
                safe[section] = chosen
    return safe, proposed


def expand(request, dataset):
    """将用户选择的目标编译为常规工具参数。使用本地群体引用，不把编号提供给模型。"""
    mode = request.get("mode", "recommended")
    goal = request.get("goal")
    if mode not in MODES or (goal is not None and goal not in GOALS):
        raise ValueError("请核对模式与分析目标")
    if any(not isinstance(section, dict) for k, section in request.items()
           if k not in ("goal", "mode", "quality_ack", "preview")):
        raise ValueError("任务步骤必须提供参数对象")
    if not isinstance(request.get("cohorts", {}).get("groups", {}), dict):
        raise ValueError("分群角色必须是对象")
    if not all(isinstance(v, dict) for v in request.get("models", {}).values()):
        raise ValueError("模型配置必须是对象")
    if mode == "manual":
        if goal:
            raise ValueError("手动模式请直接配置步骤和模型，不使用自动目标")
        return []
    if not goal:
        return []
    notes = []
    summary = dataset["summary"]
    traits = sorted(code for code, counts in summary["traits"].items() if counts.get("valid"))
    request.setdefault("cohorts", {})
    groups = request["cohorts"].setdefault("groups", {})
    if ("pca" in request or "impute" in request) and goal not in ("evaluation", "genomic_selection"):
        request.setdefault("qc", {}).setdefault("population", "all")
    if goal in ("qc", "pca", "impute"):
        request.setdefault("qc", {}).setdefault("population", "all")
        notes.append("使用全部芯片样本进行质控，结果范围限本批芯片。")
        if goal == "pca":
            request.setdefault("pca", {})
        if goal == "impute":
            request.setdefault("impute", {})
    if goal in ("evaluation", "genomic_selection"):
        # 根据系谱和分型覆盖生成基线建议，具体模型的最低条件由编译器再次检查。
        method = baseline(dataset)
        # 用户可提供精确角色范围。没有候选群定义时只列出建议，禁止静默把全群当作候选。
        if traits and "reference" not in groups:
            groups["reference"] = {} if method in ("ablup", "ssgblup") else {"has_genotype": True}
            notes.append("参考范围为技术建议，各性状仅取有效测定。请确认参考群与候选群是否允许重叠。")
        if "candidate" not in groups:
            notes.append("请指定 cohorts.groups.candidate，可按批次或规范编号筛选。")
        if not traits:
            notes.append("缺少有效性状测定，先交付档案及分群。")
        if traits and not request.get("models"):
            request["models"] = {code: dict(model_id=method, trait_code=code) for code in traits}
            notes.append({
                "ablup": "仅有系谱和表型时建议 ABLUP，输出 EBV，不能替代综合指数需要的 GEBV。",
                "ssgblup": "分型覆盖不全且测定个体有双亲，建议使用 ssGBLUP 结合系谱和芯片。",
                "gblup": "按性状建立 GBLUP 基线，使用质控后的芯片，缺芯片时暂停评估。",
            }[method])
        for spec in request.get("models", {}).values():
            spec.setdefault("model_id", method)
        if any(m.get("model_id") != "ablup" for m in request.get("models", {}).values()):
            request.setdefault("qc", {}).setdefault("population", "reference")
        if goal == "genomic_selection":
            models = request.get("models", {})
            bindings = {v["trait_code"]: k for k, v in models.items() if v.get("trait_code") in INDEX_TRAITS}
            request.setdefault("index", {}).setdefault("bindings", bindings)
            selection = request.setdefault("selection", {})
            if "candidate" in groups:
                selection.setdefault("use_candidates", "candidates" not in selection)
            if "index_base" not in groups:
                notes.append("综合指数需要确认基准群与权重。缺项时保留可算的单性状评估。")
            request.setdefault("pairs", {"from_selection": True})
            request.setdefault("matching", {})
    if goal == "mating":
        request.setdefault("pairs", {})
        request.setdefault("matching", {})
    if goal in ("core", "culling", "replacement", "core_management"):
        request.setdefault("core", {})
        if goal in ("culling", "core_management"):
            request.setdefault("cull", {})
        if goal in ("replacement", "core_management"):
            request.setdefault("replacements", {})
        if not request["core"].get("members"):
            notes.append("请提供核心群成员清单及统计截止日。")
    return notes


def validate_grant(request, grant):
    """一次性授权精确绑定目标、档案版本和预览选项。授权只能由用户入口传入。"""
    if grant is None:
        return
    if request.get("mode") != "auto" or not isinstance(grant, dict):
        raise ValueError("只有自动模式可预授权")
    inputs = request["inputs"]
    expected = dict(dataset_id=inputs.get("dataset_id"), version_id=inputs.get("version_id"),
                    goal=request.get("goal"), preview=request.get("preview", True))
    if not all(expected[k] for k in ("dataset_id", "version_id", "goal")) or (
        type(grant.get("preview")) is not bool or grant != expected
    ):
        raise ValueError("授权范围与指定档案、目标或预览选项不一致")
    # 授权仅覆盖对应目标和必要前置步骤，不能附带其他独立任务。
    common = {"inputs", "quality_ack", "mode", "goal", "preview", "cohorts", "review"}
    if expected["goal"] not in SECTIONS or request.keys() - common - SECTIONS[expected["goal"]]:
        raise ValueError("请求包含超出授权目标的任务")
    if expected["goal"] in ("evaluation", "genomic_selection"):
        groups = request.get("cohorts", {}).get("groups", {})
        if not {"reference", "candidate"} <= groups.keys():
            raise ValueError("自动评估前请明确参考群与候选群")


def provenance(request, previous, model_patch, generated, revision):
    """逐项记录确认来源和内容摘要。数组作为一个用户确认单元，未修改的规则继承原始来源。"""
    fields = {}
    def walk(value, keys):
        """展开非空对象，空规则、0 和空列表同样记录。"""
        if isinstance(value, dict) and value:
            for key, item in value.items():
                walk(item, keys + (key,))
            return
        path = ".".join(keys)
        checksum = digest(value)
        old = previous.get(path, {})
        if old.get("digest") == checksum:
            fields[path] = old
            return
        origin = "user"
        if path in generated:
            origin = "planner"
        elif keys[0] in model_patch:
            origin = "model_suggestion"
        fields[path] = dict(origin=origin, revision=revision, digest=checksum)
    for name, section in request.items():
        if name != "inputs":
            walk(section, (name,))
    return fields
