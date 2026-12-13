"""在会话认证前处理账号存储关闭或数据库暂时失联，禁止使用其他存储接管。"""

from django.conf import settings
from django.db import InterfaceError, OperationalError
from django.http import JsonResponse
from django.utils.deprecation import MiddlewareMixin


class PersistenceGate(MiddlewareMixin):
    """网站依赖 MySQL 的账号与会话。通过统一错误码让前端识别服务未启用。"""

    def process_request(self, request):
        """账号库关闭时在认证、上传和任何业务写入前结束请求。"""
        if not settings.PERSISTENCE_ENABLED:
            return JsonResponse({"code": "MYSQL_DISABLED", "detail": "MySQL 未开启，网站账号和业务服务已关闭。"},
                                status=503)

    def process_exception(self, request, exception):
        """运行中数据库连接中断时隐藏驱动细节，保留既有数据供服务恢复后使用。"""
        if isinstance(exception, (InterfaceError, OperationalError)):
            return JsonResponse({"code": "MYSQL_UNAVAILABLE", "detail": "MySQL 暂不可用。"}, status=503)
