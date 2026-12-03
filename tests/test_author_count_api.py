import asyncio
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from pathlib import Path
from threading import Barrier, Event
from types import SimpleNamespace
from unittest.mock import patch

from fastapi.testclient import TestClient

from app.main import make_app


TOKEN = 'test-admin-key_V9!7'
COOKIE = 'sessionid=test-cookie'


class FakeCore:
    def __init__(self):
        self.calls = []
        self.value = 0
        self.error = None
        self.delay = 0
        self.active = 0
        self.max_active = 0
        self.started = Event()

    async def _query(self, sec_uid):
        self.calls.append(sec_uid)
        self.started.set()
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        try:
            if self.delay:
                await asyncio.sleep(self.delay)
            if self.error:
                raise self.error
            return {'count': self.value, 'nickname': '匿名昵称'}
        finally:
            self.active -= 1

    async def author_profile(self, sec_uid):
        return await self._query(sec_uid)

    async def author_count(self, sec_uid):
        return (await self._query(sec_uid))['count']


@asynccontextmanager
async def no_lifespan(app):
    yield


class AuthorCountApiTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.core = FakeCore()
        self.app = make_app(root / 'data', root / 'media', token=TOKEN, core=self.core)
        self.app.router.lifespan_context = no_lifespan
        self.client = TestClient(self.app)
        self.addCleanup(self.app.state.media_lookup.close)
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)
        self.headers = {'Authorization': f'Bearer {TOKEN}'}
        self.app.state.store.set_setting('cookie', COOKIE)

    def get(self, uid='valid_author', headers=None):
        return self.client.get('/api/author-count', params={'sec_uid': uid}, headers=self.headers if headers is None else headers)

    def test_requires_auth_and_valid_identity_without_side_effects(self):
        self.assertEqual(self.get(headers={}).status_code, 401)
        for uid in ['', '../bad', 'a' * 129, 'bad/author']:
            self.assertEqual(self.get(uid).status_code, 422)
        self.assertEqual(self.core.calls, [])
        self.assertEqual(self.app.state.store.authors(), [])
        self.assertEqual(self.app.state.store.tasks(), [])

    def test_unknown_author_is_committed_before_anonymous_enrichment(self):
        self.core.delay = 0.25
        author = self.client.post('/api/authors', headers=self.headers,
                                  json={'url': 'https://www.douyin.com/user/valid_author'})
        self.assertEqual(author.status_code, 200)
        self.assertEqual(author.json()['name'], '待获取作者')
        self.assertEqual(self.app.state.store.author(author.json()['id'])['name'], '待获取作者')
        with ThreadPoolExecutor(max_workers=1) as pool:
            self.assertEqual(pool.submit(self.get).result(timeout=3).status_code, 200)
        deadline = time.monotonic() + 2
        while self.app.state.store.author(author.json()['id'])['name'] != '匿名昵称':
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.01)
        task = self.client.post('/api/tasks', headers=self.headers,
                                json={'link': 'https://www.douyin.com/user/another_author', 'kind': 'author',
                                      'name': '页面昵称'})
        self.assertEqual(task.status_code, 200)
        self.assertEqual(task.json()['preview'][0]['nickname'], '页面昵称')
        self.assertEqual(self.core.calls, ['valid_author'])

    def test_zero_success_is_cached_independently_of_login_cookie(self):
        first = self.get()
        self.assertEqual(first.status_code, 200)
        self.assertEqual(first.json(), {'sec_uid': 'valid_author', 'count': 0, 'source': 'upstream',
                                        'cached': False, 'stale': False})
        self.assertEqual(first.headers['cache-control'], 'no-store')
        self.assertEqual(self.get().json(), first.json() | {'source': 'cache', 'cached': True})
        self.assertEqual(len(self.core.calls), 1)
        self.app.state.store.set_setting('cookie', 'sessionid=new-cookie')
        self.core.value = 42
        self.assertEqual(self.get().json()['count'], 0)
        self.assertEqual(self.core.calls, ['valid_author'])
        self.assertEqual(self.app.state.store.authors(), [])
        self.assertEqual(self.app.state.store.tasks(), [])

    def test_failure_is_safe_cached_and_missing_cookie_still_queries_anonymously(self):
        self.core.error = RuntimeError('private-secret')
        for _ in range(2):
            response = self.get()
            self.assertEqual(response.status_code, 503)
            self.assertNotIn('private-secret', response.text)
            self.assertNotIn(COOKIE, response.text)
            self.assertEqual(response.headers['cache-control'], 'no-store')
        self.assertEqual(len(self.core.calls), 1)
        self.app.state.store.set_setting('cookie', '')
        self.assertEqual(self.get().status_code, 503)
        self.assertEqual(len(self.core.calls), 1)
        self.core.error = None
        self.assertEqual(self.get('anonymous_author').status_code, 200)
        self.assertEqual(self.core.calls, ['valid_author', 'anonymous_author'])

    def test_concurrent_same_author_is_one_query_and_download_lock_is_not_taken(self):
        self.core.delay = 0.1
        self.client.portal.call(self.app.state.service.lock.acquire)
        self.addCleanup(self.client.portal.call, self.app.state.service.lock.release)
        barrier = Barrier(6)

        def request():
            barrier.wait(timeout=3)
            return self.get()

        with ThreadPoolExecutor(max_workers=6) as pool:
            responses = list(pool.map(lambda _: request(), range(6)))
        self.assertTrue(all(r.status_code == 200 for r in responses))
        self.assertEqual(len(self.core.calls), 1)
        self.assertTrue(self.app.state.service.lock.locked())

    def test_different_authors_use_at_most_five_connections(self):
        self.core.delay = 0.2
        barrier = Barrier(7)

        def request(uid):
            barrier.wait(timeout=3)
            return self.get(uid)

        with ThreadPoolExecutor(max_workers=7) as pool:
            responses = list(pool.map(request, (f'concurrent_{i}' for i in range(7))))
        self.assertTrue(all(r.status_code == 200 for r in responses))
        self.assertEqual(len(self.core.calls), 7)
        self.assertEqual(self.core.max_active, 5)

    def test_failure_expiry_and_hard_success_expiry(self):
        now = [time.time()]
        clock = SimpleNamespace(monotonic=lambda: now[0], time=lambda: now[0])
        with patch('app.author_count.time', clock):
            self.core.value = 7
            self.assertEqual(self.get().json()['count'], 7)
            now[0] += 6 * 3600 - 1
            self.assertEqual(self.get().json()['source'], 'cache')
            self.assertEqual(len(self.core.calls), 1)
            now[0] += 7 * 86400 + 1
            self.core.value = 9
            self.assertEqual(self.get().json()['count'], 9)
            self.assertEqual(len(self.core.calls), 2)
            self.core.error = RuntimeError('private')
            self.assertEqual(self.get('failed').status_code, 503)
            self.core.error = None
            now[0] += 119
            self.assertEqual(self.get('failed').status_code, 503)
            now[0] += 1
            self.assertEqual(self.get('failed').status_code, 200)

    def test_stale_count_returns_before_refresh_and_survives_reopen(self):
        from app.store import Store

        self.core.value = 7
        self.assertEqual(self.get().json()['count'], 7)
        store = self.app.state.store
        with store.connect() as db:
            db.execute("UPDATE author_count_cache SET fetched_at=? WHERE sec_uid=?",
                       (time.time() - 7 * 3600, 'valid_author'))
        reopened = Store(store.root)
        app = make_app(reopened.root, self.app.state.service.media_root, token=TOKEN, core=self.core)
        app.router.lifespan_context = no_lifespan
        self.addCleanup(app.state.media_lookup.close)
        self.core.value = 42
        self.core.delay = 0.4
        self.core.started.clear()
        with TestClient(app) as client:
            state = client.get('/api/sender/author-state?sec_uid=valid_author', headers=self.headers)
            self.assertEqual(state.json()['author_count'], {'count': 7, 'source': 'stale_cache', 'cached': True})
            self.assertFalse(self.core.started.is_set())
            for _ in range(3):
                self.assertEqual(client.get('/api/author-count?sec_uid=valid_author',
                                            headers=self.headers).json()['count'], 7)
            deadline = time.monotonic() + 3
            while True:
                result = client.get('/api/author-count?sec_uid=valid_author', headers=self.headers).json()
                if result['count'] == 42:
                    break
                self.assertLess(time.monotonic(), deadline)
                time.sleep(0.02)
        self.assertEqual(self.core.calls, ['valid_author', 'valid_author'])

    def test_cookie_change_during_request_does_not_affect_anonymous_result(self):
        self.core.delay = 0.1
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(self.get)
            self.assertTrue(self.core.started.wait(timeout=3))
            self.app.state.store.set_setting('cookie', 'sessionid=new-cookie')
            self.assertEqual(pending.result(timeout=3).status_code, 200)
        self.assertEqual(self.get().status_code, 200)
        self.assertEqual(self.core.calls, ['valid_author'])

    def test_timeout_releases_slots_and_caches_failure(self):
        self.core.delay = 0.15
        barrier = Barrier(3)

        def request(uid):
            barrier.wait(timeout=3)
            return self.get(uid)

        with patch('app.author_count.REQUEST_TIMEOUT', 0.04), ThreadPoolExecutor(max_workers=3) as pool:
            responses = list(pool.map(request, ['slow_a', 'slow_b', 'slow_c']))
            self.assertTrue(all(r.status_code == 503 for r in responses))
            self.assertEqual(self.core.active, 0)
            calls = len(self.core.calls)
            self.assertEqual(self.get('slow_a').status_code, 503)
            self.assertEqual(len(self.core.calls), calls)
            self.core.delay = 0
            self.assertEqual(self.get('after_timeout').status_code, 200)


if __name__ == '__main__':
    unittest.main()
