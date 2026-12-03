import os
import sqlite3
import sys
import tempfile
import threading
import unittest
from collections import Counter
from contextlib import closing, contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from app import legacy
from app.core import Core
from app.legacy import LegacyIndex
from app.main import JobService
from app.store import Store
from tests.test_backend import FakeCore


STAMP = '2025-12-01T12:30:00'
WORK_ID = '7000000000000000007'


def item(work_id=WORK_ID, **kwargs):
    return {'id': work_id, 'uid': '123', 'create_time': STAMP,
            'type': '视频', 'downloads': 'https://example.invalid/media', **kwargs}


class Fixture:
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.media = self.root / 'media'
        self.old = self.root / 'legacy'
        self.media.mkdir()
        self.old.mkdir()
        self.store = Store(self.root / 'data')
        self.core = FakeCore(self.media)
        self.service = JobService(self.store, self.core, self.media, self.old)

    def original(self, name='2025-12-01 12.30.00-视频-作者-旧作品.mp4', content=b'legacy'):
        path = self.old / 'UID123_作者_发布作品' / name
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(content)
        return path

    def symlink(self, path, target):
        try:
            path.symlink_to(target)
        except OSError as exc:
            self.skipTest(f'当前账号不能创建符号链接（{exc.winerror if os.name == "nt" else exc.errno}）')


