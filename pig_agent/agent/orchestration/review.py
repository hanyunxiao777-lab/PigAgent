"""按本轮只读任务的可交付范围裁决，不替代 Workflow 正式计算门禁。"""
import re
from pig_agent.domains.breeding.plugins import CAPABILITIES

PASS = {"ok", "warning", "partial"}
LABEL = {"ok": "通过", "warning": "警告", "partial": "部分可用", "blocked": "必须阻断",
         "unverified": "未复核", "replan": "请求重规划"}


def assess(name, job, result):
    if CAPABILITIES.agents[name].custom_review:
        level, note = CAPABILITIES.agent(name).assess(job, result)
        if level not in PASS | {"blocked"} or not isinstance(note, str) or not note.strip():
            raise ValueError("专业插件复核结论无效")
        return level, note
    if name == "knowledge":
        if result.get("hits"):
            return "ok", "已取得授权资料，引用仍需核对原文。"
        if re.search("必须引用|仅依据|只根据|原文出处|逐字引用", job.text):
            return "blocked", "没有可核验的授权原文，不能提供指定引用。"
        return "warning", "未命中授权原文，只能给一般解释，不得虚构引用。"

    summary = job.info["summary"]
    if name == "quality":
        valid = sum(t.get("valid", 0) for t in summary["traits"].values())
        if not valid and re.search("表型|离群|测定", job.text):
            return "partial", "仅可核对导入质量与身份信息，无有效表型，不能判定离群。"
        if result["screened"] < valid:
            return "partial", f"可核对记录质量，离群筛查仅覆盖 {result['screened']}/{valid} 条有效观测。"
        if result["counts"] or result["import_checks"] or job.info.get("issues"):
            return "warning", "检查完成，有待核查记录。缺日期不影响无时间限制的分组统计。"
        return "ok", "已完成适用检查，未发现规则命中。"

    if name == "modeling":
        eligible = [t["trait_code"] for t in result["traits"] if t["available"]]
        result["eligible_traits"] = eligible
        if not eligible:
            return "blocked", "没有通过样本量、标签与模型适用性检查的性状，不能推荐候选模型。"
        if len(eligible) < len(result["traits"]) or result["remaining"]:
            return "partial", "仅可对通过适用性初筛的性状推荐候选。"
        if any(t.get("measurement") == "mixed" for t in result["traits"]):
            return "warning", "存在多个单位或测定口径，拟合前须确认分群范围内口径一致。"
        return "ok", "各性状均有候选。这里只核验初筛条件，不代表模型已经训练或验证。"

    checks = result["checks"]
    denied = [c["goal"] for c in checks if c.get("blockers")]
    allowed = [c["goal"] for c in checks if not c.get("blockers")]
    result.update(blocked_goals=denied, usable_goals=allowed)
    if name == "genomics" and not job.data["genotype_sets"]:
        result.update(blocked_goals=[c["goal"] for c in checks], usable_goals=[])
        return "blocked", "没有芯片数据，无法执行基因型分析。"
    if denied:
        return ("partial" if allowed else "blocked"), "工具预检未通过：" + "、".join(denied)
    if not checks:
        return "partial", "仅有覆盖摘要，未识别可试编译的具体目标。"
    if any(c.get("pending_rules") for c in checks):
        return "warning", "预检可继续，正式运行前仍须确认业务规则。"
    if name == "genomics" and result["unmatched_samples"]:
        return "warning", "存在未关联样本，芯片独立分析仍可预检，联合分析须另核对。"
    return "ok", "所请求的目标通过工具预检，不代表已正式计算。"


def verified_context(results):
    return {name: {k: v for k,v in row.items() if not k.startswith("model_")}
            for name,row in results.items()}


