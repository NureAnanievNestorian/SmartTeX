from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from django.test import SimpleTestCase, override_settings

from projects import tinymist_preview_service as preview


class PreviewConnectionTests(SimpleTestCase):
    @override_settings(TINYMIST_PREVIEW_ENABLED=True, TINYMIST_MAX_PREVIEW_SESSIONS=1)
    async def test_busy_slot_reuses_existing_session_and_rejects_another_project(self):
        session = Mock()
        session.is_alive.return_value = True
        with patch.object(preview, "_sessions", {(1, 2): session}), patch.object(preview, "_registry_lock", None):
            with patch("asgiref.sync.sync_to_async", return_value=AsyncMock(return_value=object())):
                self.assertIs(await preview.get_or_create_preview_session(1, 2), session)
                with self.assertRaises(preview.PreviewCapacityError):
                    await preview.get_or_create_preview_session(3, 2)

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
