"""Offline egress policy and real curl_cffi loopback TLS contracts."""

import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
import os
from pathlib import Path
import ssl
import tempfile
import unittest
from unittest.mock import patch

import curl_cffi
from curl_cffi.requests import Headers

from app import net_guard as guard

P = guard.EgressPurpose
WORK = "7281234567890123456"
MIX = "7371234567890123456"
SHORT = "https://v.douyin.com/AbC123/"
VIDEO = "https://www.douyin.com/video/" + WORK
DETAIL = "https://www.douyin.com/aweme/v1/web/aweme/detail/"
MEDIA = "https://v3.douyinvod.com/video/tos/"
BOOT = "https://ttwid.bytedance.com/ttwid/union/register/"
PIC = "https://p3-pc-sign.douyinpic.com/path.png"
# Synthetic loopback TLS fixture, never used outside this test.
CERT, KEY = """-----BEGIN CERTIFICATE-----
MIIBsDCCAVegAwIBAgIUQFTJGybrxSjy9OZ6P0e4HMjeys0wCgYIKoZIzj0EAwIw
HjEcMBoGA1UEAwwTbWVkaWEtZ3VhcmQuaW52YWxpZDAeFw0yMDAxMDEwMDAwMDBa
Fw00NjExMjQwMDAwMDBaMB4xHDAaBgNVBAMME21lZGlhLWd1YXJkLmludmFsaWQw
WTATBgcqhkjOPQIBBggqhkjOPQMBBwNCAARxuatVLcAyA9ea/H2mFX3hx2y0IOBD
qKoPV+WPuxKsAiBsp6n3+NXeFcswgCD7IZ5x20U1m+ZbCwl+bkzn79NQo3MwcTAd
BgNVHQ4EFgQUM2lA7OgHzWbg/ady0uH9Ctu65YUwHwYDVR0jBBgwFoAUM2lA7OgH
zWbg/ady0uH9Ctu65YUwDwYDVR0TAQH/BAUwAwEB/zAeBgNVHREEFzAVghNtZWRp
YS1ndWFyZC5pbnZhbGlkMAoGCCqGSM49BAMCA0cAMEQCIBltVjW7d/ut8wjTJBle
nl7epRQ7fNNUKU143fIK2QzWAiBikTXzq5HltbLeyaGMsYJScynMHX/rSbEBRIsj
iCS4RQ==
-----END CERTIFICATE-----
-----BEGIN PRIVATE KEY-----
MIGHAgEAMBMGByqGSM49AgEGCCqGSM49AwEHBG0wawIBAQQgJBYd4KK+UBG7wXEa
h0tKnPqBDk0yfptCezRhuh175JKhRANCAARxuatVLcAyA9ea/H2mFX3hx2y0IOBD
qKoPV+WPuxKsAiBsp6n3+NXeFcswgCD7IZ5x20U1m+ZbCwl+bkzn79NQ
-----END PRIVATE KEY-----
""".split("-----BEGIN PRIVATE KEY-----")
KEY = "-----BEGIN PRIVATE KEY-----" + KEY


