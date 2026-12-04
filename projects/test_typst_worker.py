import subprocess
import tempfile
import threading
from pathlib import Path
from unittest.mock import patch

from django.test import SimpleTestCase, override_settings

from projects.typst_worker import (
    TypstServer,
    TypstWorkerUnavailable,
    WorkerRequest,
    compile_using_worker,
)


class TypstWorkerTests(SimpleTestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="stx-", dir="/tmp")))
        self.workdir = root / "projects" / "1" / "2"
        self.workdir.mkdir(parents=True)
        (self.workdir / "main.typ").write_text("= Worker test", encoding="utf-8")
        endpoint = str(root / "typst.sock")
        self.enterContext(override_settings(MEDIA_ROOT=root, TYPST_WORKER_SOCKET=endpoint, SMARTTEX_PROFILING=False))
        server = self.enterContext(TypstServer(endpoint, WorkerRequest))
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)

    def test_worker_runs_the_native_compiler_in_the_shared_workspace(self):
        def run(command, **kwargs):
            self.assertEqual(command[-3:], ["--", "main.typ", ".smarttex/main.pdf"])
            self.assertEqual(Path(kwargs["cwd"]).resolve(), self.workdir.resolve())
            return subprocess.CompletedProcess(command, 0)

        with patch("projects.typst_worker.subprocess.run", side_effect=run) as compiler:
            result = compile_using_worker(self.workdir, "main.typ", ["typst"], 5)

        compiler.assert_called_once()
        self.assertEqual(result.returncode, 0)

    def test_worker_rejects_source_paths_outside_the_workspace(self):
        with patch("projects.typst_worker.subprocess.run") as compiler:
            with self.assertRaisesRegex(TypstWorkerUnavailable, "source file is no longer available"):
                compile_using_worker(self.workdir, "../other.typ", ["typst"], 5)
        compiler.assert_not_called()
