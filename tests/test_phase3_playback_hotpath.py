import asyncio
import os
import sqlite3
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI, HTTPException, Request
from fastapi.testclient import TestClient

from app.playback import PlaybackCache


INFO = {'streams': [{'codec_type': 'video', 'codec_name': 'hevc', 'pix_fmt': 'yuv420p'}]}


def write_copy(cache, output, content):
    part = output.with_suffix('.part.mp4')
    cache._reserve_part(part, [])
    part.write_bytes(content)
    cache.publish(part, output)
    return output


class CacheHotPathTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.cache = PlaybackCache(self.root / 'cache', limit=10000)
        self.addAsyncCleanup(self.cache.close)
        self.source = self.root / 'original.mp4'
        self.source.write_bytes(b'original')

    def make_copy(self, key, content=b'c'):
        return write_copy(self.cache, self.cache.root / f'{key}.mp4', content)

    async def test_inventory_leaves_unregistered_compat_names_and_timestamps_alone(self):
        final = self.cache.target(self.source)
        part = final.with_suffix('.part.mp4')
        final.write_bytes(b'older application or user file')
        part.write_bytes(b'unregistered temporary-looking file')
        os.utime(final, (10, 10))
        before = final.stat().st_mtime_ns
        await self.cache.wait_index()
        self.assertTrue(part.exists())
        self.assertIsNone(self.cache.ready(self.source))
        self.cache._touch_ready(self.source)
        self.cache._flush_touches()
        self.assertEqual(final.stat().st_mtime_ns, before)
        self.cache.limit = 0
        self.cache.prune(self.cache.root / ('b' * 64 + '.mp4'))
        self.assertEqual(part.read_bytes(), b'unregistered temporary-looking file')
        self.assertEqual(final.read_bytes(), b'older application or user file')

    async def test_conversion_preserves_unknown_destination_and_partial(self):
        output = self.cache.target(self.source)
        part = output.with_suffix('.part.mp4')

        async def encode(path, temporary, record):
            temporary.write_bytes(b'generated')

        with patch.object(self.cache, 'encode', encode):
            for blocker in (output, part):
                with self.subTest(blocker=blocker.name):
                    blocker.write_bytes(b'unregistered')
                    record = {}
                    await self.cache.convert(self.source, output, record)
                    self.assertIn('error', record)
                    self.assertEqual(blocker.read_bytes(), b'unregistered')
                    blocker.unlink()

    async def test_publication_rejects_a_destination_created_after_encoding(self):
        output = self.cache.target(self.source)

        async def encode(path, temporary, record):
            temporary.write_bytes(b'generated')

        flush = os.fsync

        def create_collision(fd):
            flush(fd)
            output.write_bytes(b'late unregistered occupant')

        with patch.object(self.cache, 'encode', encode), patch('app.playback.os.fsync', create_collision):
            record = {}
            await self.cache.convert(self.source, output, record)
        self.assertIn('error', record)
        self.assertEqual(output.read_bytes(), b'late unregistered occupant')
        self.assertFalse(output.with_suffix('.part.mp4').exists())

    async def test_inventory_retries_with_backoff_and_prunes_after_recovery(self):
        old = self.make_copy('a' * 64, b'1234')
        newest = self.make_copy('b' * 64, b'5678')
        await self.cache.close()
        restarted = PlaybackCache(self.cache.root, limit=6)
        self.addAsyncCleanup(restarted.close)
        scandir = os.scandir
        attempts = []

        def delayed(path):
            attempts.append(time.monotonic())
            if len(attempts) < 3:
                raise PermissionError('cache directory temporarily unavailable')
            return scandir(path)

        with patch('app.playback.os.scandir', delayed):
            restarted.start()
            try:
                async with asyncio.timeout(4):
                    while old.exists():
                        await asyncio.sleep(.01)
            except TimeoutError:
                self.fail(f'inventory still had not removed the old copy after {len(attempts)} attempts')
        self.assertTrue(newest.exists())
        self.assertEqual(len(attempts), 3)
        self.assertGreater(attempts[1] - attempts[0], .20)
        self.assertGreater(attempts[2] - attempts[1], .45)

    async def test_failed_unlink_retries_without_new_playback_or_publication(self):
        old = self.make_copy('a' * 64, b'1234')
        newest = self.make_copy('b' * 64, b'5678')
        os.utime(old, (10, 10))
        await self.cache.close()
        restarted = PlaybackCache(self.cache.root, limit=6)
        self.addAsyncCleanup(restarted.close)
        remove = restarted._unlink_matching
        attempts = []

        def fail_once(directory, name, *args, **kwargs):
            if name == old.name:
                attempts.append(time.monotonic())
                if len(attempts) == 1:
                    raise PermissionError('cache deletion temporarily denied')
            return remove(directory, name, *args, **kwargs)

        with patch.object(restarted, '_unlink_matching', fail_once):
            restarted.start()
            try:
                async with asyncio.timeout(2):
                    while old.exists():
                        await asyncio.sleep(.01)
            except TimeoutError:
                self.fail(f'old cache still exceeds its quota after {len(attempts)} deletion attempts')
        self.assertTrue(newest.exists())
        self.assertEqual(restarted._bytes, 4)
        self.assertEqual(len(attempts), 2)
        self.assertGreater(attempts[1] - attempts[0], .20)

    async def test_close_cancels_scheduled_eviction_retries(self):
        output = self.make_copy('a' * 64, b'cache')
        await self.cache.wait_index()
        self.cache.limit = 0
        attempts = []

        def deny(*args):
            attempts.append(True)
            raise PermissionError('no delete access until later')

        with patch.object(self.cache, '_unlink_matching', deny):
            self.cache.prune(self.cache.root / ('b' * 64 + '.mp4'))
            await self.cache.close()
            await asyncio.sleep(.3)
        self.assertEqual(attempts, [True])
        self.assertEqual(output.read_bytes(), b'cache')

    async def test_queued_conversion_recovers_a_registered_part_skipped_at_startup(self):
        output = self.cache.target(self.source)
        part = output.with_suffix('.part.mp4')
        self.cache._reserve_part(part, [])
        part.write_bytes(b'interrupted encoding')

        async def encode(path, temporary, record):
            self.assertEqual(temporary.read_bytes(), b'')
            temporary.write_bytes(b'regenerated')

        record = {}
        with patch.object(self.cache, 'encode', encode):
            async with self.cache.encode_lock:
                job = self.cache.jobs[output.stem] = asyncio.create_task(
                    self.cache.convert(self.source, output, record))
                await self.cache.wait_index()
            await job
        self.assertNotIn('error', record)
        self.assertEqual(output.read_bytes(), b'regenerated')
        self.assertFalse(part.exists())

    async def test_another_cache_instance_does_not_reclaim_a_live_encoder_part(self):
        output = self.cache.target(self.source)
        part = output.with_suffix('.part.mp4')
        other = PlaybackCache(self.cache.root)
        self.addAsyncCleanup(other.close)
        writing, release = asyncio.Event(), asyncio.Event()

        async def encode(path, temporary, record):
            temporary.write_bytes(b'active encoder')
            writing.set()
            await release.wait()

        with patch.object(self.cache, 'encode', encode):
            job = asyncio.create_task(self.cache.convert(self.source, output, {}))
            try:
                await asyncio.wait_for(writing.wait(), 2)
                await asyncio.wait_for(other.wait_index(), 2)
                self.assertTrue(part.exists(), 'inventory must not remove an active writer from another instance')
                rival = {}
                await other.convert(self.source, output, rival)
                self.assertIn('error', rival)
                self.assertEqual(part.read_bytes(), b'active encoder')
            finally:
                release.set()
                await job
        self.assertEqual(output.read_bytes(), b'active encoder')

    @unittest.skipIf(os.name == 'nt', 'POSIX directory mode bits')
    async def test_eviction_preserves_file_if_directory_stops_being_private(self):
        output = self.make_copy('a' * 64, b'cache')
        await self.cache.wait_index()
        self.cache.limit = 0
        lookup = self.cache._stat_entry

        def widen_permissions(directory, name):
            result = lookup(directory, name)
            if name == output.name:
                self.cache.root.chmod(0o777)
            return result

        try:
            with patch.object(self.cache, '_stat_entry', widen_permissions):
                self.cache.prune(self.cache.root / ('b' * 64 + '.mp4'))
            self.assertEqual(output.read_bytes(), b'cache')
        finally:
            self.cache.root.chmod(0o700)

    @unittest.skipUnless(os.name == 'nt', 'Windows managed-directory ACL')
    async def test_eviction_preserves_file_if_another_windows_principal_can_write_the_cache(self):
        output = self.make_copy('a' * 64, b'cache')
        await self.cache.wait_index()
        self.cache.limit = 0
        grant = ['icacls', str(self.cache.root)]
        subprocess.run([*grant, '/grant', '*S-1-1-0:(M)'], check=True, capture_output=True)
        try:
            self.cache.prune(self.cache.root / ('b' * 64 + '.mp4'))
            self.assertTrue(output.exists())
            self.assertEqual(output.read_bytes(), b'cache')
        finally:
            subprocess.run([*grant, '/remove:g', '*S-1-1-0'], check=True, capture_output=True)

    async def test_cache_does_not_create_a_directory_through_a_redirected_parent(self):
        unrelated = self.root / 'unrelated'
        unrelated.mkdir()
        link = self.root / 'alias'
        if os.name == 'nt':
            subprocess.run(['cmd', '/c', 'mklink', '/J', str(link), str(unrelated)],
                           check=True, capture_output=True)
        else:
            link.symlink_to(unrelated, target_is_directory=True)
        with self.assertRaises((OSError, ValueError)):
            PlaybackCache(link / 'cache')
        self.assertFalse((unrelated / 'cache').exists())

    async def test_registered_part_is_recovered_without_claiming_an_identical_name(self):
        registered = self.cache.target(self.source).with_suffix('.part.mp4')
        other = self.cache.root / ('b' * 64 + '.part.mp4')
        self.cache._reserve_part(registered, [])
        registered.write_bytes(b'previously written by encoder')
        other.write_bytes(registered.read_bytes())
        stale = time.time() - self.cache._part_min_age - 60
        os.utime(registered, (stale, stale))
        os.utime(other, (stale, stale))
        restarted = PlaybackCache(self.cache.root)
        self.addAsyncCleanup(restarted.close)
        await restarted.wait_index()
        self.assertFalse(registered.exists())
        self.assertEqual(other.read_bytes(), b'previously written by encoder')

    async def test_replaced_registered_copy_is_neither_touched_nor_evicted(self):
        output = self.make_copy(self.cache.target(self.source).stem, b'original-cache')
        await self.cache.wait_index()
        self.cache._touch_ready(self.source)
        replacement = self.cache.root / 'replacement'
        replacement.write_bytes(b'new unregistered occupant')
        os.utime(replacement, (10, 10))
        replacement.replace(output)
        before = output.stat().st_mtime_ns
        self.cache._flush_touches()
        self.cache.limit = 0
        self.cache.prune(self.cache.root / ('b' * 64 + '.mp4'))
        self.assertEqual(output.read_bytes(), b'new unregistered occupant')
        self.assertEqual(output.stat().st_mtime_ns, before)
        self.assertIsNone(self.cache.ready(self.source))

    @unittest.skipIf(os.name == 'nt', 'POSIX directory mode bits')
    async def test_cache_initialization_never_chmods_a_redirected_directory(self):
        root = self.root / 'new-cache'
        unrelated = self.root / 'unrelated'
        unrelated.mkdir(mode=0o755)
        unrelated.chmod(0o755)
        resolve = Path.resolve

        def swap_before_resolution(path, *args, **kwargs):
            if path == root and not path.is_symlink():
                path.rename(path.with_name('displaced'))
                path.symlink_to(unrelated, target_is_directory=True)
            return resolve(path, *args, **kwargs)

        with patch.object(Path, 'resolve', swap_before_resolution):
            try:
                cache = PlaybackCache(root)
            except (OSError, ValueError):
                pass
            else:
                self.addAsyncCleanup(cache.close)
        self.assertEqual(unrelated.stat().st_mode & 0o777, 0o755)

    async def test_hot_hit_does_not_stat_source_again_or_touch_disk(self):
        self.make_copy(self.cache.target(self.source).stem, b'cached')
        real_stat = Path.stat
        tally = 0

        def stat(path, *args, **kwargs):
            nonlocal tally
            if path == self.source:
                tally += 1
            return real_stat(path, *args, **kwargs)

        with patch.object(Path, 'stat', stat), patch('app.playback.os.utime') as utime:
            result = await self.cache.prepare(self.source)
            self.assertEqual(result, {'status': 'ready', 'mode': 'compatible'})
            self.assertEqual(tally, 1)
            utime.assert_not_called()

    async def test_publish_uses_incremental_lru_and_protects_a_leased_copy(self):
        self.cache.start()
        await self.cache.wait_index()
        target = self.cache.target(self.source)
        protected = self.make_copy(target.stem, b'a' * 7000)
        older = self.make_copy('b' * 64, b'b' * 2000)
        with patch('app.playback.os.scandir', side_effect=AssertionError('steady-state directory scan')):
            async with self.cache.lease(self.source) as copy:
                self.assertTrue(copy.path.samefile(protected))
                fresh = self.make_copy('c' * 64, b'c' * 3000)
                self.assertTrue(protected.exists())
                self.assertTrue(fresh.exists())
                self.assertFalse(older.exists())
                newest = self.make_copy('d' * 64, b'd' * 7000)
                self.assertTrue(protected.exists())
                self.assertTrue(newest.exists())
            self.assertFalse(protected.exists())

    async def test_hit_and_publish_work_while_startup_inventory_is_blocked(self):
        legacy = self.make_copy(self.cache.target(self.source).stem, b'a' * 7000)
        await self.cache.close()
        self.cache = PlaybackCache(self.cache.root, limit=10000)
        self.addAsyncCleanup(self.cache.close)
        entered, release = threading.Event(), threading.Event()
        scandir = os.scandir

        def blocked(path):
            entered.set()
            if not release.wait(3):
                raise RuntimeError('test failed to release inventory')
            return scandir(path)

        with patch('app.playback.os.scandir', side_effect=blocked):
            self.cache.start()
            try:
                self.assertTrue(await asyncio.to_thread(entered.wait, 2))
                await asyncio.wait_for(self.cache.prepare(self.source), .5)
                new = self.make_copy('b' * 64, b'b' * 7000)
            finally:
                release.set()
            await self.cache.wait_index()
        self.assertTrue(new.exists())
        self.assertFalse(legacy.exists())

    async def test_twenty_gib_default_with_simulated_large_cache_entries(self):
        cache = PlaybackCache(self.root / 'large-cache')
        inventory = [write_copy(cache, cache.root / (letter * 64 + '.mp4'), b'x') for letter in 'abc']
        await cache.close()
        for age, path in enumerate(inventory, 1):
            os.utime(path, (age, age))
        cache = PlaybackCache(cache.root)
        self.addAsyncCleanup(cache.close)
        real_fstat = os.fstat

        def large(fd):
            info = real_fstat(fd)
            if info.st_size == 1:
                from types import SimpleNamespace

                fields = {key: getattr(info, key) for key in dir(info) if key.startswith('st_')}
                fields['st_size'] = 7 * 1024**3
                return SimpleNamespace(**fields)
            return info

        with patch('app.playback.os.fstat', large):
            await cache.wait_index()
        self.assertEqual(cache.limit, 20 * 1024**3)
        self.assertEqual([path.exists() for path in inventory], [False, True, True])

    async def test_repeated_hits_coalesce_timestamp_write(self):
        output = self.make_copy(self.cache.target(self.source).stem, b'cached')
        old_mtime = output.stat().st_mtime_ns
        with patch('app.playback.os.utime', wraps=os.utime) as utime:
            await self.cache.prepare(self.source)
            await self.cache.prepare(self.source)
            utime.assert_not_called()
            await asyncio.to_thread(self.cache._flush_touches)
            self.assertEqual(utime.call_count, 1)
        self.assertGreaterEqual(output.stat().st_mtime_ns, old_mtime)

    async def test_foreground_cache_hit_never_waits_for_warm_encoder(self):
        self.make_copy(self.cache.target(self.source).stem, b'cached')
        warm = self.root / 'warm.mp4'
        warm.write_bytes(b'warm')
        entered, release = asyncio.Event(), asyncio.Event()

        async def encode(path, part, record):
            entered.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                await release.wait()
                raise

        with patch.object(self.cache, 'probe', AsyncMock(return_value=INFO)), patch.object(self.cache, 'encode', encode):
            await self.cache.prepare(warm, warm=True)
            try:
                await asyncio.wait_for(entered.wait(), 1)
                got = await asyncio.wait_for(self.cache.prepare(self.source), .4)
                self.assertEqual(got['mode'], 'compatible')
            finally:
                release.set()

    async def test_foreground_preempts_unwatched_warm_but_promotes_same_key(self):
        first, second = asyncio.Event(), asyncio.Event()
        warm = self.root / 'warm.mp4'
        warm.write_bytes(b'warm')
        stopped = []

        async def encode(path, part, record):
            if path == warm:
                first.set()
                try:
                    await asyncio.Future()
                finally:
                    stopped.append(path)
            else:
                second.set()
                await asyncio.Future()

        with patch.object(self.cache, 'probe', AsyncMock(return_value=INFO)), patch.object(self.cache, 'encode', encode):
            self.assertEqual((await self.cache.prepare(warm, warm=True))['status'], 'preparing')
            await asyncio.wait_for(first.wait(), 1)
            self.assertEqual((await self.cache.prepare(self.source, warm=True))['status'], 'preparing')
            self.assertEqual((await self.cache.prepare(self.source))['status'], 'preparing')
            await asyncio.wait_for(second.wait(), 1)
            self.assertEqual(stopped, [warm])
            self.assertFalse(self.cache.records[self.cache.target(self.source).stem]['warm'])

    async def test_progressive_stream_drains_tail_appended_at_eof(self):
        from app.playback import run_blocking

        started, finish = asyncio.Event(), asyncio.Event()
        prefix, tail = b'a' * 6000, b'last fragment'

        async def encode(path, part, record):
            part.write_bytes(prefix)
            started.set()
            await finish.wait()
            with part.open('ab') as file:
                file.write(tail)

        async def publish_after_eof(operation, *args, **kwargs):
            result = await run_blocking(operation, *args, **kwargs)
            if not finish.is_set() and (
                (operation.__name__ == '_read_windows_part' and result == (b'', False))
                or (operation.__name__ == 'read' and result == b'')
            ):
                finish.set()
                await asyncio.gather(*list(self.cache.jobs.values()))
            return result

        with patch.object(self.cache, 'probe', AsyncMock(return_value=INFO)), patch.object(self.cache, 'encode', encode):
            await self.cache.prepare(self.source)
            await asyncio.wait_for(started.wait(), 1)
            with patch('app.playback.run_blocking', side_effect=publish_after_eof):
                async def consume():
                    return b''.join([chunk async for chunk in self.cache.stream(self.source)])

                self.assertEqual(await asyncio.wait_for(consume(), 1), prefix + tail)

    async def test_cache_publication_rejects_a_part_hardlinked_to_original(self):
        target = self.cache.target(self.source)
        part = target.with_suffix('.part.mp4')
        part.hardlink_to(self.source)
        try:
            with self.assertRaisesRegex(RuntimeError, '未完整'):
                self.cache.publish(part, target)
            self.assertFalse(target.exists())
            self.assertEqual(self.source.read_bytes(), b'original')
        finally:
            part.unlink()

    async def test_failed_stream_never_reads_from_a_new_attempt_for_the_same_key(self):
        ready, fail, second = asyncio.Event(), asyncio.Event(), asyncio.Event()
        attempts = 0

        async def encode(path, part, record):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                part.write_bytes(b'a' * 6000)
                ready.set()
                await fail.wait()
                raise RuntimeError('GPU failed')
            part.write_bytes(b'b' * 9000)
            second.set()
            await asyncio.Future()

        with patch.object(self.cache, 'probe', AsyncMock(return_value=INFO)), patch.object(self.cache, 'encode', encode):
            await self.cache.prepare(self.source)
            await asyncio.wait_for(ready.wait(), 1)
            stream = self.cache.stream(self.source)
            try:
                self.assertEqual(await anext(stream), b'a' * 6000)
                fail.set()
                await asyncio.gather(*list(self.cache.jobs.values()))
                await self.cache.prepare(self.source, retry=True)
                await asyncio.wait_for(second.wait(), 1)
                with self.assertRaisesRegex(RuntimeError, '未完成'):
                    await asyncio.wait_for(anext(stream), .5)
            finally:
                await stream.aclose()

    async def test_playing_preload_is_not_interrupted_by_another_foreground_request(self):
        warm, requested = asyncio.Event(), asyncio.Event()
        other = self.root / 'other.mp4'
        other.write_bytes(b'other')
        stopped = []

        async def encode(path, part, record):
            try:
                if path == self.source:
                    part.write_bytes(b'v' * 5000)
                    warm.set()
                else:
                    requested.set()
                await asyncio.Future()
            except asyncio.CancelledError:
                stopped.append(path)
                raise

        with patch.object(self.cache, 'probe', AsyncMock(return_value=INFO)), patch.object(self.cache, 'encode', encode):
            await self.cache.prepare(self.source, warm=True)
            await asyncio.wait_for(warm.wait(), 1)
            async with self.cache.lease(self.source) as copy:
                self.assertIsNotNone(copy)
                await self.cache.prepare(other)
                self.assertEqual(stopped, [])
                self.assertFalse(requested.is_set())

    async def test_qsv_is_probed_once_before_use_and_falls_back(self):
        self.cache.hardware = self.cache.qsv_requested = True
        part = self.cache.target(self.source).with_suffix('.part.mp4')
        self.cache._reserve_part(part, [])
        with patch.object(self.cache, '_probe_qsv', AsyncMock(return_value=True)) as probe, patch.object(
            self.cache, '_encode', AsyncMock(side_effect=[RuntimeError('QSV rejected input'), None, None])
        ) as encode:
            await self.cache.encode(self.source, part, {})
            await self.cache.encode(self.source, part, {})
        self.assertEqual(probe.await_count, 1)
        self.assertEqual([c.args[3] for c in encode.await_args_list], ['qsv', False, 'qsv'])

    async def test_vaapi_falls_back_for_this_file_unless_clients_are_reading(self):
        self.cache.hardware = True
        target = self.cache.target(self.source)
        part = target.with_suffix('.part.mp4')
        self.cache._reserve_part(part, [])
        part.write_bytes(b'a' * 5000)

        async def encode(path, temporary, record, hardware):
            if hardware:
                raise RuntimeError('GPU rejected input')
            self.assertEqual(temporary.stat().st_size, 0)
            temporary.write_bytes(b'software-copy')

        with patch.object(self.cache, '_encode', side_effect=encode) as worker:
            active = {'clients': 1}
            with self.assertRaisesRegex(RuntimeError, '重试'):
                await self.cache.encode(self.source, part, active)
            self.assertEqual(worker.call_count, 1)
            self.assertEqual(part.stat().st_size, 5000)
            idle = {'clients': 0}
            await self.cache.encode(self.source, part, idle)
            self.assertEqual([c.args[3] for c in worker.call_args_list], [True, True, False])
            self.assertEqual(part.read_bytes(), b'software-copy')
            self.assertTrue(idle['software'])

    async def test_changed_source_during_fsync_is_not_published(self):
        def change_source(_):
            self.source.write_bytes(b'new and different original')

        async def encode(path, temporary, record):
            temporary.write_bytes(b'copy')

        with patch.object(self.cache, 'probe', AsyncMock(return_value=INFO)), patch.object(
            self.cache, 'encode', encode
        ), patch('app.playback.os.fsync', change_source):
            target = self.cache.target(self.source)
            await self.cache.prepare(self.source)
            await asyncio.gather(*list(self.cache.jobs.values()))
        self.assertFalse(target.exists())
        self.assertIn('发生变化', self.cache.records[target.stem]['error'])


