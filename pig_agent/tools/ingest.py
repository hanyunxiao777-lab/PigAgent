"""种猪档案统一导入入口，支持从 Python 调用或通过命令行运行。

ingest_pigs 先合并表格中的基础信息、事件和性状，再按规范个体号关联基因型，
最后检查系谱并统计覆盖情况。每次调用使用独立的档案集合与冲突记录。
解析器只读原始文件，是否把结果保存为本地快照由调用方决定。
"""

import csv
import hashlib
from collections import Counter, defaultdict
from contextlib import closing
from graphlib import CycleError, TopologicalSorter
from pathlib import Path
from typing import Iterable, TypedDict

from pig_agent.domain.genotypes import PedMap, read_ped_map
from pig_agent.domain.records import Observation, PigEvent, PigRecord, Source, new_pig
from pig_agent.domain.tables import INFO, PigTable, bind_columns, observation, parse_date, rows, text
from pig_agent.domain.traits import TraitColumn, TraitRegistry, normalize

# 调用方可以从同一入口导入表格、基因型和性状配置，无需依赖各解析模块的内部函数。
__all__ = ["PigTable", "PedMap", "TraitColumn", "TraitRegistry", "ingest_pigs", "ImportResult"]


class ImportResult(TypedDict):
    """一次导入的可复用结果。可用记录与需要复核的问题可以同时存在。

    建议先看 summary 和 issues，再按个体号读取 pigs。若需定位某个值的来源，
    可结合观测上的来源行列、输入清单和当时使用的字典定义进行核对。
    """

    pigs: dict[str, PigRecord]      # 规范个体号 → 单猪档案，含只出现在一侧的个体。
    issues: list[str]              # 被隔离的记录、缺件、歧义及待确认事项。
    registry: dict                 # 该批次使用的字典版本和完整性状规则。
    tables: list[dict]             # 成功读取的表格、来源摘要、字段映射和接纳行数。
    genotype_sets: dict[str, dict] # 文件组键 → 基因型文件摘要及样本、位点统计。
    summary: dict                  # 个体覆盖、性别分布、事件条数及分性状的观测状态计数。


# 表格使用文字别名。PED 专有的 1、2 编码在 genotypes.py 中解释，避免套用到其他表格。
SEX = {"公": "公", "公猪": "公", "male": "公", "m": "公",
       "母": "母", "母猪": "母", "female": "母", "f": "母"}


def _read(table: PigTable, registry: TraitRegistry, issues: list[str]):
    """读取一张表并完成身份映射，返回字段映射、性状列、记录列表、工作表名、摘要及未使用列。

    先暂存本表通过身份校验的行，整表可读后再交给合并步骤。单行错误记入 issues，
    表头或底层文件错误向上传递，避免读到一半时把残缺数据写入共享档案。
    """
    warnings = []
    records = []
    rejected = []
    # 表头校验提前失败时也要关闭生成器，释放 Excel 工作簿或 CSV 文件句柄。
    with closing(rows(table)) as stream:
        header = next((r for r in stream if any(map(text, r[2]))), None)
        if header is None:
            raise ValueError("缺少表头")
        sheet, _, cells = header
        columns = list(map(text, cells))
        fields, traits = bind_columns(table, columns, registry, warnings)
        name = f"{table.path.name}/{sheet or 'CSV'}"
        for _, number, cells in stream:
            if not any(map(text, cells)):
                continue
            if len(cells) != len(columns):
                rejected.append(number)
                warnings.append(f"第 {number} 行列数不匹配")
                continue
            row = dict(zip(columns, cells))
            raw = row[fields["animal_id"]]
            # Excel 将 0007 存成数值 7 后无法确定原始长度，拒绝猜测编号或自动补零。
            if not isinstance(raw, str) or not raw.strip():
                rejected.append(number)
                warnings.append(f"第 {number} 行个体号须为非空文本")
                continue
            animal = raw.strip()
            if table.animal_ids is not None:
                # 显式映射限定允许的来源身份。未命中的本地号不能回退为全局规范号。
                animal = table.animal_ids.get(animal, "").strip()
                if not animal:
                    rejected.append(number)
                    warnings.append(f"第 {number} 行个体号 {raw} 未映射")
                    continue
            source = Source(file=table.path.name, sheet=sheet, row=number, raw_id=raw)
            records.append((animal, source, row))
    issues.extend(f"{name} {warning}" for warning in warnings)
    # 摘要覆盖整个源文件。多张表共用同一份文件摘要，以 sheet 再区分工作表。
    with table.path.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    # 单独记录未使用的列，网站无需解析中文警告。保留显式忽略信息，便于追溯。
    used = set(fields.values()) | set(table.event_fields.values()) | {s.column for s in traits.values()}
    unused = [c for c in columns if c not in used and c not in table.ignore_columns]
    return fields, traits, records, sheet, digest, unused, rejected


