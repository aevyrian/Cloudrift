"""Purpose-bound HTTPS egress. DNS validation and the dial share one pinned IP."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass, field
from enum import Enum
import ipaddress
import json as jsonlib
import math
import re
import socket
import unicodedata
from typing import Callable
from urllib.parse import parse_qsl, unquote, urlencode, urljoin, urlsplit

from curl_cffi import AsyncCurl, Curl, CurlOpt
from curl_cffi.curl import CURL_WRITEFUNC_PAUSE, CURLPAUSE_CONT, CurlError
from curl_cffi.requests import Headers


class EgressDenied(Exception):
    """Non-retryable policy error. Messages never contain request data."""

    def __init__(self, reason_code: str):
        descriptions = {
            "url_invalid": "链接格式不安全，仅允许无凭据的 HTTPS 链接。",
            "host_denied": "该用途不允许访问此主机。",
            "path_denied": "该用途不允许访问此路径。",
            "dns_failed": "域名没有可用的 DNS 结果。",
            "dns_ip_denied": "DNS 包含未获允许的地址。",
            "proxy_scheme_unsupported": "只支持本地解析目标的 SOCKS5 代理。",
            "proxy_invalid": "代理端点配置无效。",
            "proxy_ip_denied": "代理地址未获允许。",
            "header_invalid": "请求头格式不安全。",
            "request_invalid": "请求方法、参数或请求体不受支持。",
            "redirect_invalid": "跳转位置无效。",
            "redirect_loop": "检测到循环跳转。",
            "redirect_limit": "链接跳转次数超过上限。",
            "redirect_body_denied": "跳转不允许向不同主机重发请求体。",
            "share_unrecognized": "链接不是可识别的抖音作品、作者、合集或口令短链。",
            "no_douyin_input": "未找到抖音链接或 19 位作品 ID。",
        }
        self.reason_code = reason_code if reason_code in descriptions else "egress_denied"
        super().__init__(descriptions.get(self.reason_code, "请求不符合出站安全规则。"))


class EgressTransportError(OSError):
    """Connection or TLS failure, with libcurl diagnostics kept out of the message."""

    def __init__(self, curl_code=None):
        self.curl_code = curl_code
        super().__init__("出站连接或传输失败。")


class EgressHTTPError(OSError):
    def __init__(self, status_code: int):
        self.status_code = status_code
        super().__init__(f"上游返回 HTTP {status_code}。")


class EgressPurpose(str, Enum):
    SHARE = "share"
    METADATA = "metadata"
    MEDIA = "media"
    BOOTSTRAP = "bootstrap"
    COMMENT_ASSET = "comment_asset"
    AUTHOR_AVATAR = "author_avatar"


@dataclass(frozen=True)
class ValidatedTarget:
    url: str = field(repr=False)
    host: str
    port: int
    path: str = field(repr=False)
    query: str = field(repr=False)
    request_target: str = field(repr=False)


_SHARE_SHORT = "v.douyin.com"
_SHARE_LANDINGS = frozenset(("douyin.com", "www.douyin.com", "iesdouyin.com", "www.iesdouyin.com"))
_METADATA_PATHS = frozenset("/aweme/v1/web/" + name for name in (
    "aweme/detail", "aweme/post", "aweme/favorite", "aweme/listcollection",
    "user/profile/self", "user/profile/other", "notice/count", "comment/list", "comment/list/reply",
    "mix/aweme", "mix/detail", "mix/list", "mix/listcollection", "series/collections",
    "collects/list", "collects/video/list", "im/user/info",
    "music/aweme", "music/detail", "music/list", "music/listcollection", "tab/feed",
    "general/search/single", "search/item", "discover/search", "live/search", "hot/search/list",
))
_BOOTSTRAP_PATHS = {"ttwid.bytedance.com": "/ttwid/union/register/",
                    "mssdk.bytedance.com": "/web/common"}
_LABEL = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?")
_AUTHORITY = re.compile(r"(https)://([^/?#]+)([^#]*)", re.IGNORECASE | re.ASCII)
_BAD_PERCENT = re.compile(r"%(?![A-Fa-f0-9]{2})")
_IPV4_NUMBER = re.compile(r"(?:[0-9]+|0x[0-9a-f]+)", re.IGNORECASE)


def _unsafe(text: str) -> bool:
    return any(c.isspace() or unicodedata.category(c) in ("Cc", "Cf", "Cs") for c in text)


def _dns_name(host: str) -> bool:
    labels = host.split(".")
    return (len(host) <= 253 and len(labels) > 1
            and all(_LABEL.fullmatch(label) for label in labels)
            and not _IPV4_NUMBER.fullmatch(labels[-1]))


def _domain(host: str, suffix: str) -> bool:
    return host == suffix or host.endswith("." + suffix)


def parse_and_validate_url(url: str) -> ValidatedTarget:
    """Check URL syntax without assigning an egress purpose or resolving DNS."""
    if (not isinstance(url, str) or _unsafe(url) or "\\" in url
            or not (match := _AUTHORITY.fullmatch(url))):
        raise EgressDenied("url_invalid")
    _, authority, tail = match.groups()
    host, colon, port = authority.partition(":")
    if not _dns_name(host) or (colon and port != "443") or _BAD_PERCENT.search(tail):
        raise EgressDenied("url_invalid")
    path, sep, query = tail.partition("?")
    path = path or "/"
    return ValidatedTarget(url, host.lower(), 443, path, query, path + sep + query)


def validate_url(url: str, purpose: EgressPurpose, *, media_hosts: Sequence[str] = ()) -> ValidatedTarget:
    target = parse_and_validate_url(url)
    host, path = target.host, target.path
    if purpose is EgressPurpose.SHARE:
        if host == _SHARE_SHORT or host in _SHARE_LANDINGS:
            return target
    elif purpose is EgressPurpose.METADATA and host == "www.douyin.com":
        if path in _METADATA_PATHS or (path.endswith("/") and path[:-1] in _METADATA_PATHS):
            return target
        raise EgressDenied("path_denied")
    elif purpose is EgressPurpose.MEDIA:
        # 抖音签名播放地址会 302 到全国轮换的公有 CDN（*.hbttl.cn、*.bdcgslb.com、
        # *.byteimg.com 等），静态域名白名单永远追不完。这里只钉住抖音播放接口本身
        # 的路径，其余主机仍必须是 HTTPS/443/无凭据，并且每个首跳和重定向跳在拨号前
        # 都要通过 DNS 与公网 IP 的 SSRF 校验（见 resolve_public_ips）。
        if host == "www.douyin.com" and path != "/aweme/v1/play/":
            raise EgressDenied("path_denied")
        return target
    elif purpose is EgressPurpose.BOOTSTRAP and host in _BOOTSTRAP_PATHS:
        if path == _BOOTSTRAP_PATHS[host]:
            return target
        raise EgressDenied("path_denied")
    elif purpose is EgressPurpose.COMMENT_ASSET and _domain(host, "douyinpic.com"):
        return target
    elif purpose is EgressPurpose.AUTHOR_AVATAR and (
        _domain(host, "douyinpic.com") or _domain(host, "douyinstatic.com") or host == "p6-dy-ipv6.byteimg.com"
    ):
        return target
    raise EgressDenied("host_denied")


_V4_SPECIAL = tuple(map(ipaddress.ip_network, (
    "0.0.0.0/8", "100.64.0.0/10", "168.63.129.16/32", "192.0.0.0/24",
    "192.88.99.0/24", "198.18.0.0/15", "240.0.0.0/4",
)))
_V6_GLOBAL = ipaddress.ip_network("2000::/3")
_V6_SPECIAL = tuple(map(ipaddress.ip_network, (
    "2001::/23", "2001:db8::/32", "2002::/16", "3fff::/20",
)))
# Clash/mihomo Fake-IP 段。不可路由，只能经由用户自己的本地代理/TUN 到达；
# 仅媒体下载放行它，避免 NAS 走代理时 198.18.x.x 被误判为非公网而拒绝。
_FAKE_IP_NETWORKS = tuple(map(ipaddress.ip_network, ("198.18.0.0/15",)))
_LOCAL_PROXY_NETWORKS = tuple(map(ipaddress.ip_network, (
    "10.0.0.0/8", "127.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16",
    "::1/128", "fc00::/7",
)))
_IPV6_METADATA = ipaddress.ip_address("fd00:ec2::254")


def is_public_ip(ip_str: str) -> bool:
    if not isinstance(ip_str, str) or "%" in ip_str:
        return False
    try:
        ip = ipaddress.ip_address(ip_str)
    except ValueError:
        return False
    if (not ip.is_global or ip.is_multicast or ip.is_reserved or ip.is_loopback
            or ip.is_unspecified or ip.is_link_local or ip.is_private):
        return False
    if ip.version == 4:
        return not any(ip in network for network in _V4_SPECIAL)
    return ip in _V6_GLOBAL and not any(ip in network for network in _V6_SPECIAL)


# Resolver hooks are synchronous and return strings or socket.getaddrinfo rows.
Resolver = Callable[[str, int], Sequence]


def resolve_public_ips(host: str, port: int = 443, *,
                       resolver: Resolver | None = None, extra_denied_cidrs=(),
                       allow_fake_ip: bool = False) -> list[str]:
    denied = tuple(ipaddress.ip_network(cidr) for cidr in extra_denied_cidrs)
    addresses = {}
    try:
        answers = (socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
                   if resolver is None else resolver(host, port))
        for answer in answers:
            if isinstance(answer, str):
                address = answer
            else:
                family, address = answer[0], answer[4][0]
                if (family not in (socket.AF_INET, socket.AF_INET6)
                        or (family == socket.AF_INET6 and answer[4][3] != 0)):
                    raise EgressDenied("dns_ip_denied")
            ip = ipaddress.ip_address(address)
            # 回环、链路本地、私网、云元数据地址始终拒绝；只有媒体用途额外接受
            # 不可路由的 Fake-IP 段，它只能经用户自己的代理/TUN 到达。
            if not is_public_ip(address) and not (
                    allow_fake_ip and any(ip in network for network in _FAKE_IP_NETWORKS)):
                raise EgressDenied("dns_ip_denied")
            if any(ip in network for network in denied):
                raise EgressDenied("dns_ip_denied")
            addresses[str(ip)] = None
    except EgressDenied:
        raise
    except Exception:
        raise EgressDenied("dns_failed") from None
    if not addresses:
        raise EgressDenied("dns_failed")
    return list(addresses)


def format_resolve_entry(host: str, port: int, ip: str) -> str:
    address = ipaddress.ip_address(ip)
    return f"{host}:{port}:{'[' + str(address) + ']' if address.version == 6 else address}"


_HEADER_NAMES = {name.lower(): name for name in (
    "User-Agent", "Accept", "Accept-Language", "Range", "Referer", "Content-Type",
    "If-Range", "If-None-Match", "If-Modified-Since",
)}


def build_safe_headers(purpose: EgressPurpose, headers: Mapping[str, str] | None = None, *,
                       allow_cookies: bool = False) -> dict[str, str]:
    safe = {}
    for key, value in (headers or {}).items():
        name = key.lower()
        canonical = ("Cookie" if name == "cookie" and purpose is EgressPurpose.METADATA and allow_cookies is True
                     else _HEADER_NAMES.get(name))
        if canonical is None:
            continue
        if (not isinstance(value, str)
                or any(unicodedata.category(c) in ("Cc", "Cf", "Cs") for c in value)):
            raise EgressDenied("header_invalid")
        safe[canonical] = value
    return safe


@dataclass(frozen=True)
class ValidatedProxy:
    url: str = field(repr=False)
    ip: str
    port: int


_PROXY_AUTHORITY = re.compile(r"(?:([^@/]+)@)?(\[[0-9A-Fa-f:.]+\]|[A-Za-z0-9.-]+):([1-9][0-9]{0,4})/?")
_PROXY_CREDENTIALS = re.compile(r"[A-Za-z0-9._~!$&'()*+,;=:%-]+")


def validate_proxy(proxy_url: str | None, *, allowed_local_proxies: Sequence[str] = (),
                   resolver: Resolver | None = None) -> ValidatedProxy | None:
    if proxy_url is None:
        return None
    if not isinstance(proxy_url, str) or _unsafe(proxy_url) or "\\" in proxy_url:
        raise EgressDenied("proxy_invalid")
    scheme, sep, remainder = proxy_url.partition("://")
    if not sep or scheme.lower() != "socks5":
        raise EgressDenied("proxy_scheme_unsupported")
    match = _PROXY_AUTHORITY.fullmatch(remainder)
    if not match:
        raise EgressDenied("proxy_invalid")
    credentials, authority, port_str = match.groups()
    port = int(port_str)
    if (port > 65535 or (credentials and (
            not _PROXY_CREDENTIALS.fullmatch(credentials) or _BAD_PERCENT.search(credentials)
            or _unsafe(unquote(credentials))))):
        raise EgressDenied("proxy_invalid")
    try:
        ip = ipaddress.ip_address(authority.strip("[]"))
    except ValueError:
        if not _dns_name(authority):
            raise EgressDenied("proxy_invalid") from None
        ip = ipaddress.ip_address(resolve_public_ips(authority.lower(), port, resolver=resolver)[0])
    address = f"[{ip}]" if ip.version == 6 else str(ip)
    endpoint = f"{address}:{port}"
    if ip == _IPV6_METADATA or (not is_public_ip(str(ip)) and not (
            endpoint in allowed_local_proxies and any(ip in network for network in _LOCAL_PROXY_NETWORKS))):
        raise EgressDenied("proxy_ip_denied")
    return ValidatedProxy("socks5://" + (credentials + "@" if credentials else "") + endpoint,
                          str(ip), port)


@dataclass
class GuardedResponse:
    status_code: int
    headers: Headers = field(repr=False)
    url: str = field(repr=False)
    content: bytes = field(default=b"", repr=False)
    _body: AsyncIterator[bytes] | None = field(default=None, repr=False)

    async def aiter_content(self, chunk_size: int | None = None) -> AsyncIterator[bytes]:
        if chunk_size is not None and chunk_size <= 0:
            raise ValueError("chunk_size must be positive")
        if self._body is None:
            if self.content:
                step = chunk_size or len(self.content)
                for offset in range(0, len(self.content), step):
                    yield self.content[offset:offset + step]
            return
        async for data in self._body:
            step = chunk_size or len(data)
            for offset in range(0, len(data), step):
                yield data[offset:offset + step]

    async def acontent(self) -> bytes:
        if self._body is not None:
            self.content = b"".join([chunk async for chunk in self.aiter_content()])
            self._body = None
        return self.content

    @property
    def text(self) -> str:
        return self.content.decode("utf-8-sig", errors="replace")

    def json(self):
        return jsonlib.loads(self.content)

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise EgressHTTPError(self.status_code)


@dataclass(frozen=True)
class DialRequest:
    target: ValidatedTarget
    ip: str
    method: str
    headers: Mapping[str, str] = field(repr=False)
    body: bytes | None = field(repr=False)
    timeout: float
    proxy: ValidatedProxy | None
    max_bytes: int | None = None


Transport = Callable[[DialRequest], AbstractAsyncContextManager[GuardedResponse]]
_HTTP_STATUS = re.compile(rb"HTTP/[0-9.]+ ([1-5][0-9]{2})(?:[ \r\n]|$)")


def _raise_curl(error: CurlError):
    if error.code == 28:
        raise TimeoutError("出站连接或传输超时。") from None
    raise EgressTransportError(error.code) from None


class _CurlTransport:
    def __init__(self, ca_bundle: str | None):
        self.ca_bundle = ca_bundle

    @asynccontextmanager
    async def __call__(self, hop: DialRequest):
        target = hop.target
        curl = Curl(cacert=self.ca_bundle or "")
        multi = None
        transfer = None
        wake = asyncio.Event()
        status = 0
        fields = []
        have_headers = False
        pending = None
        paused = False
        closed = False

        def header(line):
            nonlocal status, have_headers
            if match := _HTTP_STATUS.match(line):
                status = int(match[1])
                fields.clear()
                have_headers = False
            elif not have_headers and line in (b"\r\n", b"\n"):
                if status >= 200 or status == 101:
                    have_headers = True
                    wake.set()
            elif not have_headers and b":" in line:
                name, value = line.split(b":", 1)
                fields.append((name, value.strip(b" \r\n\t")))
            return len(line)

        def receive(chunk):
            nonlocal pending, paused
            if pending is not None:
                paused = True
                return CURL_WRITEFUNC_PAUSE
            pending = chunk
            wake.set()
            return len(chunk)

        async def body():
            nonlocal pending, paused
            while not closed:
                wake.clear()
                if pending is not None:
                    chunk, pending = pending, None
                    if paused and not transfer.done():
                        paused = False
                        try:
                            curl.pause(CURLPAUSE_CONT)
                        except CurlError as error:
                            _raise_curl(error)
                    yield chunk
                elif transfer.done():
                    try:
                        transfer.result()
                    except CurlError as error:
                        _raise_curl(error)
                    return
                else:
                    await wake.wait()

        try:
            try:
                options = {
                    CurlOpt.URL: target.url,
                    CurlOpt.PORT: target.port,
                    CurlOpt.PROTOCOLS_STR: "https",
                    CurlOpt.PATH_AS_IS: 1,
                    CurlOpt.REQUEST_TARGET: target.request_target,
                    CurlOpt.NOBODY: int(hop.method == "HEAD"),
                    CurlOpt.CUSTOMREQUEST: hop.method,
                    CurlOpt.FOLLOWLOCATION: 0,
                    CurlOpt.NETRC: 0,
                    CurlOpt.PROXY: hop.proxy.url if hop.proxy else "",
                    CurlOpt.NOPROXY: "" if hop.proxy else "*",
                    CurlOpt.SSL_VERIFYPEER: 1,
                    CurlOpt.SSL_VERIFYHOST: 2,
                    CurlOpt.RESOLVE: [format_resolve_entry(target.host, target.port, hop.ip)],
                    CurlOpt.TIMEOUT_MS: max(1, math.ceil(hop.timeout * 1000)),
                    CurlOpt.ACCEPT_ENCODING: "identity",
                    CurlOpt.HTTPHEADER: [f"{k}: {v}".encode() if v else f"{k};".encode()
                                         for k, v in hop.headers.items()],
                    CurlOpt.HEADERFUNCTION: header,
                    CurlOpt.WRITEFUNCTION: receive,
                }
                if hop.body is not None:
                    options[CurlOpt.POSTFIELDS] = hop.body
                    options[CurlOpt.POSTFIELDSIZE_LARGE] = len(hop.body)
                if hop.max_bytes is not None:
                    options[CurlOpt.MAXFILESIZE_LARGE] = hop.max_bytes
                for option, value in options.items():
                    curl.setopt(option, value)
                multi = AsyncCurl()
                transfer = multi.add_handle(curl)
                transfer.add_done_callback(lambda _: wake.set())
                while not have_headers and not transfer.done():
                    await wake.wait()
                    wake.clear()
                if transfer.done():
                    transfer.result()
                if not have_headers:
                    raise EgressTransportError()
            except CurlError as error:
                _raise_curl(error)
            yield GuardedResponse(status, Headers(fields), target.url, _body=body())
        finally:
            closed = True
            wake.set()
            try:
                if multi is not None:
                    # Remove before awaiting cleanup: a peer can stall with no more write callbacks.
                    if transfer is not None and not transfer.done():
                        multi.remove_handle(curl)
                    elif transfer is not None and not transfer.cancelled():
                        transfer.exception()
                    await multi.close()
            finally:
                curl.close()


_REDIRECT_STATUS = {301, 302, 303, 307, 308}
_MAX_REDIRECTS = 5
_METHODS = {"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"}


def _redirect_url(target: ValidatedTarget, location: str) -> str:
    if not location or _unsafe(location) or "\\" in location or location.startswith("///"):
        raise EgressDenied("redirect_invalid")
    if re.match(r"[A-Za-z][A-Za-z0-9+.-]*:", location):
        return location
    if location.startswith("//"):
        return "https:" + location
    origin = "https://" + urlsplit(target.url).netloc
    if location.startswith("/"):
        return origin + location
    if location.startswith("?"):
        return origin + target.path + location
    # urljoin resolves relative path segments. Join the query separately to retain a trailing '?'.
    path, sep, query = location.partition("?")
    return urljoin(origin + target.path, path) + sep + query


def _with_params(url, params):
    if params is None:
        return url
    try:
        suffix = params if isinstance(params, str) else urlencode(params, doseq=True)
    except (TypeError, ValueError):
        raise EgressDenied("request_invalid") from None
    return url + ("" if url.endswith("?") else "&" if "?" in url else "?") + suffix if suffix else url


def _request_body(data, json, headers):
    if data is not None and json is not None:
        raise EgressDenied("request_invalid")
    try:
        if json is not None:
            headers.setdefault("Content-Type", "application/json")
            return jsonlib.dumps(json, ensure_ascii=False, allow_nan=False).encode()
        if isinstance(data, str):
            return data.encode()
        if isinstance(data, (bytes, bytearray, memoryview)):
            return bytes(data)
        if data is not None:
            headers.setdefault("Content-Type", "application/x-www-form-urlencoded")
            return urlencode(data, doseq=True).encode()
    except (TypeError, ValueError):
        raise EgressDenied("request_invalid") from None
    return None


class EgressGateway:
    """One independently resolved, TLS-verified connection per request hop."""

    def __init__(self, *, transport: Transport | None = None, resolver: Resolver | None = None,
                 proxy_url: str | None = None, allowed_local_proxies: Sequence[str] = (),
                 extra_denied_cidrs=(), media_hosts: Sequence[str] = (), ca_bundle: str | None = None):
        self._media_hosts = frozenset(host.lower() for host in media_hosts)
        if not all(_dns_name(host) for host in self._media_hosts):
            raise EgressDenied("host_denied")
        self._transport = transport if transport is not None else _CurlTransport(ca_bundle)
        self._resolver = resolver
        self._extra_denied = tuple(ipaddress.ip_network(cidr) for cidr in extra_denied_cidrs)
        self._proxy = validate_proxy(proxy_url, allowed_local_proxies=allowed_local_proxies, resolver=resolver)

    async def request(self, purpose: EgressPurpose, method: str, url: str, *,
                      headers=None, params=None, data=None, json=None, allow_cookies=False,
                      max_redirects=None, timeout=20.0) -> GuardedResponse:
        async with self._open(purpose, method, url, headers, params, data, json,
                              allow_cookies, max_redirects, timeout) as response:
            await response.acontent()
            return response

    def stream(self, purpose: EgressPurpose, method: str, url: str, *,
               headers=None, allow_cookies=False, max_redirects=None, timeout=60.0, max_bytes=None
               ) -> AbstractAsyncContextManager[GuardedResponse]:
        return self._open(purpose, method, url, headers, None, None, None,
                          allow_cookies, max_redirects, timeout, max_bytes=max_bytes)

    async def resolve_share_url(self, url: str, *, timeout=15.0) -> str:
        target = validate_url(url, EgressPurpose.SHARE)
        if _landing_input(target) is not None:
            return url
        if _short_input(target) is None:
            raise EgressDenied("share_unrecognized")
        async with self._open(EgressPurpose.SHARE, "GET", url, None, None, None, None,
                              False, _MAX_REDIRECTS, timeout, share_only=True) as result:
            return result.url

    @asynccontextmanager
    async def _open(self, purpose, method, url, headers, params, data, json, allow_cookies,
                    max_redirects, timeout, *, share_only=False, max_bytes=None):
        if (not isinstance(method, str) or method.upper() not in _METHODS
                or not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or timeout <= 0
                or (max_bytes is not None and (type(max_bytes) is not int or max_bytes <= 0))):
            raise EgressDenied("request_invalid")
        method = method.upper()
        limit = _MAX_REDIRECTS if max_redirects is None else max_redirects
        if type(limit) is not int or not 0 <= limit <= _MAX_REDIRECTS:
            raise EgressDenied("redirect_limit")
        target = validate_url(url, purpose, media_hosts=self._media_hosts)
        if params is not None:
            target = validate_url(_with_params(url, params), purpose, media_hosts=self._media_hosts)
        if purpose is EgressPurpose.SHARE and target.host != _SHARE_SHORT:
            raise EgressDenied("host_denied")
        safe = build_safe_headers(purpose, headers, allow_cookies=allow_cookies)
        body = _request_body(data, json, safe)
        if body is not None and (method in ("HEAD", "GET")
                                 or purpose not in (EgressPurpose.METADATA, EgressPurpose.BOOTSTRAP)):
            raise EgressDenied("request_invalid")
        if purpose is EgressPurpose.SHARE and method not in ("GET", "HEAD"):
            raise EgressDenied("request_invalid")

        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        seen = set()
        # Comment images retain their credential-free, direct-only policy.
        proxy = None if purpose is EgressPurpose.COMMENT_ASSET else self._proxy
        for hop_index in range(limit + 1):
            key = target.host, target.request_target
            if key in seen:
                raise EgressDenied("redirect_loop")
            seen.add(key)
            async with asyncio.timeout_at(deadline):
                ips = await asyncio.to_thread(resolve_public_ips, target.host, target.port,
                                              resolver=self._resolver,
                                              extra_denied_cidrs=self._extra_denied,
                                              allow_fake_ip=purpose is EgressPurpose.MEDIA)
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise TimeoutError("出站连接或传输超时。")
            async with self._transport(DialRequest(target, ips[0], method, safe, body, remaining,
                                                   proxy, max_bytes)) as response:
                status = response.status_code
                if status not in _REDIRECT_STATUS:
                    if share_only:
                        raise EgressDenied("share_unrecognized")
                    yield response
                    return
                locations = response.headers.get_list("location")
                if len(locations) != 1 or not locations[0]:
                    raise EgressDenied("redirect_invalid")
                location = locations[0]
            if hop_index == limit:
                raise EgressDenied("redirect_limit")
            next_target = validate_url(_redirect_url(target, location), purpose, media_hosts=self._media_hosts)
            if share_only and _landing_input(next_target) is not None:
                yield GuardedResponse(status, Headers(), next_target.url)
                return
            if ((status == 303 and method != "HEAD") or (status in (301, 302) and method == "POST")):
                method, body = "GET", None
            if body is not None and target.host != next_target.host:
                raise EgressDenied("redirect_body_denied")
            safe, target = {}, next_target


@dataclass(frozen=True)
class DouyinInput:
    kind: str
    id: str | None
    url: str = field(repr=False)


_WORK_ID = re.compile(r"[0-9]{19}")
_WORK_PATH = re.compile(r"/(?:share/)?(?:video|note|slides)/([0-9]{19})/?")
_USER_PATH = re.compile(r"/(?:share/)?user/([A-Za-z0-9_-]+)/?")
_COLLECTION_PATH = re.compile(r"/(?:collection|mix|share/mix/detail)/([0-9]{19})/?")
_SHORT_PATH = re.compile(r"/[A-Za-z0-9_-]+/?")
_MODAL_PATH = re.compile(r"/(?:discover/?|search(?:/[^?#]*)?|channel/[0-9]+/?|follow/?)?")
_URL_START = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://|(?:https?|ftps?|file|javascript|data):|(?<![:/])//(?=[^\s/])",
                        re.IGNORECASE)
_URL_BREAK = re.compile(r'[\s<>"，。；、！？：‘’“”「」『』【】《》]')


def _short_input(target) -> DouyinInput | None:
    if target.host == _SHARE_SHORT and _SHORT_PATH.fullmatch(target.path):
        return DouyinInput("short", None, target.url)
    return None


def _landing_input(target) -> DouyinInput | None:
    if target.host not in _SHARE_LANDINGS:
        return None
    user = _USER_PATH.fullmatch(target.path)
    if user or _MODAL_PATH.fullmatch(target.path):
        modal = [v for k, v in parse_qsl(target.query) if k == "modal_id"]
        if len(modal) == 1 and _WORK_ID.fullmatch(modal[0]):
            return DouyinInput("work", modal[0], target.url)
    for pattern, kind in ((_WORK_PATH, "work"), (_COLLECTION_PATH, "collection"), (_USER_PATH, "user")):
        if match := pattern.fullmatch(target.path):
            return DouyinInput(kind, match[1], target.url)
    return None


def extract_and_validate_douyin_inputs(raw_text: str) -> list[DouyinInput]:
    """Parse a pasted batch atomically and preserve link octets and order."""
    if not isinstance(raw_text, str):
        raise EgressDenied("no_douyin_input")
    result = []
    for match in _URL_START.finditer(raw_text):
        start = match.start()
        end = _URL_BREAK.search(raw_text, start)
        url = raw_text[start:end.start() if end else len(raw_text)]
        # Strip one matched prose wrapper without changing a bare signed URL.
        opener = raw_text[start - 1] if start else ""
        closer = {"(": ")", "[": "]"}.get(opener)
        if closer and url.endswith(closer) and url.count(closer) > url.count(opener):
            url = url[:-1]
        target = validate_url(url, EgressPurpose.SHARE)
        item = _short_input(target) or _landing_input(target)
        if item is None:
            raise EgressDenied("share_unrecognized")
        result.append(item)
    if result:
        return result
    ids = raw_text.split()
    if ids and all(_WORK_ID.fullmatch(work_id) for work_id in ids):
        return [DouyinInput("work", work_id, f"https://www.douyin.com/video/{work_id}") for work_id in ids]
    raise EgressDenied("no_douyin_input")

