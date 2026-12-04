from unittest.mock import AsyncMock

from django.test import SimpleTestCase, override_settings

from SmartTeX.preview_proxy import is_preview_request, proxy_preview_http


class PreviewProxyTests(SimpleTestCase):
    def test_only_preview_routes_are_forwarded(self):
        for scope_type, path in [
            ("http", "/api/projects/116/typst-preview/"),
            ("http", "/api/projects/116/typst-preview/restart/"),
            ("websocket", "/ws/typst-preview/"),
            ("websocket", "/ws/projects/116/typst-preview/control/"),
        ]:
            self.assertTrue(is_preview_request({"type": scope_type, "path": path}))
        for scope_type, path in [
            ("http", "/"),
            ("http", "/api/projects/116/compile/"),
            ("http", "/api/projects/116/files/nested/typst-preview/notes.md/content/"),
            ("websocket", "/ws/projects/116/tinymist/"),
        ]:
            self.assertFalse(is_preview_request({"type": scope_type, "path": path}))

    @override_settings(TINYMIST_PREVIEW_SOCKET="/tmp/smarttex-preview-test-nonexistent.sock")
    async def test_unavailable_preview_can_fall_back_without_affecting_editor(self):
        scope = {
            "type": "http", "path": "/api/projects/116/typst-preview/", "method": "GET",
            "headers": [(b"accept", b"text/html")],
        }
        receive = AsyncMock(return_value={"type": "http.request", "body": b""})
        send = AsyncMock()
        await proxy_preview_http(scope, receive, send)
        start, body = (call.args[0] for call in send.await_args_list)
        self.assertEqual(start["status"], 503)
        self.assertIn(b"smarttex-preview-capacity", body["body"])
