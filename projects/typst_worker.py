"""Run native Typst with a FIFO socket queue in a separate process."""

import json
import logging
import os
import re
import signal
import socket
import socketserver
import stat
import subprocess
import tempfile
import time
from pathlib import Path

from django.conf import settings

from SmartTeX.profiling import request_id


logger = logging.getLogger(__name__)
MAX_REQUEST_BYTES = 8192
MAX_LOG_BYTES = 1024 * 1024
MAX_RESPONSE_BYTES = 12 * MAX_LOG_BYTES + 8192


class TypstWorkerUnavailable(RuntimeError):
    pass


def native_compiler_command(workdir, source):
    command = [settings.TYPST_BINARY, "compile", "--root", "."]
    if settings.TYPST_FONTS_DIR:
        command.extend(["--font-path", settings.TYPST_FONTS_DIR])
    command.extend([source, ".smarttex/main.pdf"])
    env = os.environ.copy()
    if settings.TYPST_PACKAGES_DIR:
        env["XDG_DATA_HOME"] = settings.TYPST_PACKAGES_DIR
    return command, {"cwd": str(workdir), "env": env}


def compile_using_worker(workdir, source, command, timeout, *, output=None):
    submitted_at = time.monotonic()
    try:
        relative = workdir.resolve().relative_to(Path(settings.MEDIA_ROOT).resolve())
    except ValueError as exc:
        raise TypstWorkerUnavailable("Invalid Typst work directory") from exc
    request = {
        "workdir": relative.as_posix(),
        "source": source,
        "output": output or ".smarttex/main.pdf",
        "submitted_at": submitted_at,
        "queue_deadline": submitted_at + timeout,
        "request_id": request_id.get(),
    }
    encoded = json.dumps(request).encode() + b"\n"
    if len(encoded) > MAX_REQUEST_BYTES:
        raise TypstWorkerUnavailable("Typst build paths exceed the worker request limit")
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(timeout)
            client.connect(settings.TYPST_WORKER_SOCKET)
            client.settimeout(2 * timeout + 5)
            client.sendall(encoded)
            with client.makefile("rb") as stream:
                reply = json.loads(stream.readline(MAX_RESPONSE_BYTES + 1))
    except (OSError, ValueError) as exc:
        raise TypstWorkerUnavailable("The Typst worker did not respond. Retry the build.") from exc
    if reply["status"] == "timeout":
        raise subprocess.TimeoutExpired(command, timeout)
    if reply["status"] == "missing_compiler":
        raise FileNotFoundError(settings.TYPST_BINARY)
    if reply["status"] != "finished":
        raise TypstWorkerUnavailable(reply["message"])
    return subprocess.CompletedProcess(command, reply["returncode"], reply["stdout"], reply["stderr"])


def _validated_paths(payload):
    relative = Path(payload["workdir"])
    parts = relative.parts
    is_project = len(parts) == 3
    is_worktree = (
        len(parts) == 7 and parts[3:5] == (".smarttex", "sessions")
        and parts[5].isdigit() and parts[6] == "worktree"
    )
    if not ((is_project or is_worktree) and parts[0] == "projects" and all(p.isdigit() for p in parts[1:3])):
        raise ValueError("Invalid Typst work directory")
    root = Path(settings.MEDIA_ROOT).resolve()
    workdir = root / relative
    if workdir.resolve() != workdir or not workdir.is_dir():
        raise ValueError("Invalid Typst work directory")
    source = Path(payload["source"])
    resolved = (workdir / source).resolve()
    if (not source.parts or source.is_absolute() or ".." in source.parts
            or not resolved.is_relative_to(workdir) or not resolved.is_file()):
        raise ValueError("The Typst source file is no longer available")
    output_name = payload.get("output", ".smarttex/main.pdf")
    if not re.fullmatch(r"\.smarttex/(main|compile-[0-9]+)\.pdf", output_name):
        raise ValueError("Invalid Typst output path")
    output = workdir / output_name
    if output.resolve() != output:
        raise ValueError("Invalid Typst output path")
    return workdir, source.as_posix(), output_name


def _read_log(stream):
    size = stream.seek(0, os.SEEK_END)
    stream.seek(max(0, size - MAX_LOG_BYTES))
    prefix = "[Earlier compiler output omitted]\n" if size > MAX_LOG_BYTES else ""
    return prefix + stream.read().decode("utf-8", errors="replace")


def _compile(payload):
    started = time.monotonic()
    if started >= float(payload["queue_deadline"]):
        return {"status": "unavailable", "message": "Compilation queue timeout"}
    workdir, source, output = _validated_paths(payload)
    command, options = native_compiler_command(workdir, source)
    command[-2:] = ["--", source, output]
    try:
        with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
            proc = subprocess.run(command, stdout=stdout, stderr=stderr, timeout=settings.TYPST_TIMEOUT_SECONDS, **options)
            return {"status": "finished", "returncode": proc.returncode, "stdout": _read_log(stdout), "stderr": _read_log(stderr)}
    except subprocess.TimeoutExpired:
        return {"status": "timeout"}
    except FileNotFoundError:
        return {"status": "missing_compiler"}
    finally:
        if settings.SMARTTEX_PROFILING:
            logger.info("smarttex_timing %s", json.dumps({
                "event": "typst_worker", "request_id": payload.get("request_id"),
                "project_id": int(Path(payload["workdir"]).parts[2]),
                "queue_ms": round((started - float(payload["submitted_at"])) * 1000, 3),
                "compiler_ms": round((time.monotonic() - started) * 1000, 3),
            }))


class WorkerRequest(socketserver.StreamRequestHandler):
    def handle(self):
        self.request.settimeout(5)
        try:
            raw = self.rfile.readline(MAX_REQUEST_BYTES + 1)
            if not raw:
                return
            if len(raw) > MAX_REQUEST_BYTES:
                raise ValueError("Typst worker request is too large")
            response = _compile(json.loads(raw))
        except (KeyError, TypeError, ValueError) as exc:
            response = {"status": "unavailable", "message": str(exc)}
        except OSError:
            logger.exception("Typst worker could not run the build")
            response = {"status": "unavailable", "message": "Typst worker could not run the build"}
        try:
            self.wfile.write(json.dumps(response).encode() + b"\n")
        except OSError:
            logger.info("Typst build caller disconnected")


class TypstServer(socketserver.UnixStreamServer):
    request_queue_size = 32
    timeout = 0.5


def serve():
    import fcntl

    endpoint = Path(settings.TYPST_WORKER_SOCKET)
    if not settings.TYPST_WORKER_SOCKET or not endpoint.is_absolute():
        raise ValueError("TYPST_WORKER_SOCKET must be an absolute path")
    endpoint.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    stopped = False

    def stop(_signal, _frame):
        nonlocal stopped
        stopped = True

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    with endpoint.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if endpoint.exists():
            if not stat.S_ISSOCK(endpoint.lstat().st_mode):
                raise ValueError("Typst worker endpoint exists and is not a socket")
            endpoint.unlink()
        with TypstServer(str(endpoint), WorkerRequest) as server:
            endpoint.chmod(0o600)
            logger.info("Typst compiler ready at %s", endpoint)
            try:
                while not stopped:
                    server.handle_request()
            finally:
                endpoint.unlink(missing_ok=True)


if __name__ == "__main__":
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "SmartTeX.settings")
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    serve()
