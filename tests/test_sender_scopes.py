import asyncio
import re
from threading import Event
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import AsyncMock, patch
from urllib.parse import urlsplit
from uuid import uuid4
import tempfile
from pathlib import Path
from unittest import TestCase

from fastapi.testclient import TestClient
from app.main import make_app
from app.secret_settings import DataKeyConfig, SettingsCipher
from app.security import generate_scoped_token
from app.store import Store
from app.security_store import AuthConflictError
from app.media_routes import _LeasedFileResponse
from tests.test_comment_fixtures import CLIENT, setup_comment_accounts


KEY = 'PrivateSample_93!Q3'
NEXT = 'DifferentKey_47!B'
WORK = '7000000000000000007'
AUTHOR = 'https://www.douyin.com/user/SEC_user_123'


class FakeCore:
    ready = True
    error = ''

    async def start(self, *_):
        pass

    async def close(self):
        pass


class SenderScopeTests(TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.app = make_app(self.root / 'data', self.root / 'media', token=KEY, core=FakeCore())
        self.client = TestClient(self.app)
        self.addCleanup(self.app.state.media_lookup.close)
        self.admin = {'Authorization': 'Bearer ' + KEY}

    def sender(self, name='test'):
        response = self.client.post('/api/auth/scoped-tokens', headers=self.admin,
                                    json={'name': name, 'scope': 'sender'})
        self.assertEqual(response.status_code, 201, response.text)
        data = response.json()
        return {'Authorization': 'Bearer ' + data['token']}, data['item']['id']

    def test_auth_metadata_has_no_current_key_hint(self):
        self.assertEqual(self.client.get('/api/auth').json(), {'setup_required': False})

    def test_sender_scope_and_rotation(self):
        sender, token_id = self.sender()
        self.assertEqual(self.client.get('/api/tasks', headers=sender).status_code, 200)
        self.assertEqual(self.client.get('/api/settings', headers=sender).status_code, 403)
        self.assertNotIn('script_token', self.client.get('/api/settings', headers=self.admin).json())
        rotation = self.client.post(f'/api/auth/scoped-tokens/{token_id}/rotate', headers=self.admin)
        self.assertEqual(rotation.status_code, 201)
        self.assertEqual(self.client.get('/api/tasks', headers=sender).status_code, 401)
        self.assertEqual(self.client.post(f'/api/auth/scoped-tokens/{token_id}/rotate', headers=self.admin).status_code, 409)

    def test_setup_rate_limit_and_rotation(self):
        self.client = TestClient(make_app(self.root / 'new', self.root / 'media'))
        for _ in range(5):
            self.assertEqual(self.client.post('/api/auth/setup', json={'key': 'Abcde1'}).status_code, 422)
        limited = self.client.post('/api/auth/setup', json={'key': KEY})
        self.assertEqual(limited.status_code, 429)
        self.assertEqual(limited.json()['code'], 'auth_rate_limited')
        self.assertGreater(int(limited.headers['Retry-After']), 0)
        self.client = TestClient(make_app(self.root / 'new', self.root / 'media'))
        self.assertEqual(self.client.post('/api/auth/setup', json={'key': 'weak'}).status_code, 422)
        self.assertEqual(self.client.post('/api/auth/setup', json={'key': KEY}).status_code, 200)
        self.assertEqual(self.client.put('/api/auth/key', headers=self.admin, json={'key': NEXT}).status_code, 200)
        self.assertEqual(self.client.get('/api/auth/session', headers=self.admin).status_code, 401)

    def test_encrypted_settings_cas_uses_plaintext_and_epoch(self):
        cipher = SettingsCipher(DataKeyConfig(b'x' * 32))
        store = Store(self.root / 'encrypted', cipher=cipher, preset_token=KEY)
        self.assertTrue(store.set_settings({'cookie': 'sessionid=sensitive'}, expected_admin_epoch=1))
        self.assertTrue(store.set_settings({'cookie': 'sessionid=new'}, expected={'cookie': 'sessionid=sensitive'}))
        self.assertEqual(store.setting('cookie'), 'sessionid=new')
        with store.connect() as db:
            self.assertNotIn('sessionid', db.execute("SELECT value FROM settings WHERE key='cookie'").fetchone()[0])
        store.security_store.rotate_admin_key(1, NEXT)
        self.assertFalse(store.set_settings({'cookie': 'stale'}, expected_admin_epoch=1))
        with self.assertRaises(ValueError):
            Store(self.root / 'encrypted')

    def test_sender_exact_route_catalog(self):
        sender, _ = self.sender()
        allowed = {
            ('GET', '/api/tasks'), ('POST', '/api/tasks'), ('GET', '/api/author-count'),
            ('GET', '/api/sender/author-state'),
            ('GET', '/api/authors'), ('POST', '/api/authors'), ('PATCH', '/api/authors/{author_id}'),
            ('POST', '/api/authors/{author_id}/check'), ('POST', '/api/browse-history'),
            ('GET', '/api/cookie-sync/{request_id}'), ('POST', '/api/cookie-sync/{request_id}'),
            ('GET', '/api/comment-accounts'), ('GET', '/api/comment-accounts/bind/{nonce}'),
            ('POST', '/api/comment-accounts/bind/{nonce}'), ('POST', '/api/comment-accounts/blocked'),
            ('POST', '/api/works/{work_id}/comments/browser'),
            ('GET', '/api/works/{work_id}/comments/browser/{token}'),
            *{('POST', f'/api/works/{{work_id}}/comments/browser/{{token}}/{op}')
              for op in ('claim', 'permit', 'page', 'finish')},
            ('GET', '/api/comment-batches/{batch_id}/browser'), ('POST', '/api/comment-batches/{batch_id}/pause'),
            ('POST', '/api/comment-batches/{batch_id}/stop'),
        }
        public = {('GET', '/api/auth'), ('POST', '/api/auth/setup')}
        protected = set()
        for route in self.app.routes:
            if not route.path.startswith('/api/') or not hasattr(route, 'methods'):
                continue
            for method in route.methods:
                pair = (method, route.path)
                if pair in allowed or pair in public:
                    protected.add(pair)
                    continue
                path = re.sub(r'\{[^}]+\}', '1234567890123456789', route.path)
                with self.subTest(method=method, path=path):
                    result = self.client.request(method, path, headers=sender, json={})
                    self.assertEqual(result.status_code, 403)
        self.assertTrue(allowed <= protected)

    def test_sender_tasks_authors_count_and_history(self):
        sender, _ = self.sender()
        call = lambda m, p, **kw: self.client.request(m, p, headers=sender, **kw)
        app_store = self.app.state.store
        for payload in ({'kind':'detail','accept_quality':True}, {'kind':'auto'}, {'kind':'collection'}):
            self.assertEqual(call('POST', '/api/tasks', json={'link':WORK, **payload}).status_code, 403)
        response = call('POST', '/api/tasks', json={'link':WORK, 'kind':'detail'})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(call('POST', '/api/tasks', json={'link':AUTHOR, 'kind':'author','name':'作者'}).status_code, 200)
        task_id = response.json()['id']
        app_store.update_task(task_id, message='Cookie: sensitive')
        tasks = call('GET', '/api/tasks').json()
        self.assertTrue(all('message' not in task and 'download_dir' not in task for task in tasks))
        for key, value in {'enabled':True, 'favorite':False, 'interval_minutes':99}.items():
            self.assertEqual(call('POST','/api/authors',json={'url':AUTHOR,key:value}).status_code,403)
        response = call('POST','/api/authors',json={'url':AUTHOR,'name':'作者','frequency':'weekly'})
        self.assertEqual(response.status_code,200,response.text)
        author_id = response.json()['id']
        self.assertEqual(call('GET','/api/authors').json()[0]['id'],author_id)
        author = '/api/authors/' + author_id
        self.assertEqual(call('PATCH',author,json={'starred':True}).status_code,403)
        self.assertEqual(call('PATCH',author,json={'frequency':'monthly'}).status_code,200)
        self.assertEqual(call('POST',author+'/check').status_code,200)
        with patch.object(self.app.state.service.core, 'author_count', create=True,
                          new_callable=AsyncMock, return_value=42):
            self.assertEqual(call('GET','/api/author-count?sec_uid=SEC_user_123').json()['count'],42)
        event = {'event_id':str(uuid4()),'url':'https://www.douyin.com/video/'+WORK,
                 'viewed_at':'2025-01-01T00:00:00.000Z','author_url':AUTHOR,'work_id':WORK,'title':'测试作品','author_name':'作者'}
        result = call('POST','/api/browse-history',json={'items':[event]})
        self.assertEqual(result.status_code,200,result.text)

    def test_cookie_first_submit_isolation_and_admin_epoch(self):
        sender, _ = self.sender()
        other, _ = self.sender('other')
        create = self.client.post('/api/cookie-sync', headers=self.admin)
        path = '/api/cookie-sync/' + create.json()['id']
        self.assertEqual(self.client.get(path, headers=sender).status_code, 200)
        self.assertEqual(self.client.post(path, headers=sender, json={'error':'read_failed'}).status_code,202)
        self.assertEqual(self.client.get(path, headers=sender).status_code,200)
        self.assertEqual(self.client.get(path, headers=other).status_code,404)
        self.assertEqual(self.client.post(path, headers=other, json={'error':'read_failed'}).status_code,404)
        self.assertEqual(self.client.get(path, headers=self.admin).status_code,200)
        self.assertEqual(self.client.put('/api/auth/key', headers=self.admin, json={'key':NEXT}).status_code,200)
        self.assertEqual(self.client.get(path, headers=sender).status_code,404)

    def test_browser_sender_ownership_and_risk_report(self):
        sender, _ = self.sender()
        other, _ = self.sender('other')
        store = self.app.state.store
        identities = setup_comment_accounts(store)
        store.save_work({'id':WORK,'type':'视频'},['sample.mp4'])
        accounts = '/api/comment-accounts'
        self.assertEqual(self.client.get(accounts,headers=sender).status_code,200)
        nonce = self.client.post(accounts+'/bind',headers=self.admin,json={'role':'secondary'}).json()['nonce']
        bind = accounts+'/bind/'+nonce
        self.assertEqual(self.client.get(bind,headers=sender).status_code,200)
        self.assertEqual(self.client.post(bind,headers=sender,json={'fingerprint':identities['secondary']}).status_code,200)
        self.assertEqual(self.client.get(bind,headers=other).status_code,403)
        store.comment_accounts.resume(True)
        url = f'/api/works/{WORK}/comments/browser'
        self.assertEqual(self.client.post(url,headers=sender,json={'account_role':'primary','allow_primary':True}).status_code,403)
        self.assertEqual(self.client.post(url,headers=sender,json={'account_role':'secondary','allow_primary':True}).status_code,403)
        started = self.client.post(url,headers=sender,json={'account_role':'secondary','allow_primary':False})
        self.assertEqual(started.status_code,200,started.text)
        url += '/' + started.json()['token']
        claim = {'fingerprint':identities['secondary'],'client_id':CLIENT}
        self.assertEqual(self.client.post(url+'/claim',headers=other,json=claim).status_code,403)
        self.assertEqual(self.client.post(url+'/claim',headers=sender,json=claim).status_code,200)
        identity_headers = {'X-Cloudrift-Comment-Identity':identities['secondary'],'X-Cloudrift-Comment-Client':CLIENT}
        self.assertEqual(self.client.get(url,headers=other|identity_headers).status_code,403)
        headers = sender|identity_headers
        self.assertEqual(self.client.get(url,headers=headers).status_code,200)
        permit = self.client.post(url+'/permit',headers=headers,json={'root_id':'','cursor':0})
        self.assertTrue(permit.json()['ready'],permit.text)
        response = self.client.post(url+'/page',headers=headers,
            json={'root_id':'','cursor':0,'permit':permit.json()['permit'],
                  'payload':{'status_code':0,'comments':[],'has_more':0,'cursor':0,'total':0}})
        self.assertEqual(response.status_code,200,response.text)
        self.assertEqual(self.client.post(url+'/finish',headers=headers,json={'status':'complete'}).status_code,200)
        self.assertEqual(self.client.post(accounts+'/blocked',headers=sender,json={'fingerprint':identities['primary']}).status_code,403)
        self.assertEqual(self.client.post(accounts+'/blocked',headers=sender,json={'fingerprint':identities['secondary']}).status_code,200)

    def test_batch_handoff_requires_current_work_proof_and_never_rebinds(self):
        sender, token_id = self.sender()
        other, _ = self.sender('other')
        service = self.app.state.service.comment_batches
        store = self.app.state.store
        setup_comment_accounts(store)
        store.save_author('author',AUTHOR,'作者')
        store.save_work({'id':WORK,'sec_uid':'SEC_user_123'},['sample.mp4'])
        service.ready = True
        start = '/api/authors/author/comment-batches'
        payload = {'channel':'browser','allow_primary':False,'request_id':'a'*32}
        response = self.client.post(start,headers=self.admin,json=payload)
        self.assertEqual(response.status_code,200,response.text)
        path = '/api/comment-batches/' + response.json()['batch']['id']
        current = self.client.get(path+'/browser',headers=self.admin).json()['work']
        self.assertEqual(self.client.get(path+'/browser',headers=sender).status_code,403)
        proof = {'X-Cloudrift-Comment-Handoff':current['token']}
        self.assertEqual(self.client.get(path+'/browser',headers=sender|proof).status_code,200)
        for suffix in ('pause','stop'):
            self.assertEqual(self.client.post(path+'/'+suffix,headers=other|proof).status_code,403)
        self.assertEqual(self.client.get(path+'/browser',headers=other|proof).status_code,403)
        self.assertEqual(self.client.post(path+'/pause',headers=sender).status_code,200)
        self.assertEqual(self.client.post(path+'/stop',headers=sender).status_code,200)
        self.assertEqual(self.client.delete('/api/auth/scoped-tokens/'+token_id,headers=self.admin).status_code,204)
        self.assertEqual(self.client.get(path+'/browser',headers=sender).status_code,401)

    def test_concurrent_sender_rotation_has_exactly_one_winner(self):
        _, token_id = self.sender()
        security = self.app.state.store.security_store
        def rotate(_):
            try:
                return security.rotate_scoped_token(token_id, expected_epoch=1)
            except AuthConflictError:
                return None
        with ThreadPoolExecutor(max_workers=2) as pool:
            winners = [item for item in pool.map(rotate, range(2)) if item is not None]
        self.assertEqual(len(winners),1)

    def test_media_range_head_renewal_epoch_and_verified_handle(self):
        store = self.app.state.store
        media = self.root / 'media'
        source = media / 'sample.mp4'
        source.write_bytes(b'0123456789')
        poison = media / 'poison.mp4'
        poison.write_bytes(b'abcdefghij')
        (media / 'bad.svg').write_text('<svg/>')
        store.save_work({'id':WORK},[source.name,'bad.svg'])
        detail = self.client.get(f'/api/works/{WORK}',headers=self.admin).json()
        signed = detail['files'][0]
        self.assertEqual(set(signed),{'name','url','playback_url','expires_at'})
        path = signed['url']
        response = self.client.get(path,headers={'Range':'bytes=2-4'})
        self.assertEqual((response.status_code,response.content),(206,b'234'))
        self.assertEqual(response.headers['cache-control'],'private, no-store')
        self.assertEqual(response.headers['x-content-type-options'],'nosniff')
        self.assertEqual(self.client.get(path,headers={'Range':'bytes=12-'}).status_code,416)
        full = self.client.get(path,headers={'Range':'bytes=2-4','If-Range':'"other"'} )
        self.assertEqual((full.status_code,full.content),(200,b'0123456789'))
        head = self.client.head(path)
        self.assertEqual((head.status_code,head.content,head.headers['content-length']),(200,b'','10'))
        self.assertEqual(self.client.get(path+'&token=',headers=self.admin).status_code,401)
        self.assertEqual(self.client.get(signed['playback_url']+'?'+urlsplit(path).query).status_code,401)
        self.assertEqual(self.client.get(detail['files'][1]['url']).status_code,404)
        renew = self.client.post('/api/media/sign',headers=self.admin,json={'kind':'work-original','work_id':WORK,'index':0})
        self.assertEqual(renew.status_code,200,renew.text)
        original_call = _LeasedFileResponse.__call__
        async def interpose(response, scope, receive, send):
            # No ASGI pathsend or open-by-path is permitted after verification.
            response.path = poison
            return await original_call(response, {**scope,'extensions':{'http.response.pathsend':{}}}, receive, send)
        with patch.object(_LeasedFileResponse,'__call__',interpose):
            self.assertEqual(self.client.get(path).content,b'0123456789')
        self.assertEqual(self.client.put('/api/auth/key',headers=self.admin,json={'key':NEXT}).status_code,200)
        self.assertEqual(self.client.get(path).status_code,401)

    def test_revocation_during_cookie_core_start_cannot_commit(self):
        sender, token_id = self.sender()
        store = self.app.state.store
        store.set_setting('cookie','sessionid=old-test')
        entered, release = Event(), Event()
        starts = []
        async def start(cookie='', directory=''):
            starts.append(cookie)
            if cookie == 'sessionid=proposed-test':
                entered.set()
                if not await asyncio.to_thread(release.wait, 5):
                    raise RuntimeError('test did not release start')
        with self.client, patch('app.cookie_sync.verify_cookie', AsyncMock(return_value=True)), \
                patch.object(self.app.state.service.core, 'start', side_effect=start):
            path = '/api/cookie-sync/' + self.client.post('/api/cookie-sync',headers=self.admin).json()['id']
            result = self.client.post(path,headers=sender,json={'cookie':'sessionid=proposed-test'})
            self.assertEqual(result.status_code,202,result.text)
            try:
                self.assertTrue(entered.wait(5))
                self.assertEqual(self.client.delete('/api/auth/scoped-tokens/'+token_id,headers=self.admin).status_code,204)
            finally:
                release.set()
            async def completed():
                await self.app.state.cookie_sync.task
            self.client.portal.call(completed)
            self.assertEqual(store.setting('cookie'),'sessionid=old-test')
            self.assertEqual(starts[-2:],['sessionid=proposed-test','sessionid=old-test'])
            self.assertEqual(self.client.get(path,headers=self.admin).json()['reason'],'changed')

    def test_signed_attachment_and_cursor_rotation(self):
        store = self.app.state.store
        store.save_work({'id':WORK}, ['sample.mp4'])
        store.save_work({'id':str(int(WORK)+1)}, ['sample.mp4'])
        image = store.root / 'comment-assets' / 'attachment.jpg'
        image.parent.mkdir(exist_ok=True)
        image.write_bytes(b'test jpg')
        asset = 'b' * 32
        with store.connect() as db:
            db.execute("INSERT INTO comments VALUES (?, '1', '', '', '', '', '', 0, 0, 0, '', '')", (WORK,))
            db.execute("INSERT INTO comment_assets(id,work_id,comment_id,kind,source_url,relative_path,status) "
                       "VALUES (?,?,'1','image','','comment-assets/attachment.jpg','saved')", (asset,WORK))
        url = f'/api/works/{WORK}/comments'
        item = self.client.get(url,headers=self.admin).json()['items'][0]['attachments'][0]
        self.assertIn('expires_at',item)
        self.assertEqual(self.client.get(item['url']).content,b'test jpg')
        self.assertEqual(self.client.head(item['url']).status_code,200)
        self.assertEqual(self.client.get(item['url']+'&token=',headers=self.admin).status_code,401)
        sign = self.client.post('/api/media/sign',headers=self.admin,json={'kind':'comment-asset','work_id':WORK,'index':asset})
        self.assertEqual(sign.status_code,200,sign.text)
        self.assertEqual(self.client.get(sign.json()['url']).content,b'test jpg')
        self.assertEqual(self.client.post('/api/media/sign',headers=self.admin,
            json={'kind':'comment-asset','work_id':str(int(WORK)+1),'index':asset}).status_code,404)
        cursor = self.client.get('/api/library/v2?limit=1',headers=self.admin).json()['next_cursor']
        self.assertTrue(cursor)
        self.assertEqual(self.client.put('/api/auth/key',headers=self.admin,json={'key':NEXT}).status_code,200)
        self.assertEqual(self.client.get(item['url']).status_code,401)
        new_admin = {'Authorization':'Bearer '+NEXT}
        result = self.client.get('/api/library/v2',headers=new_admin,params={'limit':1,'cursor':cursor})
        self.assertEqual(result.status_code,422)
        self.assertEqual(result.json()['code'],'cursor_mismatch')

    def test_scoped_shaped_legacy_admin_is_not_locked_out(self):
        legacy_key = generate_scoped_token()
        root = self.root / 'legacy-sender-shaped'
        store = Store(root)
        with store.connect() as db:
            db.execute("INSERT INTO settings VALUES ('access_token', json_quote(?))", (legacy_key,))
        app = make_app(root, self.root / 'media', core=FakeCore())
        self.assertEqual(TestClient(app).get('/api/auth/session',
            headers={'Authorization':'Bearer '+legacy_key}).status_code,200)
