import asyncio
import os
import re

from django.core.handlers.asgi import ASGIRequest
from django.http import HttpResponse, StreamingHttpResponse
from django.utils.cache import get_conditional_response
from django.utils.http import content_disposition_header, http_date

_RANGE = re.compile(r"bytes=([0-9]{0,20})-([0-9]{0,20})", re.ASCII)
_CHUNK_SIZE = 64 * 1024


def _byte_range(value, size):
    match = _RANGE.fullmatch(value)
    if not match or not any(match.groups()):
        return 0, size, 200
    first, last = match.groups()
    if first:
        start = int(first)
        end = min(int(last) + 1, size) if last else size
    else:
        start, end = max(0, size - int(last)), size
    if start >= end:
        return 0, 0, 416
    return start, end, 206


class _PdfChunks:
    def __init__(self, file, start, end):
        self.file = file
        self.remaining = end - start
        file.seek(start)

    def read(self):
        chunk = self.file.read(min(self.remaining, _CHUNK_SIZE))
        self.remaining -= len(chunk)
        return chunk

    def close(self):
        self.file.close()


class _SyncPdfChunks(_PdfChunks):
    def __iter__(self):
        while chunk := self.read():
            yield chunk


class _AsyncPdfChunks(_PdfChunks):
    async def __aiter__(self):
        while chunk := await asyncio.to_thread(self.read):
            yield chunk


def serve_pdf(request, file, filename, project_id):
    stat = os.fstat(file.fileno())
    etag = f'"{project_id:x}-{stat.st_ino:x}-{stat.st_mtime_ns:x}-{stat.st_size:x}"'
    last_modified = int(stat.st_mtime)
    headers = {
        "Accept-Ranges": "bytes",
        "Cache-Control": "private, no-cache",
        "ETag": etag,
        "Last-Modified": http_date(last_modified),
        "Content-Disposition": content_disposition_header(False, filename),
    }
    baseline = HttpResponse(content_type="application/pdf", headers=headers)
    conditional = get_conditional_response(request, etag=etag, last_modified=last_modified, response=baseline)
    if conditional is not baseline:
        file.close()
        return conditional
    value = request.headers.get("Range", "")
    if request.headers.get("If-Range", etag) not in {etag, headers["Last-Modified"]}:
        value = ""
    start, end, status = _byte_range(value, stat.st_size)
    if status == 416:
        file.close()
        headers["Content-Range"] = f"bytes */{stat.st_size}"
        return HttpResponse(status=416, headers=headers)
    if status == 206:
        headers["Content-Range"] = f"bytes {start}-{end - 1}/{stat.st_size}"
    headers["Content-Length"] = str(end - start)
    if request.method == "HEAD":
        file.close()
        return HttpResponse(status=status, content_type="application/pdf", headers=headers)
    chunks_type = _AsyncPdfChunks if isinstance(request, ASGIRequest) else _SyncPdfChunks
    return StreamingHttpResponse(chunks_type(file, start, end), status=status, content_type="application/pdf", headers=headers)
