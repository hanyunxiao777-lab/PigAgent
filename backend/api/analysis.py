"""文件、字段、档案、知识库和对话 API。各阶段传递短编号，客户端不提交服务器文件路径。"""

from django.conf import settings
from pig_agent.agent.planning.modes import GOALS, MODES
from rest_framework import serializers
from rest_framework.parsers import MultiPartParser
from . import responses as out
from .common import AccountView, StrictSerializer, endpoint


def page(request):
    """统一分页并限制每次返回数量。历史消息以离最新消息的偏移量读取。"""
    query = Pagination(data=request.query_params)
    query.is_valid(raise_exception=True)
    return query.validated_data


class Pagination(StrictSerializer):
    """列表查询的分页参数。"""

    offset = serializers.IntegerField(min_value=0, default=0)
    limit = serializers.IntegerField(min_value=1, max_value=100, default=20)


class UploadBody(StrictSerializer):
    """一次接收一个文件。先检查声明大小，实际写入时重新计数。"""

    file = serializers.FileField(max_length=255)

    def validate_file(self, value):
        """过大的文件在进入业务目录前被拒绝。"""
        if value.size > settings.MAX_UPLOAD_BYTES:
            raise serializers.ValidationError("文件超过上传限制")
        return value


class Uploads(AccountView):
    """上传档案、字典、芯片或知识库文件。"""

    parser_classes = [MultiPartParser]
    throttle_scope = "upload"

    @endpoint(UploadBody, status=201, response=out.FileReference)
    def post(self, request, data):
        """以 multipart/form-data 提交 file，返回当前账号专属的文件编号。"""
        file = data["file"]
        key = self.agent.upload_stream(file.name, file.chunks(), max_bytes=settings.MAX_UPLOAD_BYTES)
        return {"file_id": key, "size": file.size}


class SampleConfirmation(StrictSerializer):
    """确认所见的合成材料及其预检版本，客户端不能传入文件路径或覆盖参数。"""

    preflight_id = serializers.RegexField("^[a-f0-9]{64}$")


class Sample(AccountView):
    """账号内的示例预检与导入。不会自动确认分析任务。"""

    throttle_scope = "upload"

    @endpoint()
    def get(self, request, sample_id):
        """读取合成表格、字段对应关系及质量摘要，不写入用户档案。"""
        return self.agent.sample(sample_id)

    @endpoint(SampleConfirmation, response=out.DatasetSummary)
    def post(self, request, sample_id, data):
        """按用户和内容去重，返回可关联对话的独立档案。"""
        return self.agent.sample(sample_id, **data)


class StartReview(StrictSerializer):
    """必须主动选择是否允许将表头发送至 LLM。"""

    file_id = serializers.CharField(max_length=40)
    registry_id = serializers.CharField(max_length=40, required=False)
    sheet = serializers.CharField(max_length=100, required=False)
    use_llm = serializers.BooleanField(required=True)


class Revision(StrictSerializer):
    """要求提交用户实际查看的版本号，避免浏览器旧页误确认新版。"""

    revision = serializers.IntegerField(min_value=1)


class FieldChanges(Revision):
    """按原始列名填写解释或人工指定标准字段，测定口径由用户提供。"""

    event_kind = serializers.ChoiceField(choices=["", "mating", "health", "status", "farrowing", "inspection"],
                                         required=False)
    answers = serializers.DictField(child=serializers.CharField(max_length=300), required=False)
    edits = serializers.DictField(child=serializers.CharField(max_length=100), required=False)
    definitions = serializers.DictField(child=serializers.DictField(), required=False)


class Reviews(AccountView):
    """开始逐表核对。"""

    throttle_scope = "model"

    @endpoint()
    def get(self, request):
        """查看本账号有效期内的核对记录，按编号恢复尚未完成的对应表。"""
        return {"items": self.agent.reviews(**page(request))}

    @endpoint(StartReview, status=201, response=out.FieldReview)
    def post(self, request, data):
        """返回完整字段对应表和问题。use_llm=false 时使用本地匹配。"""
        return self.agent.start_review(**data)


