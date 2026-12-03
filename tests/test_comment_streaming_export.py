import asyncio
import csv
import io
import json
import os
import subprocess
import tempfile
import unittest
import zipfile
from collections import namedtuple
from pathlib import Path
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.responses import FileResponse
from fastapi.testclient import TestClient

from app.auth_routes import Authentication
from app.disk_guard import DiskGuard, DiskLowError
from app.maintenance import LeaseRegistry
from app.store import Store


WORK = '7000000000000000007'
KEY = 'test-streaming-_V9!7'
ASSET = 'a' * 64
IMAGE = b'\x89PNG\r\n\x1a\nimage'
FORMULAS = ('=cmd', '+cmd', '-cmd', '@cmd', '\tcmd', '\rcmd', '  =cmd')


class ExportFixture:

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = Store(self.root, preset_token=KEY)
        self.store.save_work({'id': WORK, 'desc': 'local work', 'type': '视频'}, ['video.mp4'])
        self.exports = self.root / 'comment-exports'
        self.exports.mkdir(exist_ok=True)
        (self.root / 'comment-assets').mkdir(exist_ok=True)
        self.leases = LeaseRegistry()

    def comments(self, count):
        def values():
            for n in range(count, 0, -1):
                yield (WORK, f'{2*n:06}', '' if n == 1 else '000002',
                       '' if n == 1 else '000002', '', FORMULAS[(n - 1) % len(FORMULAS)],
                       '评论😀', n, 0, 0, '', '')
        with self.store.connect() as db:
            db.executemany('INSERT INTO comments VALUES (?,?,?,?,?,?,?,?,?,?,?,?)', values())

    def asset(self, asset_id, relative, *, status='saved', comment_id='000002'):
        with self.store.connect() as db:
            db.execute("""INSERT INTO comment_assets(id,work_id,comment_id,kind,source_url,relative_path,status)
                VALUES (?,?,?,'image','https://example.invalid/?token=private',?,?)""",
                       (asset_id, WORK, comment_id, relative, status))

    def exporter(self, **limits):
        from app.comment_export import CommentExporter, ExportLimits
        return CommentExporter(self.store, leases=self.leases, limits=ExportLimits(**limits))

    def payload(self, exporter, fmt):
        with exporter.prepare(WORK, fmt) as file:
            self.assertTrue(self.leases.is_leased(file.path))
            return file.read()

    def assert_clean(self):
        self.assertEqual(list(self.exports.iterdir()), [])

