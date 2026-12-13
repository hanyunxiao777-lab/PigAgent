"""Django 管理入口。请在项目根目录执行迁移、启动服务和管理员维护命令。"""

import os
import sys


def main():
    """使用项目配置启动 Django，保留部署方显式指定的设置模块。"""
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "backend.settings")
    from django.core.management import execute_from_command_line

    execute_from_command_line(sys.argv)


if __name__ == "__main__":
    main()
