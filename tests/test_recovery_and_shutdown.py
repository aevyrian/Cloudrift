import asyncio
import os
import runpy
import shutil
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from app.comments import CommentService
from app.core import DownloadBlocked
from app.disk_guard import DiskGuard, DiskLowError
from app.main import JobService, make_app
from app.store import Store
from test_backend import FakeCore
import test_comment_batch
from test_comment_fixtures import setup_comment_accounts
from test_comments_service import FakeCore as CommentCore
from test_comments_store import item
from test_sender_scopes import KEY


WORK = test_comment_batch.WORK


class RecoveryStoreTests(unittest.TestCase):
    def test_cli_request_drain_and_lifespan_share_shutdown_budget(self):
        for override, drain in ((None, 8), ('11', 11)):
            with self.subTest(override=override), patch.dict(os.environ), patch('app.main.make_app') as make, patch(
                    'uvicorn.run') as run:
                os.environ.pop('APP_REQUEST_DRAIN_TIMEOUT_S', None)
                if override is not None:
                    os.environ['APP_REQUEST_DRAIN_TIMEOUT_S'] = override
                runpy.run_module('app', run_name='__main__')
                self.assertEqual(run.call_args.kwargs.get('timeout_graceful_shutdown'), drain)
                self.assertEqual(make.call_args.kwargs.get('shutdown_budget_s'), 27 - drain)

    def test_repeated_recovery_keeps_due_retry_progress_and_longer_cooldown(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp))
            task = store.create_task(WORK, 'detail')
            due = int(time.time()) - 60
            with store.connect() as db:
                db.execute("UPDATE tasks SET status='downloading',retry_at=?,completed=2,total=4 WHERE id=?",
                           (due, task['id']))
            deadline = time.time() + 600
            store.extend_queue_cooldown(deadline, rate_limited=True)
            store.set_setting('queue_paused', True)
            for _ in range(2):
                store = Store(Path(tmp))
                store.recover(automatic=True, configuration_abandoned=True)
            row = store.task(task['id'])
            self.assertEqual((row['status'], row['pause_source'], row['retry_at'], row['completed'],
                              row['interruption_count']), ('paused', 'global', due, 2, 1))
            self.assertEqual(store.setting('queue_resume_at'), deadline)
            self.assertEqual(store.setting('queue_rate_limit_until'), deadline)

    def test_startup_fences_a_stranded_request_only_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp))
            store.create_task(WORK, 'detail')
            store.claim_task()
            store.recover(automatic=True, configuration_abandoned=True)
            deadline = store.setting('queue_resume_at')
            self.assertGreater(deadline, time.time())
            store.recover(automatic=True, configuration_abandoned=True)
            self.assertEqual(store.setting('queue_resume_at'), deadline)

    def test_finished_batch_token_is_settled_once_across_two_restarts(self):
        fixture = test_comment_batch.CommentBatchTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        batch = fixture.start('core', True)
        with fixture.store.connect() as db:
            db.execute("UPDATE comment_jobs SET operation='finished',integrity='finished-visible',new_comments=6 WHERE work_id=?", (WORK,))
        fixture.service.recover()
        fixture.service.recover()
        current = fixture.service.status()['batch']
        self.assertEqual((current['id'], current['completed'], current['added'], current['interruption_count']),
                         (batch['id'], 1, 6, 1))


