"""Deterministic, plan-bound changes. Selection never reads a model's score."""
from collections import defaultdict

from pig_agent.platform_core.artifacts import bind_inputs as bind_ports, usable


def runtime_parameters(node, qc):
    rule = node.get("adaptive")
    if not rule:
        return {}
    if any(type(qc.get(k)) is not int or qc[k] < 1 for k in ("samples", "variants")):
        raise ValueError("缺少有效质控后样本或位点")
    if node["tool_id"] == "run_pca" and rule == "qc_bounded_pca_v1":
        n = min(2, qc["samples"] - 1, qc["variants"])
        if n < 1:
            raise ValueError("质控后无可拟合的主成分")
        return {"n_components": n}
    if node["tool_id"] == "fit_model" and rule == "qc_bounded_kaml_v1":
        return {"top": min(5, qc["variants"])}
    raise ValueError("未注册的动态参数规则")


def verified_parameters(step, steps, summary):
    values = runtime_parameters(step, steps["qc"]["summary"])
    if any(type(summary.get(k)) is not int or summary[k] != v for k, v in values.items()):
        raise ValueError("产物与动态参数规则不符")
    return values


def select_inputs(step, steps):
    ready = [k for k in step["needs"] if usable(steps[k])]
    if not step.get("input_policy"):
        return ready
    if (step["input_policy"] != "common_training_v1" or step["tool_id"] != "compare_models"
            or not step.get("min_success")):
        raise ValueError("未授权的动态比较策略")
    groups = defaultdict(dict)
    intents = set()
    for key in ready:
        summary = steps[key]["summary"]
        if not all(summary.get(k) for k in ("comparison_intent", "comparison_scope", "model_run_id")):
            raise ValueError("比较候选缺少经核验的口径")
        intents.add(summary["comparison_intent"])
        groups[summary["comparison_scope"]].setdefault(summary["model_run_id"], key)
    if len(intents) != 1:
        raise ValueError("性状、结果语义或验证目标不一致，须重新确认比较范围")
    ranked = sorted(groups.values(), key=len, reverse=True)
    if not ranked or len(ranked[0]) < step["min_success"]:
        raise ValueError("共同训练口径下独立模型数量不足")
    if len(ranked) > 1 and len(ranked[0]) == len(ranked[1]):
        raise ValueError("多个训练群包含的独立候选模型数量并列，请明确比较范围")
    return list(ranked[0].values())


def bind_inputs(step, steps, snapshot):
    return bind_ports(step, steps, snapshot, eligible=select_inputs)


def adapt_ready(run, key, step, accepted):
    """Run once per ready transition. Recompute deterministically after recovery."""
    steps = run["steps"]
    if not (step.get("input_policy") or step.get("adaptive") or step.get("training_gate")):
        return accepted
    event = dict(step=key, action="continue")
    try:
        if step.get("training_gate"):
            gate = step["training_gate"]
            summary = steps["cohorts"]["summary"]
            upper = summary.get("label_heads", {}).get(gate["trait"])
            if upper is not None:
                if gate["typed"]:
                    upper = min(upper, steps["qc"]["summary"]["samples"])
                event.update(label_upper_bound=upper, required=gate["minimum"])
                if upper < gate["minimum"]:
                    raise ValueError("分群后可训练头数上限低于模型要求，保留其他候选")
        if step.get("adaptive"):
            event.update(action="bind_parameters", rule=step["adaptive"],
                         parameters=runtime_parameters(step, steps["qc"]["summary"]))
        if step.get("input_policy"):
            selected = select_inputs(step, steps)
            event.update(action="select_inputs", rule=step["input_policy"], selected=selected,
                         excluded=[k for k in step["needs"] if k not in selected])
            accepted = selected
    except (KeyError, TypeError, ValueError) as exc:
        reason = str(exc) if isinstance(exc, ValueError) else "动态决策缺少必要输入"
        event.update(action="hold", reason=reason)
        step.update(status="BLOCKED", issues=[reason], deliverable=False)
    events = run.setdefault("adaptations", [])
    if event not in events:
        events.append(event)
    return accepted
