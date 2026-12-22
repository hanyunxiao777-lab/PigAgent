"""使用已绑定的验证任务构造试算分支。所有候选进入同一调度器。"""
from math import isclose
from statistics import correlation, StatisticsError, fmean
from pig_agent.tools._common import digest
from .workflow.eligibility import exclusion
from pig_agent.domains.breeding.semantics import METRICS


def initial_patch(plan, run, limit):
    """没有既有划分时，只对单模型预览提供可复现的留出试算，保留原始训练方案。"""
    from pig_agent.platform_core.artifacts import resolve
    request = plan["request"]
    specs = request.get("models",{})
    if not run["preview"] or len(specs)!=1 or "compare" in request or limit<2:
        raise ValueError("需要预览、单模型及两个以上候选名额")
    label, seed = next(iter(specs.items()))
    if seed.get("use_pca") or seed.get("validation_ids") or seed["model_id"] not in ("gblup","rrblup","kaml"):
        raise ValueError("需要显式指定相容的验证集与预处理")
    step = run["steps"]["model_"+label]
    if step["status"]!="SUCCEEDED" or (step.get("business") or {}).get("can_use_downstream") is False:
        raise ValueError("模型尚未通过核验")
    base = resolve(step, run["dataset_snapshot_id"], downstream=True)
    cohort = resolve(run["steps"]["cohorts"], run["dataset_snapshot_id"], downstream=True)
    trait = cohort["trait_records"][seed["trait_code"]]
    pool = sorted(base["train_ids"], key=lambda k:digest([run["dataset_snapshot_id"],k]))
    if len(pool)<20:
        raise ValueError("训练群小于当前预览试算的最小样本数")
    held = pool[:len(pool)//5]
    baseline = fmean(trait["animals"][k]["value"] for k in pool[len(held):])
    targets = {k:trait["animals"][k]["value"]-baseline for k in held}
    if len(set(targets.values()))<2:
        raise ValueError("留出标签无变异")
    split = "preview_"+digest(held)[:12]
    variants = {}
    for method, penalty in (("gblup",1),("rrblup",1),("kaml",1),("gblup",.5),("gblup",2)):
        if len(variants)>=limit:
            break
        spec = dict(seed,model_id=method,parameters={"penalty":penalty},validation_ids=held,
                    validation_split_id=split)
        name = "trial_"+method+"_"+digest(spec)[:8]
        if name in specs:
            raise ValueError("试算名称已使用")
        variants[name] = spec
    return dict(models=variants,compare=dict(runs=list(variants),targets=targets,
        target_name="预览留出表型相对训练均值的偏差",unit=base["unit"],metrics=["correlation","mae","rmse"]))


def draft_patch(plan, limit, run=None):
    request = plan["request"]
    compare = request.get("compare", {})
    labels = list(compare.get("runs", []))
    if not labels and run:
        return initial_patch(plan,run,limit)
    if len(labels) < 2:
        raise ValueError("先提供具名验证目标和至少两组同口径的验证模型")
    models = request["models"]
    seed = models[labels[0]]
    if not seed.get("validation_ids") or seed["model_id"] not in ("gblup","rrblup","kaml"):
        raise ValueError("当前自动扩展仅支持具备固定验证集的 GBLUP、rrBLUP 和 KAML")
    variants = {}
    for method, penalty in (("gblup",1),("rrblup",1),("kaml",1),("gblup",.5),("gblup",2),("rrblup",2)):
        if len(labels) >= limit:
            break
        if exclusion(plan["inspection"],method,seed["trait_code"]):
            continue
        spec = dict(seed,model_id=method,parameters={"penalty":penalty})
        if any(m["model_id"] == method and (m.get("parameters") or {}).get("penalty",1)==penalty
               for m in [models[k] for k in compare["runs"]] + list(variants.values())):
            continue
        name = "trial_" + method + "_" + digest(spec)[:8]
        if name in models:
            continue
        variants[name] = spec
        labels.append(name)
    if not variants:
        raise ValueError("没有可追加候选，请核对候选预算和适用条件")
    return dict(models=variants, compare=dict(runs=labels,metrics=["correlation","mae","rmse"]))


def rank(plan, run, models, comparison, objective="correlation"):
    if objective not in METRICS:
        raise ValueError("不支持的择优指标")
    if not comparison:
        return {}
    node = plan["steps"]["compare"]
    targets = node["params"]["targets"]
    ids = comparison["common_ids"]
    rows = []
    floor = plan["request"].get("review",{}).get("min_best_correlation",-1)
    comparison_step = run["steps"]["compare"]
    excluded = comparison_step.get("excluded_dependencies", [])
    for name in comparison_step.get("accepted_dependencies", node["refs"]["evaluations"]):
        model = models[name]
        metric = comparison["comparison"][model["model_run_id"]]
        r = metric.get("correlation")
        row = dict(step=name, model=model["model_id"], metrics=metric, parameters=model["parameters"],
                   compute_ms=run["steps"][name].get("compute_ms"))
        # 逐块删除验证观测，只评估已生成预测的敏感性，不重新拟合或宣称交叉验证。
        jack = []
        if len(ids)>=4:
            n = min(10,len(ids))
            for i in range(n):
                keep = [k for j,k in enumerate(ids) if j%n != i]
                try:
                    jack.append(correlation([model["estimates"][k] for k in keep],[targets[k] for k in keep]))
                except StatisticsError:
                    pass
        row["sensitivity"] = [min(jack),max(jack)] if jack else None
        row["eligible"] = (r is not None and r>0 and r>=floor and metric.get(objective) is not None
                           and (run["steps"][name].get("business") or {}).get("can_use_downstream") is not False)
        rows.append(row)
    def order(row):
        value = row["metrics"].get(objective)
        return (not row["eligible"], float("inf") if value is None else
                -value if METRICS[objective].direction == "max" else value)
    rows.sort(key=order)
    winner = None
    reasons = ["已对可用候选重新计算共同验证集；排除 " + "、".join(excluded)] if excluded else []
    if (run["steps"]["compare"].get("business") or {}).get("can_use_downstream") is False:
        reasons.append("比较未通过确认的业务门槛")
    elif sum(r["metrics"].get(objective) is not None and r["metrics"].get("correlation") is not None for r in rows)<2:
        reasons.append("可比较模型不足")
    elif not rows[0]["eligible"]:
        reasons.append("没有正相关且达标的候选")
    elif rows[1]["eligible"] and isclose(order(rows[0])[1],order(rows[1])[1],abs_tol=1e-8):
        reasons.append("主指标并列，需复核")
    else:
        winner = rows[0]["step"]
        if rows[0]["sensitivity"] and rows[0]["sensitivity"][0] <= 0:
            reasons.append("删除部分验证观测后相关性可能非正，建议扩大验证集")
        if rows[0]["metrics"]["coverage"] < 1:
            reasons.append("优胜模型未覆盖全部验证个体")
    if winner and rows[1]["eligible"]:
        gap = abs(order(rows[0])[1]-order(rows[1])[1])
        if gap < .01 * abs(order(rows[1])[1]):
            reasons.append("前两名主指标相对差异小于 1%，排序仅供参考，建议独立复验")
    if plan.get("strategy") and comparison["validation_split_id"].startswith("preview_"):
        reasons.append("采用预览留出表型偏差作为代理目标，未做独立家系或跨批次验证")
    return dict(objective=objective, winner=winner, rows=rows, common=len(ids), warnings=reasons,
                target=comparison["target_name"], excluded=excluded,
                split=comparison["validation_split_id"], unit=comparison["unit"])
