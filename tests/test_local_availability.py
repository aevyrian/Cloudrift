import asyncio
import os
import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from fastapi import FastAPI, HTTPException, Request
from fastapi.testclient import TestClient

from app import local_availability, work_lookup
from app.local_availability import LocalAvailability, register_availability_routes
from app.store import Store
from app.work_lookup import lookup_work, lookup_works

IDS = tuple(str(7000000000000000005 + n) for n in range(101))
ALIAS, MISSING, OTHER, FOURTH = IDS[:4]
OLD_ID = 'legacy-example'
OLD_VIDEO = '2025-12-01 12.30.00-视频-博主-旧作品.mp4'
OLD_SLIDE = '2025-12-01 12.30.00-图集-博主-旧作品_1.jpg'
ROUTE = '/api/works/availability'


class AvailabilityTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.media, self.legacy = self.root / 'media', self.root / 'old'
        self.media.mkdir()
        self.legacy.mkdir()
        self.store = Store(self.root / 'data')

    def save(self, work_id, files, kind='视频', **metadata):
        self.store.save_work({'id': work_id, 'type': kind, **metadata}, files)

    def file(self, relative, content=b'media', *, legacy=False):
        path = (self.legacy if legacy else self.media) / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        return path

    def old_records(self, *ids):
        path = self.legacy / 'DouK-Downloader.db'
        with closing(sqlite3.connect(path)) as db, db:
            db.execute('CREATE TABLE download_data(ID TEXT PRIMARY KEY)')
            db.executemany('INSERT INTO download_data VALUES (?)', [(work_id,) for work_id in ids])
        return path

    def availability(self, *ids, **options):
        return asyncio.run(LocalAvailability(self.store, self.media, self.legacy, **options).check(ids))

    def test_direct_id_has_priority_over_even_an_ambiguous_alias(self):
        self.file('new.mp4')
        self.save(ALIAS, ['new.mp4'])
        self.save(OLD_ID, [OLD_VIDEO])
        with self.store.connect() as db:
            db.executemany('INSERT INTO work_aliases VALUES (?,?)', [(ALIAS, OLD_ID), (OTHER, OLD_ID)])
        self.assertEqual(lookup_work(self.store, ALIAS).work_id, ALIAS)
        self.assertEqual(self.availability(ALIAS, OTHER), [
            {'id': ALIAS, 'status': 'saved', 'work_id': ALIAS},
            {'id': OTHER, 'status': 'needs_verification', 'reason': 'ambiguous_alias'},
        ])

    def test_unambiguous_alias_opens_the_local_id(self):
        self.file(OLD_VIDEO, legacy=True)
        self.save(OLD_ID, [OLD_VIDEO])
        self.store.link_work(ALIAS, OLD_ID)
        self.assertEqual(self.availability(ALIAS), [
            {'id': ALIAS, 'status': 'saved', 'work_id': OLD_ID},
        ])

    def test_alias_to_missing_target_is_not_treated_as_no_evidence(self):
        with self.store.connect() as db:
            db.execute('INSERT INTO work_aliases VALUES (?,?)', (ALIAS, OLD_ID))
        self.assertEqual(self.availability(ALIAS), [
            {'id': ALIAS, 'status': 'needs_verification', 'reason': 'alias_target_missing'},
        ])

    def test_old_record_alone_is_not_saved_and_unknown_id_is_not_downloaded(self):
        self.old_records(ALIAS)
        self.file(f'作品/{OTHER}/unindexed.mp4')
        self.assertTrue(lookup_work(self.store, ALIAS, legacy_root=self.legacy).legacy_recorded)
        with patch.object(os, 'walk', side_effect=AssertionError('must not scan')):
            self.assertEqual(self.availability(ALIAS, OTHER), [
                {'id': ALIAS, 'status': 'needs_verification', 'reason': 'legacy_record_only'},
                {'id': OTHER, 'status': 'not_downloaded'},
            ])

    def test_legacy_index_pending_preserves_confirmed_media_record_and_duplicate_order(self):
        self.file('saved.mp4')
        self.save(ALIAS, ['saved.mp4'])
        self.old_records(OTHER)
        ready = False
        service = LocalAvailability(self.store, self.media, self.legacy, legacy_index_ready=lambda: ready)
        ids = [MISSING, ALIAS, OTHER, MISSING]
        with patch.object(os, 'walk', side_effect=AssertionError('must not scan')):
            self.assertEqual(asyncio.run(service.check(ids)), [
                {'id': MISSING, 'status': 'needs_verification', 'reason': 'legacy_index_pending'},
                {'id': ALIAS, 'status': 'saved', 'work_id': ALIAS},
                {'id': OTHER, 'status': 'needs_verification', 'reason': 'legacy_record_only'},
                {'id': MISSING, 'status': 'needs_verification', 'reason': 'legacy_index_pending'},
            ])
            ready = True
            self.assertEqual(asyncio.run(service.check([MISSING])), [{'id': MISSING, 'status': 'not_downloaded'}])

    def test_gallery_requires_all_expected_files_and_trusted_count(self):
        self.file('a.jpg')
        self.save(ALIAS, ['a.jpg', 'b.jpg'], '图集', downloads=['a', 'b'])
        self.file(OLD_SLIDE, legacy=True)
        self.save(OLD_ID, [OLD_SLIDE], '图集')
        self.store.link_work(OTHER, OLD_ID)
        self.save(FOURTH, ['a.jpg'], '图集', downloads=['a', 'b'])
        self.assertEqual(self.availability(ALIAS, OTHER, FOURTH), [
            {'id': ALIAS, 'status': 'needs_verification', 'reason': 'media_missing'},
            {'id': OTHER, 'status': 'needs_verification', 'reason': 'expected_count_unknown'},
            {'id': FOURTH, 'status': 'needs_verification', 'reason': 'media_count_mismatch'},
        ])
        self.file('b.jpg')
        self.assertEqual(self.availability(ALIAS), [{'id': ALIAS, 'status': 'saved', 'work_id': ALIAS}])

    def test_live_manifest_accepts_mixed_media_and_rejects_duplicate_pages(self):
        self.file('first.jpg')
        self.file('second.mp4')
        self.save(ALIAS, ['first.jpg', 'second.mp4'], '实况', downloads=['image', 'clip'])
        self.save(OTHER, ['first.jpg', 'first.jpg'], '图集', downloads=['image', 'image'])
        self.assertEqual(self.availability(ALIAS, OTHER), [
            {'id': ALIAS, 'status': 'saved', 'work_id': ALIAS},
            {'id': OTHER, 'status': 'needs_verification', 'reason': 'manifest_invalid'},
        ])

    def test_zero_byte_and_non_media_files_cannot_be_saved(self):
        self.file('empty.mp4', b'')
        self.file('text.txt')
        self.save(ALIAS, ['empty.mp4'])
        self.save(OTHER, ['text.txt'])
        self.assertEqual(self.availability(ALIAS, OTHER), [
            {'id': ALIAS, 'status': 'needs_verification', 'reason': 'media_empty'},
            {'id': OTHER, 'status': 'needs_verification', 'reason': 'manifest_invalid'},
        ])

    def test_cannot_claim_saved_if_media_cannot_be_opened_for_reading(self):
        path = self.file('private.mp4')
        self.save(ALIAS, ['private.mp4'])
        open_file = os.open

        def deny_open(candidate, flags, **options):
            if Path(candidate) == path or candidate == path.name:
                raise PermissionError('read not allowed')
            return open_file(candidate, flags, **options)

        with patch.object(os, 'open', side_effect=deny_open):
            self.assertEqual(self.availability(ALIAS), [
                {'id': ALIAS, 'status': 'needs_verification', 'reason': 'media_unreadable'},
            ])

    def test_absolute_traversal_and_platform_dependent_paths_are_refused(self):
        outside = self.root / 'outside.mp4'
        outside.write_bytes(b'must not be opened')
        for work_id, path in zip(IDS[:4], ['../outside.mp4', str(outside), r'sub\outside.mp4', 'file.mp4:stream.mp4']):
            self.save(work_id, [path])
        self.assertEqual(self.availability(*IDS[:4]), [
            {'id': work_id, 'status': 'needs_verification', 'reason': 'unsafe_media_path'} for work_id in IDS[:4]
        ])

    def test_final_symlink_or_reparse_point_is_refused_even_inside_mount(self):
        inside = self.file('real/video.mp4')
        link = self.media / 'linked.mp4'
        try:
            link.symlink_to(inside)
        except OSError as exc:
            if getattr(exc, 'winerror', None) != 1314:
                raise
            from _winapi import CreateJunction
            CreateJunction(str(inside.parent), str(link))
        self.save(ALIAS, ['linked.mp4'])
        self.assertEqual(self.availability(ALIAS), [
            {'id': ALIAS, 'status': 'needs_verification', 'reason': 'unsafe_media_path'},
        ])

    def test_parent_symlink_or_windows_junction_cannot_escape_mount(self):
        outside = self.root / 'outside'
        outside.mkdir()
        (outside / 'video.mp4').write_bytes(b'media')
        link = self.media / 'linked-dir'
        if os.name == 'nt':
            from _winapi import CreateJunction
            CreateJunction(str(outside), str(link))
        else:
            link.symlink_to(outside, target_is_directory=True)
        self.save(ALIAS, ['linked-dir/video.mp4'])
        self.assertEqual(self.availability(ALIAS), [
            {'id': ALIAS, 'status': 'needs_verification', 'reason': 'unsafe_media_path'},
        ])

    def test_missing_or_not_directory_mount_is_unknown(self):
        self.media.rmdir()
        self.legacy.rmdir()
        self.legacy.write_bytes(b'not a directory')
        self.save(ALIAS, ['video.mp4'])
        self.assertEqual(self.availability(ALIAS, OTHER), [
            {'id': ALIAS, 'status': 'needs_verification', 'reason': 'media_mount_unavailable'},
            {'id': OTHER, 'status': 'needs_verification', 'reason': 'legacy_mount_unavailable'},
        ])

    def test_bad_legacy_database_does_not_hide_verified_primary_media(self):
        (self.legacy / 'DouK-Downloader.db').write_bytes(b'not a database')
        self.file('video.mp4')
        self.save(ALIAS, ['video.mp4'])
        self.assertEqual(self.availability(ALIAS, OTHER), [
            {'id': ALIAS, 'status': 'saved', 'work_id': ALIAS},
            {'id': OTHER, 'status': 'needs_verification', 'reason': 'legacy_database_unavailable'},
        ])

    def test_file_budget_skips_large_manifest_without_losing_smaller_work(self):
        self.file('a.jpg')
        self.file('b.jpg')
        self.file('c.mp4')
        self.save(ALIAS, ['a.jpg', 'b.jpg'], '图集', downloads=['a', 'b'])
        self.save(OTHER, ['c.mp4'])
        self.assertEqual(self.availability(ALIAS, OTHER, max_files=1), [
            {'id': ALIAS, 'status': 'needs_verification', 'reason': 'check_budget_exceeded'},
            {'id': OTHER, 'status': 'saved', 'work_id': OTHER},
        ])

    def test_stalled_file_checks_time_out_and_do_not_create_unbounded_workers(self):
        self.file('video.mp4')
        self.save(ALIAS, ['video.mp4'])
        stalled = threading.Semaphore(0)
        release = threading.Event()
        real_probe = local_availability._check_file

        def hold_worker(*args):
            stalled.release()
            release.wait(5)
            return real_probe(*args)

        async def check():
            service = LocalAvailability(self.store, self.media, self.legacy, timeout=0.3)
            expected = [{'id': ALIAS, 'status': 'needs_verification', 'reason': 'check_budget_exceeded'}]
            self.assertEqual(await asyncio.gather(service.check([ALIAS]), service.check([ALIAS])), [expected, expected])
            self.assertTrue(stalled.acquire(blocking=False))
            self.assertTrue(stalled.acquire(blocking=False))
            self.assertEqual(await service.check([ALIAS]), expected)
            self.assertFalse(stalled.acquire(blocking=False))

        submitted = []
        submit = local_availability._PROBE_POOL.submit

        def track_submit(*args):
            future = submit(*args)
            submitted.append(future)
            return future

        with patch.object(local_availability, '_check_file', side_effect=hold_worker), patch.object(
            local_availability._PROBE_POOL, 'submit', side_effect=track_submit
        ):
            try:
                asyncio.run(check())
            finally:
                release.set()
                for future in submitted:
                    future.result(timeout=3)

    def test_batch_uses_one_read_only_connection_and_query_per_database(self):
        old_db = self.old_records(OTHER)
        self.save(ALIAS, ['video.mp4'])
        before = {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in (self.store.path, old_db)}
        connect = sqlite3.connect
        connections, queries = [], []

        def trace_connect(path, *args, **kwargs):
            connection = connect(path, *args, **kwargs)
            with self.assertRaisesRegex(sqlite3.OperationalError, 'readonly'):
                connection.execute('CREATE TABLE no_write_allowed (id TEXT)')
            connections.append(str(path))
            connection.set_trace_callback(queries.append)
            return connection

        with patch.object(work_lookup.sqlite3, 'connect', side_effect=trace_connect):
            results = lookup_works(self.store, IDS[:100], legacy_root=self.legacy)
        self.assertEqual(len(results), 100)
        self.assertEqual(results[ALIAS].work_id, ALIAS)
        self.assertTrue(results[OTHER].legacy_recorded)
        self.assertEqual(len(connections), 2)
        self.assertEqual(sum('SELECT' in query for query in queries), 2)
        self.assertEqual(before, {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in before})
        with self.store.connect() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM work_aliases').fetchone()[0], 0)
        with self.assertRaises(ValueError):
            lookup_works(self.store, IDS, legacy_root=self.legacy)

    def test_route_requires_admin_validates_ids_and_returns_ordered_results(self):
        app = FastAPI()

        def authorize(request: Request):
            if request.headers.get('Authorization') != 'Bearer test-admin':
                raise HTTPException(401, 'admin required')

        self.file('video.mp4')
        self.save(ALIAS, ['video.mp4'])
        self.old_records(OTHER)
        register_availability_routes(app, self.store, authorize, media_root=self.media, legacy_root=self.legacy)
        headers = {'Authorization': 'Bearer test-admin'}
        with TestClient(app) as client:
            self.assertEqual(client.post(ROUTE, json={'ids': [ALIAS]}).status_code, 401)
            for invalid in (IDS, [ALIAS] * 101, [], [int(ALIAS)], ['legacy-example'], ['0' * 18], [ALIAS + '\n']):
                with self.subTest(invalid=invalid[:1]):
                    response = client.post(ROUTE, json={'ids': invalid}, headers=headers)
                    self.assertEqual(response.status_code, 422)
            response = client.post(ROUTE, json={'ids': [MISSING, ALIAS, OTHER, ALIAS]}, headers=headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers['cache-control'], 'no-store')
        self.assertEqual(response.json(), {'items': [
            {'id': MISSING, 'status': 'not_downloaded'},
            {'id': ALIAS, 'status': 'saved', 'work_id': ALIAS},
            {'id': OTHER, 'status': 'needs_verification', 'reason': 'legacy_record_only'},
            {'id': ALIAS, 'status': 'saved', 'work_id': ALIAS},
        ]})
