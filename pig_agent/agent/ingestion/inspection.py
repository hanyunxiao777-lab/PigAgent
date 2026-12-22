"""预检仅读取文件和导入解析器。正式运行使用经用户确认的同一份快照。"""

from pathlib import Path

from pig_agent.domain.genotype_files import sha256
from pig_agent.domain.snapshot import load_snapshot, snapshot_id
from pig_agent.tools import get_tool
from pig_agent.tools.ingest import PedMap, PigTable, TraitColumn, TraitRegistry


def fingerprint(path):
    """把缺少的文件登记为未知，便于缺基因型时独立开展表型统计。"""
    return sha256(Path(path)) if Path(path).is_file() else None


def inspect(inputs):
    """将原始表格、PED/MAP 或已有快照解析为统一档案，并固定可复核的文件清单。

    不修改原件。输入路径相对本次调用工作目录，保存为绝对路径，续跑不依赖后来所在目录。
    """
    if not isinstance(inputs, dict) or set(inputs) - {
        "tables",
        "genotypes",
        "snapshot",
        "registry",
        "source_dir",
    }:
        raise ValueError("inputs 只接受 tables、genotypes、snapshot、registry 和 source_dir")
    files, sources, missing = {}, {}, []

    def source(value):
        """保存输入的绝对路径和字节摘要，缺失状态同样参与确认校验。"""
        path = str(Path(value).resolve())
        if path not in files:
            files[path] = fingerprint(path)
        return path

    if inputs.get("source_dir"):
        inputs["source_dir"] = str(Path(inputs["source_dir"]).resolve())
    if "snapshot" in inputs:
        if any(key in inputs for key in ("tables", "genotypes", "registry")):
            raise ValueError("快照和原件请二选一。补表时请提供完整原件清单或更新后的快照")
        inputs["snapshot"] = source(inputs["snapshot"])
        dataset = load_snapshot(inputs["snapshot"])
    else:
        tables, genotypes = [], []
        for i, table in enumerate(inputs.get("tables", [])):
            if isinstance(table, str):
                table = {"path": table}
                inputs["tables"][i] = table
            table["path"] = source(table["path"])
            traits = {k: TraitColumn(**spec) for k, spec in table.get("traits", {}).items()}
            tables.append(PigTable(**{**table, "path": Path(table["path"]), "traits": traits}))
        for item in inputs.get("genotypes", []):
            for name in ("ped", "map_file"):
                item[name] = source(item[name])
            group = PedMap(**{**item, "ped": Path(item["ped"]), "map_file": Path(item["map_file"])})
            if group.key in sources or group.ped.parent != group.map_file.parent:
                raise ValueError("PED/MAP 须同目录且文件组名唯一")
            sources[group.key] = str(group.ped.parent)
            genotypes.append(group)
        registry = None
        if "registry" in inputs:
            inputs["registry"] = source(inputs["registry"])
            registry = TraitRegistry.load(inputs["registry"])
        from pig_agent.agent.tool_gateway import bind_calculation
        bound = bind_calculation("ingest",dict(tables=tables,genotypes=genotypes,registry=registry),stage="archive")
        dataset = get_tool("ingest")(*bound.args,**bound.kwargs)
        if len(dataset["tables"]) != len(tables):
            missing.append("部分表格未成功读取，请核对预检问题与字段映射")
        if len(dataset["genotype_sets"]) != len(genotypes):
            missing.append("部分 PED/MAP 未成功读取")
        if any(fingerprint(k) != v for k, v in files.items()):
            raise ValueError("预检期间原件发生变化，请重新预检")
    # 快照未嵌入原始 PED/MAP。只允许文件组引用指定来源目录内的文件名。
    for key, meta in dataset["genotype_sets"].items():
        folder = sources.get(key, inputs.get("source_dir"))
        if folder:
            for name in ("ped", "map_file"):
                path = (Path(folder) / meta[name]).resolve()
                if path.parent != Path(folder):
                    raise ValueError("基因型原件必须位于指定目录")
                source(path)
            sources[key] = str(folder)
    if not dataset["pigs"]:
        raise ValueError("无可用档案，请补充有效表格或 PED/MAP。" + str(dataset["issues"][:3]))
    from .quality import assess
    from pig_agent.agent.workflow.eligibility import pedigree_coverage

    sid = snapshot_id(dataset)
    from pig_agent.domains.breeding.semantics import describe
    semantics = describe(dataset, sid)
    info = dict(
        dataset_snapshot_id=sid, semantics=semantics,
        valid_heads={code: entry["valid_heads"] for code, entry in semantics["traits"].items()},
        quality=assess(dataset, sid),
        pedigree=pedigree_coverage(dataset),
        summary=dataset["summary"],
        tables=dataset["tables"],
        genotype_sets=dataset["genotype_sets"],
        sources=sources,
        issues=dataset["issues"],
        incomplete=missing,
        files=files,
    )
    return dataset, info
