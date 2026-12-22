"""对话内显式提出、预览、批准或拒绝一个表型修订。"""
from math import isfinite
from pig_agent.agent.contracts import Correction, Issue
from datetime import datetime, timezone
from pig_agent.agent.specialists.quality import audit
from pig_agent.agent.state import token
from pig_agent.domain.snapshot import snapshot_id
from pig_agent.domain.traits import TraitDefinition


def apply_value(data, issue, value):
    if issue.get("kind") not in {"missing", "outlier"} or not isfinite(value):
        raise ValueError("只允许复核缺失和离群观测的有限数值")
    code = issue["trait"]
    rule = next((TraitDefinition(**t) for t in data["registry"]["traits"] if t["code"] == code), None)
    if not rule or not rule.accepts(value):
        raise ValueError("新值不符合性状字典，请核对单位、范围与整数要求")
    if not issue.get("table") or not issue.get("row"):
        raise ValueError("缺少来源坐标，请重新导入原表")
    table = data["tables"][issue["table"] - 1]
    matches = [i for i in data["pigs"][issue["animal"]]["traits"][code]
               if i["column"] == issue["column"] and i["source"]["row"] == issue["row"]
               and all(i["source"][k] == table[k] for k in ("sheet", "file"))]
    if len(matches) != 1 or matches[0]["raw_value"] != issue["raw"]:
        raise ValueError("来源不唯一或原值已变化")
    item = matches[0]
    if item["status"] not in ("missing", "valid") or item["value"] == value:
        raise ValueError("该观测无法校正或数值未变化")
    if item["unit"] != rule.unit or item["protocol"] != rule.protocol:
        raise ValueError("单位或测定口径待核对")
    old = item["value"]
    if item["status"] == "missing":
        counts = data["summary"]["traits"][code]
        counts["missing"] -= 1
        counts["valid"] = counts.get("valid", 0) + 1
    item.update(value=value, status="valid")
    return old


def review(session, chat, turns, text):
    from pig_agent.agent.dialogue.react import reply_card
    catalog = session.agent.catalog
    if not chat.get("dataset_id") or chat.get("plan_id") or session.authorization is not None:
        raise ValueError("请使用绑定档案且未绑定方案的对话进行校正")
    parts = text.split()
    patch = chat.get("_pending")
    inputs = {k: chat[k] for k in ("dataset_id", "version_id")}
    if parts[0] == "/correct":
        if len(parts) != 4 or patch:
            raise ValueError("请先处理待审批项。格式为 /correct 消息序号 问题序号 校正值")
        seq, index, value = int(parts[1]), int(parts[2]), float(parts[3])
        facts = next((t["reply"]["facts"] for t in turns if t["seq"] == seq), {})
        issues = facts.get("quality_examples", [])
        if facts.get("quality_source") != inputs or not 1 <= index <= len(issues):
            raise ValueError("请对当前档案重新质控并选择问题")
        issue = Issue.model_validate(issues[index-1]).model_dump(exclude_unset=True)
        data, info = catalog.read(inputs)
        old = apply_value(data, issue, value)
        patch = dict(id=token(), issue=issue, value=value, old=old, base=inputs,
                     snapshot=info["dataset_snapshot_id"], proposed=snapshot_id(data),
                     review=audit(data)["counts"])
        patch = Correction.model_validate(patch).model_dump(exclude_unset=True)
        chat["_pending"] = patch
        status, answer = "pending", "校正预览已生成，请核对原值、新值和复检结果。"
    else:
        if not patch or parts[1:] != [patch["id"]] or inputs != patch["base"]:
            raise ValueError("审批不存在、已处理或已过期")
        if parts[0] == "/reject":
            status, answer = "rejected", "已驳回，档案未修改。"
        elif parts[0] == "/approve":
            patch = Correction.model_validate(patch).model_dump(exclude_unset=True)
            data, info = catalog.read(inputs)
            apply_value(data, patch["issue"], patch["value"])
            if info["dataset_snapshot_id"] != patch["snapshot"] or snapshot_id(data) != patch["proposed"]:
                raise ValueError("档案发生变化，请重新预览")
            info["dataset_snapshot_id"] = patch["proposed"]
            meta = catalog.metadata(inputs["dataset_id"])
            if meta.get("correction", {}).get("id") != patch["id"]:
                meta = catalog.publish(data, info, {"snapshot": True}, dataset_id=inputs["dataset_id"],
                                       expected=inputs["version_id"], correction=dict(patch, chat_id=chat["id"],
                                       actor=session.agent.store.user_key, approved=datetime.now(timezone.utc).isoformat()))
            status, answer = "approved", "已发布 " + meta["version_id"] + "。当前会话仍绑定原版，请在新会话选择新版。"
            patch["published"] = meta["version_id"]
        else:
            raise ValueError("未知审批操作")
        chat.pop("_pending")
    card = reply_card(message=dict(answer=answer, limitations=[], evidence_ids=[]))
    card["message_source"] = "local_review"
    card["facts"]["correction"] = dict(patch, status=status)
    return card
