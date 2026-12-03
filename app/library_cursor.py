"""Authenticated keyset state for the v2 library."""

import base64
import hmac
import json
from typing import NamedTuple

from .security import derive_purpose_key


class CursorMismatch(ValueError):
    pass


class CursorState(NamedTuple):
    ceiling: int
    seed: int | None
    position: int | list[str] | None = None


class LibraryCursor:
    VERSION = 1

    def __init__(self, seed, epoch, generation, filters):
        key = derive_purpose_key(seed, 'library-cursor/v2', epoch)
        self.key = hmac.digest(key, generation.encode(), 'sha256')
        self.filters = json.dumps(filters, separators=(',', ':')).encode() + b'\0'

    def encode(self, state):
        payload = json.dumps([self.VERSION, *state], separators=(',', ':')).encode()
        signature = hmac.digest(self.key, self.filters + payload, 'sha256')
        return base64.urlsafe_b64encode(payload + signature).rstrip(b'=').decode('ascii')

    def decode(self, token):
        try:
            if not 1 <= len(token) <= 2048:
                raise CursorMismatch
            raw = base64.b64decode(token + '=' * (-len(token) % 4), altchars=b'-_', validate=True)
            payload, signature = raw[:-32], raw[-32:]
            if (base64.urlsafe_b64encode(raw).rstrip(b'=').decode('ascii') != token
                    or not hmac.compare_digest(signature, hmac.digest(self.key, self.filters + payload, 'sha256'))):
                raise CursorMismatch
            version, *state = json.loads(payload)
            if version != self.VERSION:
                raise CursorMismatch
            return CursorState(*state)
        except (TypeError, ValueError) as exc:
            raise CursorMismatch('分页游标已失效，请重新提交筛选条件') from exc
