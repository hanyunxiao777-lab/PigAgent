"""网站内置材料。只接受随源码发布的场景编号，个人工作区不参与目录发现。"""

import json
from pathlib import Path

from filelock import FileLock

from pig_agent.paths import EXAMPLES_ROOT
from pig_agent.tools._common import digest
from .inspection import inspect

# 与 Vite 共用一份明确列举的目录。放进 examples 的其他文件不会自动成为网站资源。
LIBRARY = json.loads((EXAMPLES_ROOT / "library.json").read_text(encoding="utf8"))


def public_file(directory, filename):
    """校验公开文件位于指定目录内，拒绝重定向到个人资料目录的文件或目录。"""
    path = directory / filename
    if path.parent != directory or not path.is_file() or path.resolve() != path:
        raise ValueError("找不到指定的公开材料")
    return path


def knowledge_files(keys):
    """把勾选的知识资料编号解析为只读文档，保留原始中文标题便于引用。"""
    names = LIBRARY["knowledge"]
    if len(set(keys)) != len(keys) or any(key not in names for key in keys):
        raise ValueError("请选择不重复的内置文档")
    return [public_file(EXAMPLES_ROOT / "knowledge", names[key]) for key in keys]


def scenario(key):
    """从已登记的任务中拆出固定输入与预览设置，文件引用以项目目录为基准。"""
    if key in LIBRARY["scenarios"]:
        filename = f"scenarios/{key}/task.json"
    elif key in LIBRARY["tutorials"]:
        filename = LIBRARY["tutorials"][key]["task"]
    else:
        raise ValueError("找不到指定的示例")
    folder = (EXAMPLES_ROOT / filename).parent
    task = json.loads(public_file(folder, Path(filename).name).read_text(encoding="utf8"))
    # 教程复用命令行材料。网站端始终以预览模式打开。
    task["preview"] = True
    inputs = task.pop("inputs")

    def material(reference):
        """只解析本场景直接包含的原件，不接收浏览器提供的路径。"""
        path = EXAMPLES_ROOT.parent / reference
        if not path.is_relative_to(folder) or path.parent not in (folder, folder / "files"):
            raise ValueError("示例文件必须位于本场景目录")
        return str(public_file(path.parent, path.name))

    if set(inputs) - {"tables", "registry", "genotypes"}:
        raise ValueError("内置示例只允许预览原始表和芯片")
    inputs["tables"] = [material(ref) for ref in inputs["tables"]]
    if "registry" in inputs:
        inputs["registry"] = material(inputs["registry"])
    for group in inputs.get("genotypes", []):
        for field in ("ped", "map_file"):
            group[field] = material(group[field])
    sample = {"id": key, "settings": task}
    if key != "preview" and (folder / "supplement.json").exists():
        sample["supplement"] = json.loads(public_file(folder, "supplement.json").read_text(encoding="utf8"))
    return inputs, sample


def import_sample(account, key, preflight_id=None):
    """先返回真实预检结果，明确确认后复制原件。相同账号重复选择同一份示例复用档案。"""
    inputs, sample = scenario(key)
    data, info = inspect(inputs)
    if info["incomplete"]:
        raise ValueError("示例原件不完整，请检查安装目录")
    # 凭据绑定当前用户、表格与芯片摘要、快照和分析配置，避免预检后材料变化。
    proof = digest([account._store.user_key, sample, info["dataset_snapshot_id"], info["files"]])
    if preflight_id is None:
        return dict(preflight_id=proof, summary=info["summary"], issues=info["issues"],
                    quality=info["quality"], tables=info["tables"], steps=[name for name in sample["settings"] if name != "preview"])
    if preflight_id != proof:
        raise ValueError("示例版本已变化，请重新预检")
    catalog = account._agent.catalog
    receipt = f"sample:{key}:{proof[:32]}"
    with FileLock(str(account._store.paths.locks / f"sample-{proof}.lock"), timeout=60):
        with account._store.reader() as con:
            previous = con.execute("SELECT dataset_id,version FROM import_receipts WHERE id=? AND fingerprint=?",
                                   (receipt, proof)).fetchone()
        if previous:
            return account.inspect(*previous)
        meta = catalog.publish(data, info, inputs, receipt=(receipt, proof), sample=sample)
        return account.inspect(meta["dataset_id"], meta["version_id"])


def annotate_samples(account, versions):
    """单次读取示例回执，给列表中的原始示例版本标记名称，补件版本不继承预设。"""
    with account._store.reader() as con:
        rows = con.execute("SELECT id,dataset_id,version FROM import_receipts WHERE id LIKE ?", ("sample:%",))
        names = {(ds, version): ident.split(":")[1] for ident, ds, version in rows}
    for item in versions:
        key = names.get((item["dataset_id"], item["version_id"]))
        if key:
            item["sample_id"] = key
    return versions
