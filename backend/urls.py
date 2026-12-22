"""版本化的同源接口与 Django 用户管理后台。所有请求均经过具体视图的权限检查。"""

from django.contrib import admin
from django.urls import include, path
from drf_spectacular.views import SpectacularAPIView
from rest_framework.permissions import IsAuthenticated

from .api import analysis, auth, tasks, platform

api = [
    path("policies/", tasks.Policies.as_view()),
    path("policies/<slug:policy_id>/", tasks.Policy.as_view()),
    path("protocol/credentials/", platform.Credential.as_view()),
    path("mcp/", platform.MCPView.as_view()),
    path("a2a/", platform.A2AView.as_view()),
    path("observability/", platform.Observability.as_view()),
    path("auth/csrf/", auth.Csrf.as_view()),
    path("auth/register/", auth.Register.as_view()),
    path("auth/login/", auth.Login.as_view()),
    path("auth/logout/", auth.Logout.as_view()),
    path("auth/me/", auth.Me.as_view()),
    path("auth/password/", auth.Password.as_view()),
    path("uploads/", analysis.Uploads.as_view()),
    path("samples/<slug:sample_id>/", analysis.Sample.as_view()),
    path("reviews/", analysis.Reviews.as_view()),
    path("reviews/<str:review_id>/", analysis.Review.as_view()),
    path("reviews/<str:review_id>/confirm/", analysis.ConfirmReview.as_view()),
    path("datasets/", analysis.Datasets.as_view()),
    path("datasets/preflight/", analysis.Preflight.as_view()),
    path("datasets/<str:dataset_id>/versions/", analysis.Versions.as_view()),
    path("datasets/<str:dataset_id>/", analysis.Dataset.as_view()),
    path("modes/", analysis.Modes.as_view()),
    path("plans/", tasks.Plans.as_view()),
    path("plans/preflight/", tasks.CheckPlan.as_view()),
    path("plans/<str:plan_id>/", tasks.Plan.as_view()),
    path("plans/<str:plan_id>/confirm/", tasks.ConfirmPlan.as_view()),
    path("runs/", tasks.Runs.as_view()),
    path("runs/<str:run_id>/", tasks.Run.as_view()),
    path("runs/<str:run_id>/review/", tasks.ReviewExecution.as_view()),
    path("runs/<str:run_id>/evidence/", tasks.Evidence.as_view()),
    path("runs/<str:run_id>/strategy/", tasks.Strategy.as_view()),
    path("runs/<str:run_id>/trials/", tasks.Trials.as_view()),
    path("runs/<str:run_id>/remember/", tasks.Remember.as_view()),
    path("runs/<str:run_id>/events/", tasks.Events.as_view()),
    path("runs/<str:run_id>/timeline/", tasks.Timeline.as_view()),
    path("runs/<str:run_id>/results/<str:step>/", tasks.Result.as_view()),
    path("runs/<str:run_id>/branch/", tasks.Branch.as_view()),
    path("runs/<str:run_id>/cancel/", tasks.Cancel.as_view()),
    path("runs/<str:run_id>/resume/", tasks.Resume.as_view()),
    path("chats/", analysis.Chats.as_view()),
    path("chats/<str:chat_id>/messages/", analysis.Messages.as_view()),
    path("chats/<str:chat_id>/progress/", analysis.Progress.as_view()),
    path("knowledge/build/", analysis.BuildKnowledge.as_view()),
    path("knowledge/search/", analysis.Search.as_view()),
    path("schema/", SpectacularAPIView.as_view(permission_classes=[IsAuthenticated])),
]

urlpatterns = [path(".well-known/agent-card.json", platform.AgentCard.as_view()),
               path("admin/", admin.site.urls), path("api/v1/", include(api))]
