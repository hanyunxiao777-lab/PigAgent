"""数值只从受控字段渲染。原始数值保留精度，显示时才舍入。"""
import re
from pig_agent.domains.breeding.semantics import COHORTS, count, number, ratio, validate_metrics


def fraction(n, d, stored=None):
    return f"{n}/{d}（{ratio(n, d, stored):.2%}）"


def comparisons(m):
    n = count(m["common_count"])
    if not n or not m["metrics"]:
        raise ValueError("没有共同验证样本")
    unit = m.get("unit") or "（单位未记录）"
    lines = [f"{m['trait_code']} 共同验证集 {n} 头"]
    for i, row in enumerate(m["metrics"], 1):
        covered = count(row["covered"])
        if covered < n:
            raise ValueError("共同验证数超过单模型覆盖数")
        detail = [f"模型 {i} {row['model_id']}"]
        if "validation_count" in m:
            validate_metrics(row, n, m["validation_count"])
            detail.append("验证覆盖 " + fraction(covered, m["validation_count"], row.get("coverage")))
        r = row.get("correlation")
        if r is not None and (n < 2 or abs(number(r)) > 1):
            raise ValueError("相关系数或共同样本量无效")
        if "correlation" in row:
            detail.append(f"相关系数 {r:.6g}" if r is not None else "相关系数不可用")
        for key in ("mae", "rmse"):
            if key in row:
                value = number(row[key])
                if value < 0:
                    raise ValueError("误差不可为负值")
                detail.append(f"{key.upper()} {value:.6g} {unit}")
        if "rmse" in row and "mae" in row and row["rmse"] + 1e-12 < row["mae"]:
            raise ValueError("同一批样本的 RMSE 不应小于 MAE")
        lines.append("，".join(detail))
    return "；".join(lines)


def statement(tool, m):
    if tool == "ingest":
        return f"档案共 {count(m['animals'])} 头"
    if tool == "define_cohorts":
        parts = [f"{label} {count(m[role + '_count'])} 头"
                 for role, label in COHORTS.items() if role + "_count" in m]
        if "phenotype_review" in m:
            qc = m["phenotype_review"]
            parts.append(f"参与离群筛查的观测有 {count(qc['screened'])} 条")
            for k,label in (("missing","缺测"),("outlier","离群"),("invalid","无效")):
                if k in qc["counts"]:
                    parts.append(f"{label} {count(qc['counts'][k])} 条观测")
        return "，".join(parts)
    if tool == "genotype_qc":
        return ("样本保留 " + fraction(m["samples"], m["input_samples"], m.get("sample_retention"))
                + "，位点保留 " + fraction(m["variants"], m["input_variants"]))
    if tool in ("convert_genotypes", "harmonize_genotypes"):
        return f"{count(m['samples'])} 个样本，{count(m['variants'])} 个位点"
    if tool == "impute":
        return f"填充 {count(m['imputed'])} 个基因型，未解决 {count(m['unresolved'])} 个"
    if tool == "run_pca":
        ratios = m["variance_explained"]
        if not ratios or any(not 0 <= number(r) <= 1 for r in ratios) or sum(ratios) > 1+1e-10:
            raise ValueError("解释方差比例异常")
        return f"{count(m['pc_scores_count'])} 个样本，前 {len(ratios)} 个主成分累计解释总方差的 {sum(ratios):.2%}"
    if tool == "fit_model":
        return (f"{m.get('trait_code','')} {m.get('model_id','')} 训练 {count(m['train_count'])} 头，"
                f"输出 {count(m['estimates_count'])} 条 {m.get('estimate_type','估计')}，需独立验证")
    if tool == "compare_models":
        return comparisons(m)
    if tool == "compute_index":
        n = count(m["index_scores_count"])
        if "candidate_count" not in m:
            return f"获得指数 {n} 头，未记录候选群分母"
        return "候选群指数覆盖 " + fraction(n, m["candidate_count"], m.get("coverage"))
    if tool == "select_animals":
        n = count(m["selected_count"])
        if "公_selected" in m and "母_selected" in m:
            male, female = count(m["公_selected"]), count(m["母_selected"])
            if male + female != n:
                raise ValueError("选留分项与总数不一致")
            return f"选留 {n} 头（公 {male} 头、母 {female} 头）"
        return f"选留 {n} 头"
    if tool == "score_pairs":
        return f"评分 {count(m['pairs_count'])} 对"
    if tool == "match_pairs":
        n, left = count(m["allocated_litters"]), count(m["remaining"])
        if n + left != count(m.get("target_litters", n+left)) or n != m.get("allocated", n):
            raise ValueError("分配窝数与目标不一致")
        return (f"匹配 {count(m['matches_count'])} 对，分配 {n} 窝，剩余 {left} 窝，"
                f"使用公猪 {count(m['used_males'])} 头、母猪 {count(m['used_females'])} 头")
    if tool == "cull_animals":
        return "淘汰规则命中 " + fraction(m["matched_count"], m["total"])
    if tool == "summarize_core":
        return "、".join(f"{k} {count(v)} 头" for k,v in m.get("counts",{}).items())
    if tool == "compute_replacements":
        parts = [f"{sex}原始需求 {number(m[sex+'_raw']):g}，取整后 {count(m[sex+'_heads'])} 头"
                 for sex in ("公","母") if sex+"_heads" in m]
        if m.get("total") is not None:
            if count(m.get("group_heads",sum(count(m.get(sex+"_heads", 0)) for sex in ("公","母")))) != count(m["total"]):
                raise ValueError("后备分项与合计不符")
            parts.append(f"后备合计 {count(m['total'])} 头")
        if not parts and "group_heads" in m:
            return f"各组已取整需求之和 {count(m['group_heads'])} 头，未指定合并规则"
        return "，".join(parts)
    return ""


