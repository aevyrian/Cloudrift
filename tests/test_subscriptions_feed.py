import sqlite3
import tempfile
import unittest
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.author_count import AuthorCountCache
from app.auth_routes import Authentication
from app.author_routes import register_author_routes
from app.blocking import run_blocking
from app.media_signing import verify_media_signature
from app.store import Store, WORK_UPSERT
from app.subscription_routes import register_subscription_routes
from app.subscription_store import ensure_schema, list_favorite_authors, list_subscription_feed, record_subscription_ingested


ADMIN = 'PrivateSample_93!Q3'
AUTHOR_URL = 'https://www.douyin.com/user/SEC_Author'
AUTHOR_KEY = 'sec_uid:SEC_Author'
OTHER_KEY = 'sec_uid:SEC_Other'


def work_id(serial):
    return str(7000000000000000000 + serial)


def work(serial):
    return {'id': work_id(serial), 'desc': '作品', 'nickname': '作者', 'type': '视频',
            'duration_s': 2.5, 'static_cover': 'https://cdn.example.invalid/cover.jpg'}


class SubscriptionTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = Store(Path(directory.name), preset_token=ADMIN)
        with self.store.connect() as db:
            ensure_schema(db)
            ensure_schema(db)

    def ingest(self, serial, when, *, key=AUTHOR_KEY, author_id=None, task_id=None, files=None):
        files = ['media/picture.JPG', 'media/video.mp4'] if files is None else files
        with self.store.connect() as db:
            db.execute('INSERT INTO works VALUES (?,?,?,?,?,?,?,?)' + WORK_UPSERT,
                       next(Store._work_values([(work(serial), files)])))
            return record_subscription_ingested(db, work_id=work_id(serial), author_key=key,
                                                author_id=author_id, ingested_at=when,
                                                source='subscription', task_id=task_id)

    def test_only_explicit_verified_subscription_ingest_creates_event(self):
        self.store.save_work(work(1), ['manual.mp4'])
        legacy_state = {'scan_id': 'legacy-fixture', 'status': 'scanning', 'indexed_works': 1}
        self.store.begin_legacy_scan(legacy_state)
        legacy_item = {'id': 'legacy-test', 'type': '视频', '_legacy_scan': legacy_state['scan_id']}
        self.store.save_legacy_scan_batch([(legacy_item, ['legacy.mp4'])], legacy_state)
        self.store.finish_legacy_scan(legacy_state['scan_id'], legacy_state | {'status': 'completed'}, lambda: None)
        task = self.store.create_task(AUTHOR_URL, 'author')
        self.store.update_task(task['id'], status='completed')
        with self.store.connect() as db:
            self.assertEqual(list_subscription_feed(db)['items'], [])
            db.execute('BEGIN')
            for source in ('manual', 'history', 'legacy_scan', 'manual_backfill', 'task_completed'):
                with self.subTest(source=source), self.assertRaises(ValueError):
                    record_subscription_ingested(db, work_id=work_id(1), author_key=AUTHOR_KEY,
                                                 author_id=None, ingested_at=10, source=source, task_id=task['id'])
            for missing in (work_id(2), 'legacy-test'):
                with self.subTest(work_id=missing), self.assertRaises(ValueError):
                    record_subscription_ingested(db, work_id=missing, author_key=AUTHOR_KEY,
                                                 author_id=None, ingested_at=10, source='subscription')
        with self.store.connect() as db, self.assertRaises(ValueError):
            record_subscription_ingested(db, work_id=work_id(1), author_key=AUTHOR_KEY,
                                         author_id=None, ingested_at=10, source='subscription')
        for files in ([], ['https://cdn.example.invalid/video.mp4'], ['../video.mp4']):
            with self.subTest(files=files), self.assertRaises(ValueError):
                self.ingest(5, 10, files=files)
        self.assertTrue(self.ingest(3, 12, task_id=task['id']))
        self.assertFalse(self.ingest(3, 99, task_id=task['id']))
        with self.store.connect() as db:
            rows = db.execute('SELECT source, task_id, ingested_at FROM subscription_feed_items').fetchall()
            self.assertEqual(len(rows), 1)
            source, stored_task_id, timestamp = rows[0]
            self.assertEqual((source, timestamp), ('subscription', 12))
            self.assertEqual(f'{stored_task_id & ((1 << 64) - 1):016x}', task['id'])
            self.assertEqual([item['work_id'] for item in list_subscription_feed(db)['items']], [work_id(3)])

    def test_ingest_and_schema_do_not_commit_callers_transaction(self):
        with self.store.connect() as db:
            db.execute('BEGIN')
            ensure_schema(db)
            db.execute('INSERT INTO works VALUES (?,?,?,?,?,?,?,?)',
                       next(Store._work_values([(work(1), ['video.mp4'])])))
            self.assertTrue(record_subscription_ingested(db, work_id=work_id(1), author_key=AUTHOR_KEY,
                                                         author_id=1, ingested_at=10, source='subscription'))
            db.rollback()
            self.assertIsNone(db.execute('SELECT id FROM works WHERE id=?', (work_id(1),)).fetchone())
            self.assertEqual(list_subscription_feed(db)['items'], [])
            self.assertEqual(db.execute('SELECT count(*) FROM subscription_watermarks').fetchone()[0], 0)

    def test_keyset_pagination_is_stable_at_ties_and_only_reads_narrow_columns(self):
        for serial, when, key in ((1, 10, AUTHOR_KEY), (2, 11, OTHER_KEY), (3, 11, AUTHOR_KEY),
                                  (4, 12, OTHER_KEY), (5, 11, AUTHOR_KEY)):
            self.ingest(serial, when, key=key)
        with self.store.connect(read_only=True) as db:
            def deny_raw_metadata(action, table, column, *_args):
                return (sqlite3.SQLITE_DENY if action == sqlite3.SQLITE_READ and table == 'works'
                        and column in ('files', 'metadata') else sqlite3.SQLITE_OK)
            db.set_authorizer(deny_raw_metadata)
            for key, expected in ((None, [4, 5, 3, 2, 1]), (AUTHOR_KEY, [5, 3, 1]), (OTHER_KEY, [4, 2])):
                cursor, seen = None, []
                while True:
                    page = list_subscription_feed(db, author_key=key, cursor=cursor, limit=2)
                    seen.extend(item['work_id'] for item in page['items'])
                    cursor = page['next_cursor']
                    self.assertEqual(page['has_more'], cursor is not None)
                    if not cursor:
                        break
                    self.assertLess(len(seen), len(expected))
                self.assertEqual(seen, [work_id(n) for n in expected])
            cursor = list_subscription_feed(db, author_key=AUTHOR_KEY, limit=1)['next_cursor']
            with self.assertRaises(ValueError):
                list_subscription_feed(db, author_key=OTHER_KEY, cursor=cursor)

    def test_favorites_paginate_independent_flags_and_keep_monotone_watermark(self):
        self.store.save_author('abcdef0123456789', AUTHOR_URL, '例子_甲', enabled=False)
        self.store.save_author('bbbbbb0123456789', 'https://www.douyin.com/user/SEC_B', '例子乙', enabled=True)
        self.store.save_author('cccccc0123456789', 'https://www.douyin.com/user/SEC_C', '例子丙', enabled=True)
        self.store.patch_author('abcdef0123456789', favorite=True, starred=False, last_checked=42, next_check=0)
        self.store.patch_author('bbbbbb0123456789', favorite=True, starred=True, next_check=64, last_error='失败')
        self.store.patch_author('cccccc0123456789', starred=True)
        for serial, when in ((5, 12), (6, 12), (3, 11), (4, 12)):
            self.ingest(serial, when, author_id='abcdef0123456789')
        with self.store.connect() as db:
            page = list_favorite_authors(db, q='例子', limit=1)
            self.assertTrue(page['has_more'])
            starred, = page['items']
            self.assertEqual((starred['favorite'], starred['starred'], starred['enabled']), (True, True, True))
            self.assertEqual((starred['next_check'], starred['last_error'], starred['watermark']), (64, '失败', None))
            following = list_favorite_authors(db, q='例子', cursor=page['next_cursor'], limit=1)
            self.assertFalse(following['has_more'])
            other, = following['items']
            self.assertEqual((other['favorite'], other['starred'], other['enabled']), (True, False, False))
            self.assertEqual(other['last_checked'], 42)
            self.assertEqual(other['watermark']['last_work_id'], work_id(6))
            self.assertEqual(other['watermark']['last_ingested_at'], 12)
            self.assertEqual(list_favorite_authors(db, starred=False, q='_')['items'], [other])
            self.assertEqual(list_favorite_authors(db, starred=True)['items'], [starred])
            self.assertEqual(list_favorite_authors(db, q='%')['items'], [])

    def test_deleted_author_watermark_does_not_follow_reused_sqlite_rowid(self):
        old, new = 'old-author-id', 'new-author-id'
        self.store.save_author(old, AUTHOR_URL, '旧作者')
        self.ingest(1, 12, author_id=old)
        with self.store.connect() as db:
            old_rowid = db.execute('SELECT rowid FROM authors WHERE id=?', (old,)).fetchone()[0]
            db.execute('DELETE FROM authors WHERE id=?', (old,))
        self.store.save_author(new, 'https://www.douyin.com/user/SEC_Other', '新作者')
        self.store.patch_author(new, favorite=True)
        with self.store.connect() as db:
            self.assertEqual(db.execute('SELECT rowid FROM authors WHERE id=?', (new,)).fetchone()[0], old_rowid)
            item, = list_favorite_authors(db)['items']
            self.assertEqual(item['id'], new)
            self.assertIsNone(item['watermark'])

    def client(self):
        app = FastAPI()
        auth = Authentication(self.store.security_store, [])
        register_subscription_routes(app, self.store, auth.require_admin, auth.seed)

        async def known_author(url, provided_name):
            return provided_name.strip() or self.store.known_author_name(url)

        def public_task(task, *, sender):
            return {key: value for key, value in task.items() if not sender or key != 'message'}

        register_author_routes(app, self.store, auth.require_admin, auth.require_sender_or_admin,
                               database=run_blocking, known_author=known_author,
                               schedule_author_name=lambda *args, **kwargs: None, public_task=public_task,
                               count_cache=AuthorCountCache(self.store, None))
        client = TestClient(app)
        self.addCleanup(client.close)
        _, token = self.store.security_store.create_scoped_token('Sender')
        return client, {'Authorization': 'Bearer ' + ADMIN}, {'Authorization': 'Bearer ' + token}

    def test_subscription_routes_require_admin_and_return_only_local_signed_media(self):
        client, admin, sender = self.client()
        self.ingest(1, 10)
        self.ingest(2, 11, files=['video.mp4'])
        self.store.set_favorite(work_id(1), True)
        for path in ('/api/subscriptions/feed', '/api/subscriptions/authors'):
            self.assertEqual(client.get(path).status_code, 401)
            self.assertEqual(client.get(path, headers=sender).status_code, 403)
        response = client.get('/api/subscriptions/feed', headers=admin, params={'limit': 2})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.headers['cache-control'], 'no-store')
        self.assertNotIn('cdn.example.invalid', response.text)
        video, mixed = response.json()['items']
        self.assertIsNone(video['cover'])
        self.assertEqual(mixed['cover']['index'], 0)
        self.assertFalse(video['favorite'])
        self.assertEqual((mixed['work_id'], mixed['title'], mixed['author_key'], mixed['author_name'],
                          mixed['media_type'], mixed['ingested_at'], mixed['duration_ms'], mixed['image_count'],
                          mixed['favorite']), (work_id(1), '作品', AUTHOR_KEY, '作者', '视频', 10, 2500, 1, True))
        for asset, index in ((mixed['cover'], 0), (mixed['playback'], 1)):
            parsed = urlsplit(asset['url'])
            self.assertEqual((parsed.scheme, parsed.netloc, parsed.path), ('', '', f'/api/media/{work_id(1)}/{index}'))
            query = parse_qs(parsed.query)
            self.assertTrue(verify_media_signature(self.store.security_store.auth_seed, self.store.security_store.current_admin_epoch(),
                                                  'work-original', work_id(1), index, query['exp'][0], query['sig'][0]))
        self.assertEqual(mixed['playback']['playback_url'], f'/api/media/{work_id(1)}/1/playback')
        self.assertEqual(client.get('/api/subscriptions/authors', headers=admin).json()['items'], [])
        for params in ({'limit': 101}, {'limit': 0}, {'cursor': '!invalid'}, {'author_key': 'not_a_key'}):
            self.assertEqual(client.get('/api/subscriptions/feed', params=params, headers=admin).status_code, 422)

    def test_author_routes_preserve_sender_field_and_route_boundaries(self):
        client, admin, sender = self.client()
        path = '/api/authors'
        for body in ({'favorite': None}, {'enabled': 'invalid'}, {'interval_minutes': 99}, {'unexpected': 1}):
            self.assertEqual(client.post(path, headers=sender, json={'url': AUTHOR_URL, **body}).status_code, 403)
        self.assertEqual(self.store.authors(), [])
        add = client.post(path, headers=sender, json={'url': AUTHOR_URL, 'name': '作者', 'frequency': 'weekly'})
        self.assertEqual(add.status_code, 200, add.text)
        author_id = add.json()['id']
        self.store.confirm_author_identity('SEC_Author')
        self.store.patch_author(author_id, last_error='Cookie: sample-value')
        self.assertEqual(client.get(path, headers=sender).json()[0]['author_key'], AUTHOR_KEY)
        self.assertNotIn('last_error', client.get(path, headers=sender).json()[0])
        author_path = f'{path}/{author_id}'
        for method, url in (('GET', f'{path}/history'), ('GET', author_path), ('DELETE', author_path)):
            self.assertEqual(client.request(method, url, headers=sender).status_code, 403)
            self.assertEqual(client.request(method, url).status_code, 401)
        for body in ({'enabled': True}, {'favorite': True}, {'starred': None}, {'unknown': True}):
            self.assertEqual(client.patch(author_path, headers=sender, json=body).status_code, 403)
        self.assertEqual(client.patch(author_path, headers=sender, json={'frequency': 'monthly'}).status_code, 200)
        checked = client.post(f'{author_path}/check', headers=sender)
        self.assertEqual(checked.status_code, 200, checked.text)
        self.assertNotIn('message', checked.json())
        self.assertNotIn('sample-value', client.get(author_path, headers=admin).text)
        self.assertTrue(client.get(f'{path}/history', headers=admin).json()[0]['registered'])
        self.assertEqual(client.patch(author_path, json={'favorite': True}, headers=admin).status_code, 200)
        authors = client.get('/api/subscriptions/authors', headers=admin)
        self.assertNotIn('sample-value', authors.text)
        self.assertEqual(authors.json()['items'][0]['id'], author_id)
        self.assertEqual(client.delete(author_path, headers=admin).json(), {'deleted': author_id})
        self.assertEqual(client.get(author_path, headers=admin).status_code, 404)
        self.assertIsNotNone(self.store.task(checked.json()['id']))
