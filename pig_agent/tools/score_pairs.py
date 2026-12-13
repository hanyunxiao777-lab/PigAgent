"""12 独立发布亲缘与打分表，配种限额和阈值不参与此步骤。"""

from pig_agent.domain.snapshot import snapshot_id
from ._common import digest, ids, matrix, number, tool
from ._models import markers, pedigree


def _relationships(dataset, males, females, method, relationships, scale, source_dir, preview, confirmed_founders):
    """按有序公母清单取外部关系表，或计算 A、A/2、以候选群为频率基准的 G。"""
    names = males + females
    if method == "provided":
        if not scale or not relationships:
            raise ValueError("外部亲缘表需要声明尺度并提供数值")
        return scale, relationships
    if method in ("A", "A/2"):
        K = pedigree(dataset["pigs"], names, founders=confirmed_founders)
        if method == "A/2":
            K /= 2
    elif method == "G":
        if not source_dir:
            raise ValueError("G 需要最终质控文件组")
        meta, data = matrix(source_dir, preview)
        if meta["dataset_snapshot_id"] != snapshot_id(dataset):
            raise ValueError("关系矩阵与档案快照不同")
        Z, d, _ = markers(data, names, names)
        K = Z @ Z.T / d
    else:
        raise ValueError("不支持的关系计算方法")
    if scale is not None and scale != method:
        raise ValueError("亲缘尺度与算法不一致")
    return method, {
        m: {f: float(K[i, len(males) + j]) for j, f in enumerate(females)} for i, m in enumerate(males)
    }


def pedigree_evidence(pigs, animals, founders, depth):
    """逐头核对指定代数内的双亲链。已确认的创始个体可终止递归，未知编号不能替代确认。"""
    if type(depth) is not int or not 1 <= depth <= 10:
        raise ValueError("系谱核查代数应为 1 至 10")
    if founders is not None and not isinstance(founders, (list, tuple)):
        raise ValueError("请逐头确认创始个体清单")
    confirmed = set(ids(founders, "创始个体")) if founders else set()
    known = set(pigs)
    for pig in pigs.values():
        known.update(pig["info"].get(key) for key in ("sire_id", "dam_id"))
    if confirmed - known:
        raise ValueError("创始个体未在系谱中登记")
    for code in confirmed:
        if any(pigs.get(code, {}).get("info", {}).get(key) for key in ("sire_id", "dam_id")):
            raise ValueError("已有亲本的个体不能声明为创始个体")
    evidence = {}
    for code in animals:
        current, missing, anchors = {code}, [], set()
        complete = 0
        for generation in range(depth):
            following = set()
            for animal in sorted(current):
                if animal in confirmed:
                    anchors.add(animal)
                    continue
                info = pigs.get(animal, {}).get("info", {})
                for key in ("sire_id", "dam_id"):
                    if info.get(key):
                        following.add(info[key])
                    else:
                        missing.append(dict(animal=animal, field=key))
            if missing or not following:
                break
            complete = generation + 1
            current = following
        evidence[code] = dict(complete_generations=complete, missing=missing,
                              confirmed_founders=sorted(anchors), sufficient=not missing)
    return evidence


@tool
def score_pairs(
    dataset,
    males=None,
    females=None,
    *,
    selection_report=None,
    method="provided",
    confirmed_founders=None,
    pedigree_depth=1,
    relationships=None,
    scale=None,
    source_dir=None,
    features=None,
    weights=None,
    score_version=None,
    preview=False,
):
    """对每一对计算加权和。变量为 relationship、male.字段、female.字段或 pair.字段。

    features 以规范号索引个体属性，配对专属属性用 features["pairs"][公号][母号]。
    传入选留报告时，只使用本次选中且有 IT 的个体，不从候选总表补足数量。
    分数口径未确认时仍返回已知的亲缘与同窝信息，缺失值不按零处理。
    """
    if selection_report is not None:
        # 输入必须来自当前档案的成功选留步骤。预览分数不能流入正式选配。
        if any(v is not None for v in (males, females, features)):
            raise ValueError("选留报告不能与外部名单或特征混用")
        if (
            selection_report["tool_id"] != "select_animals"
            or selection_report["status"] != "SUCCEEDED"
            or selection_report["dataset_snapshot_id"] != snapshot_id(dataset)
            or not selection_report.get("business", {}).get("can_use_downstream")
            or selection_report["basis"] != "IT"
            or (selection_report["preview"] and not preview)
        ):
            raise ValueError("需要同一档案、可用于当前模式的 IT 选留结果")
        males, females, features = [], [], {}
        for animal in ids(selection_report["selected"], "选留名单"):
            sex = dataset["pigs"][animal]["info"].get("sex")
            if sex not in ("公", "母"):
                raise ValueError("入选个体缺少有效性别")
            (males if sex == "公" else females).append(animal)
            features[animal] = {"IT": number(selection_report["scores"][animal])}
    males, females = ids(males, "公猪"), ids(females, "母猪")
    info = {a: dataset["pigs"][a]["info"] for a in males + females}
    if any(info[a].get("sex") != sex for group, sex in ((males, "公"), (females, "母")) for a in group):
        raise ValueError("候选个体性别错误或未知")
    evidence = {}
    if method in ("A", "A/2"):
        evidence = pedigree_evidence(dataset["pigs"], males + females, confirmed_founders, pedigree_depth)
    scale, table = _relationships(
        dataset, males, females, method, relationships, scale, source_dir, preview, confirmed_founders
    )
    features = features or {}
    pairs = []
    for m in males:
        for f in females:
            left, right = info[m].get("litter_id"), info[f].get("litter_id")
            rel = table.get(m, {}).get(f)
            values = {"relationship": number(rel) if rel is not None else None}
            for prefix, attrs in (
                ("male", features.get(m, {})),
                ("female", features.get(f, {})),
                ("pair", features.get("pairs", {}).get(m, {}).get(f, {})),
            ):
                values.update({prefix + "." + key: v for key, v in attrs.items()})
            missing = [k for k in set(weights or {}) | {"relationship"} if values.get(k) is None]
            components = {
                k: number(w) * number(values[k])
                for k, w in (weights or {}).items()
                if values.get(k) is not None
            }
            score = sum(components.values()) if weights and score_version and not missing else None
            pairs.append(
                dict(
                    male=m,
                    female=f,
                    relationship=rel,
                    # 试算值与证据资格分开，避免把创始假设下的零当作已核实的亲缘。
                    relationship_verified=rel is not None and all(
                        evidence[a]["sufficient"] for a in (m, f) if a in evidence
                    ),
                    same_litter=left == right if left and right else None,
                    score=score,
                    components=components,
                    missing=sorted(missing),
                    features=values,
                )
            )
    return dict(
        dataset_snapshot_id=snapshot_id(dataset),
        preview=preview,
        pairs=pairs,
        scale=scale,
        method=method,
        relationship_id=digest(table),
        pedigree_evidence=evidence,
        pedigree_depth=pedigree_depth if evidence else None,
        weights=weights,
        score_version=score_version,
        issues=[] if weights and score_version else ["缺少配对权重或评分版本，仅提供亲缘"],
    )
