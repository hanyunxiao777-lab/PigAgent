"""网站配置。账号库只保存身份、会话和后台管理数据，分析材料留在对应用户的业务库。"""

import os
import secrets
from pathlib import Path

from django.core.exceptions import ImproperlyConfigured
from filelock import FileLock

from pig_agent.config import load_config
from pig_agent.paths import DEFAULT_CONFIG, DEFAULT_WORKSPACE, directory
from pig_agent.clients.database import connection_options

BASE_DIR = Path(__file__).resolve().parent.parent
AGENT_CONFIG = Path(os.getenv("PIGAGENT_CONFIG") or DEFAULT_CONFIG).expanduser().resolve()
WORKSPACE = DEFAULT_WORKSPACE
PLATFORM = directory(WORKSPACE / "system")
PRODUCTION = os.getenv("PIGAGENT_ENV", "development") == "production"
DEBUG = not PRODUCTION and os.getenv("PIGAGENT_DEBUG") == "1"
ALLOW_SIGNUP = os.getenv("PIGAGENT_SIGNUP", "0" if PRODUCTION else "1") == "1"
ALLOWED_HOSTS = [host.strip() for host in os.getenv(
    "PIGAGENT_HOSTS", "localhost,127.0.0.1,[::1]"
).split(",") if host.strip()]


def signing_key():
    """生产环境使用部署密钥。开发时首次生成随机文件，多进程启动和重启共享同一把密钥。"""
    value = os.getenv("PIGAGENT_SECRET_KEY", "")
    if value:
        if len(value) < 50:
            raise ImproperlyConfigured("PIGAGENT_SECRET_KEY 需要至少 50 个字符")
        return value
    if PRODUCTION:
        raise ImproperlyConfigured("部署前请设置 PIGAGENT_SECRET_KEY")
    path = PLATFORM / "development.key"
    with FileLock(str(PLATFORM / "key.lock"), timeout=10):
        if not path.exists():
            with open(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w") as stream:
                stream.write(secrets.token_urlsafe(64))
        return path.read_text().strip()


def identity_database():
    """沿用数据库开关。账号库使用配置中的基础库，各用户的分析库沿用独立派生库名。"""
    options = connection_options(load_config(AGENT_CONFIG), "mysql")
    if not options:
        # 关闭账户持久化时保留 Django 检查命令，网站接口由中间件统一返回 503。
        return {"ENGINE": "django.db.backends.dummy"}
    import pymysql

    # Django 的 MySQL 后端使用 DB-API，复用项目已有的 PyMySQL 驱动。
    pymysql.install_as_MySQLdb()
    return {"ENGINE": "django.db.backends.mysql", "NAME": options["database"],
            "HOST": options["host"], "PORT": options["port"], "USER": options["username"],
            "PASSWORD": options["password"], "OPTIONS": {"charset": "utf8mb4", "connect_timeout": 5}}


SECRET_KEY = signing_key()
DATABASES = {"default": identity_database()}
PERSISTENCE_ENABLED = DATABASES["default"]["ENGINE"] == "django.db.backends.mysql"
AUTH_USER_MODEL = "api.Account"
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
ROOT_URLCONF = "backend.urls"
WSGI_APPLICATION = "backend.wsgi.application"
ASGI_APPLICATION = "backend.asgi.application"
USE_TZ = True
TIME_ZONE = "Asia/Shanghai"
LANGUAGE_CODE = "zh-hans"
STATIC_URL = "/static/"
STATIC_ROOT = PLATFORM / "static"
INSTALLED_APPS = [
    "django.contrib.admin", "django.contrib.auth", "django.contrib.contenttypes",
    "django.contrib.sessions", "django.contrib.messages", "django.contrib.staticfiles",
    "rest_framework", "drf_spectacular", "backend.api",
]
MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "backend.persistence.PersistenceGate",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]
TEMPLATES = [{
    "BACKEND": "django.template.backends.django.DjangoTemplates", "APP_DIRS": True,
    "OPTIONS": {"context_processors": [
        "django.template.context_processors.request", "django.contrib.auth.context_processors.auth",
        "django.contrib.messages.context_processors.messages",
    ]},
}]
AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation." + name}
    for name in ("UserAttributeSimilarityValidator", "MinimumLengthValidator",
                 "CommonPasswordValidator", "NumericPasswordValidator")
]
SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = "Lax"
SESSION_COOKIE_AGE = 12 * 3600
SESSION_COOKIE_SECURE = CSRF_COOKIE_SECURE = PRODUCTION
CSRF_FAILURE_VIEW = "backend.api.common.csrf_error"
SECURE_CONTENT_TYPE_NOSNIFF = True
# 仅在可信反向代理已覆盖该请求头的环境开启，开发直连不信任转发头。
if os.getenv("PIGAGENT_TRUST_PROXY") == "1":
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
SECURE_SSL_REDIRECT = PRODUCTION
SECURE_HSTS_SECONDS = 31536000 if PRODUCTION else 0
MAX_UPLOAD_BYTES = int(os.getenv("PIGAGENT_UPLOAD_MB", "128")) * 1024 * 1024
FILE_UPLOAD_MAX_MEMORY_SIZE = 2 * 1024 * 1024
DATA_UPLOAD_MAX_MEMORY_SIZE = 4 * 1024 * 1024
DATA_UPLOAD_MAX_NUMBER_FILES = 1
REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": ["rest_framework.authentication.SessionAuthentication"],
    "DEFAULT_PERMISSION_CLASSES": ["rest_framework.permissions.IsAuthenticated"],
    "DEFAULT_RENDERER_CLASSES": ["rest_framework.renderers.JSONRenderer"],
    "DEFAULT_PARSER_CLASSES": ["rest_framework.parsers.JSONParser"],
    "DEFAULT_SCHEMA_CLASS": "drf_spectacular.openapi.AutoSchema",
    "DEFAULT_THROTTLE_CLASSES": ["rest_framework.throttling.ScopedRateThrottle"],
    # 内置限流按真实连接地址或已登录账号计数。公网请求入口另行做跨进程限流。
    "NUM_PROXIES": 0,
    "DEFAULT_THROTTLE_RATES": {"auth": "30/min", "model": "30/min", "upload": "40/min", "run": "30/min"},
    "EXCEPTION_HANDLER": "backend.api.common.api_error",
}
SPECTACULAR_SETTINGS = {
    "TITLE": "PigAgent API", "VERSION": "1.0.0", "COMPONENT_SPLIT_REQUEST": True,
    "DESCRIPTION": "同源会话认证。先 GET auth/csrf/，写请求使用 X-CSRFToken。登录后更新令牌。",
}
