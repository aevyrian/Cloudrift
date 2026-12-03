import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.auth_routes import Authentication
from app.secret_settings import DataKeyConfig, SettingsCipher
from app.store import Store


WORK = '7000000000000000007'
ADMIN = 'test-admin-key_V9!7'
HISTORY = '/api/browse-history'


def event(viewed_at=None):
    return {
        'event_id': str(uuid4()), 'work_id': WORK,
        'url': 'https://www.douyin.com/video/' + WORK,
        'viewed_at': viewed_at or datetime.now(timezone.utc).isoformat(
            timespec='milliseconds').replace('+00:00', 'Z'),
    }


class HistoryCase(unittest.TestCase):
    def setUp(self):
        from app.history_routes import register_history_routes
        from app.history_thumbnails import HistoryThumbnailStore

        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        cipher = SettingsCipher(DataKeyConfig(bytes(32)))
        self.store = Store(root / 'data', preset_token=ADMIN, cipher=cipher)
        self.headers = {'Authorization': 'Bearer ' + ADMIN}
        app = FastAPI()
        self.thumbnails = HistoryThumbnailStore(self.store.root)
        register_history_routes(app, store=self.store, auth=Authentication(self.store.security_store, ()),
                                thumbnails=self.thumbnails)
        self.client = self.enterContext(TestClient(app))

    def send(self, *items, headers=None):
        return self.client.post(HISTORY, headers=headers or self.headers, json={'items': items})

    def history(self):
        return self.client.get(HISTORY, headers=self.headers).json()


class HistoryGovernanceTests(HistoryCase):
    def test_deleted_and_not_yet_arrived_ids_are_acknowledged_without_resurrection(self):
        from app.history_store import is_tombstoned

        saved, delayed, live = event(), event(), event()
        self.assertEqual(self.send(saved).json(), {'accepted': 1})
        for item, expected in ((saved, True), (saved, False), (delayed, False)):
            response = self.client.delete(f"{HISTORY}/{item['event_id']}", headers=self.headers)
            self.assertEqual(response.json(), {'deleted': expected})
            with self.store.connect() as db:
                self.assertTrue(is_tombstoned(db, item['event_id']))
        self.assertEqual(self.send(saved, delayed, live).json(), {'accepted': 3})
        self.store.record_browse_history([dict(saved, title='', author_name='', author_url='',
                                                metadata_revision=9)])
        self.assertEqual([row['event_id'] for row in self.history()['items']], [live['event_id']])

    def test_purge_cutoff_is_strict_and_clear_all_tombstones_survivors(self):
        old = event('2025-01-01T00:00:00.000Z')
        current = event('2025-02-01T00:00:00.000Z')
        self.send(old, current)
        response = self.client.post(HISTORY + '/purge', headers=self.headers,
                                    json={'before_ts': current['viewed_at']})
        self.assertEqual(response.json(), {'deleted': 1})
        self.assertEqual(self.history()['items'][0]['event_id'], current['event_id'])
        response = self.client.post(HISTORY + '/purge', headers=self.headers, json={'clear_all': True})
        self.assertEqual(response.json(), {'deleted': 1})
        self.assertEqual(self.send(old, current).json(), {'accepted': 2})
        self.assertEqual(self.history()['total'], 0)
        self.assertEqual(self.client.post(HISTORY + '/purge', headers=self.headers, json={}).status_code, 422)

    def test_retention_is_persisted_and_expiry_preserves_tombstones(self):
        from app.history_store import get_retention_days, purge_expired_history, set_retention_days

        old, young = event('2025-01-01T00:00:00.000Z'), event('2025-01-31T00:00:00.000Z')
        self.send(old, young)
        now = datetime(2025, 2, 1, tzinfo=timezone.utc)
        with self.store.connect() as db:
            self.assertEqual(get_retention_days(db), 0)
            self.assertEqual(purge_expired_history(db, now=now), 0)
            set_retention_days(db, 7)
        with self.store.connect() as db:
            self.assertEqual(get_retention_days(db), 7)
            self.assertEqual(purge_expired_history(db, now=now), 1)
        self.send(old)
        self.assertEqual(self.history()['items'][0]['event_id'], young['event_id'])
        self.assertEqual(self.history()['total'], 1)

    def test_sender_only_posts_history_and_request_models_remain_strict(self):
        _, token = self.store.security_store.create_scoped_token('test sender')
        headers = {'Authorization': 'Bearer ' + token}
        item = event()
        path = f"{HISTORY}/{item['event_id']}"
        self.assertEqual(self.send(item, headers=headers).json(), {'accepted': 1})
        self.assertEqual(self.send(dict(item, thumbnail='invalid'), headers=headers).status_code, 422)
        self.assertEqual(self.send(dict(item, metadata_revision='2'), headers=headers).status_code, 422)
        self.assertEqual(self.send(dict(item, metadata_revision=2, title='new')).status_code, 200)
        self.assertEqual(self.send(dict(item, metadata_revision=1, title='stale')).status_code, 200)
        self.assertEqual(self.history()['items'][0]['title'], 'new')
        for method, endpoint, kwargs in (
            ('GET', HISTORY, {}), ('DELETE', path, {}),
            ('GET', path + '/thumbnail', {}), ('PUT', path + '/thumbnail', {'content': b''}),
            ('POST', HISTORY + '/purge', {'json': {'clear_all': True}}),
            ('GET', f'/api/works/{WORK}/tags', {}), ('PUT', f'/api/works/{WORK}/tags', {'json': {'tags': []}}),
            ('GET', '/api/favorites/tags', {}),
        ):
            with self.subTest(method=method, endpoint=endpoint):
                self.assertEqual(self.client.request(method, endpoint, headers=headers, **kwargs).status_code, 403)
        self.assertEqual(self.client.get(path + '/thumbnail', params={'token': ADMIN}).status_code, 401)
        self.assertEqual(self.client.get(HISTORY, headers=self.headers, params={'before': 'broken'}).status_code, 422)

    def test_favorite_tags_are_idempotent_and_filter_only_current_favorites(self):
        from app.favorite_store import add_work_tag, filter_favorite_works, remove_work_tag

        other = '7000000000000000008'
        for work_id in (WORK, other):
            self.store.save_work({'id': work_id, 'nickname': 'test'}, ['v.mp4'])
        self.store.set_favorite(WORK, True)
        url = f'/api/works/{WORK}/tags'
        saved = self.client.put(url, headers=self.headers, json={'tags': [' round ', 'keep', 'round']})
        self.assertEqual(saved.json(), {'tags': ['keep', 'round']})
        self.assertEqual(self.client.get(url, headers=self.headers).json(), saved.json())
        with self.store.connect() as db:
            self.assertFalse(add_work_tag(db, WORK, 'round'))
            self.assertTrue(add_work_tag(db, other, 'round'))
            self.assertTrue(remove_work_tag(db, WORK, 'keep'))
            self.assertFalse(remove_work_tag(db, WORK, 'keep'))
            self.assertEqual([row['id'] for row in filter_favorite_works(db, 'round')], [WORK])
        self.assertEqual(self.client.get('/api/favorites/tags', headers=self.headers).json(),
                         {'tags': [{'tag': 'round', 'count': 1}]})
        self.store.set_favorite(WORK, False)
        self.assertEqual(self.client.get('/api/favorites/tags', headers=self.headers).json(), {'tags': []})
        self.assertEqual(self.client.get(url, headers=self.headers).json(), {'tags': ['round']})
        self.assertEqual(self.client.put(url, headers=self.headers, json={'tags': []}).json(), {'tags': []})
