"""
Tinymist web preview sidecar manager.

Runs `tinymist preview` per (project_id, user_id) and exposes a local HTTP server
that Django can proxy into the editor iframe.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import socket
import time
from collections import deque
from pathlib import Path

from django.conf import settings

from .preview_admission import PreviewAdmission

logger = logging.getLogger(__name__)

SESSION_IDLE_TIMEOUT: int = int(getattr(settings, "TINYMIST_SESSION_IDLE_TIMEOUT", 600))
_TINYMIST_STDERR_LEVEL_RE = re.compile(r"\b(TRACE|DEBUG|INFO|WARN|ERROR)\b")
_TINYMIST_LISTEN_RE = re.compile(r"listening on http://127\.0\.0\.1:(?P<port>\d+)")


class PreviewCapacityError(RuntimeError):
    pass


def _tinymist_bin() -> str:
    return str(getattr(settings, "TINYMIST_BIN", os.getenv("TINYMIST_BIN", "tinymist")) or "tinymist")


def _reserve_local_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


async def _wait_until_ready(port: int, ready_event: asyncio.Event | None = None, timeout: float = 30.0) -> None:
    if ready_event is not None:
        try:
            await asyncio.wait_for(ready_event.wait(), timeout=timeout)
            return
        except asyncio.TimeoutError as exc:
            raise RuntimeError("Tinymist preview did not start in time") from exc

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            writer.close()
            await writer.wait_closed()
            return
        except Exception:
            await asyncio.sleep(0.15)
    raise RuntimeError("Tinymist preview did not start in time")


def _normalize_invert_colors(value: str | None) -> str:
    normalized = str(value or "auto").strip().lower()
    if normalized in {"auto", "always", "never"}:
        return normalized
    return "auto"


def _tinymist_stderr_level(text: str) -> int:
    match = _TINYMIST_STDERR_LEVEL_RE.search(text)
    if not match:
        return logging.WARNING
    return {
        "TRACE": logging.DEBUG,
        "DEBUG": logging.DEBUG,
        "INFO": logging.DEBUG,
        "WARN": logging.WARNING,
        "ERROR": logging.ERROR,
    }.get(match.group(1), logging.WARNING)


class TinymistPreviewSession:
    def __init__(self, project_id: int, user_id: int, project_root: Path, main_file: Path, invert_colors: str = "auto"):
        self.project_id = project_id
        self.user_id = user_id
        self.project_root = project_root
        self.main_file = main_file
        self.invert_colors = _normalize_invert_colors(invert_colors)
        self.port = _reserve_local_port()          # data plane: HTTP static files + WS data
        self.control_plane_port = _reserve_local_port()  # WS control/sync
        self._proc: asyncio.subprocess.Process | None = None
        self._stderr_task: asyncio.Task | None = None
        self._last_activity = time.monotonic()
        self.connections = 0
        self._stderr_lines: deque[str] = deque(maxlen=40)
        self._data_plane_ready = asyncio.Event()
        self._control_plane_ready = asyncio.Event()

    @property
    def data_plane_port(self) -> int:
        return self.port

    async def start(self) -> None:
        if self._proc and self._proc.returncode is None:
            return
        cmd = [
            _tinymist_bin(),
            "preview",
            str(self.main_file),
            f"--root={self.project_root}",
            "--partial-rendering=true",
            f"--data-plane-host=127.0.0.1:{self.port}",
            f"--control-plane-host=127.0.0.1:{self.control_plane_port}",
            f"--invert-colors={self.invert_colors}",
            "--no-open",
        ]
        logger.info(
            "tinymist preview: starting project=%s user=%s data_port=%s control_port=%s",
            self.project_id,
            self.user_id,
            self.port,
            self.control_plane_port,
        )
        self._proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
            cwd=str(self.project_root),
        )
        self._stderr_task = asyncio.create_task(self._stderr_reader())
        try:
          await asyncio.gather(
              _wait_until_ready(self.port, self._data_plane_ready),
              _wait_until_ready(self.control_plane_port, self._control_plane_ready),
          )
        except BaseException as exc:
          returncode = self._proc.returncode if self._proc else None
          tail = self.stderr_tail()
          await self.stop()
          if isinstance(exc, asyncio.CancelledError):
            raise
          if returncode is not None:
            raise RuntimeError(f"Tinymist preview exited early ({returncode}). {tail}".strip()) from exc
          raise RuntimeError(f"Tinymist preview did not start in time. {tail}".strip()) from exc
        logger.info(
            "tinymist preview: ready project=%s user=%s port=%s",
            self.project_id,
            self.user_id,
            self.port,
        )

    async def stop(self) -> None:
        if self._stderr_task:
            self._stderr_task.cancel()
            try:
                await self._stderr_task
            except asyncio.CancelledError:
                pass
            self._stderr_task = None
        if self._proc:
            try:
                self._proc.terminate()
                await asyncio.wait_for(self._proc.wait(), timeout=5)
            except Exception:
                try:
                    self._proc.kill()
                except Exception:
                    pass
            self._proc = None
        logger.info("tinymist preview: stopped project=%s user=%s", self.project_id, self.user_id)

    async def restart(self) -> None:
        await self.stop()
        self.port = _reserve_local_port()
        self.control_plane_port = _reserve_local_port()
        self._data_plane_ready = asyncio.Event()
        self._control_plane_ready = asyncio.Event()
        await self.start()

    async def _stderr_reader(self) -> None:
        while True:
            try:
                if not self._proc or not self._proc.stderr:
                    return
                line = await self._proc.stderr.readline()
                if not line:
                    return
                text = line.decode(errors="replace").rstrip()
                self._stderr_lines.append(text)
                self._mark_ready_from_stderr(text)
                logger.log(_tinymist_stderr_level(text), "tinymist preview stderr: %s", text)
            except asyncio.CancelledError:
                raise
            except Exception:
                return

    def _mark_ready_from_stderr(self, text: str) -> None:
        match = _TINYMIST_LISTEN_RE.search(text)
        if not match:
            return
        try:
            port = int(match.group("port"))
        except (TypeError, ValueError):
            return
        if port == self.port:
            self._data_plane_ready.set()
        if port == self.control_plane_port:
            self._control_plane_ready.set()

    def is_alive(self) -> bool:
        return self._proc is not None and self._proc.returncode is None

    def touch(self) -> None:
        self._last_activity = time.monotonic()

    def idle_seconds(self) -> float:
        return time.monotonic() - self._last_activity

    def stderr_tail(self) -> str:
        if not self._stderr_lines:
            return ""
        return "stderr: " + " | ".join(self._stderr_lines)


_sessions: dict[tuple[int, int], TinymistPreviewSession] = {}
_registry_lock: asyncio.Lock | None = None
_admission = PreviewAdmission()


def _free_preview_slots():
    limit = settings.TINYMIST_MAX_PREVIEW_SESSIONS
    return max(0, limit - sum(s.is_alive() for s in _sessions.values()))


def _publish_preview_capacity():
    _admission.publish(_free_preview_slots())


def _lock() -> asyncio.Lock:
    global _registry_lock
    if _registry_lock is None:
        _registry_lock = asyncio.Lock()
    return _registry_lock


async def get_or_create_preview_session(project_id: int, user_id: int, invert_colors: str | None = None) -> TinymistPreviewSession:
    if not bool(getattr(settings, "TINYMIST_PREVIEW_ENABLED", True)):
        raise RuntimeError("Tinymist preview is disabled")
    key = (project_id, user_id)
    async with _lock():
        session = _sessions.get(key)
        next_invert = _normalize_invert_colors(invert_colors) if invert_colors is not None else None
        if session and session.is_alive() and (next_invert is None or session.invert_colors == next_invert):
            session.touch()
            return session
        replacing_live_session = bool(session and session.is_alive())
        if replacing_live_session:
            await session.stop()

        from asgiref.sync import sync_to_async

        from projects.models import Project
        from projects.services import main_source_filename, project_dir

        project = await sync_to_async(
            lambda: Project.objects.filter(id=project_id, owner_id=user_id).first()
        )()
        if project is None:
            raise PermissionError(f"project {project_id} not accessible for user {user_id}")

        limit = settings.TINYMIST_MAX_PREVIEW_SESSIONS
        if limit:
            free = _free_preview_slots()
            if settings.TINYMIST_PREVIEW_QUEUE_STATE and not replacing_live_session:
                admitted = _admission.request(key, free)
                if not admitted:
                    _publish_preview_capacity()
                    raise PreviewCapacityError("All live preview sessions are in use")
            elif free == 0:
                raise PreviewCapacityError("All live preview sessions are in use")

        root = project_dir(project)
        main = root / main_source_filename(project)
        session = TinymistPreviewSession(project_id, user_id, root, main, invert_colors=next_invert or "auto")
        try:
            await session.start()
            _sessions[key] = session
        finally:
            _publish_preview_capacity()
        return session


async def get_latest_preview_session_for_user(user_id: int) -> TinymistPreviewSession | None:
    async with _lock():
        alive = [session for (_project_id, uid), session in _sessions.items() if uid == user_id and session.is_alive()]
        if not alive:
            return None
        session = max(alive, key=lambda item: item._last_activity)
        session.touch()
        return session


async def restart_preview_session(project_id: int, user_id: int, invert_colors: str | None = None) -> TinymistPreviewSession:
    key = (project_id, user_id)
    async with _lock():
        session = _sessions.get(key)
        if session is not None:
            session.invert_colors = _normalize_invert_colors(invert_colors or session.invert_colors)
            try:
                await session.restart()
            except BaseException:
                _sessions.pop(key, None)
                _publish_preview_capacity()
                raise
            session.touch()
            return session
    # Creation acquires the same non-reentrant registry lock.
    return await get_or_create_preview_session(project_id, user_id, invert_colors=invert_colors)


async def close_preview_session(project_id: int, user_id: int) -> None:
    key = (project_id, user_id)
    async with _lock():
        session = _sessions.pop(key, None)
        if session:
            await session.stop()
            _publish_preview_capacity()


async def reap_idle_preview_sessions() -> None:
    async with _lock():
        expired = [k for k, s in _sessions.items() if not s.connections and s.idle_seconds() > SESSION_IDLE_TIMEOUT]
        for key in expired:
            session = _sessions.pop(key)
            logger.info(
                "tinymist preview: reaping idle session project=%s user=%s",
                session.project_id,
                session.user_id,
            )
            await session.stop()
    _publish_preview_capacity()


async def release_preview_connection(session: TinymistPreviewSession) -> None:
    session.connections -= 1
    if session.connections:
        return
    session.touch()
    # Allow a reload or the other plane to reconnect before stopping the sidecar.
    await asyncio.sleep(1)
    key = (session.project_id, session.user_id)
    async with _lock():
        if _sessions.get(key) is session and not session.connections:
            _sessions.pop(key)
            logger.info("tinymist preview: stopping disconnected session project=%s user=%s", *key)
            await session.stop()
            _publish_preview_capacity()