class ExportTests(ExportFixture, unittest.TestCase):
    def test_thousands_of_rows_in_all_formats_from_bounded_keyset_pages(self):
        self.comments(2601)
        image = self.root / 'comment-assets' / 'one.png'
        image.write_bytes(IMAGE)
        self.asset(ASSET, 'comment-assets/one.png')
        self.asset('b' * 64, 'comment-assets/one.png', comment_id='000004')
        self.asset('c' * 64, '', status='pending')
        exporter = self.exporter(batch_size=500)
        original = exporter.comments.iter_batches
        sizes = []

        def observe(*args, **kwargs):
            for batch in original(*args, **kwargs):
                sizes.append(len(batch))
                yield batch

        with patch.object(exporter.comments, 'iter_batches', side_effect=observe), patch.object(
                self.store, 'comment_snapshot', side_effect=AssertionError('full snapshot')):
            json_bytes = self.payload(exporter, 'json')
            csv_bytes = self.payload(exporter, 'csv')
            zip_bytes = self.payload(exporter, 'zip')
        self.assertEqual(sizes, [500] * 5 + [101] + [500] * 5 + [101] + [500] * 5 + [101])
        doc = json.loads(json_bytes)
        self.assertEqual(doc['status']['total'], 2601)
        self.assertEqual(doc['status']['replies'], 2600)
        self.assertEqual(doc['items'][0]['reply_count'], 2600)
        self.assertFalse(doc['items'][1]['reply_target_missing'])
        self.assertEqual([item['id'] for item in doc['items']], [f'{2*n:06}' for n in range(1, 2602)])
        self.assertEqual(doc['missing_attachments'], [{'comment_id': '000002', 'asset_id': 'c' * 64,
                                                       'status': 'missing'}])
        self.assertNotIn(b'token=private', json_bytes)
        self.assertTrue(csv_bytes.startswith(b'\xef\xbb\xbf'))
        rows = list(csv.DictReader(io.StringIO(csv_bytes.decode('utf-8-sig'), newline='')))
        self.assertEqual(list(rows[0]), ['work_id', 'id', 'root_id', 'reply_to_id', 'reply_to_user',
                                        'nickname', 'text', 'created_at', 'likes', 'first_saved_at',
                                        'last_saved_at', 'attachments'])
        self.assertEqual([row['nickname'] for row in rows[:7]], ["'" + value for value in FORMULAS])
        self.assertEqual(rows[0]['attachments'], 'comment-assets/one.png')
        with zipfile.ZipFile(io.BytesIO(zip_bytes)) as archive:
            self.assertEqual(set(archive.namelist()), {'comments.json', 'comments.csv', 'README.txt', 'assets/one.png'})
            self.assertEqual(archive.getinfo('assets/one.png').compress_type, zipfile.ZIP_STORED)
            self.assertEqual(archive.read('assets/one.png'), IMAGE)
            self.assertEqual(archive.getinfo('comments.json').compress_type, zipfile.ZIP_DEFLATED)
            self.assertEqual(archive.getinfo('comments.csv').compress_type, zipfile.ZIP_DEFLATED)
            zip_doc = json.loads(archive.read('comments.json'))
            self.assertEqual(zip_doc['items'][0]['attachments'][0]['relative_path'], 'assets/one.png')
            self.assertEqual(zip_doc['missing_attachments'], doc['missing_attachments'])
            self.assertIn('missing attachments: ', archive.read('README.txt').decode())
            zip_rows = list(csv.DictReader(io.StringIO(archive.read('comments.csv').decode('utf-8-sig'), newline='')))
            self.assertEqual([row['id'] for row in zip_rows], [row['id'] for row in rows])
            self.assertEqual(zip_rows[0]['attachments'], 'assets/one.png')
        self.assert_clean()

    def test_batches_release_reads_and_exclude_concurrent_inserts(self):
        from app.comment_store import CommentStore
        self.comments(4)
        reader = CommentStore(self.store)
        window = reader.export_window(WORK)
        batches = reader.iter_batches(WORK, batch_size=2, window=window)
        self.assertEqual([item['id'] for item in next(batches)], ['000002', '000004'])
        with self.store.connect() as db:
            for new_id in ('000001', '000005', '000010'):
                db.execute("""INSERT INTO comments SELECT work_id,?,root_id,reply_to_id,reply_to_user,nickname,
                              text,created_at,likes,platform_reply_count,first_saved_at,last_saved_at
                              FROM comments WHERE work_id=? AND id='000004'""", (new_id, WORK))
        with self.store.connect() as db:
            self.assertEqual(tuple(db.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()), (0, 0, 0))
        self.assertEqual([item['id'] for batch in batches for item in batch], ['000006', '000008'])
        self.assertEqual([item['id'] for batch in reader.iter_batches(WORK, root_id='000002', batch_size=2)
                          for item in batch], ['000001', '000004', '000005', '000006', '000008', '000010'])
        self.assertEqual([item['id'] for item in reader.page(WORK, '000002', 0, 2)['items']], ['000008', '000006'])

    def test_zip_and_json_reject_linked_and_traversing_attachments(self):
        self.comments(1)
        outside = self.root / 'outside'
        outside.mkdir()
        private = outside / 'private.png'
        private.write_bytes(b'PRIVATE OUTSIDE')
        assets = self.root / 'comment-assets'
        link = assets / 'link.png'
        try:
            link.symlink_to(private)
            relative = 'comment-assets/link.png'
        except OSError:
            if os.name != 'nt':
                raise
            # Windows can create a real directory reparse point without symlink privileges.
            subprocess.run(['powershell.exe', '-NoLogo', '-NoProfile', '-NonInteractive', '-Command',
                            "New-Item -ItemType Junction -Path 'comment-assets/linked' -Target 'outside' "
                            '| Out-Null'], cwd=self.root, check=True, capture_output=True)
            self.addCleanup((assets / 'linked').rmdir)
            relative = 'comment-assets/linked/private.png'
        self.asset(ASSET, relative)
        self.asset('b' * 64, 'comment-assets/../outside/private.png')
        exporter = self.exporter()
        with zipfile.ZipFile(io.BytesIO(self.payload(exporter, 'zip'))) as archive:
            self.assertEqual(set(archive.namelist()), {'comments.json', 'comments.csv', 'README.txt'})
            zip_doc = json.loads(archive.read('comments.json'))
        json_doc = json.loads(self.payload(exporter, 'json'))
        for doc in (zip_doc, json_doc):
            self.assertEqual([a['status'] for a in doc['items'][0]['attachments']], ['missing', 'missing'])
        self.assert_clean()


    def test_process_wide_admission_includes_open_downloads(self):
        from app.comment_export import ExportBusy
        first, second = self.exporter(), self.exporter()
        with first.prepare(WORK, 'json'), second.prepare(WORK, 'csv'):
            with self.assertRaises(ExportBusy):
                first.prepare(WORK, 'zip')
        self.payload(second, 'zip')
        self.assert_clean()

    def test_byte_limits_for_all_formats_and_zip_working_files(self):
        from app.comment_export import ExportLimit
        self.comments(10)
        for fmt in ('json', 'csv', 'zip'):
            with self.subTest(fmt=fmt), self.assertRaises(ExportLimit):
                self.exporter(max_bytes=256).prepare(WORK, fmt)
            self.assert_clean()
        zip_payload = self.payload(self.exporter(), 'zip')
        self.assertLess(len(zip_payload), 3000)
        with self.assertRaises(ExportLimit):
            self.exporter(max_bytes=3000).prepare(WORK, 'zip')
        self.assert_clean()

    def test_entry_budget_includes_attachments(self):
        from app.comment_export import ExportLimit
        self.comments(2)
        self.asset(ASSET, '', status='pending')
        with self.assertRaises(ExportLimit):
            self.exporter(batch_size=1, max_entries=2).prepare(WORK, 'zip')
        self.assert_clean()
        combo = json.loads(self.payload(self.exporter(batch_size=1, max_entries=3), 'json'))
        self.assertEqual(combo['status']['total'], 2)
        self.assert_clean()

    def test_low_disk_rejects_before_creating_files(self):
        from app.comment_export import CommentExporter
        usage = namedtuple('usage', 'total used free')(1024, 1024, 0)
        guard = DiskGuard(self.root, self.root, usage_probe=lambda _: usage)
        exporter = CommentExporter(self.store, leases=self.leases, disk_guard=guard)
        with self.assertRaises(DiskLowError) as exc:
            exporter.prepare(WORK, 'json')
        self.assertEqual(exc.exception.mount_label, 'data')
        self.assert_clean()

    def test_unexpected_serialization_error_releases_all_resources(self):
        exporter = self.exporter()
        with patch.object(exporter.comments, 'iter_batches', side_effect=RuntimeError('test failure')):
            with self.assertRaisesRegex(RuntimeError, 'test failure'):
                exporter.prepare(WORK, 'zip')
        self.assert_clean()
        with exporter.prepare(WORK, 'zip'), exporter.prepare(WORK, 'zip'):
            pass
        self.assert_clean()

    def test_startup_cleanup_is_scoped_and_respects_lease(self):
        from app.comment_export import cleanup_comment_exports
        exporter = self.exporter()
        stale = self.exports / ('export-' + 'a' * 32 + '.json')
        unrelated = self.exports / 'unrelated.json'
        for path in (stale, unrelated):
            path.write_bytes(b'stale')
            os.utime(path, (1, 1))
        with exporter.prepare(WORK, 'zip') as live:
            os.utime(live.path, (1, 1))
            self.assertEqual(cleanup_comment_exports(self.root, leases=self.leases, min_age_seconds=0), 1)
            self.assertTrue(live.path.is_file())
            self.assertTrue(live.read())
        self.assertFalse(stale.exists())
        self.assertTrue(unrelated.exists())


