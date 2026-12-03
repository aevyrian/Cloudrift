import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from app.main import make_app
from app.subscription_store import list_subscription_feed
from tests.test_sender_scopes import FakeCore, KEY


CONTRACT = Path(__file__).resolve().parents[1] / 'docs' / 'openapi.json'
REQUIRED = {
    '/api/auth/session': ('get',),
    '/api/settings': ('get', 'put'),
    '/api/cookie-sync/{request_id}': ('get', 'post'),
    '/api/legacy/scan': ('post', 'delete'),
    '/api/library': ('get',),
    '/api/library/v2': ('get',),
    '/api/library/authors': ('get',),
    '/api/library/authors/{author_key}': ('get',),
    '/api/works/{work_id}': ('get',),
    '/api/works/availability': ('post',),
    '/api/authors': ('get', 'post'),
    '/api/author-count': ('get',),
    '/api/sender/author-state': ('get',),
    '/api/authors/{author_id}': ('get', 'patch', 'delete'),
    '/api/subscriptions/authors': ('get',),
    '/api/subscriptions/feed': ('get',),
    '/api/tasks': ('get', 'post'),
    '/api/tasks/v2': ('get',),
    '/api/tasks/batch': ('post',),
    '/api/tasks/v2/batch/preview': ('post',),
    '/api/tasks/v2/batch': ('post',),
    '/api/favorites/{work_id}': ('put',),
    '/api/browse-history': ('get', 'post'),
    '/api/browse-history/{event_id}/thumbnail': ('get', 'put'),
    '/api/browse-history/{event_id}': ('delete',),
    '/api/browse-history/purge': ('post',),
    '/api/works/{work_id}/tags': ('get', 'put'),
    '/api/favorites/tags': ('get',),
    '/api/comment-batches/current': ('get',),
    '/api/authors/{author_id}/comment-batches': ('post',),
    '/api/comment-assets/{asset_id}': ('get', 'head'),
    '/api/works/{work_id}/comments/export': ('get',),
    '/api/media/{work_id}/{index}': ('get', 'head'),
    '/api/media/sign': ('post',),
}


class OpenAPIContractTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.app = make_app(root / 'data', root / 'media', token=KEY, core=FakeCore())
        self.addCleanup(self.app.state.media_lookup.close)
        self.client = TestClient(self.app)
        self.addCleanup(self.client.close)
        self.admin = {'Authorization': f'Bearer {KEY}'}

    def test_offline_contract_matches_routes_and_checked_in_file(self):
        from app.api_contract import render_openapi

        rendered = render_openapi()
        self.assertEqual(rendered, CONTRACT.read_text(encoding='utf-8'))
        refs = set()
        def collect_refs(value):
            if '$ref' in value:
                refs.add(value['$ref'])
            return value

        schema = json.loads(rendered, object_hook=collect_refs)
        for ref in refs:
            node = schema
            for segment in ref.removeprefix('#/').split('/'):
                self.assertIn(segment, node, ref)
                node = node[segment]
        self.assertTrue(schema['openapi'].startswith('3.1.'))
        self.assertEqual(set(schema['components']['securitySchemes']),
                         {'AdminBearer', 'SenderBearer', 'MediaSignedQuery'})
        operations = [(route.path_format, method.lower()) for route in self.app.routes
                      if isinstance(route, APIRoute) and route.include_in_schema for method in route.methods]
        self.assertEqual(len(operations), len(set(operations)))
        self.assertEqual(set(operations), {(path, method) for path, methods in schema['paths'].items()
                                          for method in methods})
        for path, methods in REQUIRED.items():
            for method in methods:
                with self.subTest(path=path, method=method):
                    self.assertIn(method, schema['paths'][path])
        paths = schema['paths']
        self.assertEqual(paths['/api/tasks']['post']['security'], [{'AdminBearer': []}, {'SenderBearer': []}])
        sender_security = [{'AdminBearer': []}, {'SenderBearer': []}]
        self.assertEqual(paths['/api/sender/author-state']['get']['security'], sender_security)
        author_count = paths['/api/author-count']['get']
        self.assertEqual(author_count['security'], sender_security)
        self.assertIn('503', author_count['responses'])
        count_response = author_count['responses']['200']['content']['application/json']['schema']
        self.assertEqual(set(count_response['required']), {'sec_uid', 'count', 'source', 'cached', 'stale'})
        self.assertEqual(count_response['properties']['source']['enum'], ['upstream', 'cache', 'stale_cache'])
        secured = paths['/api/browse-history/{event_id}/thumbnail']['get']
        self.assertEqual(secured['security'], [{'AdminBearer': []}])
        self.assertIn('403', secured['responses'])
        self.assertEqual(paths['/api/comment-assets/{asset_id}']['head']['security'],
                         [{'AdminBearer': []}, {'MediaSignedQuery': []}])
        self.assertEqual(paths['/api/auth']['get']['security'], [])
        ids = [op['operationId'] for methods in paths.values() for op in methods.values()]
        self.assertEqual(len(ids), len(set(ids)))

    def test_production_does_not_serve_contract_or_documentation(self):
        self.assertIsNone(self.app.openapi_url)
        self.assertIsNone(self.app.docs_url)
        self.assertIsNone(self.app.redoc_url)
        for path in ('/openapi.json', '/docs', '/redoc'):
            with self.subTest(path=path):
                self.assertEqual(self.client.get(path).status_code, 404)

    def test_history_capability_uses_live_thumbnail_availability(self):
        url = '/api/auth/session'
        response = self.client.get(url, headers=self.admin)
        self.assertEqual(response.status_code, 200)
        self.assertIs(response.json()['capabilities']['history_thumbnails'],
                      self.app.state.history_thumbnails.is_available())
        with patch.object(self.app.state.history_thumbnails, 'is_available', side_effect=[True, False]):
            for available in (True, False):
                response = self.client.get(url, headers=self.admin)
                self.assertEqual(response.status_code, 200, response.text)
                self.assertIs(response.json()['capabilities']['history_thumbnails'], available)

    def test_scheduler_provenance_and_feed_transaction(self):
        store = self.app.state.store
        author_id, sec_uid = 'synthetic-author', 'test-author'
        url = f'https://www.douyin.com/user/{sec_uid}'
        item = {'id': '7000000000000000003', 'sec_uid': sec_uid, 'type': '视频'}
        files = [f"new/{item['id']}.mp4"]
        store.save_author(author_id, url, 'test', True, 60)

        def feed():
            with store.connect(read_only=True) as conn:
                return list_subscription_feed(conn)['items']

        manual = store.create_task(url, 'author', author_id=author_id)
        store.save_work(dict(item, id='7000000000000000001'), files, subscription_task_id=manual['id'])
        store.update_task(manual['id'], status='completed')
        store.save_work(dict(item, id='7000000000000000002'), files)
        self.assertEqual(feed(), [])

        store.patch_author(author_id, next_check=1)
        store.enqueue_due_author(2)
        scheduled = next(task for task in store.tasks() if task['id'] != manual['id'])
        self.assertEqual(feed(), [])
        store.save_work(dict(item, id='7000000000000000002'), files, subscription_task_id=scheduled['id'])
        self.assertEqual(feed(), [])
        with patch('app.subscription_store.record_subscription_ingested', side_effect=RuntimeError('rollback')):
            with self.assertRaisesRegex(RuntimeError, 'rollback'):
                store.save_work(item, files, subscription_task_id=scheduled['id'])
        self.assertIsNone(store.work(item['id']))
        service = self.app.state.service
        invalid = dict(item, id='7000000000000000004')

        async def download(candidate):
            if candidate == invalid:
                return ['missing.mp4']
            path = service.media_root / files[0]
            path.parent.mkdir()
            path.write_bytes(b'synthetic local media')
            return files

        service.core.parse = AsyncMock(return_value=[item, invalid])
        service.core.download = AsyncMock(side_effect=download)
        self.assertTrue(asyncio.run(service.process_one()))
        self.assertIsNone(store.work(invalid['id']))
        response = self.client.get('/api/subscriptions/feed', headers=self.admin)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual([row['work_id'] for row in response.json()['items']], [item['id']])

    def test_legacy_availability_waits_until_index_is_ready(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        legacy = root / 'old-media'
        legacy.mkdir()
        app = make_app(root / 'data', root / 'media', token=KEY, core=FakeCore(), legacy_dir=legacy)
        self.addCleanup(app.state.media_lookup.close)
        client = TestClient(app)
        self.addCleanup(client.close)
        url = '/api/works/availability'
        ids = {'ids': ['7000000000000000003']}
        pending = client.post(url, headers=self.admin, json=ids)
        self.assertEqual(pending.status_code, 200, pending.text)
        self.assertEqual(pending.json()['items'][0]['reason'], 'legacy_index_pending')
        app.state.legacy.state['status'] = 'completed'
        ready = client.post(url, headers=self.admin, json=ids)
        self.assertEqual(ready.status_code, 200, ready.text)
        self.assertEqual(ready.json()['items'][0]['status'], 'not_downloaded')