class LocalAuditTests(Fixture, unittest.IsolatedAsyncioTestCase):
    async def audit(self, items):
        batch = getattr(self.service, 'audit_saved', None)
        self.assertTrue(callable(batch), '下载前核对缺少批处理入口')
        return await batch(items)

    async def test_large_author_matches_individual_results_and_stats_shared_path_once(self):
        present = self.media / 'shared.mp4'
        present.write_bytes(b'download')
        original = self.original()
        index = LegacyIndex(self.store, self.old)
        index.scan()
        originals = sorted(self.store.library()['items'], key=lambda work: work['id'])
        requested = [item(str(7000000000000000001 + i)) for i in range(435)]
        self.store.save_works([(work, ['shared.mp4']) for work in requested[:430]])
        self.store.save_work(requested[430], ['missing.mp4'])
        direct_before_alias = requested[0]['id']
        with self.store.connect() as db:
            db.execute('INSERT INTO work_aliases VALUES (?,?)', (direct_before_alias, 'legacy-stale'))
        counts, io_under_lock, statements = Counter(), [], []
        real_stat, real_connect = Path.stat, self.store.connect

        def stat_file(path, *args, **kwargs):
            if path in {present, original}:
                counts[path] += 1
                if self.service.database_lock.locked():
                    io_under_lock.append(path)
            return real_stat(path, *args, **kwargs)

        @contextmanager
        def traced(*args, **kwargs):
            with real_connect(*args, **kwargs) as db:
                db.set_trace_callback(statements.append)
                yield db

        with patch.object(Path, 'stat', stat_file), patch.object(self.store, 'connect', traced):
            results = await self.audit(requested)
        self.assertEqual(results, [True] * 431 + [False] * 4)
        self.assertEqual(io_under_lock, [])
        self.assertEqual(counts, {present: 1, original: 2})  # Initial claim and final check, both before commit.
        self.assertLess(sum(s.lstrip().upper().startswith(('SELECT', 'WITH')) for s in statements), 55)
        self.assertEqual(self.store.work(requested[430]['id'])['id'], requested[430]['id'])
        with self.store.connect() as db:
            linked = db.execute('SELECT work_id FROM work_aliases WHERE id=?', (requested[430]['id'],)).fetchone()
        self.assertEqual(linked[0], originals[0]['id'])
        with self.store.connect() as db:
            db.execute('DELETE FROM work_aliases WHERE id=?', (requested[430]['id'],))
        sample = [0, *range(428, len(requested))]
        self.assertEqual([(await self.audit([requested[i]]))[0] for i in sample],
                         [results[i] for i in sample])

    async def test_incomplete_gallery_remains_unsaved_and_old_record_allows_missing_file(self):
        self.original('2025-12-01 12.30.00-图集-作者-一张_1.jpeg')
        LegacyIndex(self.store, self.old).scan()
        gallery = item(type='图集', downloads=['1', '2'])
        self.assertEqual(await self.audit([gallery]), [False])
        self.original('未知时间.mp4')
        LegacyIndex(self.store, self.old).scan()
        different_date = item(create_time='2025-12-02T12:30:00')
        missing_id = '7000000000000000008'
        with closing(sqlite3.connect(self.old / 'DouK-Downloader.db')) as db, db:
            db.execute('CREATE TABLE download_data(ID TEXT PRIMARY KEY)')
            db.execute('INSERT INTO download_data VALUES (?)', (missing_id,))
        failed, missing = await self.audit([different_date, item(missing_id, create_time=different_date['create_time'])])
        self.assertIsInstance(failed, RuntimeError)
        self.assertFalse(missing)

    async def test_missing_empty_and_escaping_media_is_not_accepted(self):
        outside = self.root / 'outside.mp4'
        outside.write_bytes(b'original')
        (self.media / 'empty.mp4').touch()
        jobs = [item(str(7000000000000000001 + i)) for i in range(3)]
        self.store.save_works(zip(jobs, [['missing.mp4'], ['empty.mp4'], ['../outside.mp4']]))
        LegacyIndex(self.store, self.old).scan()
        self.assertEqual(await self.audit(jobs), [False] * len(jobs))

    async def test_escaping_file_symlink_is_not_accepted(self):
        outside = self.root / 'outside.mp4'
        outside.write_bytes(b'original')
        self.symlink(self.media / 'linked.mp4', outside)
        self.store.save_work(item(), ['linked.mp4'])
        LegacyIndex(self.store, self.old).scan()
        self.assertEqual(await self.audit([item()]), [False])

    async def test_alias_inserted_during_probe_is_not_overwritten(self):
        original = self.original()
        LegacyIndex(self.store, self.old).scan()
        local_id = self.store.library()['items'][0]['id']
        real_stat, other_id = Path.stat, '7000000000000000008'

        def claim_from_another_writer(path, *args, **kwargs):
            info = real_stat(path, *args, **kwargs)
            if path == original:
                self.store.link_work(other_id, local_id)
            return info

        with patch.object(Path, 'stat', claim_from_another_writer):
            self.assertEqual(await self.audit([item()]), [False])
        self.assertIsNone(self.store.work(WORK_ID))
        self.assertEqual(self.store.work(other_id)['id'], local_id)

    async def test_busy_audit_checks_at_most_one_slice_at_once(self):
        gate = getattr(legacy, 'ForegroundPlaybackGate', None)
        self.assertTrue(callable(gate))
        gate = gate()
        gate.mark_active(5)
        self.service.is_foreground_busy = gate.is_foreground_busy
        requested = [item(str(7000000000000000001 + i)) for i in range(17)]
        (self.media / 'shared.mp4').write_bytes(b'video')
        self.store.save_works((work, ['shared.mp4']) for work in requested)
        slice_lengths = []
        probe = self.service._probe_audit_slice

        def track_slice(entries, *args):
            slice_lengths.append(len(entries))
            return probe(entries, *args)

        with patch.object(self.service, '_probe_audit_slice', track_slice):
            self.assertEqual(await self.audit(requested), [True] * 17)
        self.assertEqual(slice_lengths, [8, 8, 1])

    async def test_post_download_does_not_reuse_audit_snapshot(self):
        target = self.media / 'video.mp4'
        target.write_bytes(b'video')
        self.store.save_work(item(), [target.name])
        self.assertEqual(await self.audit([item()]), [True])
        target.write_bytes(b'')
        with self.assertRaises(RuntimeError):
            self.service.verify_download(item(), [target.name])

    async def test_candidate_change_during_probe_never_links_stale_row(self):
        original = self.original()
        LegacyIndex(self.store, self.old).scan()
        indexed = self.store.library()['items'][0]
        real_stat = Path.stat
        changed = threading.Event()

        def stat_file(path, *args, **kwargs):
            result = real_stat(path, *args, **kwargs)
            if path == original and not changed.is_set():
                self.store.save_work(item(indexed['id']), ['2025-12-01 12.30.00-视频-作者-稍后已移走.mp4'])
                changed.set()
            return result

        with patch.object(Path, 'stat', stat_file):
            self.assertEqual(await self.audit([item()]), [False])
        self.assertTrue(changed.is_set())
        self.assertIsNone(self.store.work(WORK_ID))

    async def test_alias_target_disappearing_after_probe_is_not_linked(self):
        original = self.original()
        LegacyIndex(self.store, self.old).scan()
        probe = self.service._probe_audit_slice

        def remove_after_probe(*args):
            decisions = probe(*args)
            original.unlink()
            return decisions

        with patch.object(self.service, '_probe_audit_slice', remove_after_probe):
            self.assertEqual(await self.audit([item()]), [False])
        self.assertIsNone(self.store.work(WORK_ID))

    async def test_retry_discards_file_probe_cache_after_snapshot_changes(self):
        original = self.original()
        LegacyIndex(self.store, self.old).scan()
        commit = self.store.commit_audit

        def change_snapshot(*args):
            if original.exists():
                original.unlink()
                self.store.set_setting('legacy_scan', {'status': 'completed', 'scan_id': 'new-generation'})
            return commit(*args)

        with patch.object(self.store, 'commit_audit', change_snapshot):
            self.assertEqual(await self.audit([item()]), [False])
        self.assertIsNone(self.store.work(WORK_ID))

    async def test_candidate_remains_invisible_to_new_and_legacy_reads_until_final_check(self):
        self.original()
        LegacyIndex(self.store, self.old).scan()
        real_check = self.service._changed_alias_files
        observed = []

        def check(candidates, mount):
            with self.store.connect(read_only=True) as reader:
                legacy_result = reader.execute('SELECT work_id FROM work_aliases WHERE id=?', (WORK_ID,)).fetchone()
            observed.append((self.store.work(WORK_ID), legacy_result))
            return real_check(candidates, mount)

        with patch.object(self.service, '_changed_alias_files', check):
            self.assertEqual(await self.audit([item()]), [True])
        self.assertTrue(observed)
        self.assertTrue(all(current is None and old is None for current, old in observed), observed)
        self.assertIsNotNone(self.store.work(WORK_ID))

    async def test_final_identity_change_never_commits_an_alias(self):
        original = self.original()
        LegacyIndex(self.store, self.old).scan()
        real_check = self.service._changed_alias_files

        def replace_before_check(*args):
            replacement = original.with_suffix('.new')
            replacement.write_bytes(b'legacy')
            replacement.replace(original)
            return real_check(*args)

        with patch.object(self.service, '_changed_alias_files', replace_before_check):
            self.assertEqual(await self.audit([item()]), [False])
        self.assertIsNone(Store(self.store.root).work(WORK_ID))


