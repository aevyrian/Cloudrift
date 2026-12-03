import asyncio
import tempfile
import unittest
from contextlib import asynccontextmanager
from unittest.mock import Mock, patch

from curl_cffi.requests import Headers

from app.cookie_sync import CookieSync, verify_cookie
from app.core import Core
from app.net_guard import EgressDenied, EgressGateway, GuardedResponse
from app.store import Store
from app.security import Principal


OWNER = 'test-admin-key_V9!7'
ADMIN = Principal('admin', 1)
OLD = 'sessionid_ss=old-test-value; ttwid=old'
NEW = 'sessionid_ss=new-test-value; ttwid=new'


class CoreStub:
    def __init__(self):
        self.ready = True
        self.calls = []
        self.fail = set()
        self.entered = asyncio.Event()
        self.resume = None
        self.rollback_entered = asyncio.Event()
        self.rollback_resume = None

    async def start(self, cookie, directory):
        self.calls.append(cookie)
        self.ready = False
        if cookie == NEW and self.resume:
            self.entered.set()
            await self.resume.wait()
        if cookie == OLD and self.rollback_resume:
            self.rollback_entered.set()
            await self.rollback_resume.wait()
        if cookie in self.fail:
            raise RuntimeError('private response: ' + cookie)
        self.ready = True


class ServiceStub:
    def __init__(self):
        self.lock = asyncio.Lock()
        self.core = CoreStub()


class SyncTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(self.tmp.name)
        self.store.set_setting('cookie', OLD)
        self.store.security_store.complete_setup(OWNER)
        self.service = ServiceStub()
        self.sync = CookieSync(self.store, self.service)

    async def asyncTearDown(self):
        await self.sync.close()
        self.tmp.cleanup()

    async def wait_status(self, request_id, statuses):
        async def poll():
            while True:
                current = await self.sync.view(request_id, ADMIN)
                if current['status'] in statuses:
                    return current
                await asyncio.sleep(.001)
        return await asyncio.wait_for(poll(), 2)

    async def test_cookie_probe_uses_current_core_gateway_and_proxy(self):
        calls = []

        @asynccontextmanager
        async def transport(hop):
            calls.append(hop)
            yield GuardedResponse(200, Headers(), hop.target.url, b'{"status_code":0,"notice_count":[]}')

        self.service.core.egress_gateway = EgressGateway(transport=transport, resolver=lambda *_: ["8.8.8.8"],
                                                         proxy_url="socks5://8.8.4.4:1080")
        first = await self.sync.create(ADMIN)
        with patch('app.cookie_sync.EgressGateway', side_effect=AssertionError('must use the current core gateway')):
            await self.sync.submit(first['id'], ADMIN, NEW)
            await asyncio.wait_for(self.sync.task, 2)
        self.assertEqual((await self.sync.view(first['id'], ADMIN))['status'], 'success')
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0].proxy.url, "socks5://8.8.4.4:1080")
        self.assertEqual(calls[0].headers['Cookie'], NEW)

    async def test_invalid_core_proxy_does_not_fall_back_to_a_direct_cookie_probe(self):
        core = self.service.core = Core(self.store.root, self.store.root / 'media')
        with self.assertRaises(EgressDenied):
            await core.start(proxy='http://unsupported-proxy.invalid:8080')
        first = await self.sync.create(ADMIN)
        with patch('app.cookie_sync.verify_cookie', return_value=False) as probe:
            await self.sync.submit(first['id'], ADMIN, NEW)
            await asyncio.wait_for(self.sync.task, 2)
            probe.assert_not_awaited()
        self.assertEqual(self.store.setting('cookie'), OLD)

    async def test_success_keeps_credentials_out_of_public_status_and_blocks_replay(self):
        with patch('app.cookie_sync.verify_cookie', return_value=True):
            first = await self.sync.create(ADMIN)
            self.assertEqual(first['status'], 'waiting')
            self.assertEqual((await self.sync.create(ADMIN))['id'], first['id'])
            with self.assertRaises(ValueError):
                await self.sync.view(first['id'], Principal('admin', 99))
            initial = await self.sync.submit(first['id'], ADMIN, NEW)
            self.assertEqual(initial['status'], 'validating')
            with self.assertRaises(ValueError):
                await self.sync.submit(first['id'], ADMIN, NEW)
            result = await self.wait_status(first['id'], {'success', 'failed'})
        self.assertEqual(result['status'], 'success')
        self.assertEqual(self.store.setting('cookie'), NEW)
        self.assertEqual(self.service.core.calls, [NEW])
        self.assertNotIn(OLD, str(result)); self.assertNotIn(NEW, str(result)); self.assertNotIn(OWNER, str(result))

    async def test_failed_probe_keeps_old_cookie_and_never_starts_core(self):
        with patch('app.cookie_sync.verify_cookie', return_value=False):
            first = await self.sync.create(ADMIN)
            await self.sync.submit(first['id'], ADMIN, NEW)
            result = await self.wait_status(first['id'], {'success', 'failed'})
        self.assertEqual(result['status'], 'failed')
        self.assertEqual(result['reason'], 'verify_failed')
        self.assertEqual(self.store.setting('cookie'), OLD)
        self.assertEqual(self.service.core.calls, [])
        self.assertNotIn(NEW, str(result))

    async def test_expiry_and_browser_error_are_single_use_and_redacted(self):
        with patch('app.cookie_sync.monotonic', return_value=100):
            first = await self.sync.create(ADMIN)
        with patch('app.cookie_sync.monotonic', return_value=701):
            with self.assertRaises(ValueError):
                await self.sync.submit(first['id'], ADMIN, NEW)
        second = await self.sync.create(ADMIN)
        result = await self.sync.submit(second['id'], ADMIN, error='sensitive-error-' + NEW)
        self.assertEqual(result['status'], 'failed')
        self.assertEqual(result['reason'], 'read_failed')
        self.assertNotIn(NEW, str(result))
        with self.assertRaises(ValueError):
            await self.sync.submit(second['id'], ADMIN, NEW)
        self.assertEqual(self.store.setting('cookie'), OLD)

    async def test_rejects_controls_empty_and_excessive_cookie_without_network(self):
        for value in ('', 'sessionid=x\r\nCookie: bad', 'x=' + 'x' * 30000):
            first = await self.sync.create(ADMIN)
            with patch('app.cookie_sync.verify_cookie') as check:
                result = await self.sync.submit(first['id'], ADMIN, value)
                self.assertEqual(result['status'], 'failed')
                check.assert_not_called()
            self.assertEqual(self.store.setting('cookie'), OLD)

    async def test_cookie_changed_during_validation_does_not_overwrite_newer_value(self):
        entered, release = asyncio.Event(), asyncio.Event()
        async def verify(_cookie):
            entered.set(); await release.wait(); return True
        with patch('app.cookie_sync.verify_cookie', verify):
            request = await self.sync.create(ADMIN)
            await self.sync.submit(request['id'], ADMIN, NEW)
            await entered.wait()
            self.store.set_setting('cookie', 'sessionid_ss=changed-by-user')
            release.set()
            result = await self.wait_status(request['id'], {'success', 'failed'})
        self.assertEqual(result['status'], 'failed')
        self.assertEqual(result['reason'], 'changed')
        self.assertEqual(self.store.setting('cookie'), 'sessionid_ss=changed-by-user')
        self.assertEqual(self.service.core.calls, [])

    async def test_waits_for_download_lock_and_does_not_break_active_work(self):
        await self.service.lock.acquire()
        with patch('app.cookie_sync.verify_cookie', return_value=True):
            request = await self.sync.create(ADMIN)
            await self.sync.submit(request['id'], ADMIN, NEW)
            await self.wait_status(request['id'], {'waiting_apply'})
            self.assertEqual(self.service.core.calls, [])
            self.assertEqual(self.store.setting('cookie'), OLD)
            self.service.lock.release()
            result = await self.wait_status(request['id'], {'success', 'failed'})
        self.assertEqual(result['status'], 'success')
        self.assertEqual(self.store.setting('cookie'), NEW)

    async def test_rotated_admin_while_waiting_for_lock_is_not_authorized(self):
        await self.service.lock.acquire()
        with patch('app.cookie_sync.verify_cookie', return_value=True):
            request = await self.sync.create(ADMIN)
            await self.sync.submit(request['id'], ADMIN, NEW)
            await self.wait_status(request['id'], {'waiting_apply'})
            self.store.security_store.rotate_admin_key(1, 'rotated-test-ad_V9!7')
            self.service.lock.release()
            await asyncio.sleep(.02)
        self.assertEqual(self.store.setting('cookie'), OLD)
        self.assertEqual(self.service.core.calls, [])
        with self.assertRaises(ValueError):
            await self.sync.view(request['id'], ADMIN)

    async def test_start_failure_recovers_old_cookie_and_does_not_expose_error(self):
        self.service.core.fail.add(NEW)
        with patch('app.cookie_sync.verify_cookie', return_value=True):
            request = await self.sync.create(ADMIN)
            await self.sync.submit(request['id'], ADMIN, NEW)
            result = await self.wait_status(request['id'], {'success', 'failed'})
        self.assertEqual(result['status'], 'failed')
        self.assertEqual(result['reason'], 'apply_failed')
        self.assertEqual(self.store.setting('cookie'), OLD)
        self.assertEqual(self.service.core.calls, [NEW, OLD])
        self.assertTrue(self.service.core.ready)
        self.assertNotIn(NEW, str(result)); self.assertNotIn('private response', str(result))

    async def test_core_restore_failure_is_reported_without_leaking_secrets(self):
        self.service.core.fail.update({NEW, OLD})
        with patch('app.cookie_sync.verify_cookie', return_value=True):
            request = await self.sync.create(ADMIN)
            await self.sync.submit(request['id'], ADMIN, NEW)
            result = await self.wait_status(request['id'], {'success', 'failed'})
        self.assertEqual(result['status'], 'failed')
        self.assertEqual(result['reason'], 'rollback_failed')
        self.assertIn('核心', result['message'])
        self.assertEqual(self.store.setting('cookie'), OLD)
        self.assertNotIn(NEW, str(result)); self.assertNotIn(OLD, str(result))

    async def test_cancel_during_start_restores_old_core_before_close_returns(self):
        self.service.core.resume = asyncio.Event()
        with patch('app.cookie_sync.verify_cookie', return_value=True):
            request = await self.sync.create(ADMIN)
            await self.sync.submit(request['id'], ADMIN, NEW)
            await self.service.core.entered.wait()
            await self.sync.close()
        self.assertEqual(self.store.setting('cookie'), OLD)
        self.assertEqual(self.service.core.calls, [NEW, OLD])
        self.assertTrue(self.service.core.ready)
        self.assertFalse(self.service.lock.locked())

    async def test_failed_database_write_restores_old_core(self):
        original = self.store.set_settings
        def write(values, **kwargs):
            if values.get('cookie') == NEW:
                raise OSError('private candidate: ' + NEW)
            return original(values, **kwargs)
        with patch('app.cookie_sync.verify_cookie', return_value=True), patch.object(self.store, 'set_settings', side_effect=write):
            request = await self.sync.create(ADMIN)
            await self.sync.submit(request['id'], ADMIN, NEW)
            result = await self.wait_status(request['id'], {'success', 'failed'})
        self.assertEqual(result['status'], 'failed')
        self.assertEqual(self.store.setting('cookie'), OLD)
        self.assertEqual(self.service.core.calls, [NEW, OLD])
        self.assertNotIn(NEW, str(result))

    async def test_candidate_account_conflict_preserves_bindings_when_invalidation_fails(self):
        old = 'uid_tt=old-synthetic; sessionid=old-synthetic'
        candidate = 'uid_tt=small-synthetic; sessionid=small-synthetic'
        self.store.set_setting('cookie', old)
        self.store.comment_accounts.bind_cookie(candidate)
        self.store.comment_accounts.resume(True)
        primary = self.store.setting('comment_account_primary')
        secondary = self.store.setting('comment_account_secondary')
        self.sync.account = Mock()
        self.sync.account.invalidate.side_effect = RuntimeError('synthetic failure')
        with patch('app.cookie_sync.verify_cookie', return_value=True):
            request = await self.sync.create(ADMIN)
            await self.sync.submit(request['id'], ADMIN, candidate)
            result = await self.wait_status(request['id'], {'success', 'failed'})
        self.assertEqual(result['status'], 'failed')
        self.assertEqual(self.store.setting('cookie'), old)
        self.assertEqual(self.store.setting('comment_account_primary'), primary)
        self.assertEqual(self.store.setting('comment_account_secondary'), secondary)
        self.assertFalse(self.store.comment_accounts.status()['paused'])
        self.assertNotIn(candidate, str(result))

    async def test_candidate_account_conflict_rolls_back_database_transaction(self):
        old = 'uid_tt=old-synthetic; sessionid=old-synthetic'
        candidate = 'uid_tt=small-synthetic; sessionid=small-synthetic'
        self.store.set_setting('cookie', old)
        self.store.comment_accounts.bind_cookie(candidate)
        self.store.comment_accounts.resume(True)
        primary = self.store.setting('comment_account_primary')
        secondary = self.store.setting('comment_account_secondary')
        with patch('app.cookie_sync.verify_cookie', return_value=True), patch.object(
                self.store.comment_accounts, 'reconcile_primary', side_effect=OSError('synthetic failure')):
            request = await self.sync.create(ADMIN)
            await self.sync.submit(request['id'], ADMIN, candidate)
            result = await self.wait_status(request['id'], {'success', 'failed'})
        self.assertEqual(result['status'], 'failed')
        self.assertEqual(self.store.setting('cookie'), old)
        self.assertEqual(self.store.setting('comment_account_primary'), primary)
        self.assertEqual(self.store.setting('comment_account_secondary'), secondary)
        self.assertFalse(self.store.comment_accounts.status()['paused'])
        self.assertNotIn(candidate, str(result))

    async def test_cookie_changed_during_core_start_is_not_overwritten(self):
        self.service.core.resume = asyncio.Event()
        with patch('app.cookie_sync.verify_cookie', return_value=True):
            request = await self.sync.create(ADMIN)
            await self.sync.submit(request['id'], ADMIN, NEW)
            await self.service.core.entered.wait()
            newer = 'sessionid_ss=changed-outside-lock'
            self.store.set_setting('cookie', newer)
            self.service.core.resume.set()
            result = await self.wait_status(request['id'], {'success', 'failed'})
        self.assertEqual(result['reason'], 'changed')
        self.assertEqual(self.store.setting('cookie'), newer)
        self.assertEqual(self.service.core.calls, [NEW, newer])

    async def test_admin_key_rotation_during_core_start_restores_old_core(self):
        self.service.core.resume = asyncio.Event()
        with patch('app.cookie_sync.verify_cookie', return_value=True):
            request = await self.sync.create(ADMIN)
            await self.sync.submit(request['id'], ADMIN, NEW)
            await self.service.core.entered.wait()
            self.store.security_store.rotate_admin_key(1, 'rotated-test-ad_V9!7')
            self.service.core.resume.set()
            await asyncio.wait_for(self.sync.task, 2)
        self.assertEqual(self.store.setting('cookie'), OLD)
        self.assertEqual(self.service.core.calls, [NEW, OLD])
        with self.assertRaises(ValueError):
            await self.sync.view(request['id'], ADMIN)

    async def test_close_before_worker_starts_fails_without_changing_cookie(self):
        with patch('app.cookie_sync.verify_cookie', return_value=True):
            request = await self.sync.create(ADMIN)
            await self.sync.submit(request['id'], ADMIN, NEW)
            await self.sync.close()
        self.assertEqual((await self.sync.view(request['id'], ADMIN))['status'], 'failed')
        self.assertEqual(self.store.setting('cookie'), OLD)
        self.assertEqual(self.service.core.calls, [])

    async def test_new_owner_replaces_old_waiter_without_waiting_for_download(self):
        await self.service.lock.acquire()
        try:
            with patch('app.cookie_sync.verify_cookie', return_value=True):
                old = await self.sync.create(ADMIN)
                old_item = self.sync.item
                await self.sync.submit(old['id'], ADMIN, NEW)
                await self.wait_status(old['id'], {'waiting_apply'})
                self.store.security_store.rotate_admin_key(1, 'new-owner_V9!7')
                first, second = await asyncio.wait_for(asyncio.gather(
                    self.sync.create(Principal('admin', 2)), self.sync.create(Principal('admin', 2))), 1)
            self.assertEqual(first['id'], second['id'])
            self.assertNotEqual(first['id'], old['id'])
            self.assertEqual(first['status'], 'waiting')
            self.assertEqual(old_item['reason'], 'changed')
            self.assertEqual(self.service.core.calls, [])
            self.assertEqual(self.store.setting('cookie'), OLD)
        finally:
            self.service.lock.release()

    async def test_new_owner_waits_for_old_core_recovery(self):
        core = self.service.core
        core.resume = asyncio.Event()
        core.rollback_resume = asyncio.Event()
        with patch('app.cookie_sync.verify_cookie', return_value=True):
            old = await self.sync.create(ADMIN)
            old_item = self.sync.item
            await self.sync.submit(old['id'], ADMIN, NEW)
            await core.entered.wait()
            self.store.security_store.rotate_admin_key(1, 'new-owner_V9!7')
            replacement = asyncio.create_task(self.sync.create(Principal('admin', 2)))
            await asyncio.wait_for(core.rollback_entered.wait(), 1)
            self.assertFalse(replacement.done())
            self.assertEqual(core.calls, [NEW, OLD])
            core.rollback_resume.set()
            new = await asyncio.wait_for(replacement, 1)
        self.assertEqual(new['status'], 'waiting')
        self.assertEqual(old_item['reason'], 'changed')
        self.assertEqual(self.store.setting('cookie'), OLD)
        self.assertTrue(core.ready)

    async def test_repeated_close_does_not_cancel_core_recovery(self):
        core = self.service.core
        core.resume = asyncio.Event()
        core.rollback_resume = asyncio.Event()
        with patch('app.cookie_sync.verify_cookie', return_value=True):
            request = await self.sync.create(ADMIN)
            await self.sync.submit(request['id'], ADMIN, NEW)
            await core.entered.wait()
            first = asyncio.create_task(self.sync.close())
            await asyncio.wait_for(core.rollback_entered.wait(), 1)
            second = asyncio.create_task(self.sync.close())
            await asyncio.sleep(.01)
            self.assertFalse(second.done())
            core.rollback_resume.set()
            await asyncio.wait_for(asyncio.gather(first, second), 1)
        self.assertEqual(core.calls, [NEW, OLD])
        self.assertTrue(core.ready)
        self.assertEqual(self.store.setting('cookie'), OLD)