class PolicyTests(unittest.TestCase):
    def test_malformed_urls_are_rejected_without_echoing_secrets(self):
        for url in (
            "http://v.douyin.com/x", "https://v.douyin.com:444/x",
            "https://v.douyin.com:0443/x", "https://v.douyin.com:/x",
            "https://secret:password@v.douyin.com/x", "https://127.0.0.1/x",
            "https://[2606:4700::1111]/x", "https://0x7f000001/x",
            "https://v.douyin.com./x", "https://v.douyín.com/x",
            "https://v.douyin.com\\@example.invalid/x", "//v.douyin.com/x",
            "https:///v.douyin.com/x", "https://v%2edouyin.com/x",
            "https://v.douyin.com/x\r\n\t\x00", " https://v.douyin.com/x",
            "https://v.douyin.com/x\u200b", "https://v.douyin.com/x y",
            "https://bad-v.douyin.com/x", "https://v.douyin.com.attacker.invalid/x",
        ):
            with self.subTest(url=url), self.assertRaises(guard.EgressDenied) as caught:
                guard.validate_url(url + "?token=not-to-be-logged", P.SHARE)
            self.assertNotIn("not-to-be-logged", str(caught.exception))
            self.assertNotIn("password", str(caught.exception))

    def test_known_paths_domains_and_signed_octets(self):
        signed = MEDIA + "../keep/%2f%2F?q=a+b%20c&arg=%2f&arg="
        target = guard.validate_url(signed, P.MEDIA)
        self.assertEqual(target.url, signed)
        self.assertEqual(target.query, "q=a+b%20c&arg=%2f&arg=")
        for purpose, url in (
            (P.METADATA, DETAIL), (P.METADATA, DETAIL.rstrip("/")),
            (P.METADATA, "https://www.douyin.com/aweme/v1/web/user/profile/self/"),
            (P.METADATA, "https://www.douyin.com/aweme/v1/web/comment/list/reply/"),
            (P.MEDIA, "https://www.douyin.com/aweme/v1/play/?video_id=xxx"),
            (P.MEDIA, "https://p6-dy-ipv6.byteimg.com/x"),
            (P.MEDIA, "https://v5-dy-ov-experiment.zjcdn.com/x"),
            # 抖音 302 会跳到全国轮换的动态 CDN，媒体用途不能再依赖静态域名白名单。
            (P.MEDIA, "https://down-updatekh18.hbttl.cn/video/tos/cn/tos-cn-ve-4/abc/?a=1"),
            (P.MEDIA, "https://v1.bdcgslb.com/video/tos/cn/tos-cn-ve-4/abc/"),
            (P.MEDIA, "https://unknown.byteimg.com/path"),
            (P.MEDIA, "https://bad-douyinvod.com/video/"),
            (P.BOOTSTRAP, BOOT), (P.BOOTSTRAP, "https://mssdk.bytedance.com/web/common"),
            (P.COMMENT_ASSET, PIC), (P.SHARE, VIDEO),
        ):
            self.assertEqual(guard.validate_url(url, purpose).url, url)
        for purpose, url in (
            (P.METADATA, VIDEO), (P.METADATA, DETAIL + "%2e%2e/x"),
            (P.METADATA, "https://douyin.com/aweme/v1/web/aweme/detail/"),
            (P.METADATA, "https://www.douyin.com/aweme/v1/web/unknown/"),
            (P.MEDIA, "https://www.douyin.com/aweme/v1/play/../other"),
            # 取消域名白名单不等于放宽协议与目标地址：明文、内网、凭据、非 443 仍拒绝。
            (P.MEDIA, "http://down-updatekh18.hbttl.cn/video/tos/"),
            (P.MEDIA, "https://127.0.0.1/video/tos/"),
            (P.MEDIA, "https://10.0.0.9/video/tos/"),
            (P.MEDIA, "https://169.254.169.254/latest/meta-data/"),
            (P.MEDIA, "https://user:pass@down-updatekh18.hbttl.cn/video/tos/"),
            (P.MEDIA, "https://down-updatekh18.hbttl.cn:8443/video/tos/"),
            (P.COMMENT_ASSET, MEDIA),
            (P.BOOTSTRAP, BOOT + "extra"), (P.BOOTSTRAP, BOOT.replace("ttwid.", "x.")),
        ):
            with self.subTest(url=url, purpose=purpose), self.assertRaises(guard.EgressDenied):
                guard.validate_url(url, purpose)
        self.assertEqual(guard.format_resolve_entry("a.invalid", 443, "2606:4700::1"),
                         "a.invalid:443:[2606:4700::1]")

    def test_public_address_policy(self):
        for ip in ("8.8.8.8", "1.1.1.1", "2606:4700::1111", "2400:3200::1"):
            self.assertTrue(guard.is_public_ip(ip), ip)
        for ip in (
            "10.0.0.1", "127.0.0.1", "169.254.169.254", "168.63.129.16",
            "100.100.100.200", "100.64.0.1", "0.0.0.0", "224.0.0.1", "240.0.0.1",
            "192.0.0.9", "192.0.2.1", "198.18.0.1", "::", "::1", "::ffff:8.8.8.8",
            "2002:0808:0808::", "2001::1", "64:ff9b::808:808", "3fff::1",
            "fe80::1%eth0", "fc00::1", "ff02::1", "not-an-ip",
        ):
            self.assertFalse(guard.is_public_ip(ip), ip)
        address = guard.resolve_public_ips("example.invalid",
            resolver=lambda host, port: ["8.8.8.8", "2606:4700::1", "8.8.8.8"])
        self.assertEqual(address, ["8.8.8.8", "2606:4700::1"])
        with self.assertRaises(guard.EgressDenied):
            guard.resolve_public_ips("example.invalid", resolver=lambda *_: ["8.8.8.8"],
                                     extra_denied_cidrs=("8.0.0.0/8",))

    def test_media_resolution_blocks_private_but_tolerates_fake_ip(self):
        self.assertEqual(
            guard.resolve_public_ips("down-updatekh18.hbttl.cn",
                                     resolver=lambda *_: ["8.8.8.8", "198.18.0.7"],
                                     allow_fake_ip=True),
            ["8.8.8.8", "198.18.0.7"])
        for ips in (["10.0.0.5"], ["127.0.0.1"], ["169.254.169.254"], ["168.63.129.16"],
                    ["198.18.0.7"], ["8.8.8.8", "192.168.1.9"]):
            with self.subTest(ips=ips), self.assertRaises(guard.EgressDenied) as caught:
                guard.resolve_public_ips("v1.bdcgslb.com", resolver=lambda *_: ips)
            self.assertEqual(caught.exception.reason_code, "dns_ip_denied")
        with self.assertRaises(guard.EgressDenied) as caught:
            guard.resolve_public_ips("v1.bdcgslb.com", resolver=lambda *_: ["198.18.0.7"],
                                     extra_denied_cidrs=("198.18.0.0/15",), allow_fake_ip=True)
        self.assertEqual(caught.exception.reason_code, "dns_ip_denied")

    def test_proxy_pin_and_explicit_local_allowlist(self):
        for url in ("socks5h://127.0.0.1:1234", "socks4a://127.0.0.1:1234",
                    "http://u:p@127.0.0.1:1234", "https://127.0.0.1:1234"):
            with self.subTest(url=url), self.assertRaises(guard.EgressDenied) as caught:
                guard.validate_proxy(url, allowed_local_proxies=("127.0.0.1:1234",))
            self.assertEqual(caught.exception.reason_code, "proxy_scheme_unsupported")
            self.assertNotIn("u:p", str(caught.exception))
        for url in ("socks5://127.0.0.1:1234", "socks5://10.0.0.1:1234",
                    "socks5://169.254.169.254:1234", "socks5://[::ffff:8.8.8.8]:1234"):
            with self.subTest(url=url), self.assertRaises(guard.EgressDenied):
                guard.validate_proxy(url, allowed_local_proxies=("127.0.0.1:4321",))
        proxy = guard.validate_proxy("socks5://u:synthetic-secret@127.0.0.1:1234",
                                     allowed_local_proxies=("127.0.0.1:1234",))
        self.assertEqual((proxy.ip, proxy.port), ("127.0.0.1", 1234))
        self.assertNotIn("synthetic-secret", repr(proxy))
        proxy = guard.validate_proxy("socks5://relay.invalid:1234", resolver=lambda *_: ["8.8.8.8"])
        self.assertEqual(proxy.url, "socks5://8.8.8.8:1234")
        with self.assertRaises(guard.EgressDenied):
            guard.validate_proxy("socks5://relay.invalid:1234",
                                 resolver=lambda *_: ["8.8.8.8", "127.0.0.1"])

    def test_metadata_endpoints_cannot_be_allowlisted_as_local_proxies(self):
        for endpoint in ("169.254.169.254:1234", "100.100.100.200:1234", "[fd00:ec2::254]:1234"):
            with self.subTest(endpoint=endpoint):
                with self.assertRaises(guard.EgressDenied) as caught:
                    guard.validate_proxy("socks5://" + endpoint, allowed_local_proxies=(endpoint,))
                self.assertEqual(caught.exception.reason_code, "proxy_ip_denied")

    def test_header_policy_canonicalizes_case_and_drops_forged_routing(self):
        headers = {"coOkie": "account=secret", "AUTHORIZATION": "Bearer token",
                   "Proxy-Authorization": "Basic secret", "Host": "internal.invalid",
                   "X-Untrusted": "other", "rAnGe": "bytes=1-", "accept": "*/*"}
        for p in P:
            expected = {"Range": "bytes=1-", "Accept": "*/*"}
            if p is P.METADATA:
                expected["Cookie"] = "account=secret"
            self.assertEqual(guard.build_safe_headers(p, headers, allow_cookies=True), expected)
        self.assertNotIn("Cookie", guard.build_safe_headers(P.METADATA, headers))
        self.assertNotIn("Cookie", guard.build_safe_headers(P.METADATA, headers, allow_cookies="false"))
        with self.assertRaises(guard.EgressDenied):
            guard.build_safe_headers(P.MEDIA, {"User-Agent": "ok\r\nCookie: injected"})

    def test_extract_batch_or_deny_whole_batch(self):
        extract = guard.extract_and_validate_douyin_inputs
        text = (f"复制口令 8.13 a@b  https://www.douyin.com/slides/{WORK}?x=1。 "
                f"https://www.iesdouyin.com/share/note/{WORK}/ "
                f"https://www.douyin.com/note/{WORK} "
                "https://www.iesdouyin.com/share/user/MS4w_Ab-123/?x=a&b=c "
                "https://www.douyin.com/user/MS4w_other "
                f"https://douyin.com/collection/{MIX}/ "
                f"https://www.douyin.com/mix/{MIX} "
                f"https://www.iesdouyin.com/share/mix/detail/{MIX}/ "
                f"https://www.douyin.com/discover?modal_id={WORK} {SHORT}")
        self.assertEqual([(item.kind, item.id) for item in extract(text)], [
            ("work", WORK), ("work", WORK), ("work", WORK), ("user", "MS4w_Ab-123"),
            ("user", "MS4w_other"), ("collection", MIX), ("collection", MIX),
            ("collection", MIX), ("work", WORK), ("short", None),
        ])
        self.assertEqual(extract(WORK)[0].url, VIDEO)
        self.assertEqual(extract(SHORT)[0].url, SHORT)
        signed = SHORT + "?sig=a%2fb+]"
        self.assertEqual(extract(signed)[0].url, signed)
        self.assertEqual(extract(f"[share]({signed})")[0].url, signed)
        for injected in ("http://10.0.0.1/x", "https://example.invalid/hidden?k=secret",
                         "//127.0.0.1/x", "ftp://example.invalid/path",
                         "https:\\\\127.0.0.1\\x", "https:/127.0.0.1/x",
                         "https://www.douyin.com/unrecognized/",
                         VIDEO + "?other=https://example.invalid/x"):
            with self.subTest(injected=injected), self.assertRaises(guard.EgressDenied) as caught:
                extract(f"<{VIDEO}>，后面还有 {injected}")
            self.assertNotIn("k=secret", str(caught.exception))


class OfflineGatewayTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.dials = []
        self.closed = []
        self.replies = []
        self.lookups = []

    @asynccontextmanager
    async def transport(self, hop):
        self.dials.append(hop)
        status, headers, content = self.replies.pop(0)
        try:
            yield guard.GuardedResponse(status, Headers(headers), hop.target.url, content)
        finally:
            self.closed.append(hop.target.url)

    def gateway(self, ips=("8.8.8.8",), **kwargs):
        def resolve(host, port):
            self.lookups.append((host, port))
            return ips
        return guard.EgressGateway(transport=self.transport, resolver=resolve, **kwargs)

    async def test_media_redirect_hops_follow_rotating_public_cdns(self):
        for host in ("down-updatekh18.hbttl.cn", "v1.bdcgslb.com"):
            with self.subTest(host=host):
                self.dials.clear()
                self.replies = [
                    (302, {"location": f"https://{host}/video/tos/cn/object?x=1"}, b""),
                    (200, {"Content-Type": "video/mp4"}, b"cdn"),
                ]
                response = await self.gateway().request(P.MEDIA, "GET", MEDIA, timeout=2)
                self.assertEqual(response.content, b"cdn")
                self.assertEqual([hop.target.host for hop in self.dials],
                                 ["v3.douyinvod.com", host])
                self.assertEqual([hop.ip for hop in self.dials], ["8.8.8.8", "8.8.8.8"])

    async def test_media_second_redirect_hop_between_cdns_is_followed(self):
        self.replies = [
            (302, {"location": "https://down-updatekh18.hbttl.cn/video/tos/cn/first"}, b""),
            (302, {"location": "https://v1.bdcgslb.com/video/tos/cn/second"}, b""),
            (206, {"Content-Type": "video/mp4", "Content-Range": "bytes 0-0/4"}, b"d"),
        ]
        response = await self.gateway().request(P.MEDIA, "GET", MEDIA,
                                                headers={"Range": "bytes=0-0"}, timeout=2)
        self.assertEqual(response.status_code, 206)
        self.assertEqual([hop.target.host for hop in self.dials],
                         ["v3.douyinvod.com", "down-updatekh18.hbttl.cn", "v1.bdcgslb.com"])
        self.assertEqual(len(self.closed), len(self.dials))

    async def test_media_redirect_to_private_target_is_denied_before_dial(self):
        for loc in ("https://127.0.0.1/latest/", "https://10.0.0.9/video/",
                    "https://169.254.169.254/latest/meta-data/",
                    "http://down-updatekh18.hbttl.cn/video/"):
            with self.subTest(loc=loc):
                self.dials.clear()
                self.replies = [(302, {"location": loc}, b"")]
                with self.assertRaises(guard.EgressDenied):
                    await self.gateway().request(P.MEDIA, "GET", MEDIA, timeout=2)
                self.assertEqual([hop.target.host for hop in self.dials], ["v3.douyinvod.com"])

    async def test_fake_ip_dns_is_allowed_for_media_only(self):
        self.replies = [(200, {}, b"ok")]
        response = await self.gateway(ips=("198.18.0.7",)).request(P.MEDIA, "GET", MEDIA, timeout=2)
        self.assertEqual(response.content, b"ok")
        self.assertEqual([hop.ip for hop in self.dials], ["198.18.0.7"])
        with self.assertRaises(guard.EgressDenied):
            await self.gateway(ips=("198.18.0.7",)).request(P.METADATA, "GET", DETAIL, timeout=2)

    async def test_invalid_dns_never_dials_even_when_mixed(self):
        for ips in ([], ["10.0.0.1"], ["127.0.0.1"], ["169.254.169.254"],
                    ["168.63.129.16"], ["::ffff:8.8.8.8"], ["8.8.8.8", "fe80::1%4"],
                    ["8.8.8.8", "192.168.1.1"], ["not-an-ip"]):
            with self.subTest(ips=ips), self.assertRaises(guard.EgressDenied):
                await self.gateway(ips).request(P.MEDIA, "GET", MEDIA)
        self.assertEqual(self.dials, [])

    async def test_redirect_bad_target_or_duplicate_location_never_dials_again(self):
        for loc in ("https://127.0.0.1/", "https://169.254.169.254/latest/",
                    "https://outside.invalid/", "https://www.douyin.com\\@example.invalid/",
                    "https://www.douyin.com/\tfoo", "///outside.invalid/"):
            with self.subTest(loc=loc), self.assertRaises(guard.EgressDenied):
                self.replies = [(302, {"location": loc}, b"")]
                await self.gateway().resolve_share_url(SHORT)
                self.fail("redirect should never leave the first hop")
        self.replies = [(302, [("location", VIDEO), ("location", VIDEO)], b"")]
        with self.assertRaises(guard.EgressDenied):
            await self.gateway().resolve_share_url(SHORT)
        self.assertEqual([hop.target.url for hop in self.dials], [SHORT] * 7)
        self.assertEqual(len(self.closed), len(self.dials))

    async def test_redirect_loop_and_limit(self):
        self.replies = [(302, {"location": SHORT}, b"")]
        with self.assertRaises(guard.EgressDenied) as caught:
            await self.gateway().resolve_share_url(SHORT)
        self.assertEqual(caught.exception.reason_code, "redirect_loop")
        self.replies = [(302, {"location": f"/step-{i}"}, b"") for i in range(6)]
        with self.assertRaises(guard.EgressDenied) as caught:
            await self.gateway().resolve_share_url(SHORT)
        self.assertEqual(caught.exception.reason_code, "redirect_limit")
        self.assertEqual(len(self.dials), 7)

    async def test_share_locates_work_without_fetching_the_landing_page(self):
        self.replies = [(302, {"location": "/step2"}, b""),
                        (302, {"location": VIDEO + "?share=a%2fb"}, b"")]
        self.assertEqual(await self.gateway().resolve_share_url(SHORT), VIDEO + "?share=a%2fb")
        self.assertEqual(self.lookups, [("v.douyin.com", 443)] * 2)
        self.assertEqual([hop.ip for hop in self.dials], ["8.8.8.8"] * 2)

    async def test_redirect_rechecks_dns(self):
        ips = iter((["8.8.8.8"], ["8.8.8.8", "10.0.0.1"]))
        self.replies = [(302, {"location": "https://p1.douyinpic.com/new"}, b"")]
        gateway = guard.EgressGateway(transport=self.transport, resolver=lambda *_: next(ips))
        with self.assertRaises(guard.EgressDenied):
            await gateway.request(P.COMMENT_ASSET, "GET", PIC)
        self.assertEqual(len(self.dials), 1)

    async def test_redirects_never_forward_caller_headers_or_server_cookies(self):
        for purpose, first, second in (
            (P.SHARE, SHORT, "https://www.iesdouyin.com/somewhere"),
            (P.MEDIA, MEDIA, "https://p1.douyinpic.com/x"),
            (P.COMMENT_ASSET, PIC, "https://p1.douyinpic.com/x"),
            (P.BOOTSTRAP, BOOT, "https://mssdk.bytedance.com/web/common"),
            (P.METADATA, DETAIL, "https://www.douyin.com/aweme/v1/web/comment/list/"),
        ):
            with self.subTest(purpose=purpose):
                self.replies = [(302, {"Location": second, "Set-Cookie": "anonymous=secret"}, b""),
                                (200, {}, b"response")]
                headers = {"COokie": "account=secret", "AUTHORIZATION": "Bearer token",
                           "proxy-authorization": "Basic secret",
                           "Referer": "https://www.douyin.com/?signed=token", "User-Agent": "contract"}
                response = await self.gateway().request(purpose, "GET", first, headers=headers,
                                                        allow_cookies=True)
                self.assertEqual(response.content, b"response")
                previous, following = self.dials[-2:]
                self.assertEqual("Cookie" in previous.headers, purpose is P.METADATA)
                self.assertNotIn("Authorization", previous.headers)
                self.assertNotIn("Proxy-Authorization", previous.headers)
                self.assertEqual(following.headers, {})
        self.assertEqual(len(self.dials), len(self.closed))

    async def test_same_host_redirect_does_not_copy_content_type_or_range(self):
        next_url = "https://www.douyin.com/aweme/v1/web/comment/list/"
        self.replies = [(307, {"Location": next_url}, b""), (200, {}, b"ok")]
        await self.gateway().request(P.METADATA, "POST", DETAIL,
                                     headers={"Content-Type": "application/json", "Range": "bytes=0-2"},
                                     data=b"{}")
        self.assertEqual(self.dials[0].headers, {"Content-Type": "application/json", "Range": "bytes=0-2"})
        self.assertEqual(self.dials[1].headers, {})

    async def test_cross_host_redirect_cannot_replay_request_body(self):
        self.replies = [(307, {"Location": "https://mssdk.bytedance.com/web/common"}, b"")]
        with self.assertRaises(guard.EgressDenied):
            await self.gateway().request(P.BOOTSTRAP, "POST", BOOT, data=b"sensitive")
        self.assertEqual(len(self.dials), 1)

    async def test_invalid_proxies_do_not_fall_back_to_direct(self):
        for proxy in ("http://8.8.8.8:8080", "socks5h://8.8.8.8:8080",
                      "socks5://127.0.0.1:8080"):
            with self.assertRaises(guard.EgressDenied):
                await self.gateway(proxy_url=proxy).request(P.MEDIA, "GET", MEDIA)
        self.assertEqual(self.dials, [])
        self.assertEqual(self.lookups, [])

    async def test_stream_range_status_and_exception_close(self):
        for status in (206, 416):
            self.replies = [(status, {"Content-Range": "bytes 0-2/3"}, b"abc")]
            with self.assertRaisesRegex(RuntimeError, "consumer"):
                async with self.gateway().stream(P.MEDIA, "GET", MEDIA,
                        headers={"Range": "bytes=0-2"}) as response:
                    self.assertEqual(response.status_code, status)
                    self.assertEqual(await response.acontent(), b"abc")
                    raise RuntimeError("consumer")
            self.assertEqual(self.dials[-1].headers, {"Range": "bytes=0-2"})
            self.assertEqual(self.closed[-1], MEDIA)