class LegacyScanTests(Fixture, unittest.TestCase):
    def test_empty_mount_failure_preserves_previous_rows(self):
        source = self.original()
        index = LegacyIndex(self.store, self.old)
        index.scan()
        source.unlink()
        index.scan()
        self.assertEqual(index.state['status'], 'failed')
        self.assertEqual(self.store.legacy_count(), 1)

    def test_cancellation_during_scan_does_not_prune_old_rows(self):
        source = self.original()
        index = LegacyIndex(self.store, self.old)
        index.scan()
        source.unlink()
        self.original('2025-12-02 12.30.00-视频-作者-新作品.mp4')
        cancel = getattr(index, 'cancel', None)
        self.assertTrue(callable(cancel), '重扫未提供取消入口')
        original_walk = legacy.directory_works

        def cancel_during_scan(*args):
            for record in original_walk(*args):
                cancel()
                yield record

        with patch.object(legacy, 'directory_works', cancel_during_scan):
            index.scan()
        self.assertEqual(index.state['status'], 'interrupted')
        self.assertIn('旧作品', {work['description'] for work in self.store.library()['items']})

    def test_partial_gallery_batch_is_invisible_until_successful_generation_switch(self):
        title = '2025-12-01 12.30.00-图集-作者-旧画册'
        self.original(title + '_1.jpeg', b'first')
        second = self.original(title + '_2.jpeg', b'second')
        index = LegacyIndex(self.store, self.old)
        index.scan()
        persisted = self.store.library()['items'][0]
        self.assertEqual(len(persisted['files']), 2)
        second.unlink()
        self.original('2025-12-02 12.30.00-视频-作者-新作品.mp4')
        save = self.store.save_legacy_scan_batch
        visible = []

        def stop_after_batch(records, state):
            save(records, state)
            if records:
                visible.append(self.store.library()['items'])
                index.cancel()

        with patch.object(self.store, 'save_legacy_scan_batch', stop_after_batch):
            index.scan()
        self.assertEqual(index.state['status'], 'interrupted')
        self.assertEqual(visible, [[persisted]])
        self.assertEqual(self.store.library()['items'], [persisted])
        second.write_bytes(b'second')
        index.stopped.clear()
        index.scan()
        self.assertEqual(index.state['status'], 'completed')
        self.assertEqual(self.store.work(persisted['id'])['files'], persisted['files'])
        self.assertEqual(self.store.legacy_count(), 2)

    def test_repeated_scan_request_cannot_start_a_second_worker(self):
        self.original()
        index = LegacyIndex(self.store, self.old)
        entered, release = threading.Event(), threading.Event()
        original_walk = legacy.directory_works
        attempts = []

        def pause_first_scan(*args):
            attempts.append(args[1])
            entered.set()
            release.wait(3)
            yield from original_walk(*args)

        with patch.object(legacy, 'directory_works', pause_first_scan):
            worker = threading.Thread(target=index.scan)
            worker.start()
            try:
                self.assertTrue(entered.wait(3))
                index.scan()
                self.assertEqual(len(attempts), 1)
            finally:
                release.set()
                worker.join(5)
        self.assertFalse(worker.is_alive())
        self.assertEqual(index.state['status'], 'completed')
        self.assertEqual(self.store.legacy_count(), 1)

    def test_mount_change_before_prune_preserves_old_index(self):
        original = self.original()
        index = LegacyIndex(self.store, self.old)
        index.scan()
        original.unlink()
        self.original('2025-12-02 12.30.00-视频-作者-新作品.mp4')
        real_identity = legacy.legacy_mount_identity
        finish = self.store.finish_legacy_scan

        def remount(scan_id, state, validate):
            with patch.object(legacy, 'legacy_mount_identity', lambda root: (*real_identity(root), 'new mount')):
                finish(scan_id, state, validate)

        with patch.object(self.store, 'finish_legacy_scan', remount):
            index.scan()
        self.assertEqual(index.state['status'], 'failed')
        self.assertIn('旧作品', {work['description'] for work in self.store.library()['items']})

    def test_foreground_gate_stays_busy_until_overlapping_streams_exit(self):
        gate = legacy.ForegroundPlaybackGate()
        self.assertTrue(callable(getattr(gate, 'enter', None)), '缺少播放请求进入钩子')
        self.assertTrue(callable(getattr(gate, 'exit', None)), '缺少播放请求结束钩子')
        gate.enter()
        gate.enter()
        gate.exit()
        self.assertTrue(gate.is_foreground_busy())
        gate.exit()
        self.assertFalse(gate.is_foreground_busy())

    def test_foreground_playback_reduces_scan_slice_size(self):
        gate_type = getattr(legacy, 'ForegroundPlaybackGate', None)
        self.assertTrue(callable(gate_type), '重扫未提供前台播放信号')
        for index in range(160):
            self.original(f'2025-12-01 12.30.00-视频-作者-作品{index}.mp4')
        gate = gate_type()
        gate.mark_active(10)
        index = LegacyIndex(self.store, self.old, is_foreground_busy=gate.is_foreground_busy)
        batches = []
        real_write = self.store.save_legacy_scan_batch

        def write(records, state):
            if records:
                batches.append(len(records))
            return real_write(records, state)

        with patch.object(self.store, 'save_legacy_scan_batch', write):
            index.scan()
        self.assertEqual(index.state['status'], 'completed')
        self.assertEqual(sum(batches), 160)
        self.assertLessEqual(max(batches), 64)

    def test_startup_does_not_walk_cache_or_attachment_tree(self):
        cache = self.store.root / 'playback-cache'
        cache.mkdir()
        nested = cache / 'unrelated.mp4'
        nested.write_bytes(b'keep')
        real_stat, seen = Path.stat, []

        def stat_file(path, *args, **kwargs):
            if path == nested:
                seen.append(path)
            return real_stat(path, *args, **kwargs)

        with patch.object(Path, 'stat', stat_file), patch.object(
                Path, 'rglob', side_effect=AssertionError('启动不得递归遍历缓存')):
            Store(self.store.root)
        self.assertEqual(seen, [])

    def test_sensitive_database_symlink_is_not_followed(self):
        outside = self.root / 'outside.sqlite3'
        outside.write_bytes(b'leave untouched')
        root = self.root / 'linked-data'
        root.mkdir()
        self.symlink(root / 'library.sqlite3', outside)
        before = outside.stat().st_mode
        with self.assertRaisesRegex(RuntimeError, '异常|符号链接'):
            Store(root)
        self.assertEqual(outside.stat().st_mode, before)
        self.assertEqual(outside.read_bytes(), b'leave untouched')