def _info(table, fields, row, source, issues):
    """提取一行里可用的个体属性，返回以规范字段名为键的字典。

    fields 将规范键定位到源列。亲本号使用和本行个体相同的编号映射，性别统一为
    公或母，出生日期保存为 ISO 文本。跳过空属性，异常字段通过 source 定位并报告，
    其余有效属性仍可参与合并。
    """
    values = {}
    for key in INFO:
        if key not in fields:
            continue
        raw = row[fields[key]]
        value = text(raw)
        if not value:
            continue
        if key in {"sire_id", "dam_id"}:
            # 这些占位值表示亲本未知。若登记成真实编号，会把许多个体误连到同一亲本。
            if value in {"0", "-9", "."}:
                continue
            if not isinstance(raw, str):
                issues.append(f"{source} {key} 须为文本编号")
                continue
            if table.animal_ids is not None:
                value = table.animal_ids.get(value, "").strip()
                if not value:
                    issues.append(f"{source} 亲本 {raw} 未映射")
                    continue
        elif key == "sex":
            value = SEX.get(normalize(value))
            if not value:
                issues.append(f"{source} 未知性别 {raw}")
                continue
        elif key == "birth_date":
            try:
                value = parse_date(raw).isoformat()
            except ValueError:
                issues.append(f"{source} 出生日期无效")
                continue
        values[key] = value
    return values


def _merge_info(pig, values, source, conflicts, issues):
    """把已验证的属性就地合并到一份档案，按个体和字段记录矛盾。

    values 是本行提供的属性，source 标识本次输入。conflicts 和 issues 由同一次
    导入的各个文件共享。不同来源给出不同值时撤下冲突字段，其余属性不受影响。
    """
    for key, value in values.items():
        identity = (pig["animal_id"], key)
        # 例如先后读到“母、公、母”时，第三行也不能悄悄恢复第一行的值。
        if identity in conflicts:
            continue
        if pig["info"].get(key, value) != value:
            issues.append(f"{source} {pig['animal_id']} 的 {key} 冲突，暂停使用该字段")
            conflicts.add(identity)
            del pig["info"][key]
        else:
            pig["info"][key] = value


def _check_pedigree(pigs, issues):
    """合并完所有来源后检查亲本关系，就地隔离矛盾的边并记录问题。

    先排查父母同号、自身作亲本、已知性别冲突和亲本出生过晚，再检查多代循环。
    只移除有问题的亲本引用，保留该个体的其他信息。没有亲本档案时仍可保留
    已知编号，但无法核实其性别和出生日期。
    """
    parents = {"sire_id": "公", "dam_id": "母"}
    graph = {}
    for animal, pig in pigs.items():
        info = pig["info"]
        if info.get("sire_id") and info.get("sire_id") == info.get("dam_id"):
            issues.append(f"{animal} 父母本相同，已隔离两个亲本字段")
            del info["sire_id"], info["dam_id"]
        for key, sex in parents.items():
            parent = info.get(key)
            if parent not in pigs:
                continue
            other = pigs[parent]["info"]
            # 日期已统一为 YYYY-MM-DD，可直接比较。未知性别不能单独作为否定关系的依据。
            if parent == animal or other.get("sex", sex) != sex or (
                "birth_date" in info and "birth_date" in other
                and other["birth_date"] >= info["birth_date"]
            ):
                issues.append(f"{animal} 与 {key} {parent} 身份、性别或出生日期冲突")
                del info[key]
        # TopologicalSorter 接收“节点 → 前置节点”，这里把亲本作为子代的前置节点。
        graph[animal] = {info[key] for key in parents if key in info}
    while True:
        try:
            TopologicalSorter(graph).prepare()
            break
        except CycleError as exc:
            # 一次异常只提供一条环路。同步移除档案和图中的环内引用，再检查其余家系。
            cycle = set(exc.args[1])
            issues.append(f"系谱循环 {exc.args[1]}，已隔离环内亲本关系")
            for animal in cycle:
                info = pigs[animal]["info"]
                for key in parents:
                    if info.get(key) in cycle:
                        del info[key]
                graph[animal] -= cycle


