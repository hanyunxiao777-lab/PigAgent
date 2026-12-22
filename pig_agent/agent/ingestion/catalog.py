"""管理数据集、只读档案版本和原件。一次导入中的多张表和多组芯片共用一个版本。"""

import json
import shutil
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

from filelock import FileLock

from pig_agent.domain.genotype_files import sha256
from pig_agent.domain.snapshot import save_snapshot
from pig_agent.tools._common import digest
from .inspection import fingerprint, inspect
from pig_agent.agent.state import log_event, next_id, write_json


class Catalog:
    """将可读批次号与内容摘要分开管理。编号供用户选取，摘要用于核对历史文件。"""

    def __init__(self, store):
        """沿用 Agent 的工作空间与业务库，保证命令行和 Python 接口共用编号。"""
        self.store = store
        self.root = store.root / "datasets"

    def versions(self, dataset_id=None):
        """按编号列出已完整发布的档案。仅返回目录索引，避免列表查询读取全部个体。"""
        sql = "SELECT dataset_id, version, snapshot_id, created FROM dataset_versions"
        args = ()
        if dataset_id is not None:
            sql += " WHERE dataset_id=?"
            args = (dataset_id,)
        with self.store.reader() as con:
            rows = con.execute(sql + " ORDER BY length(dataset_id), dataset_id, version", args)
            return [dict(dataset_id=d, version_id=f"V{v:03d}", snapshot_id=s, created=t)
                    for d, v, s, t in rows]

    def metadata(self, dataset_id, version_id=None):
        """从库中查出确切编号再拼接目录。未给版本时取最新，明确指定的旧版本不会被替换。"""
        number = None
        if version_id is not None:
            if not isinstance(version_id, str) or not version_id.startswith("V") or not version_id[1:].isdigit():
                raise ValueError("档案版本号应为 V001 等格式")
            number = int(version_id[1:])
            if version_id != f"V{number:03d}":
                raise ValueError("档案版本号格式不正确")
        with self.store.reader() as con:
            row = con.execute(
                """SELECT dataset_id, version, checksum FROM dataset_versions
                   WHERE dataset_id=? AND (? IS NULL OR version=?)
                   ORDER BY version DESC LIMIT 1""", (dataset_id, number, number)
            ).fetchone()
        if row is None:
            raise ValueError("未找到指定数据集或版本")
        name, number, checksum = row
        path = self.root / name / "versions" / f"V{number:03d}" / "metadata.json"
        if sha256(path) != checksum:
            raise ValueError("版本元数据已变化，请检查归档文件")
        return json.loads(path.read_text(encoding="utf8"))

    def folder(self, meta):
        """定位版本专属目录。调用方只能传入已核验的元数据或内部生成的计划记录。"""
        return self.root / meta["dataset_id"] / "versions" / meta["version_id"]

    def read(self, inputs):
        """按版本读取档案并核验原件。固定版本号，确保用户确认前其他新导入不会改变计算对象。"""
        if "dataset_id" not in inputs:
            return inspect(inputs)
        if inputs.keys() - {"dataset_id", "version_id"}:
            raise ValueError("已登记数据集只需 dataset_id 和可选 version_id，补表请用 ingest --dataset-id")
        meta = self.metadata(**inputs)
        inputs["version_id"] = meta["version_id"]
        folder = self.folder(meta)
        data, info = inspect({"snapshot": str(folder / "pig_records.json")})
        if info["dataset_snapshot_id"] != meta["snapshot_id"]:
            raise ValueError("档案与登记摘要不一致")
        for path, expected in meta["files"].items():
            if fingerprint(path) != expected:
                raise ValueError("已归档原件发生变化，请检查数据版本")
        info["files"].update(meta["files"])
        info.update(sources=meta["sources"], incomplete=meta["incomplete"], **inputs)
        return data, info

    def _archive(self, base, inputs, info):
        """复制用户选中的原件，使用内容摘要隔离同名文件。PED 和 MAP 必须留在同一目录。"""
        frozen = deepcopy(inputs)
        files, sources = {}, {}

        def copy_group(paths):
            """按文件名和摘要确定原件组。先校验临时副本再发布，历史原件不随源文件修改。"""
            items = [(Path(p), info["files"][str(p)]) for p in paths]
            folder = base / "raw" / digest([(p.name, h) for p, h in items])
            folder.mkdir(parents=True, exist_ok=True)
            for source, checksum in items:
                target = folder / source.name
                if checksum is not None:
                    if not target.exists():
                        with TemporaryDirectory(dir=folder) as tmp:
                            staged = Path(tmp) / source.name
                            shutil.copyfile(source, staged)
                            if sha256(staged) != checksum:
                                raise ValueError("归档期间原件发生变化，请重新导入")
                            staged.rename(target)
                    elif sha256(target) != checksum:
                        raise ValueError("已有归档文件摘要不一致")
                files[str(target)] = checksum
            return folder

        def copy_one(value):
            """单独归档一张表或字典，保留原始文件名供导入工具识别。"""
            return str(copy_group([value]) / Path(value).name)

        for table in frozen.get("tables", []):
            table["path"] = copy_one(table["path"])
        if "registry" in frozen:
            frozen["registry"] = copy_one(frozen["registry"])
        for group in frozen.get("genotypes", []):
            folder = copy_group([group["ped"], group["map_file"]])
            key = group.get("dataset", "").strip() or Path(group["ped"]).stem
            sources[key] = str(folder)
            for field in ("ped", "map_file"):
                group[field] = str(folder / Path(group[field]).name)
        if "snapshot" in frozen:
            # 快照本身另存为 pig_records.json，只复制其明确引用的基因型，不扫描整个来源目录。
            frozen = {}
            for key, folder in info["sources"].items():
                group = info["genotype_sets"][key]
                sources[key] = str(copy_group([Path(folder) / group[k] for k in ("ped", "map_file")]))
        return frozen, files, sources

    def publish(self, data, info, inputs, *, dataset_id=None, reuse=False, expected=None, receipt=None, source_ids=None, sample=None, correction=None):
        """归档一次导入。耗时的原件复制在业务库写事务外完成，版本号与发布记录一起提交。"""
        if "dataset_id" in inputs:
            return self.metadata(**inputs)
        # 同一份档案可由原件或导出的 JSON 进入。两者的快照摘要一致时，仍需区分
        # 基因型原件是否齐备，避免用只有档案、没有 PED/MAP 的旧版本替代完整输入。
        genotypes = {
            key: [info["files"].get(str(Path(folder) / info["genotype_sets"][key][field]))
                  for field in ("ped", "map_file")]
            for key, folder in info["sources"].items() if key in info["genotype_sets"]
        }
        source_key = digest([info["dataset_snapshot_id"], genotypes, info["incomplete"]])
        # 分析相同输入、调整规则或补件续跑时，已登记的原件和档案可以直接复用。
        if reuse:
            with self.store.reader() as con:
                row = con.execute(
                    """SELECT dataset_id, version FROM dataset_versions
                       WHERE source_key=? AND (? IS NULL OR dataset_id=?) ORDER BY created DESC, dataset_id DESC, version DESC LIMIT 1""",
                    (source_key, dataset_id, dataset_id)
                ).fetchone()
            if row:
                return self.metadata(row[0], f"V{row[1]:03d}")
        if dataset_id is None:
            with self.store.write() as con:
                dataset_id = next_id(con, "DS")
            base = self.root / dataset_id
            base.mkdir(parents=True, exist_ok=False)
        else:
            self.metadata(dataset_id)
            base = self.root / dataset_id
        # 不同数据集可并行归档。同一数据集逐次写入，避免发布未完成的原件或覆盖版本。
        with FileLock(str(base / ".writer.lock"), timeout=120):
            frozen, files, sources = self._archive(base, inputs, info)
            versions = base / "versions"
            versions.mkdir(exist_ok=True)
            with TemporaryDirectory(dir=base) as staging:
                temp = Path(staging)
                sid = save_snapshot(data, temp / "pig_records.json")
                if sid != info["dataset_snapshot_id"]:
                    raise ValueError("档案内容与预检不一致")
                report = dict(tool_id="ingest", status="SUCCEEDED", dataset_snapshot_id=sid,
                              summary=info["summary"], issues=info["issues"],
                              artifacts={"pig_records.json": sha256(temp / "pig_records.json")})
                write_json(temp / "report.json", report)
                with self.store.write() as con:
                    last = con.execute("SELECT coalesce(max(version),0) FROM dataset_versions WHERE dataset_id=?",
                                       (dataset_id,)).fetchone()[0]
                    if expected and expected != f"V{last:03d}":
                        raise ValueError("补件期间已出现新版本，请基于最新版本重新提交")
                    version_id = f"V{last+1:03d}"
                    created = datetime.now(timezone.utc).isoformat()
                    meta = dict(dataset_id=dataset_id, version_id=version_id, created=created,
                                snapshot_id=sid, animals=info["summary"]["animals"], inputs=frozen,
                                sources=sources, files=files, incomplete=info["incomplete"],
                                source_ids=source_ids, parent_version=expected)
                    # 示例参数与该版原件一起冻结。补件不会自动套用旧示例的人群或选择规则。
                    if sample is not None:
                        meta["sample"] = sample
                    if correction is not None:
                        meta["correction"] = correction
                    write_json(temp / "metadata.json", meta)
                    checksum = sha256(temp / "metadata.json")
                    target = versions / version_id
                    if target.exists():
                        raise FileExistsError("目标版本目录已存在，拒绝覆盖")
                    temp.rename(target)
                    con.execute("INSERT INTO dataset_versions VALUES (?,?,?,?,?,?)",
                                (dataset_id, last+1, sid, source_key, checksum, created))
                    if receipt:
                        con.execute("INSERT INTO import_receipts VALUES (?,?,?,?)",
                                    (*receipt, dataset_id, version_id))
            write_json(base / "metadata.json", dict(dataset_id=dataset_id, latest=version_id,
                       created=created, animals=meta["animals"], snapshot_id=sid))
        log_event(self.store.root, "dataset.saved", dataset_id=dataset_id, version_id=version_id,
                  animals=meta["animals"], issues=len(info["issues"]))
        return meta

    def import_files(self, inputs, dataset_id=None):
        """新建数据集或给最新版本补交材料。同名同工作表及同名芯片组按整份替换，其他来源保留。"""
        if dataset_id is None:
            return self._import_files(inputs, None)
        # 补件需要覆盖从读取基线到登记结果的整个周期，避免同时补两张表时后提交者漏掉前一张。
        base = self.folder(self.metadata(dataset_id)).parent.parent
        with FileLock(str(base / ".supplement.lock"), timeout=120):
            return self._import_files(inputs, dataset_id)

    def _import_files(self, inputs, dataset_id):
        """复用上次归档的表格和映射。整个快照作为一次完整替换，不能将其当作一张增量表。"""
        inputs = deepcopy(inputs)
        previous = None
        if "dataset_id" in inputs:
            raise ValueError("导入需要原件或快照，已有版本请使用预检或方案入口")
        if dataset_id is not None and "snapshot" not in inputs:
            previous = self.metadata(dataset_id)
            old = previous["inputs"]
            if not old:
                raise ValueError("仅快照无法增量合并，请提交更新后的完整快照或用原件新建数据集")
            # 用已校验的原件重建，避免把旧快照中的表型与新增表格简单拼接造成重复计数。
            self.read({"dataset_id": dataset_id, "version_id": previous["version_id"]})
            for kind in ("tables", "genotypes"):
                combined = {}
                original = old.get(kind, [])
                for index, item in enumerate([*original, *inputs.get(kind, [])]):
                    if isinstance(item, str):
                        item = {"path": item}
                    if kind == "tables":
                        key = (Path(item["path"]).name, item.get("sheet"))
                    else:
                        key = item.get("dataset", "").strip() or Path(item["ped"]).stem
                    # 只替换明确补交的同名来源。历史版本中同名但来自不同文件夹的表不能静默丢失。
                    if key in combined and index < len(original):
                        raise ValueError("历史档案包含同名来源，请使用完整快照补件")
                    if key in combined:
                        item = {**combined[key], **item}
                    combined[key] = item
                inputs[kind] = list(combined.values())
            if "registry" in old:
                inputs.setdefault("registry", old["registry"])
        data, info = inspect(inputs)
        if info["incomplete"]:
            raise ValueError("部分原件未成功读取，未发布新版本。请先执行只读预检")
        meta = self.publish(data, info, inputs, dataset_id=dataset_id,
                            expected=previous["version_id"] if previous else None)
        return dict(dataset_id=meta["dataset_id"], version_id=meta["version_id"],
                    snapshot_id=meta["snapshot_id"], snapshot=str(self.folder(meta) / "pig_records.json"),
                    summary=info["summary"], issues=info["issues"], tables=info["tables"],
                    genotype_sets=info["genotype_sets"])
