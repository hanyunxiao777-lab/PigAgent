"""将用户在方案中指定的门槛绑定到对应节点，不为企业预设业务合格线。"""

from pig_agent.domains.breeding.decision_rules import attach as configure_checks, evaluate_step as evaluate


def checkpoints(plan):
    """生成当前方案实际涉及的检查点，字段核对和意图理解由各自的上游入口负责。"""
    keys = plan["steps"]
    result = ["CP03", "CP04"]
    if "qc" in keys:
        result.append("CP05")
    if "compare" in keys or any(node["tool_id"] == "fit_model" for node in keys.values()):
        result.append("CP06")
    if keys.keys() & {"selection", "matching", "cull", "index", "pairs"}:
        result.append("CP07")
    return result + ["CP08", "CP09"]
