"""REST 接口的通用校验、错误边界和用户身份绑定。"""

import re
from collections.abc import Mapping
from functools import wraps
from django.conf import settings
from django.http import JsonResponse
from django.core.exceptions import RequestDataTooBig
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import extend_schema
from filelock import Timeout
from rest_framework import serializers
from rest_framework.response import Response
from rest_framework.views import APIView, exception_handler

from pig_agent.agent import UserAgent
from pig_agent.agent.runtime.queue import QueueFull, SchedulingUnavailable


def csrf_error(request, reason=""):
    """统一返回可由前端识别的 CSRF 错误，避免把请求头和服务端配置返回给浏览器。"""
    return JsonResponse({"detail": "请重新获取 CSRF 令牌并重试。"}, status=403)


def api_error(exc, context):
    """保留 DRF 的字段错误，对文件、数据库和第三方异常只公开可处理的描述。"""
    response = exception_handler(exc, context)
    if response is not None:
        return response
    if isinstance(exc, SchedulingUnavailable):
        return Response({"code": "SCHEDULING_UNAVAILABLE", "detail": str(exc)}, status=503)
    if isinstance(exc, QueueFull):
        return Response({"code": "USER_QUEUE_FULL", "detail": str(exc)}, status=429,
                        headers={"Retry-After": "1"})
    if isinstance(exc, RequestDataTooBig):
        return Response({"detail": "请求体超过限制"}, status=413)
    if isinstance(exc, Timeout):
        return Response({"detail": "本次操作仍在执行，请稍后再试"}, status=409)
    if isinstance(exc, FileNotFoundError):
        return Response({"detail": "文件或索引不存在"}, status=404)
    if isinstance(exc, ValueError):
        message = str(exc)
        # 个别底层解析错误会带绝对路径、SQL 或驱动文本，禁止直接暴露。
        if not message or len(message) > 300 or re.search(r'[/\\]|https?:|password|api.key', message, re.I):
            message = "输入未通过校验，请核对字段、数据来源及参数"
        status = 400
        if any(t in message for t in ("不存在或已过期", "找不到", "未找到", "上传编号无效")):
            status = 404
        elif any(t in message for t in ("版本", "修订", "已更新", "先确认", "尚未", "仍在进行")):
            status = 409
        return Response({"detail": message}, status=status)
    if isinstance(exc, (KeyError, TypeError, IndexError, OverflowError)):
        return Response({"detail": "输入结构不符合要求，请检查数据类型及必要字段"}, status=400)
    if isinstance(exc, (OSError, RuntimeError, ImportError)):
        return Response({"detail": "服务或计算资源暂不可用，请检查配置和运行状态"}, status=503)
    # 未预期的程序错误由 Django 的异常处理链记录，生产环境关闭 DEBUG。
    return None


class StrictSerializer(serializers.Serializer):
    """禁止静默忽略额外属性，特别是客户端企图提交的账号、权限、配置路径等字段。"""

    def to_internal_value(self, data):
        """根据接口契约拒绝陌生参数，并防止表单重复提交同名文件。"""
        if not isinstance(data, Mapping):
            raise serializers.ValidationError({"detail": "请提交 JSON 对象或有效的上传表单"})
        if set(data) - set(self.fields):
            raise serializers.ValidationError({"detail": "请求包含未声明的字段"})
        if hasattr(data, "getlist") and any(len(data.getlist(k)) != 1 for k in data):
            raise serializers.ValidationError({"detail": "请勿重复提交同一字段"})
        return super().to_internal_value(data)


class Empty(StrictSerializer):
    """仅允许空对象的控制命令，业务身份与资源编号均取自服务端和 URL。"""


def endpoint(body=None, *, status=200, response=OpenApiTypes.OBJECT):
    """为 DRF 方法声明输入输出和成功状态。文档与实际使用同一份请求校验器。"""
    def decorate(method):
        """绑定接口说明，并在进入业务逻辑前完成输入校验。"""
        @wraps(method)
        def validated(view, request, **kwargs):
            """有请求体时展开已校验参数，其他方法直接使用 URL 参数。"""
            if body is not None:
                form = body(data=request.data)
                form.is_valid(raise_exception=True)
                kwargs["data"] = form.validated_data
            result = method(view, request, **kwargs)
            return Response(result, status=status)

        return extend_schema(request=body, responses={status: response},
                             operation_id=method.__qualname__.replace(".", "_"),
                             description=method.__doc__)(validated)
    return decorate


class AccountView(APIView):
    """仅为通过 Django 会话认证的账号初始化业务服务。实例生存周期为一次请求。"""

    @property
    def agent(self):
        """只读内部 UUID，忽略外部身份头。每次请求最多初始化一次业务库。"""
        if not hasattr(self, "_agent"):
            self._agent = UserAgent(str(self.request.user.subject), workspace=settings.WORKSPACE,
                                    config_path=settings.AGENT_CONFIG)
        return self._agent

    def finalize_response(self, request, response, *args, **kwargs):
        """避免浏览器或反向代理复用不同账号的业务结果。"""
        response = super().finalize_response(request, response, *args, **kwargs)
        response["Cache-Control"] = "private, no-store"
        return response