def render(row):
    if row.get("status", "SUCCEEDED") != "SUCCEEDED" or row.get("verdict") == "blocked":
        return row.get("note", "未完成核验")
    try:
        text = statement(row["tool"], row["metrics"])
        if text and row.get("verdict") in ("partial", "warning"):
            return text + "。" + row.get("note", "")
        return text or row.get("note", "")
    except (KeyError, ValueError, TypeError, OverflowError):
        return "指标不完整或不一致，已隐藏数值，需复核"


QUANTITY = re.compile(r"\d|[%％‰]|[零〇一二两三四五六七八九十百千万]+(?:头|只|条|个|窝|对|倍|分之|千克|公斤|克|毫米|天|日龄|成|点)|百分之|半数")


def preflight(results):
    lines = []
    for task_id, data in results.items():
        name = data.get("agent", task_id)
        if name == "knowledge":
            continue
        note = data.get("review", "")
        if data.get("verdict") not in ("blocked", "replan"):
            if name == "quality" and "screened" in data:
                note += statement("define_cohorts", {"phenotype_review": data})
            if name == "genomics" and "genotyped" in data:
                note += f"已关联芯片的个体 {count(data['genotyped'])} 头，未关联样本 {count(data['unmatched_samples'])} 个。"
            if name == "modeling":
                note += "、".join(f"{t['trait_code']} 有 {len(t['available'])} 个候选模型" for t in data.get("traits", []))
        if note:
            lines.append(note)
    return "仅为预检。\n" + "\n".join(lines) if lines else ""


def cited_text(answer, snippets):
    """知识数值只允许逐句引用本轮已授权片段，避免数字正确但主语或单位错位。"""
    for sentence in re.split(r"[。！？\n]", answer):
        refs = re.findall(r"\[(\d+)\]", sentence)
        claim = re.sub(r"\[\d+\]", "", sentence).strip()
        if QUANTITY.search(claim):
            if not any(claim == part.strip() for i in refs
                       for part in re.split(r"[。！？\n]", snippets.get(int(i), ""))):
                return False
    return True
