from django.urls import path

from . import sharing
from .views import ai_connect_guide, ai_workflow_guide, create_project_from_dashboard, dashboard, editor, github_app_callback, home, session_review

app_name = "projects"

urlpatterns = [
    path("projects/<int:project_id>/share/", sharing.manage_share, name="manage_share"),
    path("share/<uuid:token>/", sharing.shared, name="shared"),
    path("share/<uuid:token>/copy/", sharing.copy_shared, name="copy_shared"),
    path("", home, name="home"),
    path("dashboard/", dashboard, name="dashboard"),
    path("ai-connect/", ai_connect_guide, name="ai-connect"),
    path("ai-workflow/", ai_workflow_guide, name="ai-workflow"),
    path("projects/new/", create_project_from_dashboard, name="create"),
    path("projects/<int:project_id>/session/", session_review, name="session_review"),
    path("projects/<int:project_id>/", editor, name="editor"),
    path("github/callback/", github_app_callback, name="github_callback"),
]
