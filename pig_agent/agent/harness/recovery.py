"""同一次草案操作复用不可变方案 ID。遇到不确定的写入结果时先回读，拒绝另建草案。"""
from contextvars import ContextVar
from dataclasses import dataclass
from time import perf_counter
from pig_agent.agent.state import PlanNotFound
from pig_agent.tools._common import digest
from .policy import transient

_ACTIVE = ContextVar("draft_operation", default=None)


class UncertainCommit(RuntimeError):
    """提交结果无法核实，需要停止模型的写入动作并提示用户核对。"""


@dataclass
class Receipt:
    """只在一次起草的调用栈内传递标识和摘要，避免跨会话共享状态。"""

    budget: object
    plan_id: str = ""
    checksum: str = ""


def _read(agent, receipt):
    """回读当前账号下的确切修订，依赖真实存储的缺失判定，禁止将查询故障视为未提交。"""
    try:
        plan = agent.get_plan(receipt.plan_id)
    except PlanNotFound:
        return None
    except KeyError as exc:
        if exc.args == (receipt.plan_id,):
            return None
        raise UncertainCommit("无法核对已保存方案") from exc
    except Exception as exc:
        raise UncertainCommit("暂时无法读取已保存方案") from exc
    # 重新计算不可变内容摘要，拒绝带有旧摘要的损坏副本。
    mutable = {"family", "revision", "plan_hash", "latest_plan_id", "status", "run_id"}
    checksum = digest({k: v for k, v in plan.items() if k not in mutable})
    if (plan.get("plan_id") != receipt.plan_id or plan.get("plan_hash") != receipt.checksum
            or checksum != receipt.checksum):
        raise UncertainCommit("方案编号或摘要冲突")
    return plan


def commit(agent, plan, previous):
    """只重试保存同一份已编译计划，避免重新归档、改变方案编号或重复确认。"""
    receipt = _ACTIVE.get()
    if receipt is None:
        return agent.store.save_plan(plan, previous)
    receipt.plan_id, receipt.checksum = plan["plan_id"], plan["plan_hash"]
    while True:
        try:
            return agent.store.save_plan(plan, previous)
        except Exception as error:
            if not transient(error):
                raise
            if _read(agent, receipt) is not None:
                receipt.budget.trace.record("reconciled", perf_counter(), stage="save")
                return
            if not receipt.budget.wait(error, "save"):
                raise UncertainCommit("存储重试预算已耗尽") from error


def draft(agent, budget, operation, *, authorized=False):
    """在采用回读策略时绑定本次提交。已授权的确认出错不自动重做。"""
    if not budget.policy.reconcile:
        return operation()
    receipt = Receipt(budget)
    handle = _ACTIVE.set(receipt)
    try:
        while True:
            try:
                result = operation()
            except Exception as exc:
                if receipt.plan_id:
                    if isinstance(exc, UncertainCommit):
                        raise
                    if authorized:
                        raise UncertainCommit("已授权操作状态待核对") from exc
                    if transient(exc):
                        known = _read(agent, receipt)
                        if known is not None:
                            return known
                        raise UncertainCommit("无法确认提交状态") from exc
                    raise
                # 尚未到达方案提交点。仅对无预授权的临时错误补试。
                if authorized and transient(exc):
                    raise UncertainCommit("预授权请求状态待核对") from exc
                if authorized or not budget.wait(exc, "draft"):
                    raise
                continue
            if receipt.plan_id:
                known = _read(agent, receipt)
                if known is None:
                    raise UncertainCommit("未找到刚提交的方案")
                if result != known:
                    budget.trace.record("reconciled", perf_counter(), stage="response")
                return known
            return result
    finally:
        _ACTIVE.reset(handle)
