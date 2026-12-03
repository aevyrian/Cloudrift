import os
import sqlite3
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Event
from unittest.mock import patch

from app.maintenance import LeaseRegistry, MaintenanceRunner, SafeTempCleaner, WalMaintainer, fsync_file_and_parent


class MaintenanceTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.data, self.media = (self.root / name for name in ('private-data', 'private-media'))
        self.now = float(int(time.time()))
        self.leases = LeaseRegistry()

    def file(self, path, *, elapsed=90):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b'original')
        os.utime(path, (self.now - elapsed, self.now - elapsed))
        return path

    def cleaner(self):
        with patch.dict(os.environ, {'APP_GC_MIN_AGE_S': '60', 'APP_GC_INTERVAL_S': '3600'}):
            return SafeTempCleaner(self.data, self.media, leases=self.leases)

    def test_gc_only_removes_old_unclaimed_files_in_managed_roots(self):
        stage = self.media / '作品' / '.cloudrift-transfer'
        orphan = self.file(stage / 'old.part')
        export = self.file(self.data / 'comment-exports' / 'old.zip')
        asset = self.file(self.data / 'comment-assets-staging' / 'old.tmp')
        leased = self.file(stage / 'leased.part')
        referenced = self.file(stage / 'retry.part')
        fresh = self.file(stage / 'fresh.part', elapsed=60)
        marker = self.file(stage / '.owner')
        work = self.file(self.media / '作品' / '123' / 'original.mp4')
        final_asset = self.file(self.data / 'comment-assets' / 'final.jpg')
        legacy = self.file(self.media / 'legacy' / '.cloudrift-transfer' / 'old.part')
        cleaner = self.cleaner()
        with self.leases.lease(leased):
            stats = cleaner.clean(now=self.now, is_referenced_fn=lambda path: path == referenced)
        self.assertEqual(stats['deleted_files'], 3, {path.name: path.exists() for path in (orphan, export, asset, fresh)})
        self.assertFalse(any(path.exists() for path in (orphan, export, asset)))
        self.assertTrue(all(path.exists() for path in (leased, referenced, fresh, marker, work, final_asset, legacy)))
        self.assertFalse(self.leases.is_leased(leased))
        self.assertNotIn(str(self.root), repr(cleaner.snapshot()))

    def test_gc_does_not_follow_links_or_delete_replaced_identity(self):
        stage = self.media / '.cloudrift-transfer'
        target = self.file(self.media / 'legacy' / 'original.mp4')
        candidate = self.file(stage / 'swap.part')
        replacement = self.file(stage / 'ready.part')
        try:
            os.link(target, stage / 'hardlink.part')
        except (OSError, NotImplementedError):
            pass
        try:
            (stage / 'link.part').symlink_to(target)
        except (OSError, NotImplementedError):
            pass

        def referenced(path):
            if path == candidate:
                replacement.replace(path)
                return False
            return path == replacement

        self.cleaner().clean(now=self.now, is_referenced_fn=referenced)
        self.assertTrue(target.exists())
        self.assertTrue(candidate.exists())
        for name in ('hardlink.part', 'link.part'):
            link = stage / name
            if os.path.lexists(link):
                self.assertTrue(link.exists())

    def test_gc_reference_lookup_does_not_block_leases_or_delete_reclaimed_file(self):
        candidate = self.file(self.data / 'comment-exports' / 'old.zip')
        unrelated = candidate.with_name('another.zip')
        querying, release = Event(), Event()
        cleaner = self.cleaner()

        def referenced(_):
            querying.set()
            if not release.wait(5):
                raise TimeoutError
            return False

        def acquire(path):
            with self.leases.lease(path):
                return self.leases.is_leased(path)

        with ThreadPoolExecutor(max_workers=2) as workers:
            cleaning = workers.submit(cleaner.clean, now=self.now, is_referenced_fn=referenced)
            try:
                self.assertTrue(querying.wait(2))
                self.assertTrue(workers.submit(acquire, unrelated).result(timeout=2))
                self.assertTrue(workers.submit(acquire, candidate).result(timeout=2))
            finally:
                release.set()
            self.assertEqual(cleaning.result(timeout=2)['deleted_files'], 0)
        self.assertTrue(candidate.exists())

    def test_cleaner_fails_closed_when_reference_lookup_is_missing_or_errors(self):
        path = self.file(self.data / 'comment-exports' / 'old.zip')
        cleaner = self.cleaner()
        cleaner.clean(now=self.now)
        self.assertTrue(path.exists())
        cleaner.clean(now=self.now, is_referenced_fn=lambda _: None)
        self.assertTrue(path.exists())

        def unavailable(_):
            raise RuntimeError(str(self.root))
        result = cleaner.clean(now=self.now, is_referenced_fn=unavailable)
        self.assertTrue(path.exists())
        self.assertNotIn(str(self.root), repr(result))

    def test_fsync_accepts_fd_and_path_and_never_hides_file_sync_failure(self):
        path = self.file(self.data / 'f')
        fsync_file_and_parent(path)
        with path.open('rb+') as stream:
            fsync_file_and_parent(stream.fileno(), path.parent)
        with patch('app.maintenance.os.fsync', side_effect=OSError('sync failed')):
            with self.assertRaisesRegex(OSError, 'sync failed'):
                fsync_file_and_parent(path)

    def test_wal_passive_backlog_then_truncate_only_when_idle(self):
        database = self.root / 'private.sqlite3'
        with patch.dict(os.environ, {'APP_WAL_AUTOCHECKPOINT_PAGES': '29',
                                     'APP_WAL_TRUNCATE_MIB': '0',
                                     'APP_WAL_CHECK_INTERVAL_S': '60'}):
            wal = WalMaintainer(database)
        with closing(sqlite3.connect(database)) as writer, closing(sqlite3.connect(database)) as reader:
            writer.execute('PRAGMA journal_mode=WAL')
            wal.configure_connection(writer)
            self.assertEqual(writer.execute('PRAGMA wal_autocheckpoint').fetchone()[0], 29)
            writer.execute('CREATE TABLE example(data BLOB)')
            reader.execute('BEGIN')
            reader.execute('SELECT * FROM example').fetchall()
            writer.execute('INSERT INTO example VALUES (zeroblob(12000))')
            writer.commit()
            first = wal.checkpoint(is_idle_fn=lambda: False)
            self.assertGreater(first['wal_bytes'], 0)
            self.assertGreater(first['log_pages'], first['checkpointed_pages'])
            self.assertEqual(first['consecutive_backlog'], 1)
            self.assertEqual(wal.checkpoint(is_idle_fn=lambda: 'unknown')['truncate_attempts'], 0)
            busy = wal.checkpoint(is_idle_fn=lambda: True)
            self.assertEqual(busy['truncate_attempts'], 1)
            self.assertTrue(busy['busy'])
            self.assertEqual(busy['consecutive_backlog'], 3)
            reader.rollback()
            trimmed = wal.checkpoint(is_idle_fn=lambda: True)
            self.assertEqual(trimmed['wal_bytes'], 0)
            self.assertEqual(trimmed['consecutive_backlog'], 0)
            self.assertEqual(trimmed['truncate_attempts'], 2)
        self.assertNotIn(str(database), repr(wal.snapshot()))

    def test_wal_maintenance_close_does_not_truncate_without_idle_confirmation(self):
        database = self.root / 'private.sqlite3'
        with closing(sqlite3.connect(database)) as writer:
            writer.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, True)
            writer.execute('PRAGMA journal_mode=WAL')
            writer.execute('CREATE TABLE example(data BLOB)')
        path = database.with_name(database.name + '-wal')
        self.assertGreater(path.stat().st_size, 0)
        wal = WalMaintainer(database)
        stats = wal.checkpoint()
        self.assertEqual(stats['truncate_attempts'], 0)
        self.assertGreater(path.stat().st_size, 0)

    def test_runner_respects_intervals_and_does_not_create_missing_database(self):
        database = self.root / 'absent.sqlite3'
        cleaner = self.cleaner()
        p1 = self.file(self.data / 'comment-exports' / 'one.zip', elapsed=1000)
        runner = MaintenanceRunner(cleaner, WalMaintainer(database))
        result = runner.tick(is_referenced_fn=lambda path: False, is_idle_fn=lambda: True)
        self.assertFalse(p1.exists())
        self.assertFalse(database.exists())
        self.assertEqual(result['gc']['deleted_files'], 1)
        p2 = self.file(self.data / 'comment-exports' / 'two.zip', elapsed=1000)
        self.assertEqual(runner.tick(is_referenced_fn=lambda path: False), result)
        self.assertTrue(p2.exists())
        self.assertEqual(runner.snapshot(), result)
