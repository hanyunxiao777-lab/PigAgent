"""管理员可在 Django 后台创建、停用账号、调整权限和重置密码。"""

from django.contrib import admin
from django.contrib.auth.admin import UserAdmin
from .models import Account


@admin.register(Account)
class AccountAdmin(UserAdmin):
    """仅后台管理员管理账号权限。业务身份只读，避免误改导致档案归属变化。"""

    fieldsets = UserAdmin.fieldsets + (("业务信息", {"fields": ("subject", "display_name")}),)
    readonly_fields = ("subject",)
    list_display = ("username", "display_name", "is_active", "is_staff", "last_login")
    search_fields = ("username", "display_name", "email")


admin.site.site_header = "PigAgent 用户管理"
admin.site.site_title = "PigAgent"
