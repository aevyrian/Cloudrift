import sqlite3
import unittest
from contextlib import contextmanager
from unittest.mock import patch

from tests import test_author_count_api


class SenderAuthorStateTests(unittest.TestCase):
    setUp = test_author_count_api.AuthorCountApiTests.setUp

    def state(self, headers=None, **params):
        return self.client.get('/api/sender/author-state', params=params,
                               headers=self.headers if headers is None else headers)

    def test_author_tasks_are_filtered_bounded_and_never_read_preview(self):
        store = self.app.state.store
        url = 'https://www.douyin.com/user/valid_author'
        store.save_author('subscribed', 'https://www.iesdouyin.com/share/user/valid_author/?from=share',
                          '已订阅', True)
        store.confirm_author_identity('valid_author')
        store.save_author('different', 'https://www.douyin.com/user/different', '另一个')
        other = store.create_task('https://www.douyin.com/user/different', 'author', author_id='different')
        history = []
        for n in range(12):
            task = store.create_task(url + '?source=one', 'author', preview=[{'desc': 'x' * 100000}])
            store.update_task(task['id'], status=('failed', 'completed', 'cancelled')[n % 3])
            history.append(task['id'])
        active = store.create_task(url, 'author')
        active_linked = store.create_task('https://v.douyin.com/fixture/', 'author', author_id='subscribed')
        store.update_task(active_linked['id'], status='awaiting_confirmation')
        sender_token = self.client.post('/api/auth/scoped-tokens', headers=self.headers,
                                        json={'name': 'state', 'scope': 'sender'}).json()['token']
        connect = store.connect

        @contextmanager
        def no_preview(**kwargs):
            with connect(**kwargs) as db:
                db.set_authorizer(lambda action, table, column, *_: sqlite3.SQLITE_DENY
                                  if action == sqlite3.SQLITE_READ and
                                  ((table == 'tasks' and column == 'preview') or table == 'task_preview_summary')
                                  else sqlite3.SQLITE_OK)
                yield db

        for headers in [self.headers, {'Authorization': 'Bearer ' + sender_token}]:
            with self.subTest(headers_are_admin=headers == self.headers):
                authors = self.client.get('/api/authors', headers=headers).json()
                summary = self.client.get('/api/tasks?summary=true', headers=headers).json()
                expected_ids = [active_linked['id'], active['id'], *reversed(history[-10:])]
                expected = [{k: v for k, v in t.items() if not k.startswith('preview')}
                            for t in summary if t['id'] in expected_ids]
                with patch.object(store, 'connect', no_preview):
                    response = self.state(headers, sec_uid='valid_author', author_id='different',
                                          url='https://www.douyin.com/user/different')
                self.assertEqual(response.status_code, 200, response.text)
                body = response.json()
                self.assertTrue(body['matched'])
                self.assertEqual(body['author'], next(a for a in authors if a['id'] == 'subscribed'))
                self.assertEqual([task['id'] for task in body['tasks']], expected_ids)
                self.assertEqual(body['tasks'], expected)
                self.assertEqual(body['author_count'], {'count': None, 'source': None, 'cached': False})
                self.assertIs(type(body['server_ts']), int)
                if headers != self.headers:
                    self.assertLess(len(response.content), 5000)
                self.assertEqual(response.headers['cache-control'], 'no-store')
                self.assertNotIn(other['id'], response.text)
        self.assertEqual(self.core.calls, [])

    def test_identity_fallback_and_cache_only_state(self):
        store = self.app.state.store
        url = 'https://www.douyin.com/user/valid_author'
        store.save_author('subscribed', url, '本地名称')
        store.create_task('https://www.douyin.com/user/standalone', 'author')
        self.assertEqual(self.state({}, sec_uid='valid_author').status_code, 401)
        self.assertEqual(self.state(sec_uid='invalid/uid').status_code, 422)
        self.assertFalse(self.state().json()['matched'])
        self.assertIsNone(self.state(sec_uid='standalone', author_id='subscribed').json()['author'])
        self.assertTrue(self.state(sec_uid='standalone').json()['matched'])
        self.assertEqual(self.state(sec_uid='unknown', author_id='subscribed').json()['author']['id'], 'subscribed')
        self.assertEqual(self.state(author_id='missing', url=url + '/?source=fixture').json()['author']['id'],
                         'subscribed')
        self.assertEqual(self.core.calls, [])
        self.assertEqual(self.client.get('/api/author-count?sec_uid=valid_author', headers=self.headers).status_code, 200)
        self.assertEqual(self.state(author_id='subscribed').json()['author_count'],
                         {'count': 0, 'source': 'cache', 'cached': True})
        self.assertEqual(self.core.calls, ['valid_author'])
