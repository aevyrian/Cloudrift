"""Short-lived, resource-specific media URLs without Bearer credentials."""

from collections.abc import Sequence
import hmac
import json
import re
import time
from urllib.parse import urlencode

from .security import _b64, _is_canonical_b64, derive_purpose_key


RESOURCE_KINDS = ('work-original', 'work-compatible', 'comment-asset')
MAX_TTL = DEFAULT_TTL = 600


def _decimal(value, *, maximum):
    if isinstance(value, str) and re.fullmatch(r'0|[1-9][0-9]{0,18}', value):
        value = int(value)
    return value if type(value) is int and 0 <= value <= maximum else None


def _resource(kind, work_id, index):
    if kind not in RESOURCE_KINDS or not isinstance(work_id, str):
        return False
    if kind == 'comment-asset':
        return index == 0 and bool(re.fullmatch(r'[a-f0-9]{32,64}', work_id))
    return bool(re.fullmatch(r'[0-9]{1,32}|legacy-[a-f0-9]{24}', work_id))


def _signature(seed, epoch, kind, work_id, index, exp):
    payload = json.dumps(['v1', kind, work_id, index, exp], separators=(',', ':')).encode('ascii')
    return _b64(hmac.digest(derive_purpose_key(seed, 'media/v1', epoch), payload, 'sha256'))


def sign_media_params(auth_seed: bytes, admin_epoch: int, kind: str, work_id: str, index: int = 0,
                      *, now: int | None = None, ttl: int = DEFAULT_TTL) -> tuple[int, str]:
    index = _decimal(index, maximum=2**31 - 1)
    now = int(time.time()) if now is None else _decimal(now, maximum=2**63 - 1)
    if (index is None or not _resource(kind, work_id, index) or now is None
            or type(ttl) is not int or not 1 <= ttl <= min(MAX_TTL, 2**63 - 1 - now)):
        raise ValueError('媒体签名参数无效')
    exp = now + ttl
    return exp, _signature(auth_seed, admin_epoch, kind, work_id, index, exp)


def build_signed_media_url(auth_seed: bytes, admin_epoch: int, kind: str, work_id: str, index: int = 0,
                           *, compatible: bool | None = None, now: int | None = None,
                           ttl: int = DEFAULT_TTL) -> str:
    if compatible is not None:
        if (type(compatible) is not bool or (compatible and kind != 'work-compatible')
                or (not compatible and kind == 'work-compatible')):
            raise ValueError('兼容播放标记必须与资源类型一致')
    exp, sig = sign_media_params(auth_seed, admin_epoch, kind, work_id, index, now=now, ttl=ttl)
    params = {'exp': exp, 'sig': sig}
    if kind == 'comment-asset':
        path = f'/api/comment-assets/{work_id}'
    else:
        path = f'/api/media/{work_id}/{index}'
        if kind == 'work-compatible':
            params['compatible'] = 'true'
    return f'{path}?{urlencode(params)}'


def validate_media_query_params(query_items: Sequence[tuple[str, str]], *, allow_compatible: bool = False) -> bool:
    if not 2 <= len(query_items) <= (3 if allow_compatible else 2):
        return False
    seen = {}
    for key, value in query_items:
        if (key not in ('exp', 'sig', 'compatible') or key in seen or not isinstance(value, str)
                or (key == 'compatible' and (not allow_compatible or value != 'true'))):
            return False
        seen[key] = value
    return ('exp' in seen and _decimal(seen['exp'], maximum=2**63 - 1) not in (None, 0)
            and 'sig' in seen and _is_canonical_b64(seen['sig'], 32))


def verify_media_signature(auth_seed: bytes, admin_epoch: int, kind: str, work_id: str,
                           index: int | str, exp: int | str, sig: str, *,
                           now: int | None = None, query_items: Sequence[tuple[str, str]] | None = None) -> bool:
    index = _decimal(index, maximum=2**31 - 1)
    exp = _decimal(exp, maximum=2**63 - 1)
    now = int(time.time()) if now is None else _decimal(now, maximum=2**63 - 1)
    if (index is None or now is None or exp is None or exp <= now or not _resource(kind, work_id, index)
            or not isinstance(sig, str) or not _is_canonical_b64(sig, 32)):
        return False
    if query_items is not None:
        compatible = kind == 'work-compatible'
        if not validate_media_query_params(query_items, allow_compatible=compatible):
            return False
        query = dict(query_items)
        if (((query.get('compatible') == 'true') != compatible) or query['exp'] != str(exp)
                or not hmac.compare_digest(query['sig'], sig)):
            return False
    try:
        expected = _signature(auth_seed, admin_epoch, kind, work_id, index, exp)
    except ValueError:
        return False
    return hmac.compare_digest(expected, sig)
