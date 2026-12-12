import tempfile
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import Client, TestCase, override_settings
from django.urls import reverse

from .models import Project, ProjectShare
from .services import project_dir


class SharingTests(TestCase):
    def setUp(self):
        media = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(override_settings(MEDIA_ROOT=media))
        self.owner = User.objects.create_user(username="author")
        self.reader = User.objects.create_user(username="reader")
        self.project = Project.objects.create(
            owner=self.owner, title="Документ", main_file="src/paper.typ",
            markup_type="typst", github_repo_url="https://github.com/example/private",
        )
        self.root = project_dir(self.project)
        for name in (
            "src/paper.typ", "figure.png", ".smarttex/context/private.md",
            ".smarttex/sessions/private.typ", ".smarttex-git/HEAD", ".env",
            ".smarttex/auto_generated/pdf_includes.typ", "src/private.log",
        ):
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("<script>test</script>")
        (self.root / "link.txt").symlink_to(self.root / ".env")
        (self.root / "folder").symlink_to(self.root / ".smarttex/context")
        self.manage = reverse("projects:manage_share", args=[self.project.pk])
        self.client.force_login(self.owner)
        self.url = self.client.post(self.manage, {"action": "enable"}).json()["url"]
        self.copy_url = self.url + "copy/"

    def test_owner_controls_link_and_revocation(self):
        self.assertEqual(self.client.post(self.manage, {"action": "enable"}).json()["url"], self.url)
        self.client.force_login(self.reader)
        self.assertEqual(self.client.get(self.manage).status_code, 404)
        self.assertEqual(self.client.post(self.manage, {"action": "revoke"}).status_code, 404)
        self.assertEqual(self.client.get(f"/projects/{self.project.pk}/").status_code, 404)
        self.assertEqual(self.client.put(f"/api/projects/{self.project.pk}/file/",
                                         {"content": "Changed"}, content_type="application/json").status_code, 404)
        self.assertEqual(self.client.post(f"/api/projects/{self.project.pk}/duplicate/").status_code, 404)
        self.client.force_login(self.owner)
        self.client.post(self.manage, {"action": "revoke"})
        self.assertIsNone(self.client.get(self.manage).json()["url"])
        self.assertNotEqual(self.client.post(self.manage, {"action": "enable"}).json()["url"], self.url)
        self.assertEqual(self.client.get(self.url).status_code, 404)
        self.assertEqual(self.client.get(self.url + "?preview").status_code, 404)
        self.assertEqual(self.client.post(self.copy_url).status_code, 404)

    def test_guest_access_and_hidden_files(self):
        self.client.logout()
        response = self.client.get(self.url)
        self.assertContains(response, "shared.js")
        self.assertNotContains(response, "editor.bundle.js")
        self.assertNotContains(response, "share-dialog")
        self.assertContains(response, "Увійти, щоб створити копію")
        self.assertContains(response, "&lt;script&gt;test&lt;/script&gt;")
        self.assertIn("no-store", response["Cache-Control"])
        self.assertEqual(self.client.post(self.url).status_code, 405)
        self.assertEqual(self.client.post(self.copy_url).status_code, 302)
        self.assertEqual(Project.objects.count(), 1)
        for name in ("../main.typ", ".env", "src/private.log", "link.txt", "folder/private.md",
                     ".smarttex/context/private.md", ".smarttex-git/HEAD", ".smarttex/sessions/private.typ"):
            self.assertNotContains(response, name)
            self.assertEqual(self.client.get(self.url, {"file": name, "raw": ""}).status_code, 404)
        pdf = self.root / ".smarttex/main.pdf"
        pdf.write_bytes(b"%PDF example")
        response = self.client.get(self.url + "?preview", HTTP_RANGE="bytes=0-3")
        self.assertEqual(response.status_code, 206)
        self.assertEqual(b"".join(response.streaming_content), b"%PDF")

    def test_independent_copy(self):
        self.client.force_login(self.reader)
        self.assertEqual(self.client.get(self.copy_url).status_code, 405)
        response = self.client.post(self.copy_url)
        copy = self.reader.projects.get()
        self.assertRedirects(response, reverse("projects:editor", args=[copy.pk]))
        self.assertFalse(ProjectShare.objects.filter(project=copy).exists())
        self.assertFalse(copy.github_repo_url)
        self.assertEqual(copy.main_file, self.project.main_file)
        self.assertEqual(copy.markup_type, "typst")
        root = project_dir(copy)
        self.assertEqual(
            {str(path.relative_to(root)) for path in root.rglob("*") if path.is_file()},
            {"src/paper.typ", "figure.png", ".smarttex/auto_generated/pdf_includes.typ"},
        )
        (root / copy.main_file).write_text("Changed")
        self.assertEqual((self.root / copy.main_file).read_text(), "<script>test</script>")

    def test_csrf_and_copy_failure(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.owner)
        self.assertEqual(client.post(self.manage, {"action": "revoke"}).status_code, 403)
        client.force_login(self.reader)
        self.assertEqual(client.post(self.copy_url).status_code, 403)
        self.client.force_login(self.reader)
        with patch("projects.sharing.shutil.copyfile", side_effect=OSError):
            self.assertRedirects(self.client.post(self.copy_url), self.url)
        self.assertFalse(self.reader.projects.exists())
        self.assertFalse(list((self.root.parent.parent / str(self.reader.pk)).glob("*")))
