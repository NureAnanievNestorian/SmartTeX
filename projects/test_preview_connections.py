from pathlib import Path
from unittest.mock import AsyncMock, patch

from django.test import SimpleTestCase

from projects import tinymist_preview_service as preview


class PreviewConnectionTests(SimpleTestCase):
    async def test_only_last_connection_stops_preview(self):
        session = preview.TinymistPreviewSession(1, 2, Path("/tmp"), Path("/tmp/main.typ"))
        session.connections = 2
        with patch.object(preview, "_sessions", {(1, 2): session}), patch.object(preview, "_registry_lock", None):
            with patch.object(session, "stop", AsyncMock()) as stop, patch.object(preview.asyncio, "sleep", AsyncMock()):
                await preview.release_preview_connection(session)
                stop.assert_not_awaited()
                await preview.release_preview_connection(session)
                stop.assert_awaited_once()
                self.assertNotIn((1, 2), preview._sessions)

    async def test_reconnect_during_grace_period_keeps_preview(self):
        session = preview.TinymistPreviewSession(1, 2, Path("/tmp"), Path("/tmp/main.typ"))
        session.connections = 1

        async def reconnect(_seconds):
            session.connections += 1

        with patch.object(preview, "_sessions", {(1, 2): session}), patch.object(preview, "_registry_lock", None):
            with patch.object(session, "stop", AsyncMock()) as stop, patch.object(preview.asyncio, "sleep", reconnect):
                await preview.release_preview_connection(session)
                stop.assert_not_awaited()
                self.assertIs(preview._sessions[(1, 2)], session)