class RouteTests(ExportFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        from app.comment_routes import register_comment_routes
        from app.comment_browser import BrowserCommentService
        from app.comment_batch import CommentBatchService
        from app.comments import CommentService
        self.app = FastAPI()
        self.auth = Authentication(self.store.security_store, ())
        browser = BrowserCommentService(self.store)
        offline = CommentService(self.store, None)
        batch = CommentBatchService(self.store, offline, browser)
        self.export_service = register_comment_routes(
            self.app, store=self.store, auth=self.auth, comments=offline, browser_comments=browser,
            comment_batches=batch, leases=self.leases)
        self.client = TestClient(self.app)
        self.admin = {'Authorization': f'Bearer {KEY}'}
        _, token = self.store.security_store.create_scoped_token('sender-test')
        self.sender = {'Authorization': f'Bearer {token}'}
        self.base = f'/api/works/{WORK}/comments'

    def test_route_permission_list_and_primary_boundary(self):
        for path in (self.base, self.base + '/status', self.base + '/export', '/api/comment-batches/current'):
            with self.subTest(path=path):
                self.assertEqual(self.client.get(path, headers=self.sender).status_code, 403)
        self.assertEqual(self.client.get('/api/comment-accounts', headers=self.sender).status_code, 200)
        self.assertEqual(self.client.post(f'{self.base}/browser', headers=self.sender,
                                          json={'account_role': 'primary', 'allow_primary': True}).status_code, 403)
        with patch.object(self.export_service.comments, 'page', side_effect=AssertionError('status is not a list')):
            self.assertEqual(self.client.get(self.base + '/status', headers=self.admin).status_code, 200)
        with self.export_service.prepare(WORK, 'csv'), self.export_service.prepare(WORK, 'zip'):
            self.assertEqual(self.client.get(self.base + '/export', headers=self.admin).status_code, 429)
        self.assert_clean()

    def test_sender_primary_handoff_needs_matching_token_owner_and_client(self):
        from tests.test_comment_fixtures import setup_comment_accounts

        primary = setup_comment_accounts(self.store)['primary']
        body = {'account_role': 'primary'}
        start = self.base + '/browser'
        self.assertNotEqual(self.client.post(start, headers=self.admin, json=body).status_code, 200)
        session = self.client.post(start, headers=self.admin, json=body | {'allow_primary': True})
        self.assertEqual(session.status_code, 200, session.text)
        token = session.json()['token']
        client_id = 'd' * 32
        claim = self.client.post(f'{start}/{token}/claim', headers=self.sender,
                                 json={'fingerprint': primary, 'client_id': client_id})
        self.assertEqual(claim.status_code, 200, claim.text)
        report = '/api/comment-accounts/blocked'
        identity = {'fingerprint': primary}
        proof = {'X-Cloudrift-Comment-Handoff': token, 'X-Cloudrift-Comment-Client': client_id}
        self.assertEqual(self.client.post(report, headers=self.sender, json=identity).status_code, 403)
        _, other = self.store.security_store.create_scoped_token('other-sender')
        self.assertEqual(self.client.post(report, headers=proof | {'Authorization': f'Bearer {other}'},
                                          json=identity).status_code, 403)
        self.assertEqual(self.client.post(report, headers=self.sender | proof |
                                          {'X-Cloudrift-Comment-Client': 'e' * 32}, json=identity).status_code, 403)
        self.assertEqual(self.client.post(report, headers=self.sender | proof, json=identity).status_code, 200)


    def test_zip_http_ranges_never_reopen_by_path(self):
        with patch.object(FileResponse, '_open_file', side_effect=AssertionError('no path reopen')):
            url = self.base + '/export?format=zip'
            for header, status in (('bytes=bad', 400), ('bytes=99999999-', 416), ('bytes=0-3', 206)):
                with self.subTest(header=header):
                    res = self.client.get(url, headers=self.admin | {'Range': header})
                    self.assertEqual(res.status_code, status)
                    if status == 206:
                        self.assertEqual(res.content, b'PK\x03\x04')
                    self.assert_clean()

    def test_attachment_signature_epoch_and_get_head_range(self):
        self.comments(1)
        (self.root / 'comment-assets' / 'one.png').write_bytes(IMAGE)
        self.asset(ASSET, 'comment-assets/one.png')
        asset_url = self.client.get(self.base, headers=self.admin).json()['items'][0]['attachments'][0]['url']
        path = asset_url.split('?')[0]
        self.assertEqual(self.client.get(path, headers=self.sender).status_code, 403)
        self.assertEqual(self.client.get(asset_url + '&token=forbidden').status_code, 401)
        with patch.object(FileResponse, '_open_file', side_effect=AssertionError('no path reopen')):
            self.assertEqual(self.client.get(asset_url).content, IMAGE)
            self.assertEqual(self.client.head(asset_url).headers['Content-Length'], str(len(IMAGE)))
            self.assertEqual(self.client.get(asset_url, headers={'Range': 'bytes=0-3'}).content, IMAGE[:4])
        epoch = self.store.security_store.current_admin_epoch()
        self.store.security_store.rotate_admin_key(epoch, 'RotatedExport!93')
        self.assertEqual(self.client.get(asset_url).status_code, 401)


class ResponseTests(unittest.IsolatedAsyncioTestCase):
    async def test_normal_disconnect_and_send_failure_close_the_export(self):
        from app.comment_export import CommentExporter, ExportFileResponse
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp))
            exporter = CommentExporter(store)
            for outcome in ('normal', 'disconnect', 'error'):
                with self.subTest(outcome=outcome):
                    handle = exporter.prepare(WORK, 'zip')
                    self.addCleanup(handle.close)
                    response = ExportFileResponse(handle, media_type=handle.media_type, filename=handle.filename)
                    started = asyncio.Event()
                    scope = {'type': 'http', 'method': 'GET', 'headers': [],
                             'extensions': {'http.response.pathsend': {}},
                             'asgi': {'spec_version': '2.3' if outcome == 'disconnect' else '2.4'}}

                    async def send(message):
                        if message['type'] == 'http.response.start':
                            started.set()
                        else:
                            self.assertEqual(message['type'], 'http.response.body')
                            if outcome == 'disconnect':
                                await asyncio.Future()
                            elif outcome == 'error':
                                raise OSError('client closed')

                    async def receive():
                        await started.wait()
                        return {'type': 'http.disconnect'}

                    if outcome == 'error':
                        with self.assertRaises(OSError):
                            await response(scope, receive, send)
                    else:
                        await asyncio.wait_for(response(scope, receive, send), 2)
                    self.assertTrue(handle.closed)
                    self.assertFalse(handle.path.exists())
