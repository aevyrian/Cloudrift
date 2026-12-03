import asyncio
import io
import json
import tempfile
import unittest
import zipfile
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient
from fastapi.responses import FileResponse

from app.comment_assets import export_snapshot
from app.main import ExportFileResponse, make_app
from test_comment_fixtures import setup_comment_accounts


WORK = '7000000000000000007'


@asynccontextmanager
async def no_lifespan(app):
    yield


class CommentApiTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.app = make_app(root / 'data', root / 'media', token='test-comments-k_V9!7')
        self.app.router.lifespan_context = no_lifespan
        self.client = TestClient(self.app)
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)
        self.auth = {'Authorization': 'Bearer test-comments-k_V9!7'}
        self.store = self.app.state.store
        self.store.save_work({'id': WORK, 'desc': 'local work', 'type': '视频'}, ['video.mp4'])
        setup_comment_accounts(self.store)
        self.core_body = {'action': 'save', 'account_role': 'primary', 'allow_primary': True}
        self.url = f'/api/works/{WORK}/comments'

    def test_all_comment_routes_require_header_auth_not_query_key(self):
        routes = [('get', self.url), ('post', self.url), ('post', self.url + '/cancel'),
                  ('get', self.url + '/export'), ('get', '/api/comment-assets/' + 'a' * 64)]
        for method, url in routes:
            kwargs = {'json': {'action': 'save'}} if method == 'post' and url == self.url else {}
            with self.subTest(url=url):
                response = getattr(self.client, method)(url, params={'token': 'test-comments-k_V9!7'}, **kwargs)
                self.assertEqual(response.status_code, 401)
                self.assertNotIn('test-comments-k_V9!7', response.text)

    def test_open_only_reads_and_manual_save_does_not_create_media_task(self):
        with patch.object(self.app.state.service.core, 'comment_page', new=AsyncMock()) as network:
            response = self.client.get(self.url, headers=self.auth)
            self.assertEqual(response.status_code, 200)
            data = response.json()
            self.assertTrue(data['can_save'])
            self.assertEqual(data['status']['operation'], 'unsaved')
            self.assertEqual(data['items'], [])
            self.assertIn('no-store', response.headers['cache-control'])
            saved = self.client.post(self.url, headers=self.auth, json=self.core_body)
            self.assertEqual(saved.status_code, 202)
            self.assertEqual(saved.json()['operation'], 'queued')
            self.assertEqual(self.store.tasks(), [])
            network.assert_not_awaited()

    def test_unknown_legacy_work_can_be_read_but_not_captured(self):
        self.store.save_work({'id': 'legacy-unknown', 'type': '视频'}, ['old.mp4'])
        url = '/api/works/legacy-unknown/comments'
        response = self.client.get(url, headers=self.auth)
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()['can_save'])
        self.assertEqual(self.client.post(url, headers=self.auth, json=self.core_body).status_code, 409)
        self.assertEqual(self.client.get('/api/works/missing/comments', headers=self.auth).status_code, 404)

    def test_inputs_and_missing_local_assets_fail_closed(self):
        for params in ({'offset': -1}, {'limit': 501}, {'root_id': '<script>'}):
            self.assertEqual(self.client.get(self.url, headers=self.auth, params=params).status_code, 422)
        for body in ({'action': 'all'}, {'action': 'save', 'url': 'https://private.example'}):
            self.assertEqual(self.client.post(self.url, headers=self.auth, json=body).status_code, 422)
        self.assertEqual(self.client.get('/api/comment-assets/' + 'a' * 64, headers=self.auth).status_code, 404)
        self.assertEqual(self.client.get(self.url + '/export?format=html', headers=self.auth).status_code, 422)

    def test_empty_export_is_local_and_temporary_file_is_cleaned(self):
        with patch.object(self.app.state.service.core, 'comment_page', new=AsyncMock()) as network:
            response = self.client.get(self.url + '/export?format=json', headers=self.auth)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()['work_id'], WORK)
            self.assertIn('attachment;', response.headers['content-disposition'])
            network.assert_not_awaited()
            self.assertFalse(list((self.store.root / 'comment-exports').glob('*')))

    def test_export_invalid_or_unsatisfiable_ranges_leave_no_temporary_files(self):
        for value, status in [('bytes=invalid', 400), ('bytes=999999999999-', 416), ('bytes=0-9', 206)]:
            with self.subTest(value=value):
                response = self.client.get(self.url + '/export?format=zip', headers={**self.auth, 'Range': value})
                self.assertEqual(response.status_code, status)
                self.assertFalse(list((self.store.root / 'comment-exports').glob('*')))

    def test_zip_delivery_does_not_open_generated_file_by_path(self):
        with patch.object(FileResponse, '_open_file', side_effect=AssertionError('path reopen is not allowed')):
            response = self.client.get(self.url + '/export?format=zip', headers=self.auth)
        self.assertEqual(response.status_code, 200)
        with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
            self.assertEqual(json.loads(archive.read('comments.json'))['work_id'], WORK)
        self.assertFalse(list((self.store.root / 'comment-exports').glob('*')))


class ExportFileResponseTests(unittest.IsolatedAsyncioTestCase):
    async def test_disconnect_and_send_error_close_the_original_handle(self):
        with tempfile.TemporaryDirectory() as tmp:
            for disconnect in (True, False):
                with self.subTest(disconnect=disconnect):
                    handle, mime, filename = export_snapshot({'work_id': WORK}, tmp, 'zip')
                    self.addCleanup(handle.close)
                    response = ExportFileResponse(handle, media_type=mime, filename=filename, headers={})
                    started = asyncio.Event()
                    scope = {'type': 'http', 'method': 'GET', 'headers': [],
                             'extensions': {'http.response.pathsend': {}},
                             'asgi': {'spec_version': '2.3' if disconnect else '2.4'}}

                    async def send(message):
                        if message['type'] == 'http.response.start':
                            started.set()
                        else:
                            self.assertEqual(message['type'], 'http.response.body')
                            if disconnect:
                                await asyncio.Future()
                            raise OSError('client closed')

                    async def receive():
                        await started.wait()
                        return {'type': 'http.disconnect'}

                    if disconnect:
                        await asyncio.wait_for(response(scope, receive, send), 1)
                    else:
                        with self.assertRaises(OSError):
                            await response(scope, receive, send)
                    self.assertTrue(handle.closed)
                    self.assertFalse(list((Path(tmp) / 'comment-exports').iterdir()))


if __name__ == '__main__':
    unittest.main()
