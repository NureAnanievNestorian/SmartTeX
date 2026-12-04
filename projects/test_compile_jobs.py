import tempfile
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone

from .compile_jobs import claim_compile, enqueue_compile, run_next_compile
from .models import Project, ServerCompileJob
from .services import CompileResult, compile_job_artifacts, pdf_file_path


@override_settings(SMARTTEX_BACKGROUND_COMPILE=True, TYPST_USE_NATIVE=True, TYPST_WORKER_SOCKET="/tmp/test-typst.sock")
class BackgroundCompileTests(TestCase):
    def setUp(self):
        media = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(override_settings(MEDIA_ROOT=Path(media)))
        user = get_user_model().objects.create_user(username="job-owner", is_staff=True)
        self.client.force_login(user)
        self.project = Project.objects.create(owner=user, title="Queued test", markup_type="typst")
        self.url = f"/api/projects/{self.project.pk}/compile/"

    def test_async_posts_coalesce_and_leave_legacy_call_synchronous(self):
        with patch("projects.views.compile_project") as compiler, patch("projects.compile_jobs.record_project_compile"):
            first = self.client.post(self.url, {"background": True}, content_type="application/json")
            self.assertEqual(first.status_code, 202)
            second = self.client.post(self.url, {"background": True}, content_type="application/json")
            self.assertEqual(second.status_code, 202)
            self.assertEqual(first.json(), second.json())
            compiler.assert_not_called()
            compiler.return_value = CompileResult(status="success", log="", compile_state="synced")
            self.assertEqual(self.client.post(self.url).status_code, 200)
            compiler.assert_called_once()

    def test_running_job_cannot_replace_a_newer_result(self):
        job = enqueue_compile(self.project)
        pdf = pdf_file_path(self.project)
        pdf.parent.mkdir(parents=True)
        pdf.write_bytes(b"previous PDF")

        def compile_document(project, *, job_id):
            self.assertEqual(job_id, job.pk)
            artifact, log = compile_job_artifacts(project, job_id)
            artifact.write_bytes(b"stale result")
            log.write_text("stale log", encoding="utf-8")
            Project.objects.filter(pk=project.pk).update(updated_at=timezone.now())
            replacement = enqueue_compile(project)
            self.assertNotEqual(job_id, replacement.pk)
            self.assertEqual(replacement.pk, enqueue_compile(project).pk)
            self.assertIsNone(claim_compile())
            return CompileResult(status="success", log="stale log", compile_state="synced")

        with patch("projects.compile_jobs.compile_project", side_effect=compile_document):
            self.assertTrue(run_next_compile())
        job.refresh_from_db()
        self.assertEqual(job.status, ServerCompileJob.Status.SUPERSEDED)
        self.assertEqual(pdf.read_bytes(), b"previous PDF")
        self.assertFalse(compile_job_artifacts(self.project, job.pk)[0].exists())

    def test_finished_job_exposes_result_only_to_owner(self):
        job = enqueue_compile(self.project)

        def compile_document(project, *, job_id):
            artifact, log = compile_job_artifacts(project, job_id)
            artifact.parent.mkdir(parents=True)
            artifact.write_bytes(b"compiled PDF")
            log.write_text("completed", encoding="utf-8")
            return CompileResult(status="success", log="completed", compile_state="synced")

        with patch("projects.compile_jobs.compile_project", side_effect=compile_document):
            self.assertTrue(run_next_compile())
        response = self.client.get(self.url, {"job_id": job.pk})
        self.assertEqual(response.json()["job_status"], "success")
        self.assertEqual(pdf_file_path(self.project).read_bytes(), b"compiled PDF")
        outsider = get_user_model().objects.create_user(username="outsider", is_staff=True)
        self.client.force_login(outsider)
        self.assertEqual(self.client.get(self.url, {"job_id": job.pk}).status_code, 404)
