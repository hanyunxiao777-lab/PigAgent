"""One turn's requested deliverables, independent of the proposed task DAG."""
from dataclasses import dataclass
import re
from time import perf_counter

from ..orchestration.followup import NEGATIVE, WRITE


@dataclass(frozen=True)
class TaskContract:
    required: tuple[str, ...]
    read_only: bool
    path: str
    quality_first: bool = False
    draft_only: bool = False
    constraints: tuple = ()

    def semantic(self, value, text):
        spec = value.get("specification") or {}
        requested = list(self.required)
        read = self.read_only or spec.get("operation") in ("read", "inspect")
        for item in spec.get("deliverables", []):
            if item not in requested:
                requested.append(item)
        if "comparison_draft" in requested and "plan" in requested:
            requested.remove("plan")
        if (not read and not set(requested) & {"plan", "comparison_draft"} and
                (spec.get("operation") in {"draft", "revise"} or
                 value["route"] == "planning" and WRITE.search(text))):
            requested.append("plan")
        if not requested and value["route"] == "knowledge":
            requested.append("answer")
        constraints = [s for s in self.constraints if not (
            s in spec.get("release", []) and s in text and re.search("取消|解除|不再要求", text))]
        constraints.extend(s for s in spec.get("constraints", []) if s in text and s not in constraints)
        return TaskContract(tuple(requested), read, self.path,
                            self.quality_first or spec.get("quality_first", False),
                            self.draft_only, tuple(constraints[-16:]))

    @classmethod
    def build(cls, session, text):
        bound = bool(session.run_id)
        negative = bool(NEGATIVE.search(text) or re.search(
            r"只读|只看|仅查看|仅解释|只解释|只查|只检查|仅咨询|先别|禁止|不再|不生成|不修改|不做|不需要", text))
        draft_only = bool(re.search(r"(?:不要|不必|别|暂不|先不|禁止|不用|无需)(?:直接|立即|正式|再)?(?:执行|计算|跑|启动|提交)|等我确认|待确认|(?:只|仅|先)(?:需|要|生成|起草|出).*?(?:草案|方案)|仅起草|只起草", text))
        draft_only = draft_only or bool(re.search(
            r"(?:只|仅|先|暂时).{0,22}(?:草案|草稿|方案)|(?:草案|方案).{0,12}(?:确认|审批|审核)", text))
        positive = re.sub(r"(?:不要|不必|别|暂不|先不|禁止|不用|无需)(?:直接|立即|正式|再)?(?:执行|计算|跑|启动|提交)|等我确认", "", text)
        explicit = bool(re.search(r"草案|起草|出方案|都算一遍|都跑一遍", positive))
        if re.search(r"别生成|不允许|不必|不许|不准|别起草|不想|不能|不得|勿|不予|不应", positive):
            negative = True
        if explicit and not NEGATIVE.search(re.sub(r"只需|仅需", "", positive)) and not re.search(
                r"只读|只看|仅查看|只查|只检查|不生成|不修改|不做|禁止|先别|别生成|不需要|不允许|不必|不许|别起草|不准|不想|不能|不得|勿|不予|不应", positive):
            negative = False
        compare = bool(re.search(r"比较|比对|对比", text))
        trial = compare and bool(re.search(r"试算|候选模型|追加模型|模型.*(?:重跑|再跑)", text))
        change = not negative and bool(WRITE.search(text) or re.search("出方案|出草案", text))
        change = change or (explicit and not negative)
        trial = trial or (compare and explicit) or bool(re.search("都[算跑]一遍", positive))
        quality_text = re.sub(r"(?:芯片|基因型|位点|SNP)质控", "", text, flags=re.I)
        first = bool(re.search("先.*(?:质控|检查表型|检查数据质量).*(?:再|然后|之后|后)", quality_text))
        needs = []
        if re.search(r"检查表型|质控|检查数据质量", quality_text) and not re.search(r"不.*(?:质控|检查)", quality_text):
            needs.append("quality")
        if change and trial and bound:
            needs.append("comparison_draft")
        elif change and re.search(r"草案|起草|生成.{0,6}方案|出方案|改成|改为", text):
            needs.append("plan")
        elif bound and compare and re.search("已有|结果|指标|RMSE|相关系数", text, re.I):
            needs.append("comparison")
        elif bound and re.search("结果|进度|状态|报告|指标", text):
            needs.append("report" if re.search("结果|报告|指标", text) else "run")
        fast = (session.policy.fast_review and bound and needs in (["run"], ["report"])
                and re.fullmatch(r"(?:请)?(?:只看|查看|查询)(?:当前|本次)?(?:运行|任务|模型)?(?:的)?(?:结果|状态|进度)[。？?]?", text))
        path = "direct" if fast else "review" if bound and negative else "standard"
        return cls(tuple(needs), negative, path, first, draft_only,
                   tuple(getattr(session, "working_constraints", ())))

    def valid_order(self, roles, dependencies):
        if not self.quality_first:
            return True
        qc = {key for key, role in roles.items() if role == "quality"}
        downstream = set(qc)
        for _ in roles:
            reached = {key for key, parents in dependencies.items() if downstream.intersection(parents)}
            if reached <= downstream:
                break
            downstream.update(reached)
        return bool(qc) and all(key in downstream for key, role in roles.items()
                                if role in {"modeling", "breeding"})

    def check_plan(self, value):
        agents = {task["agent"] for task in value["tasks"]}
        if "plan" in self.required and value["route"] != "planning":
            return "生成草案需要 planning 路由"
        if self.read_only and set(self.required) & {"comparison_draft", "plan"}:
            return "读写意图冲突，请核对是否只需草案"
        if "quality" in self.required and "quality" not in agents:
            return "缺少用户要求的 quality 检查"
        if self.quality_first:
            roles = {t.get("task_id") or t["agent"]: t["agent"] for t in value["tasks"]}
            deps = {t.get("task_id") or t["agent"]: t.get("after", []) for t in value["tasks"]}
            if not self.valid_order(roles, deps):
                return "先质控时下游任务必须依赖质控任务"
        if "comparison_draft" in self.required:
            if value.get("intent") != "COMPARE" or value["route"] != "planning" or "modeling" not in agents:
                return "追加试算需要 COMPARE、planning 以及 modeling 检查"
        return None

    def evaluate(self, result, tasks, denied=False):
        card = result["reply"]
        facts = card["facts"]
        plan = result.get("plan") or {}
        delta = plan.get("changes", {})
        has_plan = bool(plan.get("plan_id") and plan.get("plan_id") == card.get("plan_id"))
        failed = [k for k,v in tasks.items() if v.get("status") != "checked"
                  or v.get("verdict") not in {"ok","partial","warning"}]
        passed = len(tasks) - len(failed)
        available = {
            "answer": bool(result.get("answer") and card.get("message_source") == "model"
                           and any(k not in failed and v.get("agent") == "knowledge" for k,v in tasks.items())),
            "run": bool(card.get("run_id")),
            "report": bool(card.get("run_id") and facts.get("execution_report", {}).get("steps")
                           and result.get("verified_report")),
            "plan": has_plan,
            "comparison_draft": has_plan and "compare" in delta.get("compute", [])
                and "compare" not in delta.get("blocked", {}),
            "comparison": bool(result.get("verified_report")) and any(a.get("action") == "compare_results" and a.get("status") == "OK"
                              for a in card.get("actions", [])),
            "quality": any(v.get("agent") == "quality" and v.get("status") == "checked"
                           and v.get("verdict") in {"ok", "partial", "warning"} for v in tasks.values())
        }
        missing = [item for item in self.required if not available[item]]
        if facts.get("questions"):
            status = "NEEDS_INPUT"
        elif result.get("budget_exhausted") and not self.required and not has_plan and not result.get("verified_report"):
            status = "BUDGET_EXHAUSTED"
        elif missing:
            status = ("BUDGET_EXHAUSTED" if denied else "PARTIAL" if len(missing) < len(self.required) or passed and failed
                      else "BLOCKED" if any(v.get("verdict") == "blocked" for v in tasks.values())
                      else "NEEDS_ACTION")
        elif failed or any(v.get("verdict") == "partial" for v in tasks.values()):
            status = "PARTIAL" if passed or has_plan else "BLOCKED"
        elif not self.required and not has_plan and not (
                passed and result.get("answer") and card.get("message_source") in {"model", "verified_metrics"}):
            status = "NEEDS_ACTION"
        elif has_plan and card.get("status") == "AWAITING_CONFIRMATION":
            status = "WAITING_APPROVAL"
        else:
            status = "COMPLETED"
        return dict(status=status, failed_tasks=failed, required=list(self.required),
                    approval_pending=bool(has_plan and card.get("status") == "AWAITING_CONFIRMATION"),
                    missing=missing, path=self.path)


