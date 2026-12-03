import asyncio
import errno
import os
import stat
import sys
import tempfile
import threading
import time
import unittest
from base64 import b64decode
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from app import core as core_module
from app.comment_assets import download_asset
from app.core import Core
from app.disk_guard import DiskGuard, DiskLowError
from app.maintenance import LeaseRegistry
from app.playback import PlaybackCache
from tests.test_audit_fixes import StreamResponse, downloader_for, fetch_file
from tests.test_playback import streams


WORK = '1234567890123456789'
ITEM = {'id': WORK, 'type': '视频', 'downloads': 'https://media.example/video'}
IMAGE = b'\x89PNG\r\n\x1a\nimage'
GALLERY_PNG = b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAAAAAA6fptVAAAACklEQVR4nGNgAAAAAgABSK+kcQAAAABJRU5ErkJggg==')
GALLERY_SECOND_PNG = b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAAAAAA6fptVAAAACklEQVR4nGP4DwABAQEAsTj2FAAAAABJRU5ErkJggg==')
GALLERY = {'id': WORK, 'type': '图集', 'downloads': ['https://media.example/first', 'https://media.example/second']}


class AssetGateway:
    requests = 0

    @asynccontextmanager
    async def stream(self, *args, **kwargs):
        self.requests += 1
        yield StreamResponse(200, IMAGE, {'content-type': 'image/png', 'content-length': str(len(IMAGE))})


class DurabilityTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.data, self.media = self.root / 'data', self.root / 'media'
        self.data.mkdir()
        self.media.mkdir()
        self.free = 100 * 1024**3
        self.guard = DiskGuard(self.data, self.media,
                              usage_probe=lambda _: SimpleNamespace(free=self.free, total=100 * 1024**3))
        self.leases = LeaseRegistry()

    def download_core(self, response=None):
        core = Core(self.data, self.media, disk_guard=self.guard, leases=self.leases)
        core.ready = True
        downloader = downloader_for(response or StreamResponse(200, b'complete'))
        destination = self.media / '作品' / WORK / f'{WORK}.mp4'
        part = destination.parent.parent / '.cloudrift-transfer' / f'.{destination.name}.part'

        async def run(self_, items, **kwargs):
            return await fetch_file(self_, destination, destination)

        self.enterContext(patch.object(type(downloader), 'run', run))
        core.parser = SimpleNamespace(downloader=downloader)
        return core, downloader, destination, part

    def download_gallery(self):
        core = Core(self.data, self.media, disk_guard=self.guard, leases=self.leases)
        core.ready = True
        downloader = downloader_for(StreamResponse(200, GALLERY_SECOND_PNG, {'Content-Type': 'image/png'}))
        downloader.recorder.has_id = AsyncMock(return_value=False)
        directory = self.media / '作品' / WORK
        directory.mkdir(parents=True, exist_ok=True)

        async def run(self_, items, **kwargs):
            tasks = []
            name = directory / WORK
            await self_.download_image(tasks, WORK, WORK, items[0], set(), name, name)
            count = SimpleNamespace(downloaded_image=set())
            return all([await self_.request_file(*task, count, Mock()) for task in tasks])

        self.enterContext(patch.object(type(downloader), 'run', run))
        core.parser = SimpleNamespace(downloader=downloader)
        return core, downloader, directory / f'{WORK}_1.png', directory / f'{WORK}_2.png'

    async def test_legacy_gallery_first_page_is_preserved_and_second_page_downloads(self):
        core, downloader, first, second = self.download_gallery()
        first.write_bytes(GALLERY_PNG)
        os.utime(first, (1, 1))
        original = first.stat()
        expected = [path.relative_to(self.media).as_posix() for path in (first, second)]

        self.assertEqual(await core.download(GALLERY.copy()), expected)
        self.assertEqual(await core.download(GALLERY.copy()), expected)
        self.assertEqual(first.read_bytes(), GALLERY_PNG)
        self.assertTrue(os.path.samestat(original, first.stat()))
        self.assertEqual(first.stat().st_mtime_ns, original.st_mtime_ns)
        self.assertEqual(second.read_bytes(), GALLERY_SECOND_PNG)
        self.assertEqual([call.args[:2] for call in downloader.client.request.await_args_list],
                         [('GET', GALLERY['downloads'][1])])

    async def test_legacy_gallery_rejects_invalid_bytes_or_incomplete_transfer(self):
        core, downloader, first, second = self.download_gallery()
        stage, _ = core_module._prepare_transfer(self.media, first.parent)
        for content, trace in (
            (b'', None),
            (b'not an image', None),
            (GALLERY_PNG[:-12], None),
            (GALLERY_PNG, first.with_name(f'.{first.name}.part')),
            (GALLERY_PNG, stage / f'.{first.stem}.jpeg.part'),
            (GALLERY_PNG, stage / f'.{first.stem}.jpeg.part.resume'),
            (GALLERY_PNG, stage / f'.{first.name}.1.2.pending.owner'),
        ):
            with self.subTest(size=len(content), trace=trace and trace.name):
                first.write_bytes(content)
                if trace:
                    trace.touch()
                    self.addCleanup(trace.unlink, missing_ok=True)
                with self.assertRaises(RuntimeError):
                    await core.download(GALLERY.copy())
                self.assertEqual(first.read_bytes(), content)
                self.assertFalse(second.exists())
                if trace:
                    self.assertTrue(trace.exists())
                    trace.unlink()
        downloader.client.request.assert_not_awaited()

    async def test_write_and_flush_enospc_preserve_leased_part_and_never_publish(self):
        from aiofiles.threadpool.binary import AsyncBufferedIOBase

        quota = OSError(getattr(errno, 'EDQUOT', errno.ENOSPC), 'injected')
        windows = OSError('injected')
        windows.winerror = 112
        for method, error in (('write', OSError(errno.ENOSPC, 'injected')),
                              ('flush', OSError(errno.ENOSPC, 'injected')),
                              ('write', quota), ('flush', windows)):
            with self.subTest(method=method, error=error):
                core, downloader, destination, part = self.download_core()

                async def failed(*_):
                    self.assertTrue(part.exists())
                    self.assertTrue(self.leases.is_leased(part))
                    raise error

                with patch.object(AsyncBufferedIOBase, method, failed), self.assertRaises(DiskLowError) as ctx:
                    await core.download(ITEM.copy())
                self.assertEqual(ctx.exception.mount_label, 'media')
                self.assertTrue(part.exists())
                self.assertFalse(self.leases.is_leased(part))
                self.assertFalse(destination.exists())
                downloader.recorder.update_id.assert_not_awaited()

    async def test_failed_file_fsync_and_unverified_final_are_never_success(self):
        core, downloader, destination, part = self.download_core()
        with patch('src.downloader.download.os.fsync', side_effect=OSError(errno.EIO, 'injected')):
            with self.assertRaises(RuntimeError):
                await core.download(ITEM.copy())
        self.assertEqual(part.read_bytes(), b'complete')
        self.assertFalse(destination.exists())
        downloader.recorder.update_id.assert_not_awaited()
        destination.write_bytes(b'half')
        restarted, downloader, _, _ = self.download_core()
        with self.assertRaises(RuntimeError):
            await restarted.download(ITEM.copy())
        downloader.client.request.assert_not_awaited()
        self.assertEqual(destination.read_bytes(), b'half')

    async def test_published_identity_can_be_reused_but_changed_bytes_are_not_adopted(self):
        core, _, destination, _ = self.download_core()
        files = await core.download(ITEM.copy())
        restarted, downloader, _, _ = self.download_core()
        self.assertEqual(await restarted.download(ITEM.copy()), files)
        downloader.client.request.assert_not_awaited()
        destination.write_bytes(b'changed!')
        with self.assertRaises(RuntimeError):
            await restarted.download(ITEM.copy())

    def fail_final_receipt_fsync(self, destination):
        flush = core_module.fsync_file_and_parent

        def full_disk(fd):
            if destination.is_file() and stat.S_ISREG(os.fstat(fd).st_mode):
                raise OSError(errno.ENOSPC, 'injected receipt fsync failure')
            return flush(fd)

        return patch('app.core.fsync_file_and_parent', side_effect=full_disk)

    async def test_receipt_enospc_after_media_publish_can_be_completed_on_retry(self):
        core, downloader, destination, part = self.download_core()
        with self.fail_final_receipt_fsync(destination), self.assertRaises(DiskLowError):
            await core.download(ITEM.copy())
        self.assertEqual(destination.read_bytes(), b'complete')
        downloader.recorder.update_id.assert_not_awaited()

        restarted, downloader, _, _ = self.download_core()
        self.assertEqual(await restarted.download(ITEM.copy()), [destination.relative_to(self.media).as_posix()])
        downloader.client.request.assert_not_awaited()
        self.assertFalse(part.exists())
        self.assertEqual(await restarted.download(ITEM.copy()), [destination.relative_to(self.media).as_posix()])

    async def test_receipt_recovery_rejects_changed_bytes_even_with_restored_mtime(self):
        core, _, destination, _ = self.download_core()
        with self.fail_final_receipt_fsync(destination), self.assertRaises(DiskLowError):
            await core.download(ITEM.copy())
        info = destination.stat()
        destination.write_bytes(b'changed!')
        os.utime(destination, ns=(info.st_atime_ns, info.st_mtime_ns))

        restarted, downloader, _, _ = self.download_core()
        with self.assertRaises(RuntimeError):
            await restarted.download(ITEM.copy())
        downloader.client.request.assert_not_awaited()
        self.assertEqual(destination.read_bytes(), b'changed!')

    async def test_managed_resume_reuses_only_the_same_strong_etag_and_length(self):
        prefix = StreamResponse(200, b'old-', {'Content-Length': '8', 'ETag': '"revision-1"'})
        core, downloader, destination, part = self.download_core(prefix)
        with self.assertRaises(RuntimeError):
            await core.download(ITEM.copy())
        self.assertEqual(part.read_bytes(), b'old-')

        downloader.client.request.return_value = StreamResponse(
            206, b'data', {'Content-Range': 'bytes 4-7/8', 'ETag': '"revision-2"'})
        with self.assertRaises(RuntimeError):
            await core.download(ITEM.copy())
        self.assertEqual(downloader.client.request.call_args.kwargs['headers']['Range'], 'bytes=4-')
        self.assertFalse(destination.exists())

        downloader.client.request.return_value = prefix
        with self.assertRaises(RuntimeError):
            await core.download(ITEM.copy())
        downloader.client.request.return_value = StreamResponse(
            206, b'data', {'Content-Range': 'bytes 4-7/8', 'ETag': '"revision-1"'})
        await core.download(ITEM.copy())
        self.assertEqual(destination.read_bytes(), b'old-data')

    async def test_managed_resume_without_validator_does_not_append(self):
        core, downloader, destination, part = self.download_core(
            StreamResponse(200, b'old-', {'Content-Length': '8'}))
        with self.assertRaises(RuntimeError):
            await core.download(ITEM.copy())
        self.assertEqual(part.read_bytes(), b'old-')
        downloader.client.request.return_value = StreamResponse(200, b'new-data')
        await core.download(ITEM.copy())
        self.assertEqual(downloader.client.request.call_args.kwargs['headers']['Range'], 'bytes=0-')
        self.assertEqual(destination.read_bytes(), b'new-data')

    async def test_write_time_guard_blocks_after_response_started(self):
        test = self

        class LateDiskLow(StreamResponse):
            async def aiter_content(self, size=None):
                test.free = 0
                yield self.body

        core, downloader, destination, part = self.download_core(LateDiskLow(200, b'complete'))
        with self.assertRaises(DiskLowError):
            await core.download(ITEM.copy())
        self.assertEqual(part.read_bytes(), b'')
        self.assertFalse(destination.exists())
        self.assertFalse(self.leases.is_leased(part))
        downloader.recorder.update_id.assert_not_awaited()

    async def test_service_close_preserves_user_empty_folders(self):
        from src.application import TikTokDownloader

        app = TikTokDownloader(service_mode=True, embedded=True, settings_root=self.data,
                               egress_gateway=object(), egress_purposes=object())
        app.embedded = False  # Exercise the CLI cleanup branch independently of embedded settings.
        folder = self.media / 'user-empty'
        folder.mkdir()
        app.parameter = SimpleNamespace(folder_mode=True, ROOT=self.media, root=self.media,
                                        close_client=AsyncMock(), logger=SimpleNamespace(info=lambda *a: None, close=lambda: None))
        with patch.object(app.database, '__aexit__', AsyncMock()):
            core = Core(self.data, self.media)
            core.app = app
            await core.close()
        self.assertTrue(folder.is_dir())

    async def save_asset(self, gateway):
        return await download_asset('unused', self.data, 1024, gateway=gateway, disk_guard=self.guard, leases=self.leases)

    async def test_comment_assets_low_before_request_and_enospc_at_fsync(self):
        gateway = AssetGateway()
        self.free = 0
        with self.assertRaises(DiskLowError):
            await self.save_asset(gateway)
        self.assertEqual(gateway.requests, 0)
        self.free = 100 * 1024**3
        staging = self.data / 'comment-assets-staging'

        def fail(_):
            part, = staging.glob('*.tmp')
            self.assertTrue(self.leases.is_leased(part))
            raise OSError(errno.ENOSPC, 'injected')

        with patch('app.maintenance.os.fsync', fail), self.assertRaises(DiskLowError):
            await self.save_asset(gateway)
        self.assertEqual(list(staging.iterdir()), [])
        self.assertEqual(list((self.data / 'comment-assets').iterdir()), [])

    async def test_comment_asset_cancel_keeps_lease_until_writer_exits(self):
        entered, release = threading.Event(), threading.Event()
        fsync = os.fsync
        seen = []

        def gated(fd):
            if not entered.is_set():
                part, = (self.data / 'comment-assets-staging').glob('*.tmp')
                seen.append(part)
                entered.set()
                if not release.wait(5):
                    raise RuntimeError('test writer did not release')
            fsync(fd)

        with patch('app.maintenance.os.fsync', gated):
            task = asyncio.create_task(self.save_asset(AssetGateway()))
            try:
                self.assertTrue(await asyncio.to_thread(entered.wait, 3))
                task.cancel()
                await asyncio.sleep(0)
                self.assertTrue(self.leases.is_leased(seen[0]))
            finally:
                release.set()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertFalse(self.leases.is_leased(seen[0]))
        self.assertFalse(seen[0].exists())

    async def test_playback_grace_and_active_leases_protect_startup_parts(self):
        with patch.dict(os.environ, {'APP_GC_MIN_AGE_S': '60'}):
            cache = PlaybackCache(self.data / 'cache', leases=self.leases)
        part_paths = [cache.root / (str(n)*64 + '.part.mp4') for n in (1, 2, 3)]
        for part in part_paths:
            cache._reserve_part(part, [])
        for part in part_paths[1:]:
            os.utime(part, (time.time() - 172800,) * 2)
        with self.leases.lease(part_paths[1]):
            await asyncio.to_thread(cache._inventory)
        self.assertTrue(part_paths[0].exists())
        self.assertTrue(part_paths[1].exists())
        self.assertFalse(part_paths[2].exists())
        await cache.shutdown()

    async def test_playback_low_space_and_shutdown_clean_part_and_reap_child(self):
        cache = PlaybackCache(self.data / 'cache', disk_guard=self.guard, leases=self.leases)
        source = self.media / 'source.mp4'
        source.write_bytes(b'original')
        part = cache.target(source).with_suffix('.part.mp4')
        process_started = asyncio.Event()
        children = []

        async def encode(*_):
            self.assertTrue(self.leases.is_leased(part))
            proc = await cache._spawn_process(
                sys.executable, '-c', 'import sys, time; sys.stdout.buffer.write(b"x"*1000000); time.sleep(60)',
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
            children.append(proc)
            await proc.stdout.read(1)
            process_started.set()
            try:
                await proc.wait()
            finally:
                await cache._reap_process(proc)

        with patch.object(cache, 'probe', AsyncMock(return_value=streams())), patch.object(cache, 'encode', encode):
            self.free = 0
            await cache.prepare(source)
            await asyncio.gather(*list(cache.jobs.values()))
            self.assertEqual((await cache.prepare(source))['status'], 'failed')
            self.assertFalse(part.exists())
            self.free = 100 * 1024**3
            await cache.prepare(source, retry=True)
            await asyncio.wait_for(process_started.wait(), 5)
            await cache.shutdown(timeout_s=5)
        self.assertTrue(children and children[0].returncode is not None)
        self.assertFalse(self.leases.is_leased(part))
        self.assertFalse(part.exists())
        self.assertIsNone(cache.ready(source))

    async def test_ffmpeg_disk_quota_does_not_retry_in_software(self):
        cache = PlaybackCache(self.data / 'cache', disk_guard=self.guard, leases=self.leases)
        source = self.media / 'source.mp4'
        source.write_bytes(b'original')
        self.addAsyncCleanup(cache.shutdown)
        cache.hardware = True
        cache.qsv_requested = False
        proc = Mock(returncode=1)
        proc.stdout.readline = AsyncMock(return_value=b'')
        proc.stderr.read = AsyncMock(side_effect=[b'Could not write: disk quota ', b'exceeded', b''])
        proc.wait = AsyncMock()
        with patch.object(cache, 'probe', AsyncMock(return_value=streams())), \
                patch.object(cache, '_probe_vaapi', AsyncMock(return_value=True), create=True), \
                patch('app.playback.asyncio.create_subprocess_exec', AsyncMock(return_value=proc)) as spawn:
            await cache.prepare(source)
            await asyncio.gather(*list(cache.jobs.values()))
            self.assertIn('空间不足', (await cache.prepare(source))['message'])
            self.assertEqual(spawn.await_count, 1)
            self.assertIn('h264_vaapi', spawn.await_args.args)
        self.assertTrue(self.guard.snapshot()['disk_low'])
        self.assertEqual(list(cache.root.glob('*.part.mp4')), [])
        self.assertIsNone(cache.ready(source))

    async def test_playback_file_fsync_failure_never_publishes(self):
        from app.maintenance import fsync_file_and_parent

        cache = PlaybackCache(self.data / 'cache', disk_guard=self.guard, leases=self.leases)
        source = self.media / 'source.mp4'
        source.write_bytes(b'original')
        self.addAsyncCleanup(cache.shutdown)
        part = cache.target(source).with_suffix('.part.mp4')
        size = len(b'converted')

        async def encode(_, temporary, record):
            temporary.write_bytes(b'converted')

        def sync(fd):
            if os.fstat(fd).st_size == size:
                self.assertTrue(self.leases.is_leased(part))
                raise OSError(errno.EIO, 'injected')
            fsync_file_and_parent(fd)

        with patch.object(cache, 'probe', AsyncMock(return_value=streams())), patch.object(cache, 'encode', encode), \
                patch('app.playback.fsync_file_and_parent', sync):
            await cache.prepare(source)
            await asyncio.gather(*list(cache.jobs.values()))
        self.assertEqual((await cache.prepare(source))['status'], 'failed')
        self.assertFalse(part.exists())
        self.assertFalse(self.leases.is_leased(part))
        self.assertIsNone(cache.ready(source))