class MediaRouteTests(unittest.TestCase):
    def setUp(self):
        from app.auth_routes import Authentication
        from app.media_routes import register_media_routes
        from app.store import Store

        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.media = self.root / 'media'
        self.media.mkdir()
        self.video = self.media / 'video.mp4'
        self.video.write_bytes(b'0123456789')
        self.cache = PlaybackCache(self.root / 'cache')
        self.calls = []
        self.items = {'12345': {'source': 'download', 'files': ['video.mp4']}}
        self.app = FastAPI()

        def lookup(work_id):
            self.calls.append(work_id)
            return self.items.get(work_id)

        store = Store(self.root / 'data', preset_token='PrivateSample_93!Q3')
        auth = Authentication(store.security_store, ())
        self.headers = {'Authorization': 'Bearer PrivateSample_93!Q3'}

        self.foreground = []
        register_media_routes(self.app, playback=self.cache, lookup_media=lookup, auth=auth, store=store,
                              media_root=self.media, on_foreground_enter=lambda: self.foreground.append('enter'),
                              on_foreground_exit=lambda: self.foreground.append('exit'))
        self.client = self.enterContext(TestClient(self.app))
        self.addCleanup(self.client.portal.call, self.cache.close)

    def test_original_range_and_prepare_each_open_verified_source_once(self):
        write_copy(self.cache, self.cache.target(self.video), b'compatible')
        from app.media_routes import open_regular_file
        real_open = open_regular_file
        tally = []

        def open_file(path, *args, **kwargs):
            if isinstance(path, (str, os.PathLike)) and Path(path) == self.video:
                tally.append(path)
            return real_open(path, *args, **kwargs)

        with patch('app.media_routes.open_regular_file', open_file):
            ready = self.client.get('/api/media/12345/0/playback', headers=self.headers)
            self.assertEqual((ready.json()['status'], ready.json()['mode']), ('ready', 'compatible'))
            self.assertIn('&compatible=true', ready.json()['url'])
            self.assertEqual(ready.headers['cache-control'], 'no-store')
            self.assertEqual(len(tally), 1)
            for suffix, total, body in [('', 10, b'234'), ('?compatible=true', 10, b'mpa')]:
                tally.clear()
                got = self.client.get('/api/media/12345/0' + suffix, headers={**self.headers, 'Range': 'bytes=2-4'})
                self.assertEqual((got.status_code, got.content), (206, body))
                self.assertEqual(got.headers['content-range'], f'bytes 2-4/{total}')
                self.assertEqual(got.headers['referrer-policy'], 'no-referrer')
                self.assertEqual(got.headers['content-type'], 'video/mp4')
                self.assertEqual(len(tally), 1)
        self.assertEqual(self.foreground, ['enter', 'exit'] * 3)

    def test_completed_range_does_not_reopen_the_validated_copy_by_name(self):
        from fastapi.responses import FileResponse

        target = write_copy(self.cache, self.cache.target(self.video), b'0123456789')
        replacement = self.root / 'different.mp4'
        replacement.write_bytes(b'abcdefghij')
        send_range = FileResponse._handle_single_range

        async def after_selection(response, *args):
            if os.name != 'nt':
                replacement.replace(target)
                await send_range(response, *args)
            else:
                # Model a changed name lookup without needing Windows reparse privileges.
                import anyio
                real_open = anyio.open_file

                async def reopen(path, *args, **kwargs):
                    return await real_open(replacement if Path(path) == target else path, *args, **kwargs)

                with patch.object(anyio, 'open_file', reopen):
                    await send_range(response, *args)

        with patch.object(FileResponse, '_handle_single_range', after_selection):
            reply = self.client.get('/api/media/12345/0?compatible=true', headers={**self.headers, 'Range': 'bytes=2-4'})
        self.assertEqual((reply.status_code, reply.content), (206, b'234'))

    def test_authorization_always_runs_and_paths_cannot_escape(self):
        self.assertEqual(self.client.get('/api/media/12345/0?token=', headers=self.headers).status_code, 401)
        self.assertEqual(self.client.get('/api/media/12345/0', headers=self.headers).status_code, 200)
        self.assertEqual(self.client.get('/api/media/12345/0').status_code, 401)
        self.assertEqual(self.client.get('/api/media/12345/0/playback').status_code, 401)
        self.assertEqual(self.calls, ['12345'])
        outside = self.root / 'outside.mp4'
        outside.write_bytes(b'private')
        self.items['12345']['files'] = ['../outside.mp4']
        auth = self.headers
        self.assertEqual(self.client.get('/api/media/12345/0', headers=auth).status_code, 404)
        self.assertEqual(self.client.get('/api/media/12345/-1', headers=auth).status_code, 404)
        self.items['12345']['source'] = 'legacy'
        self.assertEqual(self.client.get('/api/media/12345/0', headers=auth).json()['detail'], '旧库目录未挂载')

    def test_range_response_holds_reference_until_transfer_ends(self):
        from fastapi.responses import FileResponse

        self.cache.limit = 12
        target = write_copy(self.cache, self.cache.target(self.video), b'0123456789')
        self.client.portal.call(self.cache.wait_index)
        new = self.cache.root / ('b' * 64 + '.mp4')
        temp = new.with_suffix('.part.mp4')
        self.cache._reserve_part(temp, [])
        temp.write_bytes(b'x' * 10)
        send_range = FileResponse._handle_single_range

        async def while_sending(response, *args):
            self.assertTrue(response.path.samefile(target))
            await asyncio.to_thread(self.cache.publish, temp, new)
            self.assertTrue(target.exists())
            await send_range(response, *args)

        with patch.object(FileResponse, '_handle_single_range', while_sending):
            reply = self.client.get('/api/media/12345/0?compatible=true', headers={**self.headers, 'Range': 'bytes=2-4'})
        self.assertEqual((reply.status_code, reply.content), (206, b'234'))
        self.assertTrue(new.exists())
        self.assertFalse(target.exists())

    def test_part_published_between_selection_and_first_send_is_not_409_or_empty(self):
        content = b'a' * 6000 + b'last'
        selected = asyncio.Event()
        publish = asyncio.Event()

        async def encode(path, temporary, record):
            temporary.write_bytes(content[:-4])
            selected.set()
            await publish.wait()
            with temporary.open('ab') as stream:
                stream.write(content[-4:])

        async def start():
            await self.cache.prepare(self.video, warm=True)
            await asyncio.wait_for(selected.wait(), 1)

        async def finish():
            publish.set()
            await asyncio.gather(*list(self.cache.jobs.values()))

        stream = self.cache.stream

        async def after_publish(*args, **kwargs):
            await finish()
            async for chunk in stream(*args, **kwargs):
                yield chunk

        with patch.object(self.cache, 'probe', AsyncMock(return_value=INFO)), patch.object(self.cache, 'encode', encode):
            self.client.portal.call(start)
            try:
                with patch.object(self.cache, 'stream', after_publish):
                    response = self.client.get('/api/media/12345/0?compatible=true', headers=self.headers)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.content, content)
                self.assertEqual(response.headers['cache-control'], 'private, no-store')
            finally:
                self.client.portal.call(finish)