class TurnHarness:
    def __init__(self, session, text):
        self.session = session
        self.contract = TaskContract.build(session, text)
        self.event("start", path=self.contract.path, required=list(self.contract.required))

    def event(self, phase, **values):
        self.session._trace.record("harness", perf_counter(), phase=phase, **values)

    def trial_action(self, text, results, options):
        """Use the same action validator and lifecycle as native function calls."""
        import json
        from types import SimpleNamespace
        from uuid import uuid4
        from ..orchestration.reasoning import ask
        from ..contracts import TrialChoice
        choice = ask(self.session, "supervisor.action",
                     "你负责选择下一步。只返回 JSON。已核实原运行，计算仍需用户另行确认。"
                     '明确要求追加模型比较且候选满足要求时返回 {"action":"draft_followup","option":0}。'
                     '有未满足的限制时返回 {"action":"request_clarification","question":"具体问题"}。',
                     dict(request=text, options={"0": options["0"]},
                          execution=self.session.execution_context["execution"],
                          reviews=[dict(agent=v.get("agent"), verdict=v.get("verdict"),
                                        review=v.get("review"), advice=v.get("followup")) for v in results.values()]),
                     contract=TrialChoice)
        if not choice:
            return None
        action = choice.pop("action")
        args = {k:v for k,v in choice.items() if v is not None}
        self.event("structured_action", action=action)
        call = SimpleNamespace(id=uuid4().hex, function=SimpleNamespace(name=action, arguments=json.dumps(args)))
        return SimpleNamespace(content="", tool_calls=[call])

    def finish(self, result, tasks):
        check = self.contract.evaluate(result, tasks, self.session._trace.allowance.denied)
        check["repairs"] = dict(self.session._budget.repairs)
        self.event("finish", **check)
        card = result["reply"]
        card["facts"]["delivery"] = check
        if check["missing"] and not card["facts"].get("questions"):
            labels = {"answer":"知识回答", "quality":"表型质控复核", "comparison_draft":"比较草案", "plan":"方案草案",
                      "comparison":"同口径模型比较", "run":"运行核实", "report":"运行结果解读"}
            note = "本轮尚未完成" + "、".join(labels[k] for k in check["missing"]) + "。"
            if "report" in check["missing"] and card.get("run_id"):
                note += "当前运行状态为 " + card["status"] + "。"
            if "comparison_draft" in check["missing"]:
                execution = self.session.execution_context.get("execution", {})
                if execution.get("terminal") and not execution.get("trial", {}).get("additional"):
                    note += "当前没有可追加的候选，请核对验证条件或候选数量限制。"
            if card.get("kind") == "plan":
                note += "已有草案仅覆盖部分要求，请先核对方案。"
            if check["status"] == "PARTIAL" and result.get("answer"):
                note = result["answer"] + "\n" + note
            result["answer"] = note
            card["message"] = {**(card.get("message") or {}), "answer": note}
            history = (self.session.knowledge_history if self.session.last_route == "knowledge"
                       else self.session.history)
            if history and history[-1]["role"] == "assistant":
                history[-1]["content"] = note
        return check
