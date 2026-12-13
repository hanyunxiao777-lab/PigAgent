"""从 Django 进程配置启动唯一的 Redis 派发服务。"""

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from filelock import Timeout

from pig_agent.agent.runtime.dispatcher import Dispatcher


class Command(BaseCommand):
    """要求与网站共享工作区和配置，启动失败直接报告错误，不启动备用调度器。"""

    help = "启动 PigAgent 常驻 Redis 任务调度器，需要 MySQL 和 Redis"

    def handle(self, *args, **options):
        """启动前检查存储开关，明确区分重复启动、配置错误与正常退出。"""
        if not settings.PERSISTENCE_ENABLED:
            raise CommandError("MySQL 未开启，无法启用任务调度。")
        try:
            Dispatcher(settings.WORKSPACE, settings.AGENT_CONFIG).run()
        except Timeout as exc:
            raise CommandError("此工作区已有调度器运行。") from exc
        except (ValueError, RuntimeError) as exc:
            raise CommandError(str(exc)) from exc
        except KeyboardInterrupt:
            self.stdout.write("调度器已停止")
