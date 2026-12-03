"""Anonymous profile counts with bounded memory, durable successes and quiet refreshes."""
import asyncio
import sqlite3
import time
from collections import OrderedDict
from typing import NamedTuple

from .blocking import run_blocking
from .core import DownloadBlocked
from .library_authors import parse_author_key


SEC_UID_PATTERN = r'^[A-Za-z0-9_-]{1,128}$'
FRESH_SECONDS = 6 * 3600
RETENTION_SECONDS = FRESH_SECONDS + 7 * 86400
FAILURE_SECONDS = 120
MEMORY_CAPACITY = 128
MAX_REQUESTS = 8
REQUEST_TIMEOUT = 8


class CountEntry(NamedTuple):
    fetched_at: float
    profile: dict

    @property
    def stale(self):
        return self.fetched_at <= time.time() - FRESH_SECONDS


class AuthorCountCache:
    def __init__(self, store, core):
        self.store, self.core = store, core
        self.entries, self.failures = OrderedDict(), OrderedDict()
        self.requests = {}
        self.limit = asyncio.Semaphore(5)
        self.blocked_until = 0

    @staticmethod
    def _remember(cache, key, value):
        cache[key] = value
        cache.move_to_end(key)
        if len(cache) > MEMORY_CAPACITY:
            cache.popitem(last=False)

    def in_memory(self, sec_uid):
        entry = self.entries.get(sec_uid)
        if entry and entry.fetched_at > time.time() - RETENTION_SECONDS:
            self.entries.move_to_end(sec_uid)
            return entry
        self.entries.pop(sec_uid, None)
        return None

    async def peek(self, sec_uid):
        entry = self.in_memory(sec_uid)
        if entry is not None:
            return entry
        try:
            row = await run_blocking(self.store.read_author_count, sec_uid, time.time() - RETENTION_SECONDS)
        except (OSError, sqlite3.Error):
            return self.in_memory(sec_uid)
        entry = self.in_memory(sec_uid)
        if entry is not None or row is None:
            return entry
        count, nickname, fetched_at = row
        entry = CountEntry(fetched_at, {'count': count, 'nickname': nickname})
        self._remember(self.entries, sec_uid, entry)
        return entry

    async def _fetch(self, sec_uid):
        try:
            try:
                async with asyncio.timeout(REQUEST_TIMEOUT):
                    async with self.limit:
                        if time.monotonic() < self.blocked_until:
                            return None
                        if callable(profile := getattr(self.core, 'author_profile', None)):
                            value = await profile(sec_uid)
                        else:
                            value = {'count': await self.core.author_count(sec_uid), 'nickname': ''}
            except DownloadBlocked:
                self.blocked_until = time.monotonic() + 300
                value = None
            except Exception:
                value = None
            count = value.get('count') if isinstance(value, dict) else None
            if type(count) is not int or not 0 <= count <= 2**53 - 1:
                self._remember(self.failures, sec_uid, time.monotonic() + FAILURE_SECONDS)
                return None

            now = time.time()
            result = CountEntry(now, {'count': count, 'nickname': value.get('nickname') or ''})
            confirmed = bool(value.get('sec_uid') == sec_uid and sec_uid.lower() != 'self'
                             and parse_author_key(f'sec_uid:{sec_uid}'))
            self._remember(self.entries, sec_uid, result)
            self.failures.pop(sec_uid, None)
            try:
                await run_blocking(self.store.save_author_count, sec_uid, result.profile,
                                   now, now - RETENTION_SECONDS, confirmed=confirmed)
            except (OSError, sqlite3.Error):
                pass
            return result
        finally:
            self.requests.pop(sec_uid, None)

    async def get(self, sec_uid):
        """Return (entry, source). A stale success wins over upstream failure or saturation."""
        entry = await self.peek(sec_uid)
        if entry and not entry.stale:
            return entry, 'cache'
        if time.monotonic() < max(self.blocked_until, self.failures.get(sec_uid, 0)):
            return (entry, 'stale_cache') if entry else (None, None)
        pending = self.requests.get(sec_uid)
        if pending is None:
            if len(self.requests) >= MAX_REQUESTS:
                if entry:
                    return entry, 'stale_cache'
                raise RuntimeError('匿名博主识别暂时繁忙')
            self.requests[sec_uid] = pending = asyncio.create_task(self._fetch(sec_uid))
        if entry:
            return entry, 'stale_cache'
        result = await asyncio.shield(pending)
        return (result, 'upstream') if result else (None, None)
