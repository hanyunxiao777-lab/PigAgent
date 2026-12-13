"""大模型建议只供用户复核。模型不能通过建议接口提交参数、修改运行或执行计算。"""

from .rules import diagnose


def propose(run, step, reason, proposal):
    """将建议绑定到当前步骤和当次观察，保留事实代码，区分模型推测与程序结论。"""
    if step not in run["steps"]:
        raise ValueError("没有可核对的步骤")
    for text in (reason, proposal):
        if not isinstance(text, str) or not text.strip() or len(text) > 500:
            raise ValueError("请提供简短的调整依据和建议")
    return dict(step=step, reason=reason.strip(), proposal=proposal.strip(),
                codes=[i["code"] for i in diagnose(run["steps"]) if i["step"] == step],
                requires_confirmation=True, version=run["version"])


def clarification(question):
    """将一个未明确的业务问题返回用户。回答只作为下次对话输入，不构成确认。"""
    if not isinstance(question, str) or not 0 < len(question.strip()) <= 300:
        raise ValueError("请明确需要用户核对的条件")
    return dict(question=question.strip(), requires_confirmation=False)
