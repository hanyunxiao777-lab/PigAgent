"""Bounded peer consultation using current-task evidence, never free-form instructions."""
from copy import copy
from time import perf_counter

from pydantic import ValidationError
from pig_agent.agent.contracts import PeerReply, Arbitration
from pig_agent.domains.breeding.semantics import guidance
from pig_agent.domains.breeding.plugins import CAPABILITIES
from .inspection_tools import Inspections


# Only these evidence types may cross role boundaries. A peer cannot initiate another round.
PEERS = {name: spec.peers for name, spec in CAPABILITIES.inspections.items()}


class Negotiation:
    def __init__(self, ctx, role, ask, roles):
        self.ctx, self.role, self.ask, self.roles = ctx, role, ask, roles
        self.remaining = 0 if ctx.observations.get("recheck") else ctx.session.policy.peer_rounds
        self.seen = set()
        self.replies = []
        self.conflicts = []
        self.registries = {}
        self.conflict = False

    def menu(self):
        if self.remaining <= 0:
            return {}
        offers = {}
        for ref, record in self.ctx.inspections.evidence.items():
            peers = [p for p in PEERS.get(record["tool"], ()) if p != self.role and (ref, p) not in self.seen]
            if peers:
                offers[ref] = peers
        return offers

    def _check(self, peer, record):
        """A peer gets a fresh registry. Charge both task and turn limits for extra reads."""
        ctx = self.ctx
        if peer == "knowledge" or not hasattr(ctx.job, "data") or not ctx.inspections.remaining:
            return None
        source = record["tool"]
        tool = {"eligibility": "phenotype"}.get(source, source)
        if source == "phenotype" and peer == "modeling":
            tool = "eligibility"
        if tool not in CAPABILITIES.inspections or not CAPABILITIES.inspections[tool].peer_check:
            return None
        if peer not in self.registries:
            branch = copy(ctx)
            branch.result = {}
            self.registries[peer] = Inspections(peer, branch, self.ask)
        registry = self.registries[peer]
        if tool not in registry.menu() or any(tool in layer.denied for layer in ctx.inspections.layers):
            return None
        ctx.inspections.remaining -= 1
        _, result = registry.invoke(tool, record["arguments"])
        if "evidence_id" not in result:
            return None
        evidence_id = result["evidence_id"]
        ctx.inspections.evidence[evidence_id] = registry.evidence[evidence_id]
        shared = record["metrics"].keys() & result["metrics"].keys()
        if any(record["metrics"][k] != result["metrics"][k] for k in shared):
            self.conflict = True
            self.conflicts.append(dict(tool=source, arguments=record["arguments"], peer=peer))
        return result

    def recheck(self, requests):
        """A disputed count cannot pass merely because the next model omits the check."""
        ctx = self.ctx
        checked = {}
        for request in requests:
            tool, peer = request["tool"], request["peer"]
            if peer not in PEERS.get(tool, ()) or not ctx.session.policy.negotiation:
                self.conflict = True
                break
            key = (tool, tuple(sorted(request["arguments"].items())))
            if key not in checked:
                _, checked[key] = ctx.inspections.invoke(tool, request["arguments"])
            record = checked[key]
            if "evidence_id" not in record or not self._check(peer, record):
                self.conflict = True
                break
            ctx.observations.setdefault("inspections", []).append(dict(tool=tool, result=record))
        if self.conflict:
            ctx.result["peer_conflict"] = True

    def request(self, action):
        started = perf_counter()
        ref, peer = action.evidence_id, action.peer
        allowed = peer in self.menu().get(ref, ())
        self.remaining -= 1
        if not allowed:
            return {"status": "denied"}
        self.seen.add((ref, peer))
        record = self.ctx.inspections.evidence[ref]
        check = self._check(peer, record)
        # The specialist receives aggregate counts and controlled vocabulary only.
        payload = dict(intent=action.intent, requester=self.role, tool=record["tool"],
                       metrics=record["metrics"], semantics=guidance(peer))
        if check:
            payload["additional"] = dict(tool=check["tool"], metrics=check["metrics"])
        answer = self.ask(self.ctx.session, peer + ".peer",
                          self.roles[peer] + '。独立复核汇总证据的口径、覆盖和可用性。'
                          '仅返回 {"position":"agree|object|insufficient|alternative",'
                          '"proposal":"continue|verify_scope|verify_units|verify_coverage|revise_plan"}。'
                          '缺原文不能确认文献结论，不得把样本数当头数。', payload)
        try:
            reply = PeerReply.model_validate(answer).model_dump()
        except ValidationError:
            reply = dict(position="unavailable", proposal="verify_scope")
        reply.update(peer=peer, requester=self.role, intent=action.intent, evidence_id=ref,
                     checked_id=check["evidence_id"] if check else None)
        self.replies.append(reply)
        self.ctx.session._trace.record("negotiation", started, task_id=self.ctx.task_id, peer=peer,
                                       position=reply["position"], checked=bool(check), conflict=self.conflict)
        return {**reply, "additional": check}

    def finalize(self, response):
        if not self.replies:
            return
        ctx = self.ctx
        contested = [r for r in self.replies if r["position"] in ("object", "alternative", "insufficient")]
        decision = "retain"
        if self.conflict:
            decision = "recompute"
        elif (response == "dispute" and any(r["position"] != "unavailable" for r in self.replies)) or (
                contested and not response):
            facts = {ref: dict(tool=r["tool"], metrics=r["metrics"])
                     for ref, r in ctx.inspections.evidence.items()}
            answer = self.ask(ctx.session, "supervisor.arbitrate",
                              '根据本任务证据裁决异议。只有必须调整依赖时才能 replan，'
                              '补查失败或非必要缺失仅提示。仅返回 {"decision":"retain|warn|replan"}。',
                              dict(replies=self.replies, facts=facts, semantics=guidance("supervisor")))
            try:
                decision = Arbitration.model_validate(answer).decision
            except ValidationError:
                decision = "warn"
        elif contested:
            decision = "warn"
        if decision == "replan" and (not ctx.session.policy.replan or not ctx.session.policy.replans):
            decision = "warn"
        ctx.result["model_negotiation"] = dict(replies=self.replies, response=response, decision=decision)
        if decision == "recompute":
            ctx.result["peer_conflict"] = True
            ctx.result["model_negotiation"]["rechecks"] = self.conflicts
        elif decision == "warn":
            ctx.result["peer_warning"] = True
        elif decision == "replan" and ctx.session.policy.replan:
            ctx.result["verdict"] = "replan"
