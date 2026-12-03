import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from app.main import make_app
from author_avatar_fixture import ADMIN_KEY, CDN_AVATAR, PNG, avatar_gateway
from test_backend import FakeCore


ROUTE = '/api/library/authors'
AUTH = {'Authorization': 'Bearer ' + ADMIN_KEY}
IDS = [str(7100000000000000000 + i) for i in range(8)]


class LibraryAuthorsTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        media = root / 'media'
        media.mkdir()
        self.cdn_calls = []
        self.gateway = avatar_gateway(self.cdn_calls)
        with patch('app.library_authors.EgressGateway', return_value=self.gateway, create=True):
            app = make_app(root / 'data', media, token=ADMIN_KEY, core=FakeCore(media))
        self.client = TestClient(app)
        self.addCleanup(self.client.close)
        self.store = app.state.store
        self.index = app.state.catalog_index

    def save(self, work_id, **data):
        files = data.pop('files', [])
        self.store.save_work({'id': work_id, 'nickname': '同名作者', 'type': '视频', **data}, files)

    def settle(self):
        while self.index.sync_once():
            pass

    def get(self, path=ROUTE, **params):
        response = self.client.get(path, headers=AUTH, params=params)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.headers['cache-control'], 'no-store')
        return response.json()

    def test_directory_paginates_by_identity_and_searches_nickname_and_uid(self):
        self.save(IDS[0], uid='123', sec_uid='AlphaAuthor', create_time='2026-01-02')
        self.save('legacy-author', uid='123', create_time='2026-01-01',
                  files=['UID123_同名作者_发布作品/作品.mp4'])
        self.save(IDS[1], uid='456', sec_uid='BravoAuthor', create_time='2026-01-03')
        self.save(IDS[2], create_time='2026-01-04')
        self.settle()
        self.assertEqual(self.client.get(ROUTE).status_code, 401)
        page = self.get(q='同名', limit=1)
        second = self.get(q='同名', limit=1, cursor=page['next_cursor'])
        self.assertEqual({page['items'][0]['author_key'], second['items'][0]['author_key']},
                         {'sec_uid:AlphaAuthor', 'sec_uid:BravoAuthor'})
        self.assertEqual(second['page_state'], 'end')
        self.assertEqual([item['author_key'] for item in self.get(q='123')['items']], ['sec_uid:AlphaAuthor'])
        self.assertEqual(self.client.get(ROUTE, headers=AUTH, params={'q': '456', 'cursor': page['next_cursor']}).status_code,
                         422)

    def test_detail_is_read_only_resolves_trusted_registered_and_unregistered_keys(self):
        self.save(IDS[0], uid='123', sec_uid='AlphaAuthor', create_time='2026-01-02')
        self.save('legacy-author', uid='123', create_time='2026-01-01',
                  files=['UID123_同名作者_发布作品/作品.mp4'])
        self.save(IDS[1], sec_uid='BravoAuthor', nickname='新作者', create_time='2026-01-03')
        self.store.save_author('alpha', 'https://www.douyin.com/user/AlphaAuthor?from=old', '登记名', True)
        self.store.save_author('unknown', 'https://www.douyin.com/user/Unverified', '新作者', True)
        self.store.save_author('verified', 'https://www.douyin.com/user/VerifiedAuthor', '无本地作品', False)
        self.store.confirm_author_identity('VerifiedAuthor')
        self.settle()
        self.assertEqual(self.client.get(ROUTE + '/uid:123').status_code, 401)
        alpha = self.get(ROUTE + '/uid:123')
        self.assertEqual((alpha['author_key'], alpha['name'], alpha['local_work_count'], alpha['latest_at'],
                          alpha['author_id'], alpha['subscription_enabled'], alpha['has_local_avatar']),
                         ('sec_uid:AlphaAuthor', '同名作者', 2, '2026-01-02', 'alpha', True, False))
        bravo = self.get(ROUTE + '/sec_uid:BravoAuthor')
        self.assertEqual((bravo['name'], bravo['local_work_count'], bravo['registered']), ('新作者', 1, False))
        self.assertEqual(self.get(ROUTE + '/sec_uid:VerifiedAuthor')['local_work_count'], 0)
        self.assertEqual(self.client.get(ROUTE + '/sec_uid:Unverified', headers=AUTH).status_code, 404)
        self.assertEqual(self.client.get(ROUTE + '/unknown', headers=AUTH).status_code, 422)
        self.assertEqual({a['id'] for a in self.store.authors()}, {'alpha', 'unknown', 'verified'})

    def test_latest_author_name_uses_actual_date_not_timestamp_separator(self):
        self.save(IDS[0], uid='321', nickname='刚更新', create_time='2026-01-02 18:00:00')
        self.save('legacy-author', uid='321', nickname='旧称呼', create_time='2026-01-02T17:59:00',
                  files=['UID321_旧称呼_发布作品/作品.mp4'])
        self.settle()
        overview = self.get(ROUTE + '/uid:321')
        self.assertEqual((overview['name'], overview['latest_at']), ('刚更新', '2026-01-02 18:00:00'))

    def test_catalog_surfaces_saved_avatars_through_the_authenticated_author_route(self):
        self.save(IDS[0], uid='123', sec_uid='AlphaAuthor', create_time='2026-01-01',
                  author={'uid': '123', 'sec_uid': 'AlphaAuthor', 'avatar_thumb': {'url_list': [CDN_AVATAR]}})
        self.save(IDS[1], uid='123', sec_uid='AlphaAuthor', create_time='2026-01-02')
        self.save(IDS[2], uid='456', sec_uid='NoAvatar')
        self.save(IDS[3], uid='789', sec_uid='UnsafeAvatar', avatar_url='https://127.0.0.1/avatar.png')
        self.save(IDS[4], sec_uid='StaticAvatar', avatar_url='/static/avatars/already-saved.webp')
        self.store.save_author('registered', 'https://www.douyin.com/user/RegisteredAvatar', '已登记', False)
        self.store.confirm_author_identity('RegisteredAvatar')
        with self.store.connect() as db:
            db.execute('ALTER TABLE authors ADD COLUMN avatar_url TEXT')
            db.execute("UPDATE authors SET avatar_url=? WHERE id='registered'", (CDN_AVATAR,))
        self.settle()

        alpha = self.get(ROUTE + '/uid:123')
        path = ROUTE + '/sec_uid%3AAlphaAuthor/avatar'
        self.assertEqual(alpha.get('avatar_url'), path)
        self.assertFalse(alpha['has_local_avatar'])
        self.assertEqual(self.get(ROUTE + '/sec_uid:RegisteredAvatar')['avatar_url'],
                         ROUTE + '/sec_uid%3ARegisteredAvatar/avatar')
        self.assertEqual(self.get(ROUTE + '/sec_uid:StaticAvatar')['avatar_url'],
                         '/static/avatars/already-saved.webp')
        for key in ('sec_uid:NoAvatar', 'sec_uid:UnsafeAvatar'):
            with self.subTest(key=key):
                self.assertIsNone(self.get(f'{ROUTE}/{key}')['avatar_url'])
                self.assertEqual(self.client.get(f'{ROUTE}/{key}/avatar', headers=AUTH).status_code, 404)
        self.assertEqual(self.client.get(path).status_code, 401)
        self.assertEqual(self.client.get(ROUTE + '/sec_uid:UnknownAvatar/avatar', headers=AUTH,
                                         params={'url': CDN_AVATAR}).status_code, 404)
        self.assertEqual(self.cdn_calls, [])

        response = self.client.get(path, headers={**AUTH, 'Cookie': 'session=fixture'},
                                   params={'url': 'https://other.douyinpic.com/other.png'})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.content, PNG)
        self.assertEqual(response.headers['content-type'], 'image/png')
        self.assertEqual(response.headers['cache-control'], 'no-store')
        self.assertEqual(response.headers['x-content-type-options'], 'nosniff')
        self.assertEqual(len(self.cdn_calls), 1)
        hop = self.cdn_calls[0]
        self.assertEqual(hop.target.url, CDN_AVATAR)
        self.assertIsNone(hop.proxy)
        self.assertTrue({'authorization', 'cookie'}.isdisjoint(key.lower() for key in hop.headers))

    def test_avatar_proxy_does_not_forward_redirects_or_non_image_content(self):
        self.save(IDS[0], sec_uid='AlphaAuthor', avatar=CDN_AVATAR)
        self.settle()
        for fixture in ({'status': 302}, {'content_type': 'image/svg+xml'}, {'data': b'<html>'},
                        {'data': PNG + b'x' * (2 * 1024 * 1024)}):
            with self.subTest(fixture=tuple(fixture)):
                calls = []
                with patch.object(self.gateway, '_transport', avatar_gateway(calls, **fixture)._transport):
                    response = self.client.get(ROUTE + '/sec_uid:AlphaAuthor/avatar', headers=AUTH)
                self.assertEqual(response.status_code, 502)
                self.assertEqual(len(calls), 1)
                self.assertNotIn(CDN_AVATAR, response.text)

    def test_conflicting_pair_never_absorbs_uid_only_works_into_either_sec_uid(self):
        self.save(IDS[0], uid='123', sec_uid='AlphaAuthor')
        self.save(IDS[1], uid='123', sec_uid='BravoAuthor')
        self.save(IDS[2], uid='123')
        self.settle()
        items = self.get(q='uid:123')['items']
        self.assertEqual({item['author_key'] for item in items}, {'sec_uid:AlphaAuthor', 'sec_uid:BravoAuthor', 'uid:123'})
        self.assertEqual(self.get(ROUTE + '/sec_uid:AlphaAuthor')['local_work_count'], 1)