class Review(AccountView):
    """恢复或修改未确认的字段表。"""

    throttle_scope = "model"

    @endpoint(response=out.FieldReview)
    def get(self, request, review_id):
        """查看当前修订和允许确认的状态。"""
        return self.agent.get_review(review_id)

    @endpoint(FieldChanges, response=out.FieldReview)
    def patch(self, request, review_id, data):
        """提交 answers 会把指定解释回传模型。edits 和 definitions 为人工设置。"""
        return self.agent.answer_review(review_id, **data)


class ConfirmReview(AccountView):
    """确认当前版本的字段对应表。"""

    @endpoint(Revision, response=out.FieldReview)
    def post(self, request, review_id, data):
        """冻结字段，不触发建档或分析。"""
        return self.agent.confirm_fields(review_id, **data)


class ChipGroup(StrictSerializer):
    """一个芯片组的两个上传编号及可选装配版本和分组名。"""

    ped = serializers.CharField(max_length=40)
    map_file = serializers.CharField(max_length=40)
    assembly = serializers.CharField(max_length=128, required=False)
    dataset = serializers.RegexField(r"^[\w.-]{1,80}$", required=False)


class ImportDataset(StrictSerializer):
    """多张已确认的表格可与多组芯片合成同一批档案。"""

    reviews = serializers.ListField(child=serializers.RegexField("^[a-f0-9]{32}$"), required=False, max_length=100)
    mappings = serializers.DictField(child=serializers.CharField(max_length=40), required=False)
    replacements = serializers.DictField(child=serializers.RegexField("^[a-f0-9]{32}$"), required=False)
    idempotency_key = serializers.CharField(max_length=128, required=False)
    preflight_id = serializers.RegexField("^[a-f0-9]{64}$", required=False)
    genotypes = ChipGroup(many=True, required=False, max_length=50)


class PreflightBody(ImportDataset):
    """新建批次可不传基线。补件需要当前数据集及最新版本。"""

    dataset_id = serializers.RegexField(r"^DS_\d{6,}$", required=False)
    base_version = serializers.RegexField(r"^V\d{3,}$", required=False)


class VersionBody(ImportDataset):
    """补件绑定预检摘要和基线，防止两个浏览器窗口互相覆盖。"""

    base_version = serializers.RegexField(r"^V\d{3,}$")
    preflight_id = serializers.RegexField("^[a-f0-9]{64}$")


class PreflightResult(serializers.Serializer):
    """预检可用于展示的汇总、来源和受影响范围。"""

    preflight_id = serializers.CharField()
    base_version = serializers.CharField(allow_null=True)
    quality = serializers.DictField()
    issues = serializers.ListField()
    summary = serializers.DictField()
    source_ids = serializers.DictField()
    animal_delta = serializers.IntegerField()
    replaced = serializers.ListField()


class Preflight(AccountView):
    """只读解析合并后的材料，不创建新版本。"""

    @endpoint(PreflightBody, response=PreflightResult)
    def post(self, request, data):
        """返回摘要、质量、来源与替换范围。"""
        return self.agent.import_confirmed(preflight=True, **data)


class Versions(AccountView):
    """为当前账号已有的档案发布不可变版本。"""

    @endpoint(VersionBody, status=201, response=out.DatasetSummary)
    def post(self, request, dataset_id, data):
        """补交表格、对照表或芯片组，旧版本保持可读。"""
        return self.agent.import_confirmed(dataset_id=dataset_id, **data)


class Datasets(AccountView):
    """本账号的档案版本目录。"""

    @endpoint()
    def get(self, request):
        """列出已发布的版本和摘要。"""
        return {"items": self.agent.datasets()}

    @endpoint(ImportDataset, status=201, response=out.DatasetSummary)
    def post(self, request, data):
        """只接受用户已确认的核对编号，按同一字典导入档案。"""
        return self.agent.import_confirmed(**data)


class Dataset(AccountView):
    """按数据集号和可选版本回查归档摘要。"""

    @endpoint(response=out.DatasetSummary)
    def get(self, request, dataset_id):
        """回读快照并核对来源文件，version_id 缺省时选最新版本。"""
        return self.agent.inspect(dataset_id, request.query_params.get("version_id"))