class CurlTLSContracts(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.assertEqual(curl_cffi.__version__, "0.16.3")
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.ca = str(Path(temp.name, "cert.pem"))
        key = Path(temp.name, "key.pem")
        Path(self.ca).write_text(CERT, encoding="ascii")
        key.write_text(KEY, encoding="ascii")
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.load_cert_chain(self.ca, str(key))
        self.sni = []
        self.requests = []
        self.socks_targets = []
        self.half_closed = asyncio.Event()
        tls.set_servername_callback(lambda _, name, __: self.sni.append(name))
        server = await asyncio.start_server(self.serve, "127.0.0.1", 0, ssl=tls)
        self.addAsyncCleanup(server.wait_closed)
        self.addCleanup(server.close)
        # IsolatedAsyncioTestCase runs cleanups in reverse registration order.
        self.port = server.sockets[0].getsockname()[1]

    async def serve(self, reader, writer):
        try:
            request = await reader.readuntil(b"\r\n\r\n")
            self.requests.append(request)
            path = request.split(b" ")[1]
            if path == b"/slow-headers":
                await reader.read()
                self.half_closed.set()
            elif path == b"/stall":
                writer.write(b"HTTP/1.1 206 Partial Content\r\nContent-Length: 9999\r\n\r\nabc")
                await writer.drain()
                await reader.read()
                self.half_closed.set()
            elif path == b"/jump":
                writer.write(b"HTTP/1.1 302 Found\r\nLocation: /landing\r\n"
                             b"Set-Cookie: temporary=opaque\r\nContent-Length: 9999\r\n\r\n")
                await writer.drain()
                await reader.read()
            elif path == b"/large":
                writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 131072\r\n\r\n" + b"a" * 131072)
                await writer.drain()
            else:
                writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 3\r\nConnection: close\r\n\r\nend")
                await writer.drain()
        except (ConnectionError, asyncio.IncompleteReadError):
            pass
        finally:
            writer.close()

    async def socks(self, reader, writer):
        upstream = None
        try:
            intro = await reader.readexactly(2)
            await reader.readexactly(intro[1])
            writer.write(b"\x05\x00")
            await writer.drain()
            cmd = await reader.readexactly(4)
            self.socks_targets.append(cmd[-1])
            if cmd != b"\x05\x01\x00\x01":
                return
            addr = await reader.readexactly(4)
            port = int.from_bytes(await reader.readexactly(2), "big")
            self.socks_targets.append((addr, port))
            if addr != b"\x7f\x00\x00\x01" or port != self.port:
                return
            origin, upstream = await asyncio.open_connection("127.0.0.1", self.port)
            writer.write(b"\x05\x00\x00\x01\x00\x00\x00\x00\x00\x00")
            await writer.drain()

            async def pipe(source, sink):
                while data := await source.read(16384):
                    sink.write(data)
                    await sink.drain()

            tasks = [asyncio.create_task(pipe(reader, upstream)), asyncio.create_task(pipe(origin, writer))]
            _, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in pending:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        finally:
            if upstream:
                upstream.close()
            writer.close()

    def gateway(self, *, trusted=True, **kwargs):
        # Only the test adapts port and public-IP policy; libcurl still sets RESOLVE itself.
        real_transport = guard._CurlTransport(self.ca if trusted else None)

        def transport(hop):
            return real_transport(replace(hop, target=replace(hop.target, port=self.port)))

        return guard.EgressGateway(resolver=lambda *_: ["127.0.0.1"],
            transport=transport, media_hosts=("media-guard.invalid", "wrong-guard.invalid"), **kwargs)

    async def test_direct_pin_preserves_sni_signed_request_target_and_ignores_env_proxy(self):
        url = "https://media-guard.invalid/x/../%2f?q=1+2&sig=%2F%20&a=&a=b"
        with patch.object(guard, "is_public_ip", return_value=True), patch.dict(os.environ, {
                "https_proxy": "http://127.0.0.1:1", "ALL_PROXY": "http://127.0.0.1:1", "NO_PROXY": "",
        }):
            response = await self.gateway().request(P.MEDIA, "GET", url, timeout=2)
        self.assertEqual(response.content, b"end")
        self.assertEqual(self.sni, ["media-guard.invalid"])
        self.assertTrue(self.requests[0].startswith(b"GET /x/../%2f?q=1+2&sig=%2F%20&a=&a=b HTTP/"))
        self.assertIn(b"\r\nhost: media-guard.invalid", self.requests[0].lower())

    async def test_certificate_trust_and_hostname_mismatch_fail(self):
        with patch.object(guard, "is_public_ip", return_value=True):
            for host, trusted in (("media-guard.invalid", False), ("wrong-guard.invalid", True)):
                with self.assertRaises(guard.EgressTransportError):
                    await self.gateway(trusted=trusted).request(P.MEDIA, "GET", "https://" + host, timeout=2)
        self.assertEqual(self.requests, [])

    async def test_socks5_receives_pinned_numeric_ip_and_tls_still_checks_sni(self):
        relay = await asyncio.start_server(self.socks, "127.0.0.1", 0)
        async with relay:
            port = relay.sockets[0].getsockname()[1]
            gateway = self.gateway(proxy_url=f"socks5://127.0.0.1:{port}",
                                   allowed_local_proxies=(f"127.0.0.1:{port}",))
            with patch.object(guard, "is_public_ip", return_value=True), patch.dict(
                os.environ, {"NO_PROXY": "*", "no_proxy": "*"}
            ):
                response = await gateway.request(P.MEDIA, "GET", "https://media-guard.invalid/socks", timeout=2)
        self.assertEqual(response.content, b"end")
        self.assertEqual(self.socks_targets, [1, (b"\x7f\x00\x00\x01", self.port)])
        self.assertEqual(self.sni, ["media-guard.invalid"])

    async def test_partial_response_exit_and_cancel_before_headers_close_socket(self):
        with patch.object(guard, "is_public_ip", return_value=True):
            gateway = self.gateway()
            async with gateway.stream(P.MEDIA, "GET", "https://media-guard.invalid/stall",
                                      headers={"Range": "bytes=0-"}, timeout=8) as response:
                self.assertEqual(response.status_code, 206)
                self.assertEqual(await anext(response.aiter_content()), b"abc")
            await asyncio.wait_for(self.half_closed.wait(), 1)
            self.half_closed.clear()
            task = asyncio.create_task(gateway.request(P.MEDIA, "GET",
                "https://media-guard.invalid/slow-headers", timeout=8))
            async with asyncio.timeout(2):
                while not any(b"/slow-headers" in request for request in self.requests):
                    await asyncio.sleep(0.01)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            await asyncio.wait_for(self.half_closed.wait(), 1)

    async def test_cancel_while_waiting_for_next_body_chunk_closes_socket(self):
        received_first_chunk = asyncio.Event()

        async def consume():
            async with self.gateway().stream(P.MEDIA, "GET", "https://media-guard.invalid/stall",
                                             timeout=8) as response:
                async for chunk in response.aiter_content():
                    self.assertEqual(chunk, b"abc")
                    received_first_chunk.set()

        with patch.object(guard, "is_public_ip", return_value=True):
            task = asyncio.create_task(consume())
            try:
                await asyncio.wait_for(received_first_chunk.wait(), 2)
            finally:
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
            await asyncio.wait_for(self.half_closed.wait(), 2)

    async def test_redirect_body_is_aborted_without_waiting_and_no_cookie_jar(self):
        with patch.object(guard, "is_public_ip", return_value=True):
            response = await asyncio.wait_for(self.gateway().request(P.MEDIA, "GET",
                "https://media-guard.invalid/jump",
                headers={"Range": "bytes=0-2", "User-Agent": "initial-only"}, timeout=8), 2)
        self.assertEqual(response.content, b"end")
        self.assertEqual(len(self.requests), 2)
        self.assertIn(b"\r\nrange: bytes=0-2\r\n", self.requests[0].lower())
        self.assertIn(b"\r\nuser-agent: initial-only\r\n", self.requests[0].lower())
        for name in (b"cookie", b"range", b"user-agent"):
            self.assertNotIn(b"\r\n" + name + b":", self.requests[1].lower())

    async def test_backpressure_does_not_drop_or_duplicate_chunks(self):
        with patch.object(guard, "is_public_ip", return_value=True):
            async with self.gateway().stream(P.MEDIA, "GET", "https://media-guard.invalid/large",
                                             timeout=3) as response:
                chunks = []
                async for chunk in response.aiter_content(4096):
                    self.assertLessEqual(len(chunk), 4096)
                    chunks.append(chunk)
                    await asyncio.sleep(0)
        self.assertEqual(b"".join(chunks), b"a" * 131072)

