"""网站批次预检与版本发布。只解析本账号的核对编号、上传编号或已登记来源。"""

import csv
from copy import deepcopy

from filelock import FileLock

from pig_agent.tools._common import digest
from .columns import confirmed_table
from .inspection import inspect


def source_list(meta):
    """按归档顺序返回稳定来源编号，兼容首次升级前没有编号的历史元数据。"""
    result = []
    for kind in ("tables", "genotypes"):
        for pos, item in enumerate(meta["inputs"].get(kind, [])):
            ids = meta.get("source_ids") or {}
            key = ids[kind][pos] if kind in ids else digest([meta["dataset_id"], kind, pos])[:32]
            result.append(dict(source_id=key, kind=kind, number=pos + 1, sheet=item.get("sheet"),
                               group=item.get("dataset"), mapped=bool(item.get("sample_ids") or item.get("animal_ids"))))
    return result


def mapping(account, file_id):
    """读取 UTF-8 两列 CSV，按文本保留前导零。禁止空号、重复键和一号多义。"""
    path = account._file(file_id, {".csv"})
    result = {}
    with open(path, encoding="utf-8-sig", newline="") as stream:
        rows = csv.reader(stream)
        if next(rows, []) not in (["raw_id", "animal_id"], ["sample_id", "animal_id"], ["原编号", "个体号"]):
            raise ValueError("编号对照表需要 raw_id 和 animal_id 两列")
        for line, row in enumerate(rows, 2):
            if len(row) != 2 or not all(v.strip() for v in row) or row[0].strip() in result:
                raise ValueError(f"编号对照表第 {line} 行为空、重复或有歧义")
            result[row[0].strip()] = row[1].strip()
    if not result:
        raise ValueError("编号对照表为空")
    return result


def compose(account, reviews, genotypes, dataset_id, base_version, replacements, mappings):
    """在原件副本上执行明确的新增或整组替换。可单独给已有来源补交对照表。"""
    catalog = account._agent.catalog
    if bool(dataset_id) != bool(base_version):
        raise ValueError("补件需要指定原数据集与基线版本")
    if len(set(reviews)) != len(reviews) or not (reviews or genotypes or mappings):
        raise ValueError("请提交不重复的核对编号或补件材料")
    previous = catalog.metadata(dataset_id, base_version) if dataset_id else None
    if previous:
        if catalog.metadata(dataset_id)["version_id"] != base_version:
            raise ValueError("基线版本已更新，请刷新后重新预检")
        catalog.read(dict(dataset_id=dataset_id, version_id=base_version))
        if not previous["inputs"]:
            raise ValueError("缺少可合并原件，请新建档案")
    inputs = deepcopy(previous["inputs"]) if previous else {}
    keys = {kind: [] for kind in ("tables", "genotypes")}
    existing = source_list(previous) if previous else []
    for source in existing:
        keys[source["kind"]].append(source["source_id"])
    for kind in keys:
        inputs.setdefault(kind, [])
    states = [account._read(k) for k in reviews]
    if states:
        hashes = {s["registry_hash"] for s in states}
        if previous:
            hashes.add(previous["files"].get(inputs.get("registry")))
        if len(hashes) != 1:
            raise ValueError("补交材料与原版本必须使用相同的性状字典")
        if states[0]["registry"]:
            inputs["registry"] = states[0]["registry"]
    additions = []
    for state in states:
        additions.append(("tables", state["review_id"], confirmed_table(state)))
    for group in genotypes:
        if set(group) - {"ped", "map_file", "assembly", "dataset"}:
            raise ValueError("芯片组配置无效")
        entry = dict(group, ped=account._file(group.get("ped"), {".ped"}),
                     map_file=account._file(group.get("map_file"), {".map"}))
        additions.append(("genotypes", group["ped"], entry))
    names = {name for _, name, _ in additions}
    origins = {s["source_id"] for s in existing}
    if len(names) != len(additions) or set(replacements) - names or set(mappings) - names - origins:
        raise ValueError("材料重复或映射目标不属于本次批次")
    if len(set(replacements.values())) != len(replacements) or set(replacements.values()) & mappings.keys():
        raise ValueError("不能重复替换，替换时请给新上传编号绑定对照表")
    seen = set()
    for kind, name, item in additions:
        # 替换时不继承旧字段和旧编号映射，防止新表无意中沿用过期解释。
        dest = replacements.get(name)
        if dest is not None:
            if dest not in origins or dest not in keys[kind]:
                raise ValueError("未找到同类型的替换来源")
            pos = keys[kind].index(dest)
            inputs[kind][pos] = item
        else:
            keys[kind].append(digest([kind, name])[:32])
            inputs[kind].append(item)
        if name in mappings:
            item["animal_ids" if kind == "tables" else "sample_ids"] = mapping(account, mappings[name])
    for kind, identifiers in keys.items():
        for ref, item in zip(identifiers, inputs[kind]):
            if ref in mappings:
                item["animal_ids" if kind == "tables" else "sample_ids"] = mapping(account, mappings[ref])
            identity = (item.get("path", item.get("ped")), item.get("sheet"))
            if identity in seen:
                raise ValueError("来源已存在，请选择替换而非再次新增")
            seen.add(identity)
    return inputs, keys, previous


def describe(account, meta):
    """按已提交的精确版本回读质量与来源，首次响应和幂等重试使用同一路径。"""
    card = account.inspect(meta["dataset_id"], meta["version_id"])
    card["snapshot_id"] = meta["snapshot_id"]
    return card


def submit(account, reviews=(), *, genotypes=(), dataset_id=None, base_version=None, replacements=None,
           mappings=None, preflight_id=None, idempotency_key=None, preflight=False):
    """按账号和请求键串行发布。预检只读，提交时重算材料摘要并在数据库事务内校验基线。"""
    catalog = account._agent.catalog
    replacements, mappings = replacements or {}, mappings or {}
    body = [reviews, genotypes, dataset_id, base_version, replacements, mappings]
    fingerprint = digest(body)
    key = digest(["custom", idempotency_key]) if idempotency_key else fingerprint
    with FileLock(str(account._store.paths.locks / f"import-{key}.lock"), timeout=60):
        if not preflight:
            with account._store.reader() as con:
                old = con.execute("SELECT fingerprint,dataset_id,version FROM import_receipts WHERE id=?",
                                  (key,)).fetchone()
            if old:
                if old[0] != fingerprint:
                    raise ValueError("请求键已用于不同内容，请更新提交版本")
                return describe(account, catalog.metadata(old[1], old[2]))
        inputs, keys, previous = compose(account, reviews, genotypes, dataset_id, base_version,
                                         replacements, mappings)
        data, info = inspect(inputs)
        if info["incomplete"]:
            raise ValueError("部分原件未完整读取，请检查表格、字典及芯片文件组")
        proof = digest([account._store.user_key, fingerprint, info["dataset_snapshot_id"], info["files"]])
        if preflight:
            return dict(preflight_id=proof, base_version=base_version, quality=info["quality"],
                        issues=info["issues"], summary=info["summary"], source_ids=keys,
                        animal_delta=len(data["pigs"]) - (previous["animals"] if previous else 0),
                        replaced=list(replacements.values()))
        if (dataset_id or preflight_id is not None) and preflight_id != proof:
            raise ValueError("请先按当前材料预检并提交对应的预检版本")
        meta = catalog.publish(data, info, inputs, dataset_id=dataset_id, expected=base_version,
                               receipt=(key, fingerprint), source_ids=keys)
        return describe(account, meta)
