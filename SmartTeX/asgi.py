"""
ASGI config for SmartTeX project.

It exposes the ASGI callable as a module-level variable named ``application``.

For more information on this file, see
https://docs.djangoproject.com/en/6.0/howto/deployment/asgi/
"""

import asyncio
import contextlib
import os

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'SmartTeX.settings')

from django.conf import settings
from django.core.asgi import get_asgi_application
from .realtime_sse import sse_project_updates
from .preview_proxy import is_preview_request, proxy_preview_http, proxy_preview_websocket
from .tinymist_preview_ws import tinymist_preview_control_websocket, tinymist_preview_websocket
from .tinymist_ws import tinymist_websocket

django_asgi_app = get_asgi_application()
_tinymist_reaper_task = None
_compile_consumer_task = None


async def _tinymist_reaper_loop():
    interval = max(10, int(getattr(settings, "TINYMIST_SESSION_IDLE_TIMEOUT", 60)) // 2)
    while True:
        await asyncio.sleep(interval)
        with contextlib.suppress(Exception):
            from projects.tinymist_service import reap_idle_sessions

            await reap_idle_sessions()
        with contextlib.suppress(Exception):
            from projects.tinymist_preview_service import reap_idle_preview_sessions

            await reap_idle_preview_sessions()


def _ensure_tinymist_reaper_task():
    global _tinymist_reaper_task
    if _tinymist_reaper_task is not None and not _tinymist_reaper_task.done():
        return
    if not (
        bool(getattr(settings, "TINYMIST_LSP_ENABLED", True))
        or bool(getattr(settings, "TINYMIST_PREVIEW_ENABLED", True))
    ):
        return
    _tinymist_reaper_task = asyncio.create_task(_tinymist_reaper_loop())


async def application(scope, receive, send):
    global _compile_consumer_task
    if scope["type"] in {"http", "websocket"}:
        preview_request = is_preview_request(scope)
        if settings.TINYMIST_PREVIEW_ONLY and not preview_request:
            if scope["type"] == "websocket":
                await send({"type": "websocket.close", "code": 1008})
            else:
                status = 200 if scope["path"] == "/healthz" else 404
                await send({"type": "http.response.start", "status": status, "headers": []})
                await send({"type": "http.response.body", "body": b""})
            return
        if settings.TINYMIST_PREVIEW_SOCKET and preview_request:
            proxy = proxy_preview_http if scope["type"] == "http" else proxy_preview_websocket
            await proxy(scope, receive, send)
            return
    _ensure_tinymist_reaper_task()
    if settings.SMARTTEX_BACKGROUND_COMPILE and (_compile_consumer_task is None or _compile_consumer_task.done()):
        from projects.compile_jobs import background_compile_enabled, consume_compile_jobs

        if background_compile_enabled():
            _compile_consumer_task = asyncio.create_task(consume_compile_jobs())
    if scope["type"] == "websocket":
        path = str(scope.get("path", ""))
        if path.startswith("/ws/projects/") and path.endswith("/tinymist/"):
            await tinymist_websocket(scope, receive, send)
        elif path.startswith("/ws/projects/") and path.endswith("/typst-preview/control/"):
            await tinymist_preview_control_websocket(scope, receive, send)
        elif path in {"/", "/ws/typst-preview", "/ws/typst-preview/"}:
            await tinymist_preview_websocket(scope, receive, send)
        else:
            await send({"type": "websocket.close", "code": 1008})
        return
    if scope["type"] == "http" and str(scope.get("path", "")).startswith("/sse/projects/"):
        await sse_project_updates(scope, receive, send)
        return
    await django_asgi_app(scope, receive, send)
