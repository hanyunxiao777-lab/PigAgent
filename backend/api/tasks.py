"""方案、任务和进度订阅。计算通过原调度器执行，HTTP 请求不等待分析完成。"""

import asyncio
import json
import time

from asgiref.sync import sync_to_async
from django.core.handlers.asgi import ASGIRequest
from django.http import StreamingHttpResponse
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import extend_schema
from rest_framework import serializers
from rest_framework.renderers import JSONRenderer

from pig_agent.agent.state import TERMINAL
from .analysis import AutoAuthorization, MODES, page
from . import responses as out
from .common import AccountView, Empty, StrictSerializer, endpoint


class PolicyChange(StrictSerializer):
    expected_version = serializers.IntegerField(min_value=0)
    action = serializers.ChoiceField(choices=["publish", "disable", "restore"])
    reason = serializers.CharField(max_length=500)
    scope = serializers.DictField(required=False)
    review = serializers.DictField(required=False)
    source = serializers.IntegerField(min_value=1, required=False)


class Policies(AccountView):
    @endpoint()
    def get(self, request):
        """当前账号的最新策略和可用规则定义。"""
        from pig_agent.domains.breeding.decision_rules import ENGINE
        return dict(items=self.agent.policies.list(), rules=[vars(r) for r in ENGINE.definitions.values()])


class Policy(AccountView):
    @endpoint()
    def get(self, request, policy_id):
        """按时间倒序查看策略修订与变更依据。"""
        return dict(items=self.agent.policies.list(policy_id))

    @endpoint(PolicyChange, status=201)
    def post(self, request, data, policy_id):
        """发布、停用或恢复指定版本，始终追加历史。"""
        return self.agent.policies.update(policy_id, **data)


class DraftBody(StrictSerializer):
    """仅按档案号绑定输入。settings 由现有分析工具白名单和参数签名继续校验。"""

    dataset_id = serializers.RegexField(r"^DS_\d{6,}$")
    version_id = serializers.RegexField(r"^V\d{3,}$", required=False)
    settings = serializers.DictField(default=dict)
    mode = serializers.ChoiceField(choices=MODES, required=False)
    authorization = AutoAuthorization(required=False)


class CheckBody(StrictSerializer):
    """仅限本账号明确选定的档案版本，不接收预授权。"""

    dataset_id = serializers.RegexField(r"^DS_\d{6,}$")
    version_id = serializers.RegexField(r"^V\d{3,}$")
    settings = serializers.DictField(default=dict)
    mode = serializers.ChoiceField(choices=MODES)


class CheckPlan(AccountView):
    """在保存草案前查看组合工作流、缺件及模型初筛结果。"""

    @endpoint(CheckBody)
    def post(self, request, data):
        """试编译与正式建单使用同一规划器，最终提交仍重新校验。"""
        return self.agent.check_plan(**data)


class Evidence(AccountView):
    @endpoint()
    def get(self, request, run_id):
        return self.agent.evidence(run_id)


class Remember(AccountView):
    throttle_scope = "run"

    @endpoint(Empty, status=201)
    def post(self, request, run_id, data):
        return self.agent.remember(run_id)


class TrialBody(StrictSerializer):
    evidence_id = serializers.RegexField(r"^[a-f0-9]{64}$")
    objective = serializers.ChoiceField(choices=["correlation","mae","rmse"])


class Trials(AccountView):
    throttle_scope = "run"

    @endpoint(TrialBody, status=201, response=out.Reply)
    def post(self, request, run_id, data):
        return self.agent.trial_plan(run_id, **data)


class StrategyBody(StrictSerializer):
    evidence_id = serializers.RegexField(r"^[a-f0-9]{64}$")
    strategy_id = serializers.RegexField(r"^[a-f0-9]{64}$")


class Strategy(AccountView):
    throttle_scope = "run"

    @endpoint(StrategyBody, status=201, response=out.Reply)
    def post(self, request, run_id, data):
        return self.agent.strategy(run_id, **data)


class Amendment(StrictSerializer):
    """只允许对已有任务应用参数补丁，输入文件由后端固定。"""

    patch = serializers.DictField()


class Plans(AccountView):
    """预检和任务拆分。授权模式可以直接启动受限范围的计算。"""

    throttle_scope = "run"

    @endpoint()
    def get(self, request):
        """分页查看本账号所有方案的最新修订。"""
        return {"items": self.agent.plans(**page(request))}

    @endpoint(DraftBody, status=201, response=out.Reply)
    def post(self, request, data):
        """生成待确认计划，并一同返回归档版本与实际分析参数。"""
        return self.agent.plan(self.agent.draft(**data)["plan_id"])


class Plan(AccountView):
    """查看及修改尚未启动的方案。"""

    @endpoint(response=out.Reply)
    def get(self, request, plan_id):
        """查看具体方案版本，不自动切换到新修订。"""
        return self.agent.plan(plan_id)

    @endpoint(Amendment, status=201, response=out.Reply)
    def patch(self, request, plan_id, data):
        """修订后生成新的方案号，过时的方案无法启动。"""
        return self.agent.amend(data["patch"], plan_id=plan_id)


class ConfirmPlan(AccountView):
    """显式确认启动。首次自动分析也可由用户提交有范围限制的预授权。"""

    throttle_scope = "run"

    @endpoint(Empty, status=202, response=out.Reply)
    def post(self, request, plan_id, data):
        """确认后立即返回运行号。重复确认同一方案返回原运行。"""
        return self.agent.confirm_plan(plan_id)


