"""从步骤事实生成问题代码。技术失败、数据缺件和业务决策分别处理。"""

from pig_agent.agent.planning.cards import issue_card

REMEDIES = {
    "LOW_RETENTION": "核对质控前后样本数与排除原因，检查各批次数据质量。",
    "LOW_VALIDATION": "复核共同验证集、性状口径与模型指标，再考虑备选模型。",
    "NO_METRIC": "没有可核验的评价值，请检查共同样本、指标配置和数据变异。",
    "INCOMPLETE_INDEX": "逐项核对指数所需的正式评估结果。",
    "QUOTA_SHORTFALL": "核对合格候选数量和目标差额，不自动放宽限制。",
    "ELIGIBILITY_UNKNOWN": "补齐选留资格证据，再复核候选群。",
    "PAIR_EVIDENCE_MISSING": "补齐亲缘关系或配对评分依据。",
    "CULL_EVIDENCE_MISSING": "核对淘汰规则对应的观测及日期。",
    "MALE_CAPACITY_LIMIT": "核对公猪配种容量与目标窝数。",
    "FEMALE_CAPACITY_LIMIT": "核对母猪配种容量与目标窝数。",
}


def diagnose(steps):
    """按节点生成可解释的根因，依赖传播导致的受阻只标在步骤卡，避免重复追问。"""
    findings = []
    for name, step in steps.items():
        status = step["status"]
        if step.get("blocked_by") or status in ("CANCELLED", "CANCELLING"):
            continue
        if status in ("RETRY_WAIT", "FAILED"):
            waiting = status == "RETRY_WAIT"
            findings.append(dict(step=name, category="technical", code=status, action="wait" if waiting else "inspect",
                                 message="等待调度器重试。" if waiting else "执行失败，请核查运行日志。"))
        elif status == "PAUSED" or step.get("deferred"):
            findings.append(dict(step=name, category="decision", code=status, checkpoint="CP09",
                                 action="continue" if status == "PAUSED" else "revise",
                                 message="分支已暂停。" if status == "PAUSED" else "分支已留待修订。"))
        elif status == "BLOCKED":
            card = issue_card(name, next(iter(step.get("issues") or []), ""))
            if card["code"] != "UPSTREAM":
                if card["code"] in ("QC_LOSS", "QUALITY", "NO_LINK", "MULTIPLE_SAMPLES"):
                    point = "CP05"
                elif card["code"] in ("TRAINING", "VALIDATION"):
                    point = "CP06"
                else:
                    point = "CP04"
                findings.append(dict(card, category="input", checkpoint=point))
        elif status == "SUCCEEDED":
            business = step.get("business") or {}
            failures = [row for row in step.get("rule_results", []) if not row["passed"]]
            for row in failures:
                point = {"genotype_qc": "CP05", "impute": "CP05", "compare_models": "CP06"}.get(
                    step["tool_id"], "CP07")
                findings.append(dict(step=name, category="decision", checkpoint=point, code=row["reason_code"],
                                     message=row["reason"], action="review", evidence=dict(row)))
            for code in business.get("reason_codes", []):
                if any(row["reason_code"] == code for row in failures):
                    continue
                point = {"genotype_qc": "CP05", "compare_models": "CP06"}.get(step["tool_id"], "CP07")
                evidence = step.get("assessment") or {k: business[k] for k in ("target", "actual", "gap", "unit", "unknown")
                                                       if business.get(k) is not None}
                findings.append(dict(step=name, category="decision", checkpoint=point, code=code,
                                     message=REMEDIES.get(code, "请核对业务条件。"), action="review", evidence=evidence))
    return findings
