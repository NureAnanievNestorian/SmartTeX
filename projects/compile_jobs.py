import asyncio
import logging
from datetime import timedelta
from time import monotonic

from asgiref.sync import sync_to_async
from django.conf import settings
from django.db import close_old_connections, connection, transaction
from django.utils import timezone

from SmartTeX.markup import MarkupType
from SmartTeX.profiling import request_id

from .models import Project, ProjectVersion, ServerCompileJob
from .services import (
    commit_project_text_changes, compile_job_artifacts, compile_project, create_project_version,
    log_file_path, main_source_filename, pdf_file_path, pdf_relative_url, pdf_version,
)


logger = logging.getLogger(__name__)
Status = ServerCompileJob.Status


def background_compile_enabled(project=None):
    return bool(settings.SMARTTEX_BACKGROUND_COMPILE and settings.TYPST_USE_NATIVE and settings.TYPST_WORKER_SOCKET
                and (project is None or project.markup_type == MarkupType.TYPST))


def record_project_compile(project, user, status, *, update_timestamp=True):
    project.last_status = status
    fields = ["last_status", "updated_at"] if update_timestamp else ["last_status"]
    project.save(update_fields=fields)
    commit = commit_project_text_changes(project, summary="Compiled", operation="compile", source="web", target_files=[])
    if commit.commit_hash:
        main = main_source_filename(project)
        create_project_version(
            project=project, actor=user, source="web", operation="compile", target=main, target_file=main,
            summary="Compiled", before_content="", after_content="", snapshot_kind=ProjectVersion.SnapshotKind.TEXT,
            event_payload={"git_commit": commit.commit_hash, "before_commit": commit.before_commit or ""},
            is_revertible=True,
        )


@transaction.atomic
def enqueue_compile(project):
    project = Project.objects.select_for_update().get(pk=project.pk)
    job, _ = ServerCompileJob.objects.update_or_create(
        project=project, status=Status.QUEUED,
        defaults={"source_updated_at": project.updated_at, "request_id": request_id.get() or ""},
    )
    return job


def job_status(job):
    return {"job_id": job.pk, "job_status": job.status}


@transaction.atomic
def claim_compile():
    running = ServerCompileJob.objects.filter(status=Status.RUNNING).values("project_id")
    candidates = ServerCompileJob.objects.filter(status=Status.QUEUED).exclude(project_id__in=running).order_by("id")
    if connection.features.has_select_for_update_skip_locked:
        candidates = candidates.select_for_update(skip_locked=True)
    job = candidates.first()
    if job is None:
        return None
    job.status = Status.RUNNING
    job.started_at = timezone.now()
    job.source_updated_at = job.project.updated_at
    job.save(update_fields=["status", "started_at", "source_updated_at"])
    return job


@transaction.atomic
def finish_compile(job, result, artifact, log):
    project = Project.objects.select_for_update().get(pk=job.project_id)
    job = ServerCompileJob.objects.select_for_update().get(pk=job.pk)
    if job.status != Status.RUNNING:
        return
    job.finished_at = timezone.now()
    if project.updated_at != job.source_updated_at:
        job.status = Status.SUPERSEDED
    else:
        if result.status == Project.CompileStatus.SUCCESS:
            artifact.replace(pdf_file_path(project))
        if log.is_file():
            log.replace(log_file_path(project))
        record_project_compile(project, project.owner, result.status, update_timestamp=False)
        job.status = result.status
        version = pdf_version(project)
        job.result = {
            "status": result.status, "compile_state": result.compile_state,
            "log": result.log[-500_000:], "diagnostics": result.diagnostics or [],
            "pdf_url": pdf_relative_url(project) if version is not None else None,
            "pdf_version": version,
        }
    job.save(update_fields=["status", "finished_at", "result"])


def run_next_compile():
    close_old_connections()
    try:
        job = claim_compile()
        if job is None:
            return False
        artifact, log = compile_job_artifacts(job.project, job.pk)
        token = request_id.set(job.request_id or None)
        try:
            result = compile_project(job.project, job_id=job.pk)
            finish_compile(job, result, artifact, log)
        except Exception:
            logger.exception("Background compilation failed for job %s", job.pk)
            ServerCompileJob.objects.filter(pk=job.pk, status=Status.RUNNING).update(
                status=Status.ERROR, finished_at=timezone.now(),
                result={"status": "error", "compile_state": "failed", "log": "Серверна збірка перервалася. Спробуйте ще раз."},
            )
        finally:
            request_id.reset(token)
            artifact.unlink(missing_ok=True)
            log.unlink(missing_ok=True)
        return True
    finally:
        close_old_connections()


def prune_compile_jobs():
    close_old_connections()
    try:
        now = timezone.now()
        ServerCompileJob.objects.filter(status=Status.RUNNING, started_at__lt=now - timedelta(minutes=10)).update(
            status=Status.ERROR, finished_at=now,
            result={"status": "error", "compile_state": "failed", "log": "Серверна збірка перервалася. Спробуйте ще раз."},
        )
        ServerCompileJob.objects.filter(finished_at__lt=now - timedelta(days=1)).delete()
    finally:
        close_old_connections()


async def consume_compile_jobs():
    next_prune = 0
    while True:
        try:
            if monotonic() >= next_prune:
                await sync_to_async(prune_compile_jobs, thread_sensitive=False)()
                next_prune = monotonic() + 60
            if await sync_to_async(run_next_compile, thread_sensitive=False)():
                continue
        except Exception:
            logger.exception("Could not consume the background compilation queue")
            await asyncio.sleep(2)
        await asyncio.sleep(0.5)
