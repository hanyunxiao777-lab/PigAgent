"""在读档阶段检查模型的数据前提，训练时仍由专业工具核验分群、变异与验证集。"""

from pig_agent.tools._models import MODELS, model_spec


def pedigree_coverage(dataset):
    """只统计有测定个体的亲本信息，避免向模型发送个体清单。"""
    rows = [p["info"] for p in dataset["pigs"].values() if p["traits"]]
    return dict(measured=len(rows), linked=sum(bool(p.get("sire_id") or p.get("dam_id")) for p in rows),
                complete=bool(rows) and all(p.get("sire_id") and p.get("dam_id") for p in rows))


def exclusion(info, model, trait):
    """返回首项可以在计算前确定的缺件。有效观测次数仅用作有效训练头数的上界。"""
    if model not in MODELS:
        return "模型未注册"
    spec = model_spec(model)
    summary = info["summary"]
    valid = summary["traits"].get(trait, {}).get("valid", 0)
    if not valid:
        return "缺少有效标签，请核对性状列、单位、日期和测定口径"
    binding = info.get("semantics", {}).get("traits", {}).get(trait, {})
    if binding.get("status") == "incomplete":
        return "有效观测缺少单位或测定口径，不能拟合此性状"
    if valid < spec["min_training"]:
        return "有效标签少于模型最低训练头数"
    if info.get("valid_heads", {}).get(trait, valid) < spec["min_training"]:
        return "有效标签头数低于最低训练头数"
    if spec["requires_genotypes"] and not summary.get("matched"):
        return "芯片与表型个体匹配为零"
    if spec["requires_pedigree"] and not info.get("pedigree", {}).get("linked"):
        return "缺少可用的亲本信息，需复核系谱"
    return None


def candidates(info, trait):
    """列出指定性状可进入预检的模型并区分输出语义，禁止把预测值当成育种值。"""
    if not isinstance(trait, str) or trait not in info["summary"]["traits"]:
        raise ValueError("请指定档案中已有的性状")
    available, excluded = [], {}
    for name in MODELS:
        reason = exclusion(info, name, trait)
        if reason:
            excluded[name] = reason
        else:
            spec = model_spec(name)
            available.append(dict(model_id=name, estimate_type=spec["estimate_type"],
                                  min_training=spec["min_training"]))
    binding = info.get("semantics", {}).get("traits", {}).get(trait, {})
    return dict(trait_code=trait, available=available, excluded=excluded,
                measurement=binding.get("status", "unknown"), unit=binding.get("unit"),
                note="仅按档案初筛。仍需核对分群、有效训练头数、标签变异及验证划分。")


def baseline(dataset):
    """自动建议只在已知覆盖条件下选择基线，混合覆盖优先核对系谱。"""
    summary = dataset["summary"]
    coverage = pedigree_coverage(dataset)
    if not summary["matched"] and coverage["linked"]:
        return "ablup"
    if summary["matched"] and summary["missing_genotypes"] and coverage["complete"]:
        return "ssgblup"
    return "gblup"