class DiskAndShutdownTests(unittest.IsolatedAsyncioTestCase):
    async def test_blocked_disk_pause_write_does_not_delay_gc_or_wal(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app = make_app(root / 'data', root / 'media', core=FakeCore(root / 'media'))
            service, store = app.state.service, app.state.store
            maintenance = app.state.maintenance
            task = store.create_task(WORK, 'detail')
            store.pause_task(task['id'])
            service.pending_disk_pause = task['id']
            service.recovery_done = True
            maintenance.cleaner.interval_s = maintenance.wal.interval_s = 1
            started, released = asyncio.Event(), threading.Event()
            loop = asyncio.get_running_loop()
            pause_task = store.pause_task

            def blocked_pause(*args, **kwargs):
                loop.call_soon_threadsafe(started.set)
                released.wait(5)
                return pause_task(*args, **kwargs)

            scratch = store.root / 'comment-exports' / 'old.zip'
            scratch.parent.mkdir(exist_ok=True)
            with patch.object(store, 'pause_task', side_effect=blocked_pause):
                async with app.router.lifespan_context(app):
                    try:
                        await asyncio.wait_for(started.wait(), 3)
                        last_wal = maintenance.wal.snapshot()['last_run_at'] or 0
                        scratch.write_bytes(b'orphan')
                        os.utime(scratch, (1, 1))

                        async def reclaimed():
                            while scratch.exists() or (maintenance.wal.snapshot()['last_run_at'] or 0) <= last_wal:
                                await asyncio.sleep(.01)

                        await asyncio.wait_for(reclaimed(), 3)
                        self.assertEqual(service.pending_disk_pause, task['id'])
                    finally:
                        released.set()

    async def test_failed_disk_pause_persistence_does_not_block_gc_or_wal(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app = make_app(root / 'data', root / 'media', core=FakeCore(root / 'media'))
            service, store = app.state.service, app.state.store
            task = store.create_task(WORK, 'detail')
            store.pause_task(task['id'])
            scratch = store.root / 'comment-exports' / 'old.zip'
            scratch.parent.mkdir(exist_ok=True)
            scratch.write_bytes(b'orphan')
            os.utime(scratch, (1, 1))
            enabled, attempted = asyncio.Event(), asyncio.Event()
            refresh = service.refresh_disk

            async def refresh_with_pending_pause():
                await enabled.wait()
                service.pending_disk_pause = task['id']
                try:
                    return await refresh()
                finally:
                    attempted.set()

            async def reclaimed():
                await attempted.wait()
                while scratch.exists() or app.state.maintenance.wal.snapshot()['last_run_at'] is None:
                    await asyncio.sleep(.01)

            error = sqlite3.OperationalError('database or disk is full')
            with patch.object(service, 'refresh_disk', side_effect=refresh_with_pending_pause):
                service.recovery_done = True
                async with app.router.lifespan_context(app):
                    with patch.object(store, 'pause_task', side_effect=error):
                        enabled.set()
                        await asyncio.wait_for(reclaimed(), 3)
                        self.assertEqual(service.pending_disk_pause, task['id'])

    async def test_429_is_committed_before_waiting_for_another_transfer_to_stop(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = Store(root / 'data')
            core = FakeCore(root / 'media')
            service = JobService(store, core, root / 'media')
            second = str(int(WORK) + 1)
            sample = (await core.parse(WORK, 'detail'))[0]
            core.parse = AsyncMock(return_value=[sample, dict(sample, id=second)])
            started, draining, released = [asyncio.Event() for _ in range(3)]

            async def transfer(work):
                if work['id'] == WORK:
                    await started.wait()
                    raise DownloadBlocked('HTTP 429')
                started.set()
                try:
                    await asyncio.Future()
                finally:
                    draining.set()
                    await released.wait()

            core.download = transfer
            task = store.create_task(WORK, 'detail')
            worker = asyncio.create_task(service.process_one())
            try:
                await asyncio.wait_for(draining.wait(), 4)
                self.assertGreater(store.setting('queue_resume_at', 0), time.time())
                self.assertGreater(store.setting('queue_rate_limit_until', 0), time.time())
            finally:
                released.set()
                await asyncio.wait_for(worker, 4)
            self.assertEqual(store.task(task['id'])['status'], 'rate_limited')

    async def test_attachment_low_disk_does_not_set_failure_or_spend_budget(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp))
            setup_comment_accounts(store)
            service = CommentService(store, CommentCore())
            service.queue(WORK, account_role='primary', allow_primary=True)
            job = store.comment_claim()
            asset = {'kind': 'image', 'source_url': 'https://example.invalid/a', 'status': 'pending', 'error': ''}
            store.comment_commit_page(WORK, job['token'], [item('111', attachments=[asset])],
                                      {'cursor': 1, 'root_done': True, 'replies': []}, 1, 0)
            before = store.comment_job(WORK)
            with patch('app.comment_assets.download_asset', new=AsyncMock(side_effect=DiskLowError('data', 'low_watermark', 1, 2))):
                self.assertFalse(await service.step())
            self.assertEqual(store.comment_job(WORK), before)
            self.assertEqual(store.comment_next_asset(WORK)['status'], 'pending')

    async def test_disk_pause_keeps_part_and_resumes_only_disk_rows(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = Store(root / 'data')
            media = root / 'media'
            media.mkdir()
            free = 10 * 1024 ** 3
            guard = DiskGuard(store.root, media, usage_probe=lambda _: shutil._ntuple_diskusage(20 * 1024 ** 3, 0, free))
            core = FakeCore(media)
            service = JobService(store, core, media, disk_guard=guard)
            task = store.create_task(WORK, 'detail')
            manual = store.create_task(str(int(WORK) + 1), 'detail')
            store.pause_task(manual['id'])
            part = media / '作品' / '.cloudrift-transfer' / ('.' + WORK + '.tmp.part')
            part.parent.mkdir(parents=True)

            async def fail(_item):
                nonlocal free
                part.write_bytes(b'keep me')
                free = 10
                guard.check_space('media')

            core.download = fail
            await service.process_one()
            row = store.task(task['id'])
            self.assertEqual((row['status'], row['pause_source'], row['retry_at'], row['interruption_count']),
                             ('paused', 'disk_low', 0, 0))
            self.assertEqual(part.read_bytes(), b'keep me')
            self.assertTrue(service.transfer_referenced(part))
            self.assertFalse(await service.refresh_disk())
            self.assertEqual(store.task(task['id'])['status'], 'paused')
            free = 10 * 1024 ** 3
            self.assertTrue(await service.refresh_disk())
            self.assertEqual(store.task(task['id'])['status'], 'queued')
            self.assertTrue(service.transfer_referenced(part))
            self.assertEqual(store.task(manual['id'])['pause_source'], 'manual')

    async def test_ordered_shutdown_drains_download_and_playback_before_core(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            started = asyncio.Event()
            order = []

            class Core(FakeCore):
                async def download(self, item):
                    started.set()
                    try:
                        await asyncio.Event().wait()
                    finally:
                        order.append('download')

                async def close(self):
                    order.append('core')

            app = make_app(root / 'data', root / 'media', token=KEY, core=Core(root / 'media'))
            playback = app.state.playback
            close = playback.close

            async def close_playback():
                order.append('playback')
                await close()

            with patch.object(playback, 'close', side_effect=close_playback):
                async with app.router.lifespan_context(app):
                    task = app.state.store.create_task(WORK, 'detail')
                    await asyncio.wait_for(started.wait(), 4)
            row = app.state.store.task(task['id'])
            self.assertEqual(order, ['download', 'playback', 'core'])
            self.assertEqual((row['status'], row['retry_at'], row['interruption_count']), ('queued', 0, 1))
