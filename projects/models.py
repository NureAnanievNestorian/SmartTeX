import uuid

from django.conf import settings
from django.db import models

from SmartTeX.markup import MarkupType
from templates_lib.models import Template


class GitHubInstallation(models.Model):
    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="github_installation")
    installation_id = models.BigIntegerField()
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self) -> str:
        return f"GitHub installation {self.installation_id} for user {self.user_id}"


class Project(models.Model):
    class CompileStatus(models.TextChoices):
        PENDING = "pending", "Pending"
        SUCCESS = "success", "Success"
        ERROR = "error", "Error"

    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="projects")
    title = models.CharField(max_length=255)
    template = models.ForeignKey(Template, null=True, blank=True, on_delete=models.SET_NULL)
    markup_type = models.CharField(max_length=10, choices=MarkupType.choices, default=MarkupType.LATEX)
    main_file = models.CharField(max_length=255, blank=True, default="")
    last_status = models.CharField(max_length=16, choices=CompileStatus.choices, default=CompileStatus.PENDING)
    github_sync_enabled = models.BooleanField(default=False)
    github_repo_url = models.CharField(max_length=512, blank=True, default="")
    github_sync_interval_minutes = models.PositiveIntegerField(default=30)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-updated_at"]

    def __str__(self) -> str:
        return f"{self.title} ({self.owner_id})"


class ProjectShare(models.Model):
    project = models.OneToOneField(Project, on_delete=models.CASCADE, related_name="share")
    token = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)


class ProjectLocalRuntime(models.Model):
    project = models.OneToOneField(Project, on_delete=models.CASCADE, related_name="local_runtime")
    enabled = models.BooleanField(default=False)
    agent_id = models.CharField(max_length=128, blank=True, default="")
    agent_version = models.CharField(max_length=64, blank=True, default="")
    capabilities = models.JSONField(default=list, blank=True)
    last_seen_at = models.DateTimeField(null=True, blank=True)
    last_error = models.TextField(blank=True, default="")
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["project_id"]

    def __str__(self) -> str:
        return f"Local runtime for project {self.project_id}: {'on' if self.enabled else 'off'}"


class ProjectLocalWorkspaceLease(models.Model):
    project = models.OneToOneField(Project, on_delete=models.CASCADE, related_name="local_workspace_lease")
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="local_workspace_leases")
    workspace_id = models.CharField(max_length=128, db_index=True)
    agent_id = models.CharField(max_length=128, blank=True, default="")
    base_version_number = models.PositiveIntegerField(default=0)
    last_seen_at = models.DateTimeField(auto_now=True)
    expires_at = models.DateTimeField(db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["project_id"]

    def __str__(self) -> str:
        return f"Local workspace {self.workspace_id} for project {self.project_id}"


class LocalCompileJob(models.Model):
    class Status(models.TextChoices):
        QUEUED = "queued", "Queued"
        RUNNING = "running", "Running"
        SUCCESS = "success", "Success"
        ERROR = "error", "Error"
        EXPIRED = "expired", "Expired"

    project = models.ForeignKey(Project, on_delete=models.CASCADE, related_name="local_compile_jobs")
    requested_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.QUEUED, db_index=True)
    agent_id = models.CharField(max_length=128, blank=True, default="")
    request_payload = models.JSONField(default=dict, blank=True)
    result_payload = models.JSONField(default=dict, blank=True)
    error = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    claimed_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["created_at", "id"]
        indexes = [
            models.Index(fields=["project", "status", "created_at"], name="projects_local_job_status_idx"),
        ]

    def __str__(self) -> str:
        return f"Local compile job {self.id} for project {self.project_id}: {self.status}"


class ServerCompileJob(models.Model):
    class Status(models.TextChoices):
        QUEUED = "queued", "Queued"
        RUNNING = "running", "Running"
        SUCCESS = "success", "Success"
        ERROR = "error", "Error"
        SUPERSEDED = "superseded", "Superseded"

    project = models.ForeignKey(Project, on_delete=models.CASCADE)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.QUEUED, db_index=True)
    source_updated_at = models.DateTimeField()
    request_id = models.CharField(max_length=32, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    started_at = models.DateTimeField(null=True)
    finished_at = models.DateTimeField(null=True)
    result = models.JSONField(default=dict)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["project"], condition=models.Q(status="queued"), name="one_queued_server_compile"),
            models.UniqueConstraint(fields=["project"], condition=models.Q(status="running"), name="one_running_server_compile"),
        ]


class ProjectVersion(models.Model):
    class SnapshotKind(models.TextChoices):
        TEXT = "text", "Text"
        EVENT = "event", "Event"

    class Category(models.TextChoices):
        SOURCE = "source", "Source"
        ASSISTANT = "assistant", "Assistant"
        SESSION_ACCEPT = "session_accept", "Session Accept"

    class Source(models.TextChoices):
        MCP = "mcp", "MCP"
        WEB = "web", "Web"
        API = "api", "API"

    project = models.ForeignKey(Project, on_delete=models.CASCADE, related_name="versions")
    number = models.PositiveIntegerField(default=1)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True)
    source = models.CharField(max_length=16, choices=Source.choices, default=Source.API)
    operation = models.CharField(max_length=64)
    target = models.CharField(max_length=255, default="main.tex")
    target_file = models.CharField(max_length=255, default="", blank=True)
    category = models.CharField(max_length=20, choices=Category.choices, default=Category.SOURCE)
    snapshot_kind = models.CharField(max_length=12, choices=SnapshotKind.choices, default=SnapshotKind.TEXT)
    event_payload = models.JSONField(default=dict, blank=True)
    is_revertible = models.BooleanField(default=True)
    summary = models.TextField()
    before_content = models.TextField()
    after_content = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "-id"]
        unique_together = [("project", "number")]

    def __str__(self) -> str:
        return f"v{self.number} {self.project_id} {self.operation}"
