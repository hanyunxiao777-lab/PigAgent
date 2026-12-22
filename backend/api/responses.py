"""面向网站和 OpenAPI 的稳定返回字段。不同分析工具的具体统计数据仍采用可扩展对象。"""

from rest_framework import serializers as s


class Identity(s.Serializer):
    """对外可见的本人资料，不含内部主体标识。"""

    username = s.CharField()
    display_name = s.CharField(allow_blank=True)
    email = s.CharField(allow_blank=True)
    is_staff = s.BooleanField()
    is_superuser = s.BooleanField()


class SignedIn(s.Serializer):
    """登录响应。前端应更新内存中的 CSRF 令牌。"""

    user = Identity()
    csrf_token = s.CharField()


class CsrfToken(s.Serializer):
    """网站初始化时取得的 CSRF 令牌和注册开关。"""

    csrf_token = s.CharField()
    signup_allowed = s.BooleanField()


class FileReference(s.Serializer):
    """账号范围内的上传编号和字节数。"""

    file_id = s.CharField()
    size = s.IntegerField()


class Column(s.Serializer):
    """字段表中的一个源列、模型建议、最终映射和未解决问题。"""

    column = s.CharField()
    target = s.CharField(allow_null=True)
    label = s.CharField()
    source = s.CharField()
    unit = s.CharField()
    protocol = s.CharField()
    model_target = s.CharField(allow_null=True)
    question = s.CharField()


class FieldReview(s.Serializer):
    """需要前端完整展示的字段确认卡。"""

    checkpoint = s.CharField()

    review_id = s.CharField()
    status = s.ChoiceField(choices=["NEEDS_CLARIFICATION", "AWAITING_FIELD_CONFIRMATION", "CONFIRMED"])
    revision = s.IntegerField()
    rows = Column(many=True)
    issues = s.ListField(child=s.CharField())
    questions = s.DictField(child=s.CharField())
    can_confirm = s.BooleanField()
    event_kind = s.CharField(allow_null=True, required=False)


class DatasetSummary(s.Serializer):
    """档案摘要，按性状和来源保留扩展统计字段。"""

    dataset_id = s.CharField()
    version_id = s.CharField()
    snapshot_id = s.CharField(required=False)
    summary = s.DictField()
    issues = s.ListField(child=s.CharField())
    incomplete = s.ListField(required=False)
    quality = s.DictField(required=False)
    sources = s.ListField(required=False)
    parent_version = s.CharField(required=False, allow_null=True)
    sample = s.DictField(required=False, allow_null=True)


class Reply(s.Serializer):
    """结构化回复的公共部分。界面从 facts 读取事实，message 仅用于文本展示。"""

    schema_version = s.IntegerField()
    kind = s.CharField()
    status = s.CharField(allow_null=True)
    plan_id = s.CharField(allow_null=True)
    run_id = s.CharField(allow_null=True)
    dataset_id = s.CharField(required=False)
    version_id = s.CharField(required=False)
    version = s.IntegerField(required=False)
    settings = s.DictField(required=False)
    next_actions = s.ListField(child=s.CharField())
    facts = s.DictField()
    message = s.DictField(allow_null=True)
    message_source = s.CharField(allow_null=True)
    actions = s.ListField(child=s.DictField())
    retrieval = s.JSONField(allow_null=True)
    citations = s.ListField(child=s.DictField())


class ConversationInfo(s.Serializer):
    """持久化会话元信息，updated 是毫秒级时间戳。"""

    id = s.CharField()
    title = s.CharField()
    mode = s.CharField(required=False)
    settings = s.DictField(required=False)
    revision = s.IntegerField()
    updated = s.IntegerField()
    dataset_id = s.CharField(allow_null=True)
    version_id = s.CharField(allow_null=True)
    plan_id = s.CharField(allow_null=True)


class Turn(s.Serializer):
    """一轮对话，包含输入文本和浏览器可展示的结果卡。"""

    seq = s.IntegerField()
    text = s.CharField()
    reply = Reply()


class Progress(s.Serializer):
    phase = s.CharField()
    active = s.ListField(child=s.CharField())
    done = s.ListField(child=s.CharField())
    revision = s.IntegerField()
    replans = s.IntegerField()


class History(s.Serializer):
    """分页消息和当前最新修订。"""

    chat = ConversationInfo()
    turns = Turn(many=True)


class Sent(s.Serializer):
    """提交消息后的会话修订与新增轮次。"""

    chat = ConversationInfo()
    turn = Turn()
