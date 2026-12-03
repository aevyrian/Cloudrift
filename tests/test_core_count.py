import json
import sys
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs

from curl_cffi.requests import Headers

from app.core import Core, DownloadBlocked
from app.net_guard import EgressGateway, GuardedResponse

SEC_UID = 'MS4wLjABAAAA_fixture_11_synthetic'


class CoreCountTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        source = str(Path('vendor/TikTokDownloader').resolve())
        sys.path.insert(0, source)
        self.addCleanup(sys.path.remove, source)
        from src.interface import template
        from src.custom import DATA_HEADERS, PARAMS_HEADERS

        self.calls = []
        self.result = {'user': {'sec_uid': SEC_UID, 'aweme_count': 70}}
        self.failure = None

        @asynccontextmanager
        async def transport(hop):
            self.calls.append(hop)
            stage = 'api' if '/aweme/' in hop.target.path else 'register'
            if self.failure == stage + '_error':
                raise OSError('private-error')
            status = 403 if self.failure == stage + '_http' else 200
            if self.failure == 'api_expired_once' and stage == 'api':
                status = 401
                self.failure = None
            headers = Headers({'Set-Cookie': '' if self.failure == 'missing_ttwid' else 'ttwid=visitor-only; Path=/; Secure; HttpOnly'})
            body = json.dumps(self.result).encode() if stage == 'api' else b'{}'
            if self.failure == stage + '_empty':
                body = b''
            elif self.failure == stage + '_captcha':
                body = '请完成验证'.encode()
            yield GuardedResponse(status, headers, hop.target.url, body)

        self.core = Core(source, '.', '.', egress_gateway=EgressGateway(transport=transport, resolver=lambda *args: ['8.8.8.8']))
        self.wait = AsyncMock(side_effect=AssertionError('下载等待不应用于数量查询'))
        for patcher in (
            patch.object(template, 'wait', self.wait),
            patch.dict(template.API.params, {'msToken': 'private-ms', 'uifid': 'private-uid', 'webid': 'private-web'}),
            patch.dict(DATA_HEADERS, {'Cookie': 'private-cookie', 'Authorization': 'private-auth', 'uifid': 'private-header'}),
            patch.dict(PARAMS_HEADERS, {'Cookie': 'private-cookie', 'Authorization': 'private-auth', 'uifid': 'private-header'}),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    async def test_independent_anonymous_request_has_no_login_identity_or_download_delay(self):
        from src.interface.template import API
        from src.encrypt import TtWid

        self.assertEqual(await self.core.author_count(SEC_UID), 70)
        registration, profile = self.calls
        self.assertEqual((registration.method, registration.target.host, registration.body),
                         ('POST', 'ttwid.bytedance.com', TtWid.DATA.encode()))
        self.assertEqual(profile.target.path, '/aweme/v1/web/user/profile/other/')
        self.assertEqual(parse_qs(profile.target.query)['sec_user_id'], [SEC_UID])
        self.assertEqual(profile.headers.get('Cookie'), 'ttwid=visitor-only')
        self.assertNotIn('Cookie', registration.headers)
        for hop in self.calls:
            self.assertNotIn('private-', hop.target.url)
            self.assertNotIn('private-', str(hop.headers))
        self.assertEqual(API.params['msToken'], 'private-ms')
        self.assertEqual(API.params['uifid'], 'private-uid')
        self.wait.assert_not_awaited()

    async def test_concurrent_profiles_share_visitor_and_refresh_once_on_explicit_expiry(self):
        import asyncio
        await asyncio.gather(*(self.core.author_count(SEC_UID) for _ in range(5)))
        self.assertEqual([hop.method for hop in self.calls], ['POST'] + ['GET'] * 5)
        self.failure = 'api_expired_once'
        self.assertEqual(await self.core.author_count(SEC_UID), 70)
        self.assertEqual([hop.method for hop in self.calls[-3:]], ['GET', 'POST', 'GET'])

    async def test_captcha_while_visitors_wait_stops_further_outbound_requests(self):
        import asyncio
        self.failure = 'register_captcha'
        results = await asyncio.gather(*(self.core.author_count(SEC_UID) for _ in range(5)), return_exceptions=True)
        self.assertTrue(all(isinstance(result, DownloadBlocked) for result in results))
        self.assertEqual([hop.method for hop in self.calls], ['POST'])

    async def test_zero_and_invalid_responses(self):
        self.result['user']['aweme_count'] = 0
        self.assertEqual(await self.core.author_count(SEC_UID), 0)
        for result in [None, {}, {'user': {}}, {'user': {'sec_uid': 'other', 'aweme_count': 1}},
                       *({'user': {'sec_uid': SEC_UID, 'aweme_count': value}} for value in [None, True, -1, 1.5, '7', 2**53])]:
            with self.subTest(result=result):
                self.result = result
                with self.assertRaises(RuntimeError):
                    await self.core.author_count(SEC_UID)

    async def test_initialization_and_profile_fail_closed_without_retry(self):
        for failure, count in [('register_error', 1), ('register_http', 1), ('register_empty', 1),
                               ('register_captcha', 1), ('missing_ttwid', 1),
                               ('api_http', 2), ('api_empty', 2), ('api_captcha', 2)]:
            with self.subTest(failure=failure):
                self.calls.clear()
                self.core._anonymous_visitor = None
                self.core._anonymous_visitor_blocked_until = 0
                self.failure = failure
                expected = DownloadBlocked if failure.endswith('_captcha') else RuntimeError
                with self.assertRaises(expected) as raised:
                    await self.core.author_count(SEC_UID)
                self.assertNotIn('private-', str(raised.exception))
                self.assertEqual(len(self.calls), count)