class AutoAuthorization(StrictSerializer):
    """用户一次性授权的档案、版本、目标和预览标志，不能从模型补丁中读取。"""

    dataset_id = serializers.RegexField(r"^DS_\d{6,}$")
    version_id = serializers.RegexField(r"^V\d{3,}$")
    goal = serializers.ChoiceField(choices=GOALS)
    preview = serializers.BooleanField(required=True)


class Modes(AccountView):
    """为网站模式选择器提供稳定枚举和默认值。"""

    @endpoint()
    def get(self, request):
        """模式按每个会话或方案保存，不会影响其他标签页。"""
        from pig_agent.agent.workflow.registry import catalog

        return dict(default="recommended", **catalog(), modes=[
            dict(value="manual", label="手动模式", requires_confirmation=True),
            dict(value="recommended", label="智能推荐模式", requires_confirmation=True),
            dict(value="auto", label="自动分析模式", requires_authorization=True),
        ])


class ChatBody(StrictSerializer):
    """知识问答可以不带材料，分析对话应绑定已发布档案或已有方案。"""

    title = serializers.CharField(max_length=100, default="新对话")
    mode = serializers.ChoiceField(choices=MODES, required=False)
    settings = serializers.DictField(required=False)
    dataset_id = serializers.RegexField(r"^DS_\d{6,}$", required=False)
    version_id = serializers.RegexField(r"^V\d{3,}$", required=False)
    plan_id = serializers.RegexField("^[a-f0-9]{32}$", required=False)


class NewMessage(StrictSerializer):
    """同一会话的新消息从 revision=0 开始，后续使用上次返回的最新版本。"""

    revision = serializers.IntegerField(min_value=0)
    text = serializers.CharField(max_length=8000)
    authorization = AutoAuthorization(required=False)


class Chats(AccountView):
    """跨刷新和重新登录恢复用户的对话。"""

    @endpoint()
    def get(self, request):
        """按最近使用时间分页。"""
        return {"items": self.agent.chats.list(**page(request))}

    @endpoint(ChatBody, status=201, response=out.ConversationInfo)
    def post(self, request, data):
        """创建对话，暂不产生模型请求。"""
        return self.agent.chats.create(**data)


class Progress(AccountView):
    @endpoint(response=out.Progress)
    def get(self, request, chat_id):
        return self.agent.chats.progress(chat_id)


class Messages(AccountView):
    """对话逐轮存储。只返回经过控制器筛选的结构化回复。"""

    throttle_scope = "model"

    @endpoint(response=out.History)
    def get(self, request, chat_id):
        """读取已保存的用户消息、工具动作、结果卡和当前会话修订。"""
        return self.agent.chats.history(chat_id, **page(request))

    @endpoint(NewMessage, response=out.Sent)
    def post(self, request, chat_id, data):
        """执行一轮 ReAct 或用户显式控制命令。相同会话并发写入时返回冲突。"""
        return self.agent.chats.send(chat_id, **data)


class BuildBody(StrictSerializer):
    """建库可选择公开文档和当前账号上传的文档，默认不向模型提供检索片段。"""

    file_ids = serializers.ListField(child=serializers.CharField(max_length=40), default=list, max_length=100)
    knowledge_ids = serializers.ListField(child=serializers.SlugField(max_length=40), default=list, max_length=3)
    allow_llm = serializers.BooleanField(default=False)


class SearchBody(StrictSerializer):
    """查询文本放在请求体中，避免进入 URL 日志。"""

    query = serializers.CharField(max_length=2000)


class BuildKnowledge(AccountView):
    """按当前账号提交的文档列表全量重建索引。"""

    throttle_scope = "model"

    @endpoint(BuildBody)
    def post(self, request, data):
        """已配置的本地嵌入模型需提前准备。只返回建库统计和授权状态。"""
        report = self.agent.build_knowledge(**data)
        return {k: report[k] for k in ("version", "parents", "children", "allow_llm")}


class Search(AccountView):
    """使用本账号的当前知识版本。"""

    throttle_scope = "model"

    @endpoint(SearchBody)
    def post(self, request, data):
        """返回混合检索命中，无需 LLM 请求。"""
        return self.agent.search(**data)