class Runs(AccountView):
    """访问当前用户的历史运行。"""

    @endpoint()
    def get(self, request):
        """按运行号降序分页。"""
        return {"items": self.agent.runs(**page(request))}


class ReviewExecution(AccountView):
    throttle_scope = "model"

    @endpoint(Empty)
    def post(self, request, run_id, data):
        return self.agent.review_execution(run_id)


class Run(AccountView):
    """任务进度和已交付的节点。"""

    @endpoint(response=out.Reply)
    def get(self, request, run_id):
        """返回当前版本、进度、各步的状态、摘要及计量单位。"""
        return self.agent.status(run_id)


class BranchBody(StrictSerializer):
    """固定目标步骤和用户看到的运行版本，拒绝迟到的暂停、恢复或延后请求。"""

    step = serializers.RegexField(r"^[A-Za-z0-9_-]{1,80}$")
    action = serializers.ChoiceField(choices=("pause", "continue", "defer"))
    version = serializers.IntegerField(min_value=1)


class Branch(AccountView):
    """仅操作当前账号未被领取的分支，无权修改已确认参数或强制发布结果。"""

    @endpoint(BranchBody, response=out.Reply)
    def post(self, request, run_id, data):
        """保留无关分支的正常派发，暂停不会占用计算名额。"""
        return self.agent.branch(run_id, **data)


class Cancel(AccountView):
    """显式停止运行，保留已经发布的结果。"""

    @endpoint(Empty, status=202, response=out.Reply)
    def post(self, request, run_id, data):
        """停止请求可重复提交，最终状态以任务查询结果为准。"""
        return self.agent.status(run_id, cancel=True)


class ResumeBody(Amendment):
    """续跑可以只改规则，也可以选用同一档案下已发布的补件版本。"""

    patch = serializers.DictField(default=dict)
    version_id = serializers.RegexField(r"^V\d{3,}$", required=False)


class Resume(AccountView):
    """从已结束的运行生成新的待确认方案。"""

    @endpoint(ResumeBody, status=201, response=out.Reply)
    def post(self, request, run_id, data):
        """补交规则并展示可以复用的节点，仍需确认新的方案号。"""
        return self.agent.amend(run_id=run_id, **data)


def public_report(value):
    """递归移除内部文件定位信息，保留属于本账号的分析数据、指标和产物校验摘要。"""
    internal = {"path", "source_dir", "output_dir", "attempt_dir", "raw_dir", "artifact_path"}
    if isinstance(value, dict):
        return {k: public_report(v) for k, v in value.items() if k not in internal}
    if isinstance(value, list):
        return [public_report(item) for item in value]
    return value


class Result(AccountView):
    """只按已发布节点读取信息，不接受下载路径。"""

    @endpoint()
    def get(self, request, run_id, step):
        """校验报告与附件摘要后返回节点结果。"""
        return public_report(self.agent.result(run_id, step))


def event(card):
    """以持久化的任务版本为事件 ID，重连时前端可用当前快照恢复进度。"""
    data = json.dumps(card, ensure_ascii=False, allow_nan=False)
    return f"id: {card['version']}\nevent: progress\ndata: {data}\n\n"


def poll(agent, run_id, first):
    """WSGI 下按版本变化输出事件，定期发送心跳，终态或连接超时后结束。"""
    card = first
    last = None
    for tick in range(120):
        if card["version"] != last:
            yield event(card)
            last = card["version"]
        elif tick % 20 == 0:
            yield ": heartbeat\n\n"
        if card["status"] in TERMINAL:
            break
        time.sleep(0.5)
        card = agent.status(run_id)


async def poll_async(agent, run_id, first):
    """ASGI 使用异步迭代器，阻塞式状态读取放在线程中，等待时让出事件循环。"""
    card = first
    last = None
    for tick in range(120):
        if card["version"] != last:
            yield event(card)
            last = card["version"]
        elif tick % 20 == 0:
            yield ": heartbeat\n\n"
        if card["status"] in TERMINAL:
            break
        await asyncio.sleep(0.5)
        card = await sync_to_async(agent.status, thread_sensitive=False)(run_id)


class Timeline(AccountView):
    @endpoint()
    def get(self, request, run_id):
        value = request.query_params.get("after", "0")
        if not value.isascii() or not value.isdecimal() or len(value) > 18:
            raise ValueError("无效的事件游标")
        items = self.agent.timeline(run_id, int(value))
        return {"items": items, "next_after": items[-1]["sequence"] if items else int(value)}


class EventRenderer(JSONRenderer):
    """让 DRF 正确协商浏览器 EventSource 的 Accept 头。成功事件流由 Django 直接发送。"""

    media_type = "text/event-stream"
    format = "sse"


class Events(AccountView):
    """通过同源 EventSource 订阅进度，断开订阅不撤销计算。"""

    renderer_classes = [JSONRenderer, EventRenderer]

    @extend_schema(responses={(200, "text/event-stream"): OpenApiTypes.STR})
    def get(self, request, run_id):
        """连接最长约一分钟。客户端接到终态后关闭，其他断开由 EventSource 自动重连。"""
        first = self.agent.status(run_id)
        generator = poll_async if isinstance(request._request, ASGIRequest) else poll
        response = StreamingHttpResponse(generator(self.agent, run_id, first), content_type="text/event-stream")
        response["X-Accel-Buffering"] = "no"
        return response