class ProbeTests(unittest.IsolatedAsyncioTestCase):
    async def test_online_probe_requires_signed_in_shape(self):
        class Response:
            status_code = 200
            body = {'status_code': 0, 'notice_count': []}
            def json(self):
                if isinstance(self.body, Exception): raise self.body
                return self.body
        response = Response()
        calls = []
        class Gateway:
            def __init__(self, **kwargs): pass
            async def request(self, purpose, method, url, **kwargs):
                calls.append((url, kwargs)); return response
        with patch('app.cookie_sync.EgressGateway', Gateway):
            self.assertTrue(await verify_cookie(NEW))
            url, kwargs = calls.pop()
            self.assertEqual(url, 'https://www.douyin.com/aweme/v1/web/notice/count/?aid=6383&device_platform=webapp')
            self.assertEqual(kwargs['max_redirects'], 0)
            self.assertTrue(kwargs['allow_cookies'])
            self.assertEqual(kwargs['headers']['Cookie'], NEW)
            for body in ({'status_code': 8}, {'status_code': 0}, {'status_code': False, 'notice_count': []}, ValueError('private response')):
                response.body = body
                self.assertFalse(await verify_cookie(NEW))
            response.status_code = 302
            self.assertFalse(await verify_cookie(NEW))


if __name__ == '__main__':
    unittest.main()
