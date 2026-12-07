import json
import tempfile
from contextlib import asynccontextmanager
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs

from curl_cffi.requests import Headers

from app.core import Core, DownloadBlocked
from app.net_guard import EgressDenied, EgressGateway, GuardedResponse

WORK = "1234567890123456789"


class CoreEgressTests(unittest.IsolatedAsyncioTestCase):
    async def test_mixed_queue_input_fails_before_network(self):
        with tempfile.TemporaryDirectory() as temp:
            transport = AsyncMock(side_effect=AssertionError("network"))
            gateway = EgressGateway(transport=transport)
            core = Core(Path(temp), Path(temp) / "media", egress_gateway=gateway)
            core.ready = True
            for invalid in ("https://example.invalid/", "https://127.0.0.1/"):
                with self.subTest(invalid=invalid), self.assertRaises(EgressDenied):
                    await core.parse(f"https://v.douyin.com/example/ {invalid} {WORK}", "detail", None)
            transport.assert_not_called()


class RecordedDownloadTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.calls = []
        self.mode = "original"
        self.version = 1
        self.media_status = {}
        self.metadata_redirect = False
        self.cookie = "sessionid=synthetic-session-fixture; uifid=synthetic-uifid"
        self.media_domain = "fixture.douyinvod.com"
        self.core = Core(self.root / "data", self.root / "media", egress_gateway=EgressGateway(
            transport=self.transport, resolver=lambda *_: ["8.8.8.8"],
        ))
        await self.core.start(cookie=self.cookie)
        self.addAsyncCleanup(self.core.close)
        from src.interface import template
        wait = patch.object(template, "wait", AsyncMock())
        wait.start()
        self.addCleanup(wait.stop)

    @asynccontextmanager
    async def transport(self, hop):
        self.calls.append(hop)
        path, host = hop.target.path, hop.target.host
        status, headers, content = 200, {}, b""
        if host in ("ttwid.bytedance.com", "mssdk.bytedance.com"):
            key = "ttwid" if host.startswith("ttwid") else "msToken"
            headers = {"Set-Cookie": key + "=synthetic-bootstrap-" + key + "; Path=/; Secure"}
        elif host == "v.douyin.com":
            landing = "https://v.douyin.com/second/" if path == "/first/" else f"https://www.douyin.com/video/{WORK}"
            status, headers = 302, {"Location": landing}
        elif path == "/aweme/v1/web/aweme/detail/":
            if self.metadata_redirect:
                yield GuardedResponse(302, Headers({"Location": "https://fixture.douyinvod.com/no-follow"}),
                                      hop.target.url)
                return
            bitrate = f"https://{self.media_domain}/bitrate-{self.version}?signature=media-test"
            detail = {"aweme_id": WORK, "desc": "fixture", "create_time": 1700000000,
                      "author": {"uid": "112233", "sec_uid": "valid-author", "nickname": "fixture"},
                      "video": {"duration": 1000, "play_addr": {"uri": "stable-uri" if self.mode == "original" else ""},
                                "bit_rate": [{"FPS": 30, "bit_rate": 100, "play_addr": {
                                    "data_size": 2, "height": 1280, "width": 720, "url_list": [bitrate] * 3}}]}}
            content = json.dumps({"aweme_detail": detail}).encode()
        elif path == "/aweme/v1/web/user/profile/self/":
            content = b'{"status_code":0,"user":{"nickname":"fixture"}}'
        elif path == "/aweme/v1/web/comment/list/":
            content = b'{"status_code":0,"comments":[],"cursor":0,"has_more":0,"total":0}'
        elif path == "/aweme/v1/play/":
            status, headers = 302, {"Location": f"https://{self.media_domain}/signed?signature=transient"}
        elif host == self.media_domain:
            status = self.media_status.get(path, 200)
            headers = {"Content-Type": "video/mp4", "Content-Length": "4"}
            content = b"data"
            if status == 200 and hop.headers.get("Range") == "bytes=0-0":
                status, content = 206, b"d"
                headers.update({"Content-Length": "1", "Content-Range": "bytes 0-0/4"})
        else:
            raise AssertionError(f"Unexpected fixture endpoint {host} {path}")
        yield GuardedResponse(status, Headers(headers), hop.target.url, content)

    async def test_share_api_original_probe_and_media_use_gateway(self):
        params = self.core.app.parameter
        params.headers_download.update({"cOoKiE": "must-not-send", "AUTHORIZATION": "must-not-send"})
        params.headers.update({"aUtHoRiZaTiOn": "must-not-send"})
        (item,) = await self.core.parse("share https://v.douyin.com/first/", "detail")
        self.assertEqual(item["id"], WORK)
        self.assertIn("video_id=stable-uri", item["downloads"])
        self.assertNotIn("signature", item["downloads"])
        files = await self.core.download(item)
        self.assertEqual((self.core.media_dir / files[0]).read_bytes(), b"data")
        short = [h for h in self.calls if h.target.host == "v.douyin.com"]
        self.assertEqual([h.target.path for h in short], ["/first/", "/second/"])
        detail = next(h for h in self.calls if h.target.path.endswith("/aweme/detail/"))
        self.assertEqual(parse_qs(detail.target.query)["aweme_id"], [WORK])
        self.assertIn("sessionid=synthetic-session-fixture", detail.headers["Cookie"])
        media = [h for h in self.calls if h.target.host == self.media_domain]
        self.assertGreaterEqual(len(media), 2)
        self.assertTrue(any(h.headers.get("Range") == "bytes=0-0" for h in media))
        for hop in self.calls:
            forbidden = {"authorization"} if hop is detail else {"authorization", "cookie"}
            self.assertFalse(forbidden.intersection(k.lower() for k in hop.headers))

    async def test_cookie_account_and_comments_use_only_metadata_credentials(self):
        self.assertEqual((await self.core.cookie_account("sessionid=independent-cookie"))["nickname"], "fixture")
        self.assertEqual((await self.core.comment_page(WORK))["items"], [])
        self.assertEqual(self.calls[-2].headers["Cookie"], "sessionid=independent-cookie")
        self.assertIn("sessionid=synthetic-session-fixture", self.calls[-1].headers["Cookie"])

    async def test_denied_media_propagates_without_refresh_and_429_cools_down(self):
        self.mode = "bitrate"
        (item,) = await self.core.parse(WORK, "detail")
        before = len(self.calls)
        with self.assertRaises(EgressDenied):
            await self.core.download(item | {"downloads": "https://169.254.169.254/latest/meta-data/"})
        self.assertEqual(len(self.calls), before)
        self.media_status["/bitrate-1"] = 429
        with self.assertRaisesRegex(DownloadBlocked, "429"):
            await self.core.download(item)
        self.assertTrue(self.core.media_blocked.is_set())
        before = len(self.calls)
        with self.assertRaisesRegex(DownloadBlocked, "429"):
            await self.core.download(item)
        self.assertEqual(len(self.calls), before)

    async def test_play_redirect_to_rotating_cdn_host_is_followed(self):
        for host in ("down-updatekh18.hbttl.cn", "v1.bdcgslb.com"):
            with self.subTest(host=host):
                self.media_domain = host
                self.version += 1
                (item,) = await self.core.parse(WORK, "detail")
                files = await self.core.download(item)
                self.assertTrue(files)
                self.assertIn(host, [hop.target.host for hop in self.calls])

    async def test_media_404_refreshes_metadata_once(self):
        self.mode = "bitrate"
        (item,) = await self.core.parse(WORK, "detail")
        self.media_status["/bitrate-1"] = 404
        self.version = 2
        files = await self.core.download(item)
        self.assertTrue(files)
        self.assertIn("bitrate-2", item["downloads"])
        self.assertEqual(sum(h.target.path.endswith("/aweme/detail/") for h in self.calls), 2)

    async def test_metadata_redirect_stops_without_retry_or_credential_forwarding(self):
        self.metadata_redirect = True
        before = len(self.calls)
        with self.assertRaises(EgressDenied):
            await self.core.parse(WORK, "detail")
        self.assertEqual(len(self.calls), before + 1)
        self.assertIn("Cookie", self.calls[-1].headers)

    async def test_embedded_free_text_link_and_proxy_direct_calls_fail_closed(self):
        from src.tools import DownloaderError
        links = self.core.parser.links
        before = len(self.calls)
        with self.assertRaises(DownloaderError):
            await links.run("https://v.douyin.com/first/")
        with self.assertRaises(DownloaderError):
            links.requester.request_url_get_proxy("https://v.douyin.com/first/", "fixture")
        with self.assertRaises(DownloaderError):
            links.requester.request_url_head_proxy("https://v.douyin.com/first/", "fixture")
        self.assertEqual(len(self.calls), before)

    async def test_get_and_post_proxy_branches_use_the_bound_gateway_only(self):
        from src.interface.template import API

        proxy = "socks5://fixture:synthetic-proxy-password@8.8.4.4:1080"
        await self.core.start(cookie=self.cookie, proxy=proxy)
        api = API(self.core.app.parameter, proxy=proxy)
        url = "https://www.douyin.com/aweme/v1/web/user/profile/self/"
        for method in ("GET", "POST"):
            data = {"example": "form"} if method == "POST" else None
            result = await api.request_data(url, method=method, data=data)
            self.assertEqual(result["status_code"], 0)
            sent = self.calls[-1]
            self.assertEqual((sent.method, sent.proxy.url), (method, proxy))
            self.assertIn("sessionid=synthetic-session-fixture", sent.headers["Cookie"])
            self.assertEqual(sent.body, b"example=form" if method == "POST" else None)
        api.proxy = "socks5://8.8.8.8:1080"
        before = len(self.calls)
        with self.assertRaises(EgressDenied):
            await api.request_data(url)
        self.assertEqual(len(self.calls), before)
