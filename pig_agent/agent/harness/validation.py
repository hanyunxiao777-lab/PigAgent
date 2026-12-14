"""校验工具协议与规划边界，生成仅含已授权信息的反馈。"""
import re
from pig_agent.agent.planning.modes import GOALS


class InvalidAction(ValueError):
    """动作格式错误或目标明显偏离，拒绝进入写入阶段。"""


def check_scope(text, goals):
    """用户明确限定业务时拒绝意图漂移。只限制明确互斥的目标，不代填业务参数。"""
    if not isinstance(goals, list) or not goals or any(not isinstance(g, str) or g not in GOALS for g in goals):
        raise InvalidAction("INVALID_GOALS")
    if not re.search("只做|只留|仅做|仅规划|只规划|仅需要|仅进行", text):
        return
    positive = re.sub(r"(?:不需要|不要|不做|无需|不含|先别|排除|暂缓)[^，。；,]*", "", text)
    # 不试图从模糊自然语言还原完整 DAG。只有存在明确业务信号时拒绝不相交的目标。
    terms = {"pca": "主成分|PCA|群体结构", "qc": "质控|基因型质量", "core": "核心群",
             "mating": "配种|选配", "overview": "概况|概览", "evaluation": "评估",
             "impute": "填充", "genomic_selection": "基因组选择|选留",
             "culling": "淘汰|剔除", "replacement": "更新|替换|补充后备"}
    expected = {g for g, pattern in terms.items() if re.search(pattern, positive, re.I)}
    if "genomic_selection" in expected or not expected:
        return
    actual = set(goals)
    if "core_management" in actual:
        actual.update(("culling", "replacement"))
    for group in (actual, expected):
        if group & {"culling", "replacement"}:
            group.add("core")
        if "pca" in group:
            group.add("qc")
        if "impute" in group:
            group.add("qc")
    if expected.isdisjoint(actual) or ("overview" in actual) != ("overview" in expected):
        raise InvalidAction("SCOPE_MISMATCH")


def feedback(code, name, available, budget):
    """只返回公开工具定义、必填项和剩余预算，不透露用户文件、异常正文或未授权接口。"""
    schemas = {tool["function"]["name"]: tool["function"]["parameters"] for tool in available}
    schema = schemas.get(name, {})
    fields = schema.get("properties", {})
    remaining = min(budget.policy.attempts - budget.corrections[name],
                    budget.policy.total - sum(budget.corrections.values()))
    hints = {
        "INVALID_PATCH": "patch 只允许技术参数，未知字段请移除。备注只写入最终说明，无技术参数时传空对象。",
        "INVALID_JSON": "请重新提交语法正确的 JSON 对象，不要返回 Markdown。",
        "NO_PROGRESS": "这项检查已经完成，请使用先前结果推进下一步，不要重复调用。",
        "SCOPE_MISMATCH": "提交范围偏离用户明确限定的目标，请按原话修正。",
    }
    return dict(error_code=code, tool_name=name if name in schemas else "unknown",
                required_fields=schema.get("required", []), allowed_tools=list(schemas),
                allowed_goals=list(GOALS) if "goals" in fields else [],
                recoverable=budget.policy.correct and remaining > 0, remaining_attempts=max(0, remaining),
                hint=hints.get(code, "根据原始目标选择允许的动作，修正必填字段。缺少业务信息时请求澄清。"))


def affected(run, step):
    """计算失败步骤的依赖闭包，供修订预览使用。成功文件的最终复用仍需验证摘要。"""
    nodes = run["steps"]
    if step not in nodes:
        raise ValueError("无法定位故障节点")
    changed = {step}
    while True:
        downstream = {k for k, node in nodes.items() if changed.intersection(node["needs"])}
        if downstream <= changed:
            break
        changed |= downstream
    return dict(affected_steps=sorted(changed),
                reuse_candidates=[k for k, node in nodes.items() if k not in changed and node["status"] == "SUCCEEDED"])
