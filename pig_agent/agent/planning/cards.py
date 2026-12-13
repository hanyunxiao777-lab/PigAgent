"""用户可见的确认与缺件卡。仅返回稳定提示，避免把驱动错误或内部目录发送给浏览器。"""

import re

from pig_agent.agent.workflow.registry import describe
from pig_agent.agent.workflow.checkpoints import checkpoints


def issue_card(step, raw):
    """对外显示可处理的缺件类别和操作。无法安全展示的第三方报错使用通用提示。"""
    message = str(raw)
    hints = [
        ("剩余样本", "QC_LOSS", "请核对质控前后样本、位点数量与排除原因", "review_quality"),
        ("亲本信息", "PEDIGREE", "请补充父母信息并核对系谱", "upload"),
        ("参考群", "REFERENCE", "请明确参考群范围", "revise"),
        ("候选群", "CANDIDATES", "请指定候选群或验证范围", "revise"),
        ("参考面板", "PANEL", "请提供与数据相符的参考面板", "upload"),
        ("组装版本", "ASSEMBLY", "请核对芯片与参考组装信息", "revise"),
        ("权重", "WEIGHTS", "请确认综合指数权重", "revise"),
        ("index.weights", "WEIGHTS", "请确认综合指数权重", "revise"),
        ("取整", "ROUNDING", "请确认后备数量取整方式", "revise"),
        ("训练样本", "TRAINING", "请检查有效训练样本与候选群", "review_quality"),
        ("共同验证", "VALIDATION", "请核对模型验证集与评价口径", "review_quality"),
        ("用户选择稍后", "DEFERRED", "本分支已留待修订", "revise"),
        ("PED/MAP", "MISSING_CHIP", "请补交同组 PED 和 MAP 文件", "upload"),
        ("population", "QC_SCOPE", "请确认质控统计群", "revise"),
        ("截止日", "CUTOFF", "请核对测定日期与决策截止日", "revise"),
        ("排序方向", "DIRECTION", "请核对排名方向", "revise"),
        ("候选范围", "CANDIDATES", "请核对候选群成员", "revise"),
        ("质量", "QUALITY", "请复核档案质量和可用范围", "review_quality"),
        ("等待", "UPSTREAM", "请先处理前置步骤", "resolve_upstream"),
        ("匹配为零", "NO_LINK", "请补充个体号与样本号映射", "upload"),
        ("多个样本", "MULTIPLE_SAMPLES", "请核对重复样本", "upload"),
        ("有效标签", "MISSING_TRAIT", "请补交性状及测定口径", "upload"),
    ]
    code, hint, action = "CHECK_INPUT", "请复核当前步骤的数据、方法与参数", "revise"
    for token, key, text, next_action in hints:
        if token in message:
            code, hint, action = key, text, next_action
            break
    return dict(step=step, code=code, message=hint, action=action)


def user_issues(issues):
    """只为本账号补充可安全展示的中文参数说明，模型上下文不包含这些明细。"""
    cards = []
    for key, values in issues.items():
        for raw in values if isinstance(values, list) else [values]:
            item = issue_card(key, raw)
            if (isinstance(raw, str) and len(raw) < 300 and re.search("[一-鿿]", raw)
                    and not re.search(r"[/\\]|password|api.key|https?:|sql|traceback", raw, re.I)):
                item["message"] = raw
            cards.append(item)
    return cards


def enrich(card, plan):
    """网页详情与聊天展示同一份有效方案。剥离文件定位和模型内部参数。"""
    request = plan["request"]
    card.update(dataset_id=plan["dataset_id"], version_id=plan["version_id"],
                settings={key: value for key, value in request.items() if key != "inputs"})
    facts = card["facts"]
    nodes = plan.get("steps", {})
    facts.update(workflows=describe(nodes), checkpoints=checkpoints(plan), review=request.get("review", {}))
    facts.update(mode=request.get("mode", "recommended"), goal=request.get("goal"),
                 authorization=plan.get("authorization"), plan_hash=plan.get("plan_hash"),
                 origins=plan.get("origins", {}), proposals=plan.get("proposals", {}),
                 notes=plan.get("notes", []), previous_version=plan.get("base_version"),
                 blockers=user_issues(plan["changes"]["blocked"]),
                 quality=plan.get("inspection", {}).get("quality"),
                 effective_cutoff=nodes.get("cohorts", {}).get("params", {}).get("plan", {}).get("cutoff"),
                 effective_direction=nodes.get("selection", {}).get("params", {}).get("higher_is_better"),
                 effective_qc=nodes.get("qc", {}).get("params", {}).get("profile"),
                 effective_models={key: node["params"] for key, node in nodes.items()
                                   if node["tool_id"] == "fit_model"})
    if facts["quality"] and facts["quality"]["requires_review"]:
        facts["quality_confirmed"] = request.get("quality_ack") == facts["quality"]["quality_id"]
        if not facts["quality_confirmed"] and plan["status"] == "AWAITING_CONFIRMATION":
            card["next_actions"].append("review_quality")
    return card