def _add_event(pig, table, fields, row, source, issues, seen_events):
    """从当前行追加一条历史事件，并在共享索引中检查重复。

    仅收集 event_fields 指定的非空内容。没有详情时跳过，日期缺失可保留，
    非空但格式无效则报告并跳过。重复事件的所有来源均保留，状态标为 duplicate。
    """
    details = {key: text(row[col]) for key, col in table.event_fields.items() if text(row[col])}
    if not details:
        return
    try:
        occurred = parse_date(row.get(fields.get("measured_on")))
    except ValueError:
        issues.append(f"{source} 事件日期无效")
        return
    if occurred is None:
        issues.append(f"{source} 事件缺少日期，不能用于历史判定")
    event = PigEvent(kind=table.event_kind, status="valid", occurred_on=occurred, details=details,
                     record_id=text(row.get(fields.get("record_id"))) or None, source=source)
    # 同日同类事件靠来源流水号区分。详情内容不同也可能是同一条记录的修订。
    identity = (pig["animal_id"], event["kind"], occurred, event["record_id"])
    if identity in seen_events:
        # 索引引用的是已放入档案的原对象，修改其状态即可同时标记首次和本次记录。
        seen_events[identity]["status"] = event["status"] = "duplicate"
        issues.append(f"{source} 事件键重复，请核对 {seen_events[identity]['source']}")
    else:
        seen_events[identity] = event
    pig["events"].append(event)


def _add_tables(tables, registry, pigs, issues, conflicts):
    """逐表建档，填充传入的 pigs、issues 和 conflicts，返回成功读取的表格清单。

    tables 可包含路径或带显式配置的 PigTable。definitions 跨表汇总单位和口径，
    seen 记录首次出现的有效或待确认测定。文件读取失败只隔离该表，其余表继续。
    """
    manifests = []
    definitions = defaultdict(set)
    seen: dict[tuple, Observation] = {}
    seen_events: dict[tuple, PigEvent] = {}
    for table in tables:
        if isinstance(table, (str, Path)):
            table = PigTable(Path(table))
        try:
            fields, traits, records, sheet, digest, unused, rejected = _read(table, registry, issues)
        except (ValueError, OSError, csv.Error) as exc:
            issues.append(f"{table.path.name}/{table.sheet or ''} {exc}")
            continue
        # 保存实际采用的列映射。rows 是通过行结构和身份检查的记录数，不等同于头数。
        manifests.append(dict(file=table.path.name, sheet=sheet, sha256=digest, fields=fields,
                              event_kind=table.event_kind, event_fields=dict(table.event_fields),
                              rejected_rows=rejected,
                              traits={k: vars(v).copy() for k, v in traits.items()}, rows=len(records)))
        if unused:
            manifests[-1]["unused_columns"] = unused
        if table.ignore_columns:
            manifests[-1]["ignored_columns"] = list(table.ignore_columns)
        for code, spec in traits.items():
            if spec.unit and spec.protocol:
                definitions[code].add((spec.unit, spec.protocol))
        old_conflicts = len(conflicts)
        for animal, source, row in records:
            if animal not in pigs:
                pigs[animal] = new_pig(animal)
            pig = pigs[animal]
            pig["sources"].append(source)
            values = _info(table, fields, row, source, issues)
            _merge_info(pig, values, source, conflicts, issues)
            if table.event_kind:
                _add_event(pig, table, fields, row, source, issues, seen_events)
            for code, spec in traits.items():
                obs = observation(row, fields, spec, registry.get(code), source, issues)
                # 先保留原始明细。空值和无效值有追溯价值，但不占用有效测定的唯一键。
                pig["traits"].setdefault(code, []).append(obs)
                if obs["status"] not in {"valid", "pending"}:
                    continue
                # 故意不把文件名、行号或测定值放进键，才能发现跨表重复或同次测定的改值。
                event = (animal, code, obs["measured_on"], obs["stage"], obs["parity"], obs["record_id"])
                if event in seen:
                    seen[event]["status"] = obs["status"] = "duplicate"
                    issues.append(f"{source} {code} 测定键重复，请核对 {seen[event]['source']}")
                else:
                    seen[event] = obs
        manifests[-1]["conflict_fields"] = len(conflicts) - old_conflicts
    # 所有表读完后统一判断。冲突时撤下整批对应性状，不让文件顺序决定采用哪个口径。
    # 被撤下的观测需从原始表格重新导入，清单仍保留各表的声明以供核查。
    for code, specs in definitions.items():
        if len(specs) > 1:
            for entry in manifests:
                if code in entry["traits"]:
                    issues.append(f"{entry['file']} {code} 单位或测定口径不一致")
            for pig in pigs.values():
                pig["traits"].pop(code, None)
    return manifests


