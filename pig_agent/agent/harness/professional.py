"""仅保存显式选择的结构化偏好与已核验案例。每个账号独立，按档案与用途召回。"""
from time import time
from pathlib import Path
import json
import re
from filelock import FileLock
from pig_agent.agent.state import token, write_json
from .governance import limit

METRICS = ("correlation", "rmse", "mae")
HELP = ("/memory metric rmse 设置个人择优偏好；/memory farm trait FCR 设置当前档案关注性状；"
        "/memory farm goal evaluation 设置目标；/memory save 保存当前已核验运行；"
        "/memory list 查看有效记忆；/memory history 查看历史；/memory forget 编号 删除记录。")


def scope(session):
    source = session.plan or (session.request or {}).get("inputs",{})
    if not isinstance(source,dict) or not source.get("dataset_id"):
        return {}
    return dict(dataset=source["dataset_id"], version=source.get("version_id"),
                preview=(session.request or {}).get("preview",True))


def ledger(store, change=None):
    path = Path(store.root)/"memory"/"professional.json"
    if change is None and not path.exists():
        return []
    path.parent.mkdir(exist_ok=True,parents=True)
    with FileLock(str(path)+".lock",timeout=5):
        rows = json.loads(path.read_text(encoding="utf8")) if path.exists() else []
        if change:
            change(rows)
            write_json(path,rows[-500:])
        return rows


def applicable(row, context):
    bound = row["scope"]
    if row["kind"] == "personal":
        return True
    if not context or bound.get("dataset") != context.get("dataset") or bound["preview"] != context.get("preview"):
        return False
    return row["kind"] == "farm" or bound["version"] == context.get("version")


def recall(store, context, history=False):
    return [row for row in reversed(ledger(store)) if applicable(row,context) and
            (history or (row["expires"]>time() and not row.get("superseded")))]


def save(store, context, kind, key, value, source=None):
    days = limit(store.config, "memory_days", 180, 3650)
    if kind != "personal" and (not context or not context.get("version")):
        raise ValueError("请绑定当前档案及明确版本")
    bound = {} if kind=="personal" else context
    item = dict(id=token(), kind=kind, key=key, scope=bound, value=value, source=source,
                created=time(), expires=time()+days*86400, revision=1)
    def update(rows):
        for old in rows:
            if (old["kind"]==kind and old["key"]==key and applicable(old,bound)):
                item["revision"] = max(item["revision"],old["revision"]+1)
                if not old.get("superseded"):
                    old["superseded"] = item["id"]
        rows.append(item)
    ledger(store,update)
    return item


def learn(agent, run_id):
    center = agent.evidence(run_id)
    run = agent.get_run(run_id)
    if run["status"]!="SUCCEEDED" or any(r["verdict"] in ("blocked","partial")
            or r["fact_status"]!="verified" for r in center["nodes"].values()):
        raise ValueError("只接受运行成功且通过事实核验的案例")
    bound = {k:center[k] for k in ("dataset","version","preview")}
    trial = center["trial"]
    selected = (trial or {}).get("winner")
    source = dict(run_id=run_id, evidence=center["id"],snapshot=center["snapshot"])
    decision = dict(tools=sorted({v["tool"] for v in center["nodes"].values()}),
                    warnings=[k for k,v in center["nodes"].items() if v["verdict"]=="warning"])
    if selected:
        row = center["lineage"][selected]
        decision.update(trait=row["trait"],model=row["model"],objective=trial["objective"],
                        validation=row["common"], metrics=row["metrics"], cautions=trial["warnings"])
    item = save(agent.store,bound,"decision",run_id,decision,source)
    recovered = [e["code"] for e in center["events"] if e["action"]=="recompute"]
    if recovered or center["strategy"]:
        save(agent.store,bound,"experience",run_id,dict(recovered=recovered,
             strategy=(center["strategy"] or {}).get("title"),outcome="计算完成，未验证生产收益"),source)
    return item


def hints(session):
    if not session.policy.memory or not session.request:
        return []
    rows = recall(session.agent.store,scope(session))
    rows.sort(key=lambda r:r["kind"] not in ("personal","farm"))
    result = []
    for row in rows:
        if row["kind"] in ("decision","experience"):
            # 历史产物被撤销、损坏或版本不同则不召回。
            try:
                original = session.agent.get_run(row["source"]["run_id"])
                if original["dataset_snapshot_id"] != row["source"]["snapshot"]:
                    continue
                from pig_agent.tools._common import digest
                source = row["source"]
                path = session.agent.store.root/"runs"/original["run_id"]/"evidence"/(source["evidence"]+".json")
                saved = json.loads(path.read_text(encoding="utf8"))
                if saved.pop("id") != source["evidence"] or digest(saved) != source["evidence"]:
                    continue
                from pig_agent.platform_core.artifacts import resolve
                for name,step in original["steps"].items():
                    if saved["nodes"][name]["artifact"] != step["artifact"]["sha256"]:
                        raise ValueError("案例来源已改变")
                    resolve(step, original["dataset_snapshot_id"], downstream=True)
            except (OSError,KeyError,ValueError,RuntimeError):
                continue
        result.append({k:row[k] for k in ("kind","key","value","scope","revision")})
        if len(result)>=6:
            break
    return result


def command(session,text):
    store = session.agent.store
    context = scope(session)
    parts = text.split()
    if parts==["/memory","help"]:
        return HELP
    if parts in (["/memory","list"],["/memory","history"]):
        rows=recall(store,context,parts[-1]=="history")
        return json.dumps(rows[:30],ensure_ascii=False) if rows else "当前范围暂无专业记忆。"
    if parts==["/memory","save"] and session.run_id:
        item=learn(session.agent,session.run_id)
    elif len(parts)==3 and parts[1]=="metric" and parts[2] in METRICS:
        item=save(store,{},"personal","metric",parts[2])
    elif len(parts)==4 and parts[1]=="farm":
        from pig_agent.agent.workflow.registry import GOALS
        key,value = parts[2:]
        if key=="trait" and context and re.fullmatch("[A-Za-z0-9_-]{1,32}",value):
            info=session.agent.inspect_dataset(dict(dataset_id=context["dataset"],version_id=context.get("version")))
            if value not in info["summary"]["traits"]:
                raise ValueError("当前档案没有此性状")
        elif key!="goal" or value not in GOALS:
            raise ValueError("目标或性状不在可用范围")
        item=save(store,context,"farm",key,value)
    elif len(parts)==3 and parts[1]=="forget":
        def remove(rows):
            matches=[r for r in rows if r["id"]==parts[2] and applicable(r,context)]
            if not matches:
                raise ValueError("未找到当前范围的记忆")
            rows.remove(matches[0])
        ledger(store,remove)
        return "已删除专业记忆。"
    else:
        raise ValueError(HELP)
    return f"已记录 {item['kind']} 第 {item['revision']} 版，编号 {item['id']}。仅供推荐，不改变已确认方案。"