def contradiction(name, job, result):
    if result.get("peer_conflict"):
        return True
    if CAPABILITIES.agents[name].custom_review:
        if CAPABILITIES.agent(name).contradiction(job, result) is not False:
            return True
    for evidence in result.get("inspection_evidence", {}).get("records", {}).values():
        tool, args, metrics = evidence["tool"], evidence["arguments"], evidence["metrics"]
        if tool == "label_gaps":
            heads = job.info["summary"]["animals"]
            known = job.info.get("valid_heads", {}).get(args["trait"])
            if (metrics["total_heads"] != heads or
                    metrics["valid_heads"] + metrics["recorded_without_valid_heads"] + metrics["no_record_heads"] != heads
                    or (known is not None and metrics["valid_heads"] != known)):
                return True
        if tool in {"phenotype", "eligibility"}:
            summary = job.info["summary"]
            counts = summary["traits"][args["trait"]]
            if job.info.get("valid_heads", {}).get(args["trait"], metrics["valid_heads"]) != metrics["valid_heads"]:
                return True
            if name == "modeling" and any(
                    t["valid_heads"] != metrics["valid_heads"] for t in result["traits"]
                    if t["trait_code"] == args["trait"]):
                return True
            if (metrics["total_heads"] != summary["animals"]
                    or metrics["valid_records"] != counts.get("valid", 0)
                    or metrics["missing_records"] != counts.get("missing", 0)
                    or metrics["records"] != sum(counts.values())):
                return True
        if tool == "chips" and name == "genomics" and metrics["unlinked_records"] != result["unmatched_samples"]:
            return True
        if tool == "requirements":
            original = next((c for c in result["checks"] if c["goal"] == args["goal"]), None)
            if (original is None or metrics["blockers"] != len(original["blockers"])
                    or metrics["pending_rules"] != len(original.get("pending_rules") or [])):
                return True
        if tool == "sources" and metrics["hits"] != result.get("hits", 0):
            return True
    if name == "knowledge":
        return result.get("hits", 0) > 0 and result.get("retrieval") == "DISABLED"
    summary = job.info["summary"]
    if name == "genomics":
        return any(result[k] != summary[k] for k in ("genotyped", "matched"))
    if name == "quality":
        valid = sum(t.get("valid", 0) for t in summary["traits"].values())
        return not 0 <= result["counts"].get("outlier", 0) <= result["screened"] <= valid
    if name == "modeling":
        from pig_agent.agent.workflow.eligibility import exclusion
        if any(t.get("valid_heads") != job.info.get("valid_heads", {}).get(t["trait_code"], t.get("valid_heads"))
               for t in result["traits"]):
            return True
        return any(exclusion(job.info, m["model_id"], t["trait_code"])
                   for t in result["traits"] for m in t["available"])
    return False


def adjudicate(name, job, result):
    model = result.get("verdict")
    level, reason = assess(name, job, result)
    if model:
        result["model_verdict"] = model
        result["model_review"] = result.pop("review", "")
    if contradiction(name, job, result):
        audit = result.get("model_negotiation")
        result.clear()
        if audit is not None:
            result["model_negotiation"] = audit
        result.update(status="checked", verdict="replan", evidence_conflict=True,
                      review="预检证据与档案不符，暂停该分支并重新规划。")
        return
    if model in {"unverified", "replan"} and level != "blocked":
        level, reason = model, "复核未完成或需要调整计划，保留已取得的工具结果。"
    elif model == "blocked" and level != "blocked":
        result["disagreement"] = dict(rule=level, model=model,
                                      checked="verification" in result)
        level, reason = "replan", reason + " 专业复核有异议，需要补查后重新裁决。"
    if result.get("peer_warning") and level in PASS:
        level = "warning" if level == "ok" else level
        reason += " 同伴提出复核建议，需核对相关口径或范围。"
    result.update(verdict=level, review=LABEL[level] + " · " + reason)


def limited_goals(results):
    """混合计划只允许明确通过预检的独立目标。"""
    if all(r.get("verdict") in PASS and not r.get("blocked_goals") for r in results.values()):
        return None
    return {g for r in results.values() if r.get("verdict") in PASS for g in r.get("usable_goals", [])}
