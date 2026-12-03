"""Fail-closed log sanitization. No database or network access."""
import ipaddress
import json
import logging
import re
import threading
from urllib.parse import quote, quote_plus, unquote, urlsplit


REDACTED = "[REDACTED]"
SAFE_FALLBACK = "[redaction failed]"
SENSITIVE_KEYS = (
    "token", "access_token", "sig", "signature", "mstoken", "a_bogus", "ttwid", "uifid",
    "tt_chain_token", "sessionid", "sessionid_ss", "odin_tt", "password", "app_data_key",
    "app_token", "cookie_tiktok", "twc_tiktok", "proxy_tiktok", "x-bogus", "x-gnarly",
)
_HEADER_NAMES = ("cookie", "set-cookie", "authorization", "proxy-authorization", "x-cloudrift-setup-code", "x-cloudrift-comment-handoff")
_QUOTED = r'''"(?:\\.|[^"\\\r\n])*"|'(?:\\.|[^'\\\r\n])*' '''
_QUOTED = _QUOTED.rstrip()


def _encoded_name(name):
    return "".join("(?:"
                   + "|".join(dict.fromkeys((re.escape(ch), f"%{ord(ch):02x}", f"%{ord(ch.upper()):02x}")))
                   + ")" for ch in name)


def _name_pattern(names):
    return "|".join(_encoded_name(name) for name in sorted(names, key=len, reverse=True))


_HEADERS = re.compile(
    rf'(?P<prefix>(?<![\w-])(?:{_name_pattern(_HEADER_NAMES)})["\x27]?\s*(?:[:=]|%3a|%3d)[ \t]*)'
    rf'(?:{_QUOTED}|[^\r\n]+(?:\r?\n[ \t]+[^\r\n]+)*)', re.I,
)
_VALUES = re.compile(
    rf'(?P<prefix>(?<![\w-])(?:{_name_pattern(SENSITIVE_KEYS)})["\x27]?\s*[:=][ \t]*)'
    rf'(?!\[REDACTED\])(?:{_QUOTED}|[^&;,\s\'"<>\]}}#]+)', re.I,
)
_AUTH = re.compile(r'(?P<prefix>\b(?:bearer|basic)[ \t]+)(?!\[REDACTED\])[^\s,"\'<>\]}]+', re.I)
_PROXY = re.compile(r'(?P<prefix>\b[a-z][a-z0-9+.-]*://)[^/\s?#"\'<>]+@', re.I)
_PERCENT = re.compile(r"%[0-9a-fA-F]{2}")
_PERCENT_LOWER = re.compile(r"%[0-9A-F]{2}")
_FORBIDDEN_HOST = re.compile(r"[^\w.:-]", re.ASCII)


class SecretRegistry:
    """Atomically replace the active/transition set, or append a transition's secrets."""
    MAX_SECRETS = 512
    MAX_SECRET_LEN = 65536

    def __init__(self):
        self._lock = threading.Lock()
        self._values = ()
        self._pattern = None

    @staticmethod
    def _collect(secrets, cookies, proxies):
        yield from secrets
        for cookie in cookies:
            yield cookie
            for item in cookie.split(";"):
                key, sep, value = item.strip().partition("=")
                if key and sep:
                    yield item.strip()
                    yield value.strip().strip('"')
        for proxy in proxies:
            yield proxy
            try:
                parsed = urlsplit(proxy if "://" in proxy else "//" + proxy)
            except ValueError:
                continue
            userinfo, sep, _ = parsed.netloc.rpartition("@")
            if sep:
                yield userinfo
                yield unquote(userinfo)
            if parsed.password is not None:
                yield parsed.password
                yield unquote(parsed.password)

    def _set(self, secrets, cookies, proxies, *, append):
        with self._lock:
            latest = {}
            for secret in self._collect(secrets, cookies, proxies):
                if not secret:
                    continue
                if not isinstance(secret, str) or len(secret) > self.MAX_SECRET_LEN:
                    raise ValueError("Secret exceeds registry limits")
                latest[secret] = None
                if len(latest) > self.MAX_SECRETS:
                    raise ValueError("Too many active secrets")
            # Bound transition history without dropping the current update's values.
            old = tuple(value for value in self._values if value not in latest) if append else ()
            values = (*old, *latest)[-self.MAX_SECRETS:]
            variants = set(values)
            for secret in values:
                for encode in (quote, quote_plus):
                    encoded = encode(secret, safe="")
                    variants.add(encoded)
                    variants.add(_PERCENT_LOWER.sub(lambda m: m[0].lower(), encoded))
            pattern = re.compile("|".join(map(re.escape, sorted(variants, key=lambda v: (-len(v), v))))) if variants else None
            self._values, self._pattern = values, pattern

    def replace(self, secrets=(), *, cookies=(), proxies=()) -> None:
        self._set(secrets, cookies, proxies, append=False)

    def update(self, secrets=(), *, cookies=(), proxies=()) -> None:
        self._set(secrets, cookies, proxies, append=True)

    def redact(self, text: str) -> str:
        with self._lock:
            pattern = self._pattern
        return pattern.sub(REDACTED, text) if pattern is not None else text


