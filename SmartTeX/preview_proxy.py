import asyncio
import re
from urllib.parse import quote

import httpx
from django.conf import settings
from websockets.asyncio.client import unix_connect
from websockets.exceptions import ConnectionClosed, InvalidHandshake


PREVIEW_UNAVAILABLE = (
    b'<!doctype html><script>'
    b'window.parent.postMessage({type:"smarttex-preview-capacity"},location.origin)'
    b'</script>'
)
_FORWARD_HEADERS = {
    b"accept", b"authorization", b"content-type", b"cookie", b"host", b"origin", b"referer", b"x-api-token",
}
_RESPONSE_HEADERS = {
    b"cache-control", b"content-type", b"etag", b"last-modified", b"location", b"vary", b"x-frame-options",
}
_PREVIEW_FRAME_LIMIT = 96 * 1024 * 1024
_HTTP_PATH = re.compile(r"^/api/projects/[0-9]+/typst-preview/")
_CONTROL_PATH = re.compile(r"^/ws/projects/[0-9]+/typst-preview/control/$")


def is_preview_request(scope):
    path = scope["path"]
    if scope["type"] == "http":
        return bool(_HTTP_PATH.match(path))
    if scope["type"] == "websocket":
        return path in {"/", "/ws/typst-preview", "/ws/typst-preview/"} or bool(_CONTROL_PATH.fullmatch(path))
    return False


def _target(scope):
    path = scope.get("raw_path") or quote(scope["path"]).encode("ascii")
    query = scope.get("query_string")
    return (path + (b"?" + query if query else b"")).decode("ascii")


async def _unavailable(scope, send):
    accept = dict(scope.get("headers", [])).get(b"accept", b"")
    html = scope.get("method") == "GET" and b"text/html" in accept
    body = PREVIEW_UNAVAILABLE if html else b'{"detail":"Live preview is temporarily unavailable"}'
    content_type = b"text/html; charset=utf-8" if html else b"application/json"
    await send({"type": "http.response.start", "status": 503, "headers": [
        (b"content-type", content_type), (b"cache-control", b"no-store"),
    ]})
    await send({"type": "http.response.body", "body": body})


async def proxy_preview_http(scope, receive, send):
    body = bytearray()
    while True:
        message = await receive()
        if message["type"] == "http.disconnect":
            return
        body.extend(message.get("body", b""))
        if len(body) > 65536:
            await send({"type": "http.response.start", "status": 413, "headers": []})
            await send({"type": "http.response.body", "body": b""})
            return
        if not message.get("more_body"):
            break

    headers = [(name, value) for name, value in scope["headers"] if name in _FORWARD_HEADERS]
    try:
        transport = httpx.AsyncHTTPTransport(uds=settings.TINYMIST_PREVIEW_SOCKET)
        async with httpx.AsyncClient(transport=transport, timeout=httpx.Timeout(40, connect=3)) as client:
            upstream = await client.request(scope["method"], "http://preview" + _target(scope),
                                            headers=headers, content=bytes(body))
    except httpx.RequestError:
        await _unavailable(scope, send)
        return
    if upstream.status_code in {500, 502, 504}:
        await _unavailable(scope, send)
        return
    await send({"type": "http.response.start", "status": upstream.status_code, "headers": [
        (name.lower(), value) for name, value in upstream.headers.raw if name.lower() in _RESPONSE_HEADERS
    ]})
    await send({"type": "http.response.body", "body": upstream.content})


async def proxy_preview_websocket(scope, receive, send):
    if (await receive())["type"] != "websocket.connect":
        return
    headers = [(name.decode("ascii"), value.decode("latin1")) for name, value in scope["headers"]
               if name in _FORWARD_HEADERS - {b"host", b"content-type"}]
    await send({"type": "websocket.accept"})
    code = 4503
    try:
        async with unix_connect(
            settings.TINYMIST_PREVIEW_SOCKET, uri="ws://localhost" + _target(scope),
            additional_headers=headers, open_timeout=40, close_timeout=2, max_size=_PREVIEW_FRAME_LIMIT,
            compression=None,
        ) as upstream:
            async def forward():
                while True:
                    message = await receive()
                    if message["type"] == "websocket.disconnect":
                        return
                    await upstream.send(message["bytes"] if message.get("bytes") is not None else message["text"])

            async def relay():
                async for frame in upstream:
                    payload = {"bytes": frame} if isinstance(frame, bytes) else {"text": frame}
                    await send({"type": "websocket.send", **payload})

            tasks = [asyncio.create_task(forward()), asyncio.create_task(relay())]
            try:
                done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                if tasks[0] in done and tasks[0].exception() is None:
                    return
                for task in done:
                    task.result()
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
    except ConnectionClosed as exc:
        if exc.rcvd and exc.rcvd.code in {4401, 4403, 4404}:
            code = exc.rcvd.code
    except (OSError, TimeoutError, InvalidHandshake, ValueError):
        pass
    await send({"type": "websocket.close", "code": code})