class MappingCacheTests(unittest.TestCase):
    def test_lightweight_lookup_preserves_direct_id_and_safe_alias_rules(self):
        from contextlib import closing

        from app.media_routes import lookup_media_row
        from app.store import AmbiguousAliasError, UnverifiableAliasError

        with closing(sqlite3.connect(':memory:')) as db:
            db.executescript("""
                CREATE TABLE works(id TEXT PRIMARY KEY, files TEXT NOT NULL);
                CREATE TABLE work_aliases(id TEXT PRIMARY KEY, work_id TEXT NOT NULL);
                INSERT INTO works VALUES ('direct', '["original.mp4"]'),
                  ('legacy-good', '["2026-10-01 08.00.00-视频-样片.mp4"]'),
                  ('legacy-bad', '["unknown.mp4"]');
                INSERT INTO work_aliases VALUES ('direct', 'missing'), ('alias', 'legacy-good'),
                  ('unverified', 'legacy-bad');
            """)
            self.assertEqual(lookup_media_row(db, 'direct'), {'source': 'download', 'files': ['original.mp4']})
            self.assertEqual(lookup_media_row(db, 'alias')['source'], 'legacy')
            with self.assertRaises(UnverifiableAliasError):
                lookup_media_row(db, 'unverified')
            db.execute("INSERT INTO work_aliases VALUES ('second-id', 'legacy-good')")
            with self.assertRaises(AmbiguousAliasError):
                lookup_media_row(db, 'alias')
            self.assertIsNone(lookup_media_row(db, 'not-found'))

    def test_unconfirmed_version_uses_fresh_read_instead_of_cached_value(self):
        from app.media_routes import MediaLookup

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'main.sqlite3'
            with sqlite3.connect(path) as db:
                db.execute('CREATE TABLE works(path TEXT)')
                db.execute("INSERT INTO works VALUES ('old.mp4')")

            def lookup(conn, _):
                return {'source': 'download', 'files': [conn.execute('SELECT path FROM works').fetchone()[0]]}

            cached = MediaLookup(path, lookup)
            try:
                self.assertEqual(cached('x')['files'], ('old.mp4',))
                with db:
                    db.execute("UPDATE works SET path='changed.mp4'")
                with patch.object(cached, '_data_version', side_effect=sqlite3.DatabaseError):
                    self.assertEqual(cached('x')['files'], ('changed.mp4',))
            finally:
                cached.close()
                db.close()

    def test_alias_changes_and_scan_deletes_invalidate_immediately(self):
        from app.media_routes import MediaLookup

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'main.sqlite3'
            db = sqlite3.connect(path)
            self.addCleanup(db.close)
            db.executescript("""
                CREATE TABLE works(id INTEGER PRIMARY KEY, path TEXT NOT NULL);
                CREATE TABLE work_aliases(id TEXT PRIMARY KEY, work_id INTEGER);
                INSERT INTO works VALUES (1, 'old.mp4'), (2, 'new.mp4');
                INSERT INTO work_aliases VALUES ('x', 1);
            """)
            reads = []

            def lookup(conn, work_id):
                reads.append(work_id)
                path = conn.execute('SELECT path FROM works JOIN work_aliases ON work_id=works.id '
                                    'WHERE work_aliases.id=?', (work_id,)).fetchone()
                return {'source': 'legacy', 'files': [path[0]]} if path else None

            cached = MediaLookup(path, lookup)
            try:
                self.assertEqual(cached('x')['files'], ('old.mp4',))
                self.assertEqual(cached('x')['files'], ('old.mp4',))
                self.assertEqual(reads, ['x'])
                with db:
                    db.execute('UPDATE work_aliases SET work_id=2')
                self.assertEqual(cached('x')['files'], ('new.mp4',))
                with db:
                    db.execute('DELETE FROM works WHERE id=2')
                self.assertIsNone(cached('x'))
                self.assertEqual(reads, ['x', 'x', 'x'])
            finally:
                cached.close()
                db.close()


if __name__ == '__main__':
    unittest.main()