_SCOPED = re.compile(r'crs_v1_(?:[a-f0-9]{32}|[A-Za-z0-9_-]{22})\.[A-Za-z0-9_-]{43}')


def _mask(text: str) -> str:
    text = _SCOPED.sub(REDACTED, text)
    text = _HEADERS.sub(lambda m: m["prefix"] + REDACTED, text)
    text = _VALUES.sub(lambda m: m["prefix"] + REDACTED, text)
    text = _AUTH.sub(lambda m: m["prefix"] + REDACTED, text)
    return _PROXY.sub(lambda m: m["prefix"] + REDACTED + "@", text)


def redact_text(text: str, *, registry: SecretRegistry | None = None, max_len: int | None = None) -> str:
    try:
        def mask(value):
            value = _mask(value)
            return registry.redact(value) if registry is not None else value

        safe = mask(text)
        # Inspect percent-encoded structures, including an encoded URL inside a URL.
        # If decoding exposes a secret, suppress the encoded payload as a whole:
        # re-emitting decoded substrings could expose a credential's encoded delimiters.
        decoded = safe
        for _ in range(2):
            if not _PERCENT.search(decoded):
                break
            updated = unquote(decoded)
            if updated == decoded:
                break
            if mask(updated) != updated:
                return REDACTED if max_len is None else REDACTED[:max(0, max_len)]
            decoded = updated
        return safe if max_len is None else safe[:max(0, max_len)]
    except Exception:
        return SAFE_FALLBACK


def safe_exception(exc: BaseException, *, registry: SecretRegistry | None = None, fallback: str = "操作失败") -> str:
    try:
        message = str(exc) or fallback
    except Exception:
        message = fallback
    return redact_text(message, registry=registry, max_len=500)


def safe_url_summary(url: str) -> str:
    try:
        parsed = urlsplit(url)
        host = parsed.hostname
        if parsed.scheme not in {"http", "https", "socks5", "socks5h", "socks4", "ftp"} or not host:
            return "[unknown endpoint]"
        if _FORBIDDEN_HOST.search(host):
            return "[unknown endpoint]"
        if ":" in host:
            host = f"[{ipaddress.IPv6Address(host)}]"
        elif not re.fullmatch(r"[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9.])?", host, re.I):
            return "[unknown endpoint]"
        return f"{parsed.scheme}://{host}"
    except Exception:
        return "[unknown endpoint]"


def format_safe_network_event(event: str, **fields) -> str:
    result = {"event": event if isinstance(event, str) and re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_.-]{0,63}", event) else "network"}
    for key in ("status", "elapsed_ms", "retries", "content_length"):
        value = fields.get(key)
        if type(value) in (int, float) and 0 <= value <= 10**18:
            result[key] = value
    patterns = {
        "method": r"GET|HEAD|POST|PUT|PATCH|DELETE|OPTIONS|CONNECT|TRACE",
        "content_range": r"bytes (?:\*|\d{1,19}-\d{1,19})/(?:\d{1,19}|\*)",
        "content_type": r"(?:text|application|image|video|audio|multipart)/[a-z0-9.+-]{1,60}",
        "error_type": r"[A-Z][A-Za-z0-9]{0,61}(?:Error|Exception|Timeout)",
        "endpoint": r"[a-z][a-z0-9_-]{0,39}",
    }
    for key, pattern in patterns.items():
        value = fields.get(key)
        if isinstance(value, str) and re.fullmatch(pattern, value, re.I if key != "error_type" else 0):
            result[key] = value
    host = fields.get("host")
    if isinstance(host, str):
        summary = safe_url_summary(host if "://" in host else f"https://{host}")
        if "://" in summary:
            result["host"] = summary.split("://", 1)[1]
    return redact_text(json.dumps(result, ensure_ascii=True, separators=(",", ":")))


class RedactingFormatter(logging.Formatter):
    def __init__(self, formatter: logging.Formatter | None = None, registry: SecretRegistry | None = None):
        super().__init__()
        self._formatter = formatter or logging.Formatter()
        self._registry = registry

    def format(self, record: logging.LogRecord) -> str:
        try:
            return redact_text(self._formatter.format(record), registry=self._registry)
        except Exception:
            return SAFE_FALLBACK


def install_redacting_formatter(handler: logging.Handler, registry: SecretRegistry) -> RedactingFormatter:
    current = handler.formatter
    if isinstance(current, RedactingFormatter):
        current = current._formatter
    formatter = RedactingFormatter(current, registry)
    handler.setFormatter(formatter)
    return formatter
