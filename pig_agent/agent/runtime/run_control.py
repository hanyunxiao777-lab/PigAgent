"""不依赖对话模型的本地运行状态机与取消入口。"""

from time import time

from pig_agent.agent.state import TERMINAL
from pig_agent.agent.workflow.checkpoints import evaluate
from pig_agent.platform_core.dispatch import resolve_dependencies


def cancel(store, run_id):
    """通过业务库写事务撤销派发和发布资格。重复点击或对终态操作不改变已有结果。"""
    with store.change(run_id) as run:
        if run["status"] == "QUEUED":
            # 初次派发与取消共用同一行锁。尚未领取的运行无需等待调度器上线。
            run["cancel_requested_at"] = time()
            finish_cancel(run)
        elif run["status"] == "RUNNING":
            run.update(status="CANCELLING", cancel_requested_at=time())
            for step in run["steps"].values():
                if step["status"] in ("PENDING", "READY", "PAUSED"):
                    step.update(status="CANCELLED", ended_at=time())
                elif step["status"] == "RUNNING":
                    step["status"] = "CANCELLING"
            # 两次派发之间可能只有就绪或退避中的步骤。没有在途进程时立即结束，
            # 即使 Redis 临时离线、没有下一次派发，也不会一直停在 CANCELLING。
            if not any(step["status"] == "CANCELLING" for step in run["steps"].values()):
                finish_cancel(run)
    return store.read(run_id)


def finish_cancel(run):
    """确认没有在途计算后，撤销所有尚未发布的步骤，保留已经交付的结果。"""
    for step in run["steps"].values():
        if step["status"] in ("PENDING", "READY", "PAUSED", "RUNNING", "CANCELLING", "RETRY_WAIT"):
            step.update(status="CANCELLED", ended_at=time())
    run.update(status="CANCELLED", cancelled_at=time(), ended_at=time())
    run["execution_feedback"] = execution_feedback(run)


def control_branch(store, run_id, step, action, version):
    """在领取步骤使用的事务锁下调整未启动分支，不改参数、依赖和已有产物。"""
    with store.change(run_id) as run:
        if run["version"] != version or run["status"] not in ("RUNNING", "QUEUED"):
            raise ValueError("运行状态已更新，请刷新后重试")
        node = run["steps"].get(step)
        if node is None:
            raise ValueError("找不到当前运行的步骤")
        if action == "pause" and node["status"] in ("PENDING", "READY"):
            node.update(status="PAUSED", paused_at=time())
        elif action == "continue" and node["status"] == "PAUSED":
            # 暂停期间前置任务可能产生异常，恢复时必须重新核对依赖。
            node.update(status="PENDING", resumed_at=time())
        elif action == "defer" and node["status"] == "PAUSED":
            node.update(status="BLOCKED", deferred=True, ended_at=time(), issues=["用户选择稍后修订此分支"])
        else:
            raise ValueError("只能暂停未领取的步骤，或处理已暂停的步骤")
        run.setdefault("branch_events", []).append(dict(step=step, action=action, at=time()))
        queued = run["status"] == "QUEUED"
        run["status"] = "RUNNING"
        advance(run)
        if queued and run["status"] == "RUNNING":
            run["status"] = "QUEUED"


def execution_feedback(run):
    """在终态事务内登记后续复核。仅保存步骤引用，不在调度器内请求模型。"""
    from pig_agent.domains.breeding.tool_catalog import CALCULATIONS
    failed, held, checks = [], [], {}
    for key, step in run["steps"].items():
        broken = step["status"] in {"FAILED", "BLOCKED", "CANCELLED"}
        restricted = (step.get("business") or {}).get("can_use_downstream") is False
        if broken:
            failed.append(key)
        if restricted:
            held.append(key)
        spec = CALCULATIONS.get(step.get("tool_id"))
        if (broken or restricted) and spec and spec.stage == "worker":
            checks.setdefault(spec.owner, []).append(key)
    return dict(status=run["status"], failed=failed, held=held, checks=checks)


def advance(run):
    """按依赖推进就绪或阻塞步骤，最后只根据用户请求的交付目标计算终态。

    02 的目标达标判断受阻时，依然允许其他工具读取同一报告中经验证的分群和观测。
    未到可交付状态的普通前置步骤不会被跳过。
    """
    if run["status"] != "RUNNING":
        return
    steps = run["steps"]
    from pig_agent.agent.workflow.consistency import schedule
    schedule(run)
    from pig_agent.agent.harness.governance import police
    police(run)
    # 新产物与复用产物统一检查，只有规则通过的上游才能解锁后续计算。
    for node in steps.values():
        evaluate(node)
    from pig_agent.agent.orchestration.professional import review_completed
    from pig_agent.platform_core.artifacts import usable as usable_artifact
    review_completed(run)
    changed = True
    while changed:
        changed = False
        for key, step in steps.items():
            if step["status"] != "PENDING":
                continue
            def usable(key):
                return usable_artifact(steps[key])

            decision, accepted, blockers = resolve_dependencies(
                step["needs"], usable=usable, terminal=lambda key: steps[key]["status"] in TERMINAL,
                minimum=step.get("min_success"),
            )
            if decision == "blocked":
                step.update(
                    status="BLOCKED", blocked_by=blockers, issues=["等待前置结果 " + ", ".join(blockers)]
                )
                changed = True
            elif decision == "ready":
                from pig_agent.domains.breeding.adaptation import adapt_ready
                accepted = adapt_ready(run, key, step, accepted)
                if step["status"] == "BLOCKED":
                    changed = True
                    continue
                if step.get("min_success"):
                    step.update(accepted_dependencies=accepted,
                                excluded_dependencies=[k for k in step["needs"] if k not in accepted])
                step["status"] = "READY"
    if any(s["status"] not in TERMINAL for s in steps.values()):
        return
    goals = [s for s in steps.values() if s["goal"]]
    if all(s["status"] == "SUCCEEDED" and usable_artifact(s) for s in goals) and not run.get("incomplete"):
        state = "SUCCEEDED"
    elif any(s.get("deliverable") for s in goals):
        state = "PARTIAL"
    elif any(s["status"] == "FAILED" for s in steps.values()):
        state = "FAILED"
    else:
        state = "BLOCKED"
    run.update(status=state, ended_at=time())
    run["execution_feedback"] = execution_feedback(run)
