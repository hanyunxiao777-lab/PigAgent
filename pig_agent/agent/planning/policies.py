"""账号内按版本追加的育种策略。发布、停用和运行确认共用工作空间事务锁。"""
import json
import re
from datetime import datetime, timezone

from pig_agent.domains.breeding.decision_rules import ENGINE
from pig_agent.domains.breeding.semantics import digest
from pig_agent.agent.workflow.registry import GOALS


def identifier(value):
    if not isinstance(value, str) or not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", value):
        raise ValueError("策略标识须以小写英文字母开头，仅可含小写字母、数字、下划线和短横线")
    return value


def validate_limits(values):
    if not isinstance(values, dict) or not values:
        raise ValueError("策略必须包含专业规则")
    for key, limit in values.items():
        rule = ENGINE.definitions.get(key)
        if not rule:
            raise ValueError(f"未注册的规则 {key}")
        rule.bind(limit)


def latest(con, policy_id):
    row = con.execute("SELECT body FROM breeding_policies WHERE policy_id=? ORDER BY revision DESC LIMIT 1",
                      (identifier(policy_id),)).fetchone()
    return json.loads(row[0]) if row else None


def resolve(con, request):
    ref = request["policy"]
    if not isinstance(ref, dict) or set(ref) != {"id", "version"} or type(ref["version"]) is not int:
        raise ValueError("策略引用须指定 id 和整数 version")
    policy = latest(con, ref["id"])
    if not policy or not policy["active"] or policy["version"] != ref["version"]:
        raise ValueError("策略不存在、已停用或已更新，请重新选择并预检")
    scope = policy["scope"]
    if (request["inputs"].get("dataset_id") != scope["dataset_id"]
            or (scope["goal"] == "manual" and request.get("mode") != "manual")
            or (request.get("goal") or "manual") != scope["goal"]):
        raise ValueError("档案或业务目标不属于该策略范围")
    verify = request.get("review", {})
    if not isinstance(verify, dict):
        raise ValueError("复核参数应为对象")
    rules = {}
    for key, limit in policy["review"].items():
        definition = ENGINE.definitions.get(key)
        if not definition or definition.bind(limit) != policy["definitions"][key]:
            raise ValueError("规则定义已变化，请重新发布策略")
        if key in verify:
            definition.bind(verify[key])
            if (verify[key] < limit if definition.operator == "ge" else verify[key] > limit):
                raise ValueError(f"任务不得放宽策略约束 {key}")
        rules[key] = limit
    return dict(id=ref["id"], version=ref["version"], scope=scope, digest=digest(policy),
                review=rules, effective={**rules, **verify})


def prepare(store, request):
    if "policy" not in request:
        return request, None
    with store.reader() as con:
        snapshot = resolve(con, request)
    # 原请求只保存用户覆盖项，切换策略时不继承旧策略下发的阈值。
    task = dict(request, review=snapshot["effective"])
    del task["policy"]
    return task, snapshot


class PolicyCenter:
    def __init__(self, store):
        self.store = store

    def list(self, policy_id=None):
        with self.store.reader() as con:
            if policy_id is not None:
                rows = con.execute("SELECT body FROM breeding_policies WHERE policy_id=? ORDER BY revision DESC",
                                   (identifier(policy_id),))
            else:
                rows = con.execute("SELECT p.body FROM breeding_policies p JOIN "
                                   "(SELECT policy_id, MAX(revision) AS rev FROM breeding_policies GROUP BY policy_id) h "
                                   "ON p.policy_id=h.policy_id AND p.revision=h.rev ORDER BY p.policy_id")
            return [json.loads(row[0]) for row in rows.fetchall()]

    def update(self, policy_id, *, expected_version, action, reason, scope=None, review=None, source=None):
        if (type(expected_version) is not int or expected_version < 0 or not isinstance(reason, str)
                or not 1 <= len(reason.strip()) <= 500):
            raise ValueError("请提供当前版本和变更原因")
        with self.store.write() as con:
            old = latest(con, policy_id)
            if expected_version != (old["version"] if old else 0):
                raise ValueError("策略并发更新，请刷新后重试")
            if action == "publish" and source is None:
                if (not isinstance(scope, dict) or set(scope) != {"farm", "line", "dataset_id", "goal"}
                        or any(not isinstance(v, str) or v.strip() != v or not 1 <= len(v) <= 80 for v in scope.values())
                        or scope["goal"] not in (*GOALS, "manual")
                        or not re.fullmatch(r"DS_\d{6,}", scope["dataset_id"])):
                    raise ValueError("请指定猪场、品系、档案号和有效业务目标")
                if not con.execute("SELECT version FROM dataset_versions WHERE dataset_id=? LIMIT 1",
                                   (scope["dataset_id"],)).fetchone():
                    raise ValueError("当前账号没有该档案")
                if old and scope != old["scope"]:
                    raise ValueError("策略范围不可变，请新建策略")
            elif old and scope is None and review is None:
                if action == "disable" and old["active"] and source is None:
                    scope, review = old["scope"], old["review"]
                elif action == "restore" and type(source) is int:
                    row = con.execute("SELECT body FROM breeding_policies WHERE policy_id=? AND revision=?",
                                      (policy_id, source)).fetchone()
                    if not row or not (prior := json.loads(row[0]))["active"]:
                        raise ValueError("请指定可恢复的历史发布版本")
                    scope, review = prior["scope"], prior["review"]
                else:
                    raise ValueError("策略操作或来源版本无效")
            else:
                raise ValueError("策略操作与参数不符")
            if action == "disable":
                definitions = old["definitions"]
            else:
                validate_limits(review)
                definitions = {k: ENGINE.definitions[k].bind(v) for k, v in review.items()}
                if action == "restore" and definitions != prior["definitions"]:
                    raise ValueError("历史规则已变更，请重新发布")
            record = dict(id=policy_id, version=expected_version + 1, action=action, source=source,
                          active=action != "disable", reason=reason.strip(), scope=scope, review=review,
                          definitions=definitions, created=datetime.now(timezone.utc).isoformat())
            con.execute("INSERT INTO breeding_policies(policy_id,revision,body) VALUES (?,?,?)",
                        (policy_id, record["version"], json.dumps(record, ensure_ascii=False, allow_nan=False)))
            return record