class PublishTests(Fixture, unittest.IsolatedAsyncioTestCase):
    async def test_stage_creation_is_anchored_to_the_checked_library_directory(self):
        import subprocess

        from app.core import _TRANSFER_DIR, _prepare_transfer

        library = self.media / '作品'
        library.mkdir()
        displaced = self.media / 'displaced'
        outside = self.root / 'outside'
        outside.mkdir()
        mkdir_path, mkdir_fd = Path.mkdir, os.mkdir
        attempted = False

        def substitute():
            nonlocal attempted
            attempted = True
            try:
                library.rename(displaced)
            except PermissionError:
                return  # The verified Windows directory handle prevents the exchange.
            if os.name == 'nt':
                subprocess.run(['cmd', '/c', 'mklink', '/J', str(library), str(outside)],
                               check=True, capture_output=True)
            else:
                library.symlink_to(outside, target_is_directory=True)

        def path_mkdir(path, *args, **kwargs):
            if path.name == _TRANSFER_DIR and not attempted:
                substitute()
            return mkdir_path(path, *args, **kwargs)

        def fd_mkdir(path, *args, **kwargs):
            if Path(path).name == _TRANSFER_DIR and not attempted:
                substitute()
            return mkdir_fd(path, *args, **kwargs)

        try:
            with patch.object(Path, 'mkdir', path_mkdir), patch.object(os, 'mkdir', fd_mkdir):
                try:
                    _prepare_transfer(self.media, library / WORK_ID)
                except (OSError, RuntimeError):
                    pass
            self.assertTrue(attempted)
            self.assertFalse((outside / _TRANSFER_DIR).exists())
        finally:
            if displaced.exists():
                library.rmdir() if os.name == 'nt' else library.unlink()
                displaced.rename(library)

    @unittest.skipUnless(os.name == 'nt', 'Windows source-path rename')
    async def test_windows_publish_moves_the_validated_file_not_a_replacement(self):
        from app.core import _prepare_transfer, _publish_download

        directory = self.media / '作品' / WORK_ID
        directory.mkdir(parents=True)
        stage, identity = _prepare_transfer(self.media, directory)
        staged = stage / (WORK_ID + '.mp4')
        partial = stage / ('.' + staged.name + '.part')
        partial.write_bytes(b'validated payload')
        replacement = stage / 'different.part'
        replacement.write_bytes(b'unrelated payload')
        opened = partial.stat()
        lstat = Path.lstat

        def replace_after_stat(path, *args, **kwargs):
            result = lstat(path, *args, **kwargs)
            if path == partial and replacement.exists():
                replacement.replace(partial)
            return result

        with patch.object(Path, 'lstat', replace_after_stat):
            _publish_download(self.media, directory, stage, identity, partial, staged, opened)
        self.assertEqual((directory / staged.name).read_bytes(), b'validated payload')

    @unittest.skipUnless(sys.platform == 'linux', 'Linux descriptor-relative publication')
    async def test_linux_publish_never_links_a_replacement_of_the_open_partial(self):
        from app.core import _prepare_transfer, _publish_download

        directory = self.media / '作品' / WORK_ID
        directory.mkdir(parents=True)
        stage, identity = _prepare_transfer(self.media, directory)
        staged = stage / (WORK_ID + '.mp4')
        partial = stage / ('.' + staged.name + '.part')
        partial.write_bytes(b'validated payload')
        displaced = stage / 'displaced'
        opened = partial.stat()
        link = os.link

        def replace_before_link(*args, **kwargs):
            partial.rename(displaced)
            partial.write_bytes(b'unrelated payload')
            return link(*args, **kwargs)

        with patch.object(os, 'link', replace_before_link), patch.object(
                os, 'supports_dir_fd', os.supports_dir_fd | {replace_before_link}):
            with self.assertRaisesRegex(RuntimeError, '无法安全发布.*已保留原件'):
                _publish_download(self.media, directory, stage, identity, partial, staged, opened)
        self.assertEqual((directory / staged.name).read_bytes(), b'validated payload')
        self.assertEqual(displaced.read_bytes(), b'validated payload')
        self.assertEqual(partial.read_bytes(), b'unrelated payload')

    async def test_core_uses_controlled_opener_for_vendored_stage_writes(self):
        from aiofiles import threadpool
        from tests.test_audit_fixes import StreamResponse, downloader_for, fetch_file

        core = Core(self.root, self.store.root, self.media)
        core.ready = True
        downloader = downloader_for(StreamResponse(200, b'complete'))
        final = self.media / '作品' / WORK_ID / (WORK_ID + '.mp4')
        final.parent.mkdir(parents=True)

        async def run(self, items, **kwargs):
            return await fetch_file(self, final, final)

        type_ = type(downloader)
        core.parser = SimpleNamespace(downloader=downloader)
        opener = Mock(wraps=threadpool.sync_open)
        with patch.object(type_, 'run', run), patch.object(threadpool, 'sync_open', opener):
            self.assertEqual(await core.download(item()), [final.relative_to(self.media).as_posix()])
        self.assertEqual(final.read_bytes(), b'complete')
        self.assertEqual(opener.call_count, 1)
        self.assertTrue(callable(opener.call_args.kwargs['opener']), '暂存文件必须由受控打开器取得句柄')

    async def test_controlled_open_rejects_shared_inode_before_truncating(self):
        from app.core import _open_stage_file, _prepare_transfer

        final = self.media / '作品' / WORK_ID
        stage, identity = _prepare_transfer(self.media, final)
        original = self.media / 'original.mp4'
        original.write_bytes(b'original')
        partial = stage / f'.{WORK_ID}.mp4.part'
        os.link(original, partial)
        with self.assertRaisesRegex(RuntimeError, '临时文件异常'):
            with open(partial, 'wb', opener=lambda path, flags: _open_stage_file(stage, identity, path, flags)):
                self.fail('多硬链接不允许用于暂存')
        self.assertEqual(original.read_bytes(), b'original')
        self.assertEqual(partial.read_bytes(), b'original')

    async def run_download(self, action):
        async def delete_id(_):
            pass

        class Downloader:
            recorder = SimpleNamespace(delete_id=delete_id)

            async def request_file(self, url, temp, actual):
                part = actual.with_name('.' + actual.name + '.part')
                part.write_bytes(b'new')
                self.save_file(part, actual)
                return True

            async def run(self, items, **kwargs):
                return await action(self)

            @staticmethod
            def save_file(cache, actual):
                cache.replace(actual)

        core = Core(self.root, self.store.root, self.media)
        core.ready = True
        core.parser = SimpleNamespace(downloader=Downloader())
        sys_path = Path('vendor/TikTokDownloader').resolve()
        with patch.object(sys, 'path', [str(sys_path), *sys.path]):
            return await core.download(item())

    async def test_preexisting_empty_original_is_not_replaced(self):
        final = self.media / '作品' / WORK_ID / (WORK_ID + '.mp4')
        final.parent.mkdir(parents=True)
        final.touch()

        async def action(downloader):
            return await downloader.request_file('url', final, final)

        with self.assertRaisesRegex(RuntimeError, '冲突|原件'):
            await self.run_download(action)
        self.assertEqual(final.read_bytes(), b'')

    async def test_publish_race_does_not_replace_original(self):
        final = self.media / '作品' / WORK_ID / (WORK_ID + '.mp4')
        final.parent.mkdir(parents=True)

        async def action(downloader):
            final.write_bytes(b'original raced with download')
            return await downloader.request_file('url', final, final)

        with self.assertRaisesRegex(RuntimeError, '冲突|原件'):
            await self.run_download(action)
        self.assertEqual(final.read_bytes(), b'original raced with download')

    async def test_unknown_legacy_part_name_is_not_opened_for_write(self):
        final = self.media / '作品' / WORK_ID / (WORK_ID + '.mp4')
        final.parent.mkdir(parents=True)
        unknown = final.with_name('.' + final.name + '.part')
        unknown.write_bytes(b'unknown provenance')

        async def action(downloader):
            return await downloader.request_file('url', final, final)

        self.assertEqual(await self.run_download(action), [final.relative_to(self.media).as_posix()])
        self.assertEqual(final.read_bytes(), b'new')
        self.assertTrue(unknown.exists(), '未知来源的断点名原件不得被重用或删除')
        self.assertEqual(unknown.read_bytes(), b'unknown provenance')