def _add_genotypes(groups, pigs, issues, conflicts):
    """逐组登记 PED/MAP，将样本引用及可用的基础属性合并到档案，返回文件组清单。

    文件组键重复时同名组均不接入。结构检查通过的组按规范个体号关联，
    仅有基因型的个体也会建档。同一头猪有多份样本时全部保留，稍后汇总提示。
    """
    manifests = {}
    # 引用通过文件组键回查摘要。先检查全部键，防止后一个同名组覆盖前一个组。
    keys = Counter(group.key for group in groups)
    for group in groups:
        if keys[group.key] > 1:
            issues.append(f"基因型文件组名称重复 {group.key}")
            continue
        try:
            summary, samples, warnings = read_ped_map(group)
        except (ValueError, OSError) as exc:
            issues.append(f"{group.key} {exc}")
            continue
        issues.extend(f"{group.key} {warning}" for warning in warnings)
        manifests[group.key] = summary
        for sample in samples:
            animal, ref = sample["animal_id"], sample["ref"]
            if animal not in pigs:
                pigs[animal] = new_pig(animal)
            pig = pigs[animal]
            source = Source(file=group.ped.name, sheet=None, row=ref["row"], raw_id=ref["sample_id"])
            pig["sources"].append(source)
            pig["genotype_refs"].append(ref)
            _merge_info(pig, sample["info"], source, conflicts, issues)
    return manifests


def ingest_pigs(
    tables: Iterable[PigTable | str | Path], *,
    genotypes: Iterable[PedMap] = (), registry: TraitRegistry | None = None,
) -> ImportResult:
    """把同一批输入合并为独立的 ImportResult，供查询、复核或保存。

    tables 接受路径和 PigTable，genotypes 接受配套的 PedMap，registry 缺省时
    使用本包的 traits.json。未指定身份映射时，文本个体号和 PED 的 IID 都视为
    规范号。跨场区重号应由调用方预先提供分来源的映射。

    返回结果允许部分可用。读取档案前应检查 issues 和 summary，尤其是待确认的
    性状、缺少样本的个体和重复样本。函数本身不会写出文件或启动下游分析。
    """
    registry = registry or TraitRegistry.load()
    pigs: dict[str, PigRecord] = {}
    issues: list[str] = []
    conflicts = set()
    manifests = _add_tables(tables, registry, pigs, issues, conflicts)
    # 先固定表格一侧的编号集合。合并基因型时 pigs 还会加入仅出现在 PED 中的个体。
    table_ids = set(pigs)
    # 调用方可以传入一次性生成器，后续需要多次遍历以检查重名和统计覆盖。
    groups = list(genotypes)
    genotype_sets = _add_genotypes(groups, pigs, issues, conflicts)
    _check_pedigree(pigs, issues)
    linked = {animal for animal, pig in pigs.items() if pig["genotype_refs"]}
    # 没提供基因型时允许单独导入表格，无需把整群都报告成缺少样本。
    missing = sorted(table_ids - linked) if groups else []
    extra = sorted(linked - table_ids) if manifests else []
    multiple = sorted(k for k, pig in pigs.items() if len(pig["genotype_refs"]) > 1)
    for label, ids in (("缺少可用基因型", missing), ("仅有基因型", extra), ("关联多个样本", multiple)):
        if ids:
            issues.append(f"{label} {len(ids)} 头，示例 {ids[:5]}")
    # 每个性状按观测条数计数，重复测定可能使其超过动物头数。
    counts = defaultdict(Counter)
    for pig in pigs.values():
        for code, items in pig["traits"].items():
            counts[code].update(item["status"] for item in items)
    summary = dict(animals=len(pigs), tabular_animals=len(table_ids), genotyped=len(linked),
                   sex=dict(Counter(pig["info"].get("sex", "未知") for pig in pigs.values())),
                   conflict_fields=len(conflicts),
                   events=sum(len(pig["events"]) for pig in pigs.values()),
                   matched=len(linked & table_ids), missing_genotypes=missing,
                   genotype_only=extra, multiple_samples=multiple,
                   traits={code: dict(count) for code, count in counts.items()})
    return ImportResult(pigs=pigs, issues=issues, tables=manifests, registry=registry.snapshot(),
                        genotype_sets=genotype_sets, summary=summary)


