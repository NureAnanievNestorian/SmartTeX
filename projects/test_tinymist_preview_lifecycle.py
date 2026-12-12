import asyncio
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

from projects import tinymist_preview_service as preview


class PreviewLifecycleTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        preview._sessions.clear()
        preview._registry_lock = None

    async def asyncTearDown(self):
        preview._sessions.clear()
        preview._registry_lock = None

    async def test_restart_after_disconnect_can_acquire_registry_lock(self):
        async def create(*args, **kwargs):
            async with preview._lock():
                return session

        session = object()
        with patch.object(preview, "get_or_create_preview_session", side_effect=create):
            result = await asyncio.wait_for(preview.restart_preview_session(1, 2), timeout=1)
        self.assertIs(result, session)

    async def test_restart_and_cleanup_are_serialized(self):
        started = asyncio.Event()
        release = asyncio.Event()

        class Session:
            project_id = 1
            user_id = 2
            invert_colors = 'auto'
            async def restart(self):
                started.set()
                await release.wait()
            def touch(self):
                pass
            async def stop(self):
                pass

        session = Session()
        session.stop = AsyncMock()
        preview._sessions[(1, 2)] = session
        restart = asyncio.create_task(preview.restart_preview_session(1, 2))
        await started.wait()
        close = asyncio.create_task(preview.close_preview_session(1, 2))
        await asyncio.sleep(0)
        session.stop.assert_not_awaited()
        release.set()
        await asyncio.gather(restart, close)
        session.stop.assert_awaited_once()
        self.assertNotIn((1, 2), preview._sessions)

    async def test_failed_start_stops_process(self):
        from pathlib import Path
        session = preview.TinymistPreviewSession(1, 2, Path('/tmp'), Path('/tmp/main.typ'))
        process = AsyncMock()
        process.returncode = None
        process.stderr = None
        process.terminate = lambda: None
        session.stop = AsyncMock()
        with patch.object(preview.asyncio, 'create_subprocess_exec', AsyncMock(return_value=process)), \
             patch.object(preview, '_wait_until_ready', AsyncMock(side_effect=RuntimeError('failure'))):
            with self.assertRaises(RuntimeError):
                await session.start()
        session.stop.assert_awaited_once()
