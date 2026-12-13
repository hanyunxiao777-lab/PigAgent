"""网站账号与授权。用户的业务库使用不随账号名称改变的主体标识。"""

import uuid
from django.contrib.auth.models import AbstractUser
from django.db import models


class Account(AbstractUser):
    """复用 Django 密码、组和权限机制。随机 UUID 防止账号删除后重名注册继承旧档案。"""

    subject = models.UUIDField("业务身份", default=uuid.uuid4, editable=False, unique=True)
    display_name = models.CharField("显示名称", max_length=64, blank=True)