def main(argv: list[str] | None = None, *, prog: str | None = None) -> int:
    """默认按一次导入一个版本归档。只读预检和显式指定单文件路径时保留原入口语义。

    读取到档案且所有表和文件组均有清单时返回 0，仍可能有行级问题或待确认项。
    没有档案或有整组输入失败时返回 1。参数、字典或写入错误由 argparse 报告，
    以状态码 2 退出。归档模式会拒绝发布整组原件读取失败的版本。
    """
    import argparse
    import json

    from ..agent.state import log_event
    from ..paths import DEFAULT_WORKSPACE, Workspace
    from pig_agent.domain.snapshot import save_snapshot

    parser = argparse.ArgumentParser(prog=prog, description="本地导入种猪档案并检查文件关联")
    parser.add_argument("tables", nargs="*", type=Path, help="CSV / XLSX / XLS 表格")
    parser.add_argument("--sheet", help="Excel 工作表名称，只有一张时可省略")
    parser.add_argument("--ped-map", nargs=2, type=Path, action="append", default=[],
                        metavar=("PED", "MAP"), help="配套的基因型文件，可多次指定")
    parser.add_argument("--registry", type=Path, help="自定义性状字典 JSON")
    parser.add_argument("--workspace", type=Path, default=Path(DEFAULT_WORKSPACE), help="本地归档根目录")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--output", type=Path, help="仅另存指定 JSON，已有文件拒绝覆盖")
    mode.add_argument("--inspect-only", action="store_true", help="仅检查，不建立档案版本")
    mode.add_argument("--dataset-id", help="给已有数据集追加表格或芯片，自动递增版本")
    args = parser.parse_args(argv)
    if not args.tables and not args.ped_map:
        parser.error("请提供表格或 PED/MAP 文件组")
    try:
        if not args.output and not args.inspect_only:
            from ..agent.controller import LocalAgent

            # 复用 Agent 预检与归档过程，确保单独命令和聊天导入共用同一数据集编号。
            inputs = {"tables": [{"path": str(p), "sheet": args.sheet if p.suffix.lower() != ".csv" else None}
                                 for p in args.tables],
                      "genotypes": [{"ped": str(ped), "map_file": str(markers)}
                                    for ped, markers in args.ped_map]}
            if args.registry:
                inputs["registry"] = str(args.registry)
            report = LocalAgent(args.workspace).import_dataset(inputs, dataset_id=args.dataset_id)
            print(json.dumps(report, ensure_ascii=False, indent=2))
            return 0
        registry = TraitRegistry.load(args.registry) if args.registry else TraitRegistry.load()
        tables = [PigTable(p, sheet=None if p.suffix.lower() == ".csv" else args.sheet)
                  for p in args.tables]
        groups = [PedMap(ped, variants) for ped, variants in args.ped_map]
        result = ingest_pigs(tables, genotypes=groups, registry=registry)
        report = {key: result[key] for key in ("summary", "issues", "genotype_sets", "tables")}
        # 允许保存成功分支以便复核，空档案则不创建输出文件。
        if args.output and result["pigs"]:
            report["snapshot_id"] = save_snapshot(result, args.output)
        log_event(Workspace(args.workspace).root, "dataset.exported" if args.output else "dataset.inspected",
                  animals=len(result["pigs"]), issues=len(result["issues"]))
    except (ValueError, OSError) as exc:
        log_event(Workspace(args.workspace).root, "import.failed", error=type(exc).__name__)
        parser.error(str(exc))
    print(json.dumps(report, ensure_ascii=False, indent=2))
    complete = (len(result["tables"]) == len(tables)
                and len(result["genotype_sets"]) == len(groups))
    return 0 if result["pigs"] and complete else 1


if __name__ == "__main__":
    raise SystemExit(main())
