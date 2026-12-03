import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from app.main import make_app
from test_backend import FakeCore


ROUTE = '/api/library/v2'
AUTH = {'Authorization': 'Bearer test-library-ke_V9!7'}
IDS = tuple(str(7000000000000000006 + i) for i in range(40))
OLD_FILE = 'UID123_博主_发布作品/2025-12-01 12.30.00-图集-博主-旧作品_1.jpg'
GALLERY_FIELDS = {'id', 'platform_work_id', 'title', 'author_name', 'author_key',
                  'type', 'duration_s', 'image_count', 'cover', 'favorite'}


class LibraryV2Tests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.media = self.root / 'media'
        self.media.mkdir()
        self.app = make_app(self.root / 'data', self.media, token='test-library-ke_V9!7', core=FakeCore(self.media))
        self.store = self.app.state.store
        self.client = TestClient(self.app)
        self.addCleanup(self.client.close)

    def save(self, work_id, desc='', author='博主', files=('存储/作品.mp4',), kind='视频', **metadata):
        self.store.save_work({'id': work_id, 'desc': desc, 'nickname': author, 'type': kind, **metadata}, list(files))

    def get(self, **params):
        response = self.client.get(ROUTE, headers=AUTH, params=params)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def ids(self, **params):
        ids = []
        for _ in range(30):
            page = self.get(**params)
            ids += [item['id'] for item in page['items']]
            if page['page_state'] == 'end':
                self.assertIsNone(page['next_cursor'])
                return ids
            previous = params.get('cursor')
            params['cursor'] = page['next_cursor']
            self.assertTrue(params['cursor'])
            self.assertNotEqual(params['cursor'], previous)
        self.fail('分页未结束')

    def test_session_auth_and_legacy_status_contract(self):
        self.save(IDS[0])
        for path in ('/api/auth/session', '/api/status', '/api/library', ROUTE):
            response = self.client.get(path)
            self.assertEqual(response.status_code, 401, path)
            if path == '/api/auth/session':
                self.assertEqual(response.headers['cache-control'], 'no-store')
        with patch.object(self.store, 'stats', side_effect=AssertionError('session must not count')):
            response = self.client.get('/api/auth/session', headers=AUTH)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers['cache-control'], 'no-store')
        self.assertEqual(set(response.json()), {'version', 'setup_required', 'capabilities'})
        self.assertFalse(response.json()['setup_required'])
        self.assertTrue(response.json()['capabilities']['library_v2'])
        old = self.client.get('/api/status', headers=AUTH).json()
        self.assertEqual(set(old), {'version', 'core_ready', 'core_error', 'worker_alive', 'queue_error',
                                    'cookie_configured', 'stats', 'media_root'})
        self.assertEqual(old['stats'], {'works': 1, 'tasks': 0, 'authors': 0})
        library = self.client.get('/api/library', headers=AUTH).json()
        self.assertEqual(set(library), {'items', 'total', 'next_offset', 'ceiling', 'has_more'})
        self.assertEqual(library['total'], 1)
        self.assertTrue(library['items'][0]['files'][0]['url'].startswith(f'/api/media/{IDS[0]}/0?exp='))

    def test_new_routes_are_no_store_on_success_auth_and_validation_errors(self):
        self.save(IDS[0])
        with self.store.connect() as db:
            db.executemany('INSERT INTO work_aliases VALUES (?,?)', [(IDS[3], IDS[0]), (IDS[4], IDS[0])])
        task_id = self.store.create_task('cache-test', 'detail')['id']
        cases = [
            ('GET', '/api/auth/session', None, 200),
            ('GET', ROUTE, None, 200), ('GET', ROUTE + '?limit=0', None, 422),
            ('GET', ROUTE + '?cursor=bad', None, 422),
            ('GET', f'/api/works/{IDS[0]}', None, 200),
            ('GET', f'/api/works/{IDS[1]}', None, 404),
            ('GET', f'/api/works/{IDS[3]}', None, 422),
            ('POST', '/api/works/availability', {'ids': [IDS[0]]}, 200),
            ('POST', '/api/works/availability', {'ids': []}, 422),
            ('GET', '/api/tasks/v2', None, 200), ('GET', '/api/tasks/v2?limit=0', None, 422),
            ('GET', f'/api/tasks/v2/{task_id}', None, 200),
            ('GET', '/api/tasks/v2/missing', None, 404),
            ('GET', f'/api/works/{IDS[0]}/comments/status', None, 200),
            ('GET', f'/api/works/{IDS[1]}/comments/status', None, 404),
        ]
        for method, path, body, expected in cases:
            for headers, status in ((AUTH, expected), ({}, 401)):
                with self.subTest(method=method, path=path, status=status):
                    response = self.client.request(method, path, headers=headers, json=body)
                    self.assertEqual(response.status_code, status, response.text)
                    self.assertEqual(response.headers.get('cache-control'), 'no-store')

    def test_author_history_exposes_typed_platform_identity_not_local_id(self):
        self.store.save_author('local-id', 'https://www.douyin.com/user/MS4wLjAB_author?from=old', '同名')
        self.store.create_task('https://www.iesdouyin.com/share/user/MS4wLjAB_history/', 'author')
        self.store.save_author('other-id', 'https://v.douyin.com/example/', '同名')
        self.store.save_author('numeric-id', 'https://www.douyin.com/user/123/', '同名')
        self.store.save_author('self-id', 'https://www.douyin.com/user/self/', '同名')
        self.store.save_author('foreign-id', 'https://example.test/user/MS4wLjAB_other/', '同名')
        self.store.save_author('unverified', 'https://www.douyin.com/user/notARealUid', '同名')
        self.save(IDS[0], sec_uid='MS4wLjAB_author')
        self.save(IDS[1], sec_uid='MS4wLjAB_history')
        response = self.client.get('/api/authors/history', headers=AUTH)
        self.assertEqual(response.status_code, 200)
        self.assertEqual({author['url']: author.get('author_key') for author in response.json()}, {
            'https://www.douyin.com/user/MS4wLjAB_author?from=old': 'sec_uid:MS4wLjAB_author',
            'https://www.iesdouyin.com/share/user/MS4wLjAB_history/': 'sec_uid:MS4wLjAB_history',
            'https://v.douyin.com/example/': None,
            'https://www.douyin.com/user/123/': None,
            'https://www.douyin.com/user/self/': None,
            'https://www.douyin.com/user/notARealUid': None,
            'https://example.test/user/MS4wLjAB_other/': None,
        })

    def test_random_matches_old_seed_order_through_holes_and_ignores_new_upper_rows(self):
        for work_id in IDS[:14]:
            self.save(work_id)
        with self.store.connect() as db:
            db.execute('DELETE FROM works WHERE rowid IN (2,5,11)')
        old_ids = [item['id'] for item in self.store.library(limit=100, seed=197)['items']]
        first = self.get(mode='random', seed=197, limit=3)
        self.save(IDS[14])
        remaining = self.ids(mode='random', seed=197, cursor=first['next_cursor'], limit=2)
        self.assertEqual([item['id'] for item in first['items']] + remaining, old_ids)
        self.assertEqual(len(old_ids), 11)

    def test_sparse_random_advances_even_when_a_budget_has_no_works(self):
        with self.store.connect() as db:
            db.executemany("INSERT INTO works(rowid,id,files,metadata) VALUES (?,?,'[]','{}')",
                           list(zip((3, 4101, 4200), IDS[:3])))
        params = {'mode': 'random', 'seed': 0, 'limit': 1}
        first = self.get(**params)
        self.assertEqual(([item['id'] for item in first['items']], first['page_state']),
                         ([IDS[0]], 'scan_pending'))
        second = self.get(**params, cursor=first['next_cursor'])
        self.assertEqual((second['items'], second['page_state']), ([], 'scan_pending'))
        self.assertEqual(self.ids(**params, cursor=second['next_cursor']), list(IDS[1:3]))

    def test_favorites_keyset_survives_removal_and_tied_timestamps(self):
        for work_id in IDS[:5]:
            self.save(work_id)
        with self.store.connect() as db:
            db.executemany('INSERT INTO favorites VALUES (?,?)',
                           [(IDS[0], '2026-11-29'), (IDS[1], '2026-10-01'), (IDS[2], '2026-10-01'),
                            (IDS[4], '2026-10-01')])
        page = self.get(favorite='true', limit=2)
        self.assertEqual([item['id'] for item in page['items']], [IDS[0], IDS[4]])
        self.store.set_favorite(IDS[4], False)
        self.assertEqual(self.ids(favorite='true', limit=1, cursor=page['next_cursor']), [IDS[2], IDS[1]])

    def test_cursor_rejects_cross_condition_tampered_token_and_changed_generation(self):
        for work_id in IDS[:4]:
            self.save(work_id, 'original phrase')
        page = self.get(q='original', limit=1)
        cursor = page['next_cursor']
        with patch('app.library_cursor.LibraryCursor.VERSION', 0):
            old_version = self.get(q='original', limit=1)['next_cursor']
        for changes in ({'q': 'ORIGINAL'}, {'author_key': 'uid:123'}, {'favorite': 'true'},
                        {'mode': 'search'}, {'view': 'gallery'}, {'seed': 1},
                        {'cursor': old_version},
                        {'cursor': ('A' if cursor[0] != 'A' else 'B') + cursor[1:]}):
            with self.subTest(changes=changes):
                params = {'q': 'original', 'cursor': cursor} | changes
                response = self.client.get(ROUTE, headers=AUTH, params=params)
                self.assertEqual(response.status_code, 422, response.text)
                self.assertEqual(response.json()['code'], 'cursor_mismatch')
        self.store.set_setting('library_cursor_generation', 'new-generation')
        response = self.client.get(ROUTE, headers=AUTH, params={'q': 'original', 'cursor': cursor})
        self.assertEqual((response.status_code, response.json()['code']), (422, 'cursor_mismatch'))
        self.assertEqual(self.client.get(ROUTE, headers=AUTH, params={'limit': 101}).status_code, 422)

    def test_search_union_and_sqlite_like_semantics_with_ready_index(self):
        self.save('legacy-abcdef0123456789abcdef01', '', files=(OLD_FILE,), uid='123')
        self.store.link_work(IDS[1], 'legacy-abcdef0123456789abcdef01')
        self.save(IDS[1], f'含{IDS[1]}', f'也含{IDS[1]}')
        self.save(IDS[2], f'描述{IDS[1]}')
        self.save(IDS[3], '', f'作者{IDS[1]}')
        self.save(IDS[4], '三字词不匹配')
        self.save(IDS[5], 'AbCxyEnd')
        self.save(IDS[6], 'abcxy')
        self.save(IDS[7], 'ÄBC')
        self.save(IDS[8], 'äbc')
        index = self.app.state.catalog_index
        while index.sync_once():
            pass
        self.assertEqual(self.ids(q=IDS[1], limit=1), [IDS[3], IDS[2], IDS[1], 'legacy-abcdef0123456789abcdef01'])
        self.assertEqual(self.ids(q='aBc_%END'), [IDS[5]])
        self.assertEqual(self.ids(q='ÄBC'), [IDS[7]])
        self.assertEqual(self.ids(q='%_', limit=3), [IDS[8], IDS[7], IDS[6], IDS[5], IDS[4], IDS[3], IDS[2], IDS[1], 'legacy-abcdef0123456789abcdef01'])

    def test_fts_ahead_of_main_read_snapshot_falls_back_to_that_snapshot(self):
        self.save(IDS[0], '原有作品可搜索')
        index = self.app.state.catalog_index
        while index.sync_once():
            pass
        if not index.status()['fts_ready']:
            self.skipTest('SQLite FTS5 trigram unavailable')
        original = index.fts_candidates

        def advance_side(pattern, *, main_db, limit, before_rowid):
            self.assertTrue(main_db.in_transaction)
            self.save(IDS[1], '新加入可搜索')
            while index.sync_once():
                pass
            result = original(pattern, main_db=main_db, limit=limit, before_rowid=before_rowid)
            self.assertFalse(result.ready)
            return result

        with patch.object(index, 'fts_candidates', side_effect=advance_side):
            self.assertEqual(self.ids(q='可搜索'), [IDS[0]])
        self.assertEqual(self.ids(q='可搜索'), [IDS[1], IDS[0]])

    def test_author_fallback_uses_pinned_main_snapshot_not_future_candidates(self):
        self.save(IDS[0], '基线', uid='123', sec_uid='oldAuthor')
        self.save('legacy-untied', '旧档', files=(OLD_FILE,), uid='123')
        index = self.app.state.catalog_index
        index.batch_size = 1
        while index.sync_once():
            pass
        self.save(IDS[0], '旧版标题', uid='123', sec_uid='oldAuthor')
        original = index.author_candidates

        def advance_side(author_key, **kwargs):
            self.assertTrue(kwargs['main_db'].in_transaction)
            self.save(IDS[0], '未来标题', uid='202', sec_uid='newAuthor')
            self.assertTrue(index.sync_once())
            return original(author_key, **kwargs)

        with patch.object(index, 'author_candidates', side_effect=advance_side):
            result = self.get(author_key='sec_uid:oldAuthor')
        self.assertEqual([item['id'] for item in result['items']], ['legacy-untied', IDS[0]])
        self.assertEqual(result['page_state'], 'end')
        self.assertEqual(self.ids(author_key='sec_uid:newAuthor', work_id=IDS[0]), [IDS[0]])
        self.assertEqual(self.ids(author_key='sec_uid:newAuthor', work_id='legacy-untied'), [])

    def test_search_budget_advances_an_empty_page_without_premature_end(self):
        self.save(IDS[0], '很远才有的字')
        self.store.save_works([({'id': f'sample-{i}', 'desc': '其他文字'}, []) for i in range(2050)])
        first = self.get(q='远', limit=4)
        self.assertEqual(first['items'], [])
        self.assertEqual(first['page_state'], 'scan_pending')
        second = self.get(q='远', cursor=first['next_cursor'], limit=4)
        self.assertEqual([item['id'] for item in second['items']], [IDS[0]])
        self.assertEqual(second['page_state'], 'end')
        self.assertIsNone(second['next_cursor'])

    def test_explicit_ids_links_and_detail_handle_alias_priority_and_ambiguity(self):
        self.save('legacy-abcdef0123456789abcdef01', '旧作品', files=(OLD_FILE,), uid='123', kind='图集')
        self.store.link_work(IDS[1], 'legacy-abcdef0123456789abcdef01')
        self.assertEqual(self.ids(q=f'https://www.douyin.com/note/{IDS[1]}?x=1'), ['legacy-abcdef0123456789abcdef01'])
        self.assertEqual(self.ids(work_id=IDS[1]), ['legacy-abcdef0123456789abcdef01'])
        detail = self.client.get(f'/api/works/{IDS[1]}', headers=AUTH).json()
        self.assertEqual(detail['id'], 'legacy-abcdef0123456789abcdef01')
        self.assertTrue(detail['files'][0]['url'].startswith('/api/media/legacy-abcdef0123456789abcdef01/0?exp='))
        self.assertEqual(self.client.get(f'/api/works/{IDS[1]}').status_code, 401)
        self.assertEqual(self.client.get(f'/api/works/{IDS[2]}', headers=AUTH).status_code, 404)
        with self.store.connect() as db:
            db.execute('INSERT INTO work_aliases VALUES (?,?)', (IDS[2], 'legacy-abcdef0123456789abcdef01'))
        self.save(IDS[1], '直接命中')
        self.assertEqual(self.ids(work_id=IDS[1]), [IDS[1]])
        for response in (self.client.get(ROUTE, headers=AUTH, params={'work_id': IDS[2]}),
                         self.client.get(f'/api/works/{IDS[2]}', headers=AUTH)):
            self.assertEqual((response.status_code, response.json()['code']), (422, 'ambiguous_alias'))

    def test_gallery_is_path_free_and_author_fallback_keeps_both_identities(self):
        self.save(IDS[0], '原作', uid='123', sec_uid='realAbc', duration='00:01:03',
                  static_cover='https://images.example/cover.jpg', downloads='https://secret.example/video.mp4')
        self.save('legacy-untied', '旧作品', uid='123', kind='图集', files=(OLD_FILE,))
        self.store.set_favorite(IDS[0], True)
        with patch.object(self.app.state.playback, 'prepare', side_effect=AssertionError('must not prepare')):
            response = self.get(view='gallery')
        old, direct = response['items']
        self.assertEqual(set(old), GALLERY_FIELDS)
        self.assertEqual(set(direct), GALLERY_FIELDS)
        self.assertIsNone(old['platform_work_id'])
        self.assertEqual((old['author_key'], old['image_count']), ('uid:123', 1))
        self.assertEqual((direct['platform_work_id'], direct['author_key'], direct['duration_s'], direct['favorite']),
                         (IDS[0], 'sec_uid:realAbc', 63, True))
        self.assertIsNone(direct['cover'])
        self.assertNotIn('secret.example', str(response))
        self.assertNotIn('UID123_', str(response))
        params = {'author_key': 'sec_uid:realAbc', 'limit': 1}
        self.assertEqual(self.ids(**params), ['legacy-untied', IDS[0]])
        index = self.app.state.catalog_index
        while index.sync_once():
            pass
        self.assertEqual(self.ids(**params), ['legacy-untied', IDS[0]])

    def test_unready_author_index_does_not_guess_from_a_partial_catalog(self):
        self.save(IDS[0], uid='123', sec_uid='realAbc')
        self.save('legacy-untied', files=(OLD_FILE,), uid='123')
        self.store.save_works([({'id': f'catalog-{i}'}, []) for i in range(2046)])
        # The final row invalidates the apparently unique pair in the first 2,048 rows.
        self.save(IDS[1], uid='123', sec_uid='differentAuthor')
        pending = self.get(author_key='sec_uid:realAbc')
        self.assertEqual((pending['page_state'], pending['items']), ('index_pending', []))
        index = self.app.state.catalog_index
        while index.sync_once():
            pass
        self.assertEqual(self.ids(author_key='sec_uid:realAbc', cursor=pending['next_cursor']), [IDS[0]])

    def test_gallery_ranked_pages_filter_across_library_and_bind_cursors(self):
        self.save(IDS[0], 'Zoo', duration='00:02:00')
        self.save(IDS[1], 'alpha', kind='图集', files=('one.jpg',))
        self.save(IDS[2], 'beta', duration_s=15)
        self.save(IDS[3], 'Alpha', duration_s=15)
        self.save(IDS[4], 'small', kind='实况', files=('one.mp4', 'two.jpg'))
        params = {'view': 'gallery', 'media_type': 'video', 'sort': 'duration_desc', 'limit': 1}
        pending = self.get(**params)
        self.assertEqual(pending['page_state'], 'index_pending')
        index = self.app.state.catalog_index
        while index.sync_once():
            pass
        self.assertEqual(self.ids(**params, cursor=pending['next_cursor']), [IDS[0], IDS[3], IDS[2]])
        first = self.get(**params)
        for change in ({'media_type': 'all'}, {'sort': 'newest'}):
            response = self.client.get(ROUTE, headers=AUTH, params=params | change | {'cursor': first['next_cursor']})
            self.assertEqual(response.json()['code'], 'cursor_mismatch')
        self.assertEqual(self.ids(view='gallery', media_type='images', sort='title_asc', limit=1), [IDS[1], IDS[4]])
        self.assertEqual(self.ids(view='gallery', sort='title_asc', q='alpha', limit=1), [IDS[1], IDS[3]])
        self.assertEqual(self.ids(view='gallery', sort='duration_desc', media_type='images', work_id=IDS[0]), [])
        self.store.set_favorite(IDS[2], True)
        self.store.set_favorite(IDS[0], True)
        self.assertEqual(self.ids(view='gallery', sort='duration_desc', favorite=True, limit=1), [IDS[0], IDS[2]])
        # A type-only edit must invalidate and update the side projection.
        with self.store.connect() as db:
            db.execute("UPDATE works SET type='图集' WHERE id=?", (IDS[0],))
        self.assertEqual(self.get(**params)['page_state'], 'index_pending')
        while index.sync_once():
            pass
        self.assertEqual(self.ids(**params), [IDS[3], IDS[2]])

    def test_long_titles_keep_their_global_order_and_fit_page_cursors(self):
        prefix = '很长的标题' * 700
        self.save(IDS[0], prefix + 'C', uid='123')
        self.save(IDS[1], prefix + 'a', uid='234')
        self.save(IDS[2], prefix + 'B', uid='123')
        index = self.app.state.catalog_index
        while index.sync_once():
            pass
        self.assertEqual(self.ids(view='gallery', sort='title_asc', limit=1), [IDS[1], IDS[2], IDS[0]])
        self.assertEqual(self.ids(view='gallery', sort='title_asc', author_key='uid:123', limit=1), [IDS[2], IDS[0]])
        self.assertEqual(self.ids(view='gallery', media_type='video', limit=1), [IDS[2], IDS[1], IDS[0]])

    def test_gallery_caches_projection_and_batches_aliases_without_opening_media(self):
        old = ['legacy-abcdef0123456789abcdef01', 'legacy-abcdef0123456789abcdef02']
        for i, work_id in enumerate(old):
            self.save(work_id, uid='123', kind='图集', files=(OLD_FILE,))
            self.store.link_work(IDS[i], work_id)
        self.save(IDS[2], kind='图集', files=('local.jpg',), static_cover='https://invalid.example/cover')
        index = self.app.state.catalog_index
        while index.sync_once():
            pass
        with (patch('app.store.Store._comment_work_id', side_effect=AssertionError('one alias query per item')),
              patch('app.library_index._gallery_assets', side_effect=AssertionError('must reuse narrow index')),
              patch('app.media_routes.open_regular_file', side_effect=AssertionError('list opened a media file')),
              patch.object(self.app.state.playback, 'prepare', side_effect=AssertionError('transcode'))):
            items = self.get(view='gallery')['items']
        self.assertTrue(items[0]['cover'].startswith(f'/api/media/{IDS[2]}/0?exp='))
        self.assertEqual([item['platform_work_id'] for item in items], [IDS[2], IDS[1], IDS[0]])
        self.assertNotIn('invalid.example', str(items))
        self.save(IDS[1], '直接编号优先')
        with self.store.connect() as db:
            db.execute('INSERT INTO work_aliases VALUES (?,?)', (IDS[3], old[0]))
        items = {item['id']: item for item in self.get(view='gallery')['items']}
        self.assertIsNone(items[old[0]]['platform_work_id'])
        self.assertIsNone(items[old[1]]['platform_work_id'])

    def test_lifespan_keeps_legacy_existence_and_backfill_off_request_path_and_mounts_availability(self):
        legacy = self.root / 'legacy'
        legacy.mkdir()
        app = make_app(self.root / 'data', self.media, token='test-library-ke_V9!7',
                       core=FakeCore(self.media), legacy_dir=legacy)
        store, index = app.state.store, app.state.catalog_index
        self.save('legacy-already-indexed', files=(OLD_FILE,))
        self.save(IDS[0], files=('movie.mp4',))
        (self.media / 'movie.mp4').write_bytes(b'video')
        entered, release = threading.Event(), threading.Event()

        def slow_backfill():
            entered.set()
            release.wait(8)
            return False

        with (patch.object(store, 'legacy_count', side_effect=AssertionError('startup must not count')),
              patch.object(app.state.legacy, 'start', side_effect=AssertionError('already indexed')),
              patch.object(index, '_probe_fts', slow_backfill),
              TestClient(app) as client):
            try:
                self.assertTrue(entered.wait(2))
                with store.connect() as db:
                    self.assertIsNotNone(db.execute('SELECT generation FROM catalog_index_clock').fetchone())
                self.assertEqual(client.get('/api/auth/session', headers=AUTH).status_code, 200)
                self.assertEqual(client.get(ROUTE, headers=AUTH).json()['items'][0]['id'], IDS[0])
                route = '/api/works/availability'
                self.assertEqual(client.post(route, json={'ids': [IDS[0]]}).status_code, 401)
                response = client.post(route, json={'ids': [IDS[0], IDS[1]]}, headers=AUTH)
                self.assertEqual(response.headers['cache-control'], 'no-store')
                self.assertEqual(response.json()['items'], [{'id': IDS[0], 'status': 'saved', 'work_id': IDS[0]},
                                                           {'id': IDS[1], 'status': 'needs_verification',
                                                            'reason': 'legacy_index_pending'}])
            finally:
                release.set()
        self.assertFalse(index.status()['running'])
