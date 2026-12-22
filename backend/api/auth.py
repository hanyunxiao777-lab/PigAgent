"""同源网站账号流程。匿名注册和登录也必须通过 CSRF 校验。"""

from django.conf import settings
from django.contrib.auth import authenticate, login, logout, update_session_auth_hash
from django.contrib.auth.password_validation import validate_password
from django.contrib.auth.validators import UnicodeUsernameValidator
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import IntegrityError, transaction
from django.middleware.csrf import get_token
from django.utils.decorators import method_decorator
from django.views.decorators.csrf import csrf_protect
from rest_framework import serializers
from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import AllowAny

from . import responses as out
from .common import AccountView, Empty, StrictSerializer, endpoint
from .models import Account


class Credentials(StrictSerializer):
    """登录只接收用户名和原始密码，保留密码两端的空格。"""

    username = serializers.CharField(max_length=150, validators=[UnicodeUsernameValidator()])
    password = serializers.CharField(max_length=256, trim_whitespace=False, write_only=True)


class Signup(Credentials):
    """普通注册只开放资料字段。管理员和权限组必须在受控后台维护。"""

    display_name = serializers.CharField(max_length=64, required=False, allow_blank=True)
    email = serializers.EmailField(required=False, allow_blank=True, max_length=254)


class Profile(StrictSerializer):
    """只允许用户修改显示名和联系邮箱。邮箱未验证，不作为身份恢复凭据。"""

    display_name = serializers.CharField(max_length=64, required=False, allow_blank=True)
    email = serializers.EmailField(max_length=254, required=False, allow_blank=True)


class ChangePassword(StrictSerializer):
    """更改密码前必须验证当前密码。"""

    old_password = serializers.CharField(max_length=256, trim_whitespace=False, write_only=True)
    new_password = serializers.CharField(max_length=256, trim_whitespace=False, write_only=True)


def profile(user):
    """过滤密码摘要、内部主体标识和权限表，只返回本人可查看的基本资料。"""
    return {"username": user.username, "email": user.email,
            "display_name": user.display_name, "is_staff": user.is_staff, "is_superuser": user.is_superuser}


def check_strength(password, user):
    """注册与改密共用 Django 密码强度策略，失败时按字段返回可读提示。"""
    try:
        validate_password(password, user=user)
    except DjangoValidationError as exc:
        raise serializers.ValidationError({"password": exc.messages}) from None


class Csrf(AccountView):
    """在登录之前建立 CSRF Cookie，供同源页面提交后续写请求。"""

    permission_classes = [AllowAny]

    @endpoint(response=out.CsrfToken)
    def get(self, request):
        """返回可放入 X-CSRFToken 请求头的令牌。"""
        return {"csrf_token": get_token(request), "signup_allowed": settings.ALLOW_SIGNUP}


@method_decorator(csrf_protect, name="dispatch")
class Register(AccountView):
    """按部署开关开放自助注册。匿名接口显式执行 CSRF 中间件。"""

    permission_classes = [AllowAny]
    throttle_scope = "auth"

    @endpoint(Signup, status=201, response=out.Identity)
    def post(self, request, data):
        """注册普通账号，成功后仍需登录。并发注册同名账号时由数据库唯一约束裁决。"""
        if not settings.ALLOW_SIGNUP:
            raise PermissionDenied("当前由管理员创建账号")
        password = data.pop("password")
        data["username"] = Account.normalize_username(data["username"])
        user = Account(**data)
        check_strength(password, user)
        try:
            with transaction.atomic():
                user = Account.objects.create_user(password=password, **data)
        except IntegrityError:
            raise serializers.ValidationError({"username": ["用户名不可用"]}) from None
        return profile(user)


@method_decorator(csrf_protect, name="dispatch")
class Login(AccountView):
    """使用 Django 认证后端验证密码和账号启用状态，避免向未登录者区分失败原因。"""

    permission_classes = [AllowAny]
    throttle_scope = "auth"

    @endpoint(Credentials, response=out.SignedIn)
    def post(self, request, data):
        """登录成功返回资料和轮换后的 CSRF 令牌，浏览器同时保存会话 Cookie。"""
        user = authenticate(request, **data)
        if user is None:
            raise PermissionDenied("账号或密码错误，或账号已停用")
        login(request, user)
        return {"user": profile(user), "csrf_token": get_token(request)}


class Logout(AccountView):
    """销毁当前会话，已确认的分析任务继续运行。"""

    @endpoint(Empty)
    def post(self, request, data):
        """登出并清除会话 Cookie。"""
        logout(request)
        return {"logged_out": True}


class Me(AccountView):
    """当前账号资料，不接受外部用户编号。"""

    @endpoint(response=out.Identity)
    def get(self, request):
        """返回当前账号资料。"""
        return profile(request.user)

    @endpoint(Profile, response=out.Identity)
    def patch(self, request, data):
        """只更新本次提交的资料字段。"""
        for key, value in data.items():
            setattr(request.user, key, value)
        if data:
            request.user.save(update_fields=list(data))
        return profile(request.user)


class Password(AccountView):
    """修改密码并更新当前会话的认证摘要。"""

    throttle_scope = "auth"

    @endpoint(ChangePassword)
    def post(self, request, data):
        """除当前会话外，使用旧密码建立的会话在后续请求时失效。"""
        user = request.user
        if not user.check_password(data["old_password"]):
            raise serializers.ValidationError({"old_password": "当前密码错误"})
        check_strength(data["new_password"], user)
        user.set_password(data["new_password"])
        user.save(update_fields=["password"])
        update_session_auth_hash(request, user)
        return {"changed": True, "csrf_token": get_token(request)}
