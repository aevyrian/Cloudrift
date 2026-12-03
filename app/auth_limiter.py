"""Bounded rate limits and single-slot administrator KDF verification."""

from collections import OrderedDict
from collections.abc import Sequence
from dataclasses import dataclass
import hmac
from ipaddress import IPv6Address, IPv6Network, ip_address, ip_network
import math
import threading
import time

from .security import derive_purpose_key


def _address(value):
    if not value or '%' in value:
        return None
    try:
        address = ip_address(value)
    except ValueError:
        return None
    if isinstance(address, IPv6Address) and address.ipv4_mapped is not None:
        return address.ipv4_mapped
    return address


def _network(value):
    network = ip_network(value, strict=False)
    if isinstance(network, IPv6Network) and network.prefixlen >= 96:
        address = network.network_address.ipv4_mapped
        if address is not None:
            return ip_network((address, network.prefixlen - 96))
    return network


def _client_key(address):
    if address is None:
        return 'unknown'
    return str(ip_network((address, 64), strict=False) if address.version == 6 else address)


def resolve_client_key(peer_ip: str | None, x_forwarded_for: str | None,
                       trusted_proxy_cidrs: Sequence[str] = ()) -> str:
    peer = _address(peer_ip)
    fallback = _client_key(peer)
    if peer is None or not trusted_proxy_cidrs or not x_forwarded_for or len(x_forwarded_for) > 4096:
        return fallback
    try:
        trusted = tuple(_network(value) for value in trusted_proxy_cidrs)
    except ValueError:
        return fallback

    def is_trusted(address):
        return any(address in network for network in trusted)

    if not is_trusted(peer):
        return fallback
    parts = x_forwarded_for.split(',')
    if len(parts) > 32:
        return fallback
    hops = [_address(part.strip(' \t')) for part in parts]
    if any(hop is None for hop in hops):
        return fallback
    return next((_client_key(hop) for hop in reversed(hops) if not is_trusted(hop)), fallback)


@dataclass(frozen=True)
class RateLimitDecision:
    allowed: bool
    retry_after: int = 0


class _Bucket:
    def __init__(self, limit, now):
        self.limit = limit
        self.remaining = float(limit)
        self.updated = now

    def delay(self, now):
        self.remaining = min(self.limit, self.remaining + (now - self.updated) * self.limit / 60)
        self.updated = now
        return max(0.0, (1 - self.remaining) * 60 / self.limit)

    def charge(self):
        self.remaining = max(0.0, self.remaining - 1)


class _Source:
    def __init__(self, now):
        self.last_seen = now
        self.all = _Bucket(20, now)
        self.setup = _Bucket(5, now)
        self.failures = {}

    @staticmethod
    def kind(category):
        return 'setup' if category == 'setup' else 'other'


class AuthRateLimiter:
    """check() reserves an attempt atomically. Record only the outcome of an allowed attempt."""

    def __init__(self, *, clock=time.monotonic, max_clients=4096):
        if type(max_clients) is not int or not 1 <= max_clients <= 4096:
            raise ValueError('限速来源桶容量无效')
        self._clock = clock
        self._max_clients = max_clients
        self._lock = threading.Lock()
        self._sources = OrderedDict()
        self._categories = {}
        now = clock()
        self._overflow_source = _Source(now)
        self._overflow_category = _Bucket(120, now)
        self._aggregate = _Bucket(300, now)

    def _source(self, client_key, now, *, create):
        while self._sources:
            first = next(iter(self._sources))
            if now - self._sources[first].last_seen < 600:
                break
            self._sources.popitem(last=False)
        source = self._sources.get(client_key)
        if source is not None:
            self._sources.move_to_end(client_key)
        elif not create or len(self._sources) >= self._max_clients:
            source = self._overflow_source
            if now - source.last_seen >= 600:
                source = self._overflow_source = _Source(now)
        else:
            source = self._sources[client_key] = _Source(now)
        source.last_seen = now
        return source

    def check(self, client_key: str, category: str) -> RateLimitDecision:
        with self._lock:
            now = self._clock()
            common_delay = self._aggregate.delay(now)
            if common_delay > 0:
                return RateLimitDecision(False, max(2, math.ceil(common_delay)))
            bucket = self._categories.get(category)
            if bucket is None:
                bucket = self._overflow_category
                if len(self._categories) < 32:
                    bucket = self._categories[category] = _Bucket(120, now)
            category_delay = bucket.delay(now)
            if category_delay > 0:
                return RateLimitDecision(False, max(2, math.ceil(category_delay)))
            source = self._source(client_key, now, create=True)
            _, blocked_until = source.failures.get(source.kind(category), (0, 0.0))
            buckets = (source.all, source.setup) if category == 'setup' else (source.all,)
            wait = max(blocked_until - now, *(item.delay(now) for item in buckets))
            if wait > 1e-9:  # Tolerate refill rounding at an exact deadline.
                return RateLimitDecision(False, min(60, max(2, math.ceil(wait))))
            for item in (*buckets, bucket, self._aggregate):
                item.charge()
            return RateLimitDecision(True)

    def record_failure(self, client_key: str, category: str) -> None:
        with self._lock:
            now = self._clock()
            source = self._source(client_key, now, create=False)
            kind = source.kind(category)
            threshold = 5 if kind == 'setup' else 20
            count, until = source.failures.get(kind, (0, 0.0))
            count = min(count + 1, threshold + 5)
            if count >= threshold:
                until = max(until, now + min(60, 2 ** (count - threshold + 1)))
            source.failures[kind] = count, until

    def record_success(self, client_key: str, category: str) -> None:
        with self._lock:
            now = self._clock()
            source = self._sources.get(client_key)
            if source is not None and now - source.last_seen < 600:
                source.failures.pop(source.kind(category), None)
            # A successful overflow request must not forgive failures from unrelated peers.


@dataclass(frozen=True)
class AdminAuthDecision:
    admin_epoch: int | None = None
    retry_after: int = 0


class AdminAuthGuard:
    """One hot fingerprint per process. Use one instance per SecurityStore."""

    def __init__(self, store, auth_seed: bytes, *, limiter: AuthRateLimiter | None = None,
                 ttl: float = 60, clock=time.monotonic):
        self._store, self._seed, self._limiter = store, auth_seed, limiter
        self._ttl, self._clock = ttl, clock
        self._slot = threading.BoundedSemaphore(1)
        self._lock = threading.Lock()
        self._entry = None
        self._inflight = None
        self._generation = 0

    def clear(self) -> None:
        with self._lock:
            self._entry = None
            self._generation += 1

    def prime(self, raw_key: str, epoch: int) -> None:
        digest = hmac.digest(derive_purpose_key(self._seed, 'admin-cache/v1', epoch),
                             raw_key.encode('utf-8'), 'sha256')
        with self._lock:
            self._generation += 1
            self._entry = (epoch, digest, self._clock() + self._ttl)

    def verify(self, raw_key: str, *, client_key: str = 'unknown', category: str = 'admin') -> AdminAuthDecision:
        if not isinstance(raw_key, str) or not raw_key:
            return AdminAuthDecision()
        try:
            supplied = raw_key.encode('utf-8')
        except UnicodeError:
            return AdminAuthDecision()
        epoch = self._store.current_admin_epoch()
        if epoch is None:
            return AdminAuthDecision()
        digest = hmac.digest(derive_purpose_key(self._seed, 'admin-cache/v1', epoch), supplied, 'sha256')
        with self._lock:
            entry = self._entry
            if entry is not None and (entry[0] != epoch or self._clock() >= entry[2]):
                self._entry = entry = None
            if entry is not None and hmac.compare_digest(entry[1], digest):
                return AdminAuthDecision(epoch)
            generation = self._generation
            if self._slot.acquire(blocking=False):
                pending = threading.Event()
                self._inflight = epoch, digest, pending
                owner = True
            else:
                inflight = self._inflight
                if inflight is None or inflight[0] != epoch or not hmac.compare_digest(inflight[1], digest):
                    return AdminAuthDecision(retry_after=2)
                pending = inflight[2]
                owner = False

        if not owner:
            if pending.wait(2) and self._store.current_admin_epoch() == epoch:
                with self._lock:
                    entry = self._entry
                    if entry is not None and entry[0] == epoch and hmac.compare_digest(entry[1], digest):
                        return AdminAuthDecision(epoch)
            return AdminAuthDecision(retry_after=2)

        limiter = self._limiter
        try:
            if limiter is not None:
                decision = limiter.check(client_key, category)
                if not decision.allowed:
                    return AdminAuthDecision(retry_after=decision.retry_after)
            matched = self._store.verify_admin(raw_key)
            if matched is None or matched != epoch or self._store.current_admin_epoch() != epoch:
                if limiter is not None:
                    limiter.record_failure(client_key, category)
                return AdminAuthDecision()
            with self._lock:
                if generation == self._generation:
                    self._entry = (epoch, digest, self._clock() + self._ttl)
            if limiter is not None:
                limiter.record_success(client_key, category)
            return AdminAuthDecision(epoch)
        finally:
            with self._lock:
                self._inflight = None
                self._slot.release()
                pending.set()
