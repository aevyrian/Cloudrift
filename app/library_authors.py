"""Trusted author identity evidence and read-only catalog routes."""
import json
import re
import sqlite3
from pathlib import PurePosixPath
from typing import NamedTuple
from urllib.parse import quote

from .blocking import run_blocking
from .comment_assets import MIME_EXTENSIONS, matches_image_signature
from .legacy import PUBLISHED_DIRECTORY, is_collection_path
from .net_guard import EgressDenied, EgressGateway, EgressPurpose, validate_url

__all__ = ['AuthorEvidence', 'parse_author_key', 'extract_author_evidence', 'create_author_schema',
           'clear_author_evidence', 'replace_author_evidence', 'author_candidate_rowids', 'author_counterpart',
           'indexed_counterpart', 'register_library_author_routes']

_UID = re.compile(r'[0-9]{1,32}')
_SEC_UID = re.compile(r'[A-Za-z0-9_-]{1,128}')
_PLATFORM_WORK_ID = re.compile(r'[0-9]{19}')
_AVATAR_FIELDS = ('avatar_url', 'avatar', 'avatar_larger', 'avatar_medium', 'avatar_thumb')
_LOCAL_AVATAR = re.compile(
    r'/(?:static|ui/assets)/(?:[A-Za-z0-9_-][A-Za-z0-9_.-]*/)*[A-Za-z0-9_-][A-Za-z0-9_.-]*\.(?:png|jpe?g|webp|gif|avif)',
    re.I,
)
_MAX_AVATAR_BYTES = 2 * 1024 * 1024


class AuthorEvidence(NamedTuple):
    uid: str | None
    sec_uid: str | None


def _uid(value):
    if type(value) is int:
        value = str(value)
    return value if isinstance(value, str) and _UID.fullmatch(value) and value.strip('0') else None


def _sec_uid(value):
    if (isinstance(value, str) and _SEC_UID.fullmatch(value) and re.search('[A-Za-z]', value)
            and value.lower() not in {'unknown', 'none', 'null', 'nan', 'false', 'undefined'}):
        return value
    return None


def parse_author_key(key: str) -> tuple[str, str] | None:
    """Recognize typed platform keys, not nicknames or local subscription IDs."""
    if not isinstance(key, str):
        return None
    kind, _, raw = key.partition(':')
    value = _uid(raw) if kind == 'uid' else _sec_uid(raw) if kind == 'sec_uid' else None
    return (kind, value) if value else None


def _decode(value):
    try:
        return json.loads(value)
    except (TypeError, ValueError, RecursionError):
        return None


def extract_author_evidence(work_id: str, files_json: str, metadata_json: str) -> AuthorEvidence | None:
    """Use Store's platform work metadata, or require a legacy UID directory to corroborate it."""
    metadata = _decode(metadata_json)
    if not isinstance(metadata, dict):
        return None
    source_id = metadata.get('id')
    if type(source_id) not in (str, int) or str(source_id) != work_id:
        return None
    uid = _uid(metadata.get('uid'))
    if _PLATFORM_WORK_ID.fullmatch(work_id) and '_legacy_scan' not in metadata:
        sec_uid = _sec_uid(metadata.get('sec_uid'))
        return AuthorEvidence(uid, sec_uid) if uid or sec_uid else None
    if not work_id.startswith('legacy-') or not uid:
        return None
    files = _decode(files_json)
    if not isinstance(files, list) or not files:
        return None
    for file in files:
        if not isinstance(file, str) or '\x00' in file:
            return None
        path = PurePosixPath(file.replace('\\', '/'))
        if len(path.parts) < 2 or path.is_absolute() or '..' in path.parts or ':' in path.parts[0]:
            return None
        directory = PUBLISHED_DIRECTORY.fullmatch(path.parent.name)
        if not directory or directory[1] != uid or is_collection_path(file):
            return None
    # The legacy importer may synthesize metadata. It cannot establish a platform cross-ID link.
    return AuthorEvidence(uid, None)


def create_author_schema(db: sqlite3.Connection) -> None:
    for sql in (
        """CREATE TABLE IF NOT EXISTS catalog_authors (
            work_rowid INTEGER PRIMARY KEY, uid TEXT, sec_uid TEXT)""",
        "CREATE INDEX IF NOT EXISTS catalog_author_uid ON catalog_authors(uid,work_rowid) WHERE uid IS NOT NULL",
        """CREATE INDEX IF NOT EXISTS catalog_author_sec_uid ON catalog_authors(sec_uid,work_rowid)
            WHERE sec_uid IS NOT NULL""",
        """CREATE TABLE IF NOT EXISTS catalog_author_pairs (
            uid TEXT NOT NULL, sec_uid TEXT NOT NULL, evidence_count INTEGER NOT NULL,
            PRIMARY KEY(uid,sec_uid)) WITHOUT ROWID""",
        "CREATE INDEX IF NOT EXISTS catalog_author_pair_sec ON catalog_author_pairs(sec_uid,uid)",
        """CREATE TRIGGER IF NOT EXISTS catalog_author_add AFTER INSERT ON catalog_authors
            WHEN NEW.uid IS NOT NULL AND NEW.sec_uid IS NOT NULL BEGIN
                INSERT INTO catalog_author_pairs VALUES (NEW.uid,NEW.sec_uid,1)
                ON CONFLICT(uid,sec_uid) DO UPDATE SET evidence_count=evidence_count+1;
            END""",
        """CREATE TRIGGER IF NOT EXISTS catalog_author_remove AFTER DELETE ON catalog_authors
            WHEN OLD.uid IS NOT NULL AND OLD.sec_uid IS NOT NULL BEGIN
                DELETE FROM catalog_author_pairs WHERE uid=OLD.uid AND sec_uid=OLD.sec_uid AND evidence_count=1;
                UPDATE catalog_author_pairs SET evidence_count=evidence_count-1 WHERE uid=OLD.uid AND sec_uid=OLD.sec_uid;
            END""",
    ):
        db.execute(sql)


def clear_author_evidence(db: sqlite3.Connection) -> None:
    db.execute('DELETE FROM catalog_authors')


def replace_author_evidence(db: sqlite3.Connection, rowid: int, evidence: AuthorEvidence | None) -> None:
    db.execute('DELETE FROM catalog_authors WHERE work_rowid=?', (rowid,))
    if evidence:
        db.execute('INSERT INTO catalog_authors VALUES (?,?,?)', (rowid, *evidence))


def author_counterpart(kind, value, related):
    """Accept a cross-ID link only if it is one-to-one in both directions."""
    other = 'sec_uid' if kind == 'uid' else 'uid'
    matches = related(kind, value, other)
    if len(matches) == 1 and related(other, matches[0], kind) == (value,):
        return other, matches[0]
    return None


def author_candidate_rowids(db: sqlite3.Connection, author_key: str, *,
                            before_rowid: int | None = None, limit: int = 501) -> tuple[int, ...]:
    """Bound both B-tree walks. Bridge only when the observed relation is one-to-one both ways."""
    key = parse_author_key(author_key)
    if key is None:
        return ()
    kind, value = key

    def rows(column, identity):
        bound = '' if before_rowid is None else ' AND work_rowid<?'
        args = (identity, limit) if before_rowid is None else (identity, before_rowid, limit)
        return tuple(row[0] for row in db.execute(
            f'SELECT work_rowid FROM catalog_authors WHERE {column}=?{bound} ORDER BY work_rowid DESC LIMIT ?', args))

    direct = rows(kind, value)
    counterpart = indexed_counterpart(db, kind, value)
    return tuple(sorted(set(direct).union(rows(*counterpart)), reverse=True)[:limit]) if counterpart else direct


def indexed_counterpart(db, kind, value, *, schema='main'):
    def related(column, identity, other):
        return tuple(row[0] for row in db.execute(
            f'SELECT {other} FROM {schema}.catalog_author_pairs WHERE {column}=? LIMIT 2', (identity,)))
    return author_counterpart(kind, value, related)


def _registrations(db, *, with_avatars=False):
    # Resolve the same platform-only URLs as the existing author history, never by nickname.
    from .core import normalize_input
    from .store import author_target_id

    fields = 'id,name,url,enabled'
    if with_avatars:
        columns = {row[1] for row in db.execute('PRAGMA main.table_info(authors)')}
        fields += ''.join(f',{field}' for field in _AVATAR_FIELDS if field in columns)
    result = {}
    for row in db.execute(f'SELECT {fields} FROM authors ORDER BY rowid DESC'):
        try:
            _, url = normalize_input(row['url'], 'author')
            target = author_target_id(url)
        except ValueError:
            continue
        key = f'sec_uid:{target}'
        if target.lower() != 'self' and parse_author_key(key):
            result.setdefault(key, row)
    return result


def _author_keys(db, key):
    kind, value = parse_author_key(key)
    counterpart = indexed_counterpart(db, kind, value, schema='libcache')
    keys = [key]
    if counterpart:
        alternate = f'{counterpart[0]}:{counterpart[1]}'
        keys.append(alternate)
        if kind == 'uid':
            key = alternate
    return key, keys


def _author_overview(db, key, registration):
    key, keys = _author_keys(db, key)
    marks = ','.join('?' for _ in keys)
    source = f'FROM libcache.catalog_gallery WHERE author_key IN ({marks})'
    count = db.execute(f'SELECT count(*) {source}', keys).fetchone()[0]
    latest = db.execute(f'SELECT author_name,created_at {source} ORDER BY created_order DESC,work_rowid DESC LIMIT 1',
                        keys).fetchone()
    registered = registration.get(key)
    if not count and not (registered and db.execute('SELECT 1 FROM verified_author_profiles WHERE sec_uid=?',
                                                     (key.removeprefix('sec_uid:'),)).fetchone()):
        return None
    # The library does not persist avatar files, including when a CDN address is known.
    return {'author_key': key, 'name': (latest[0] if latest else '') or (registered['name'] if registered else ''),
            'local_work_count': count, 'latest_at': latest[1] if latest else None, 'has_local_avatar': False,
            'registered': registered is not None,
            'author_id': registered['id'] if registered else None,
            'subscription_enabled': bool(registered['enabled']) if registered else None}


def _avatar_address(record):
    for field in _AVATAR_FIELDS:
        value = record.get(field)
        candidates = value.get('url_list') if isinstance(value, dict) else [value]
        if not isinstance(candidates, list):
            continue
        for url in candidates:
            if not isinstance(url, str) or not 0 < len(url) <= 8192:
                continue
            if _LOCAL_AVATAR.fullmatch(url):
                return url
            try:
                return validate_url(url, EgressPurpose.AUTHOR_AVATAR).url
            except EgressDenied:
                continue
    return None


def _saved_avatar(db, key, registration):
    if key in registration and (url := _avatar_address(dict(registration[key]))):
        return url
    _, keys = _author_keys(db, key)
    marks = ','.join('?' for _ in keys)
    # Follow only indexed works belonging to this identity, not nicknames or request URLs.
    for (raw,) in db.execute(f"""SELECT w.metadata FROM libcache.catalog_gallery g
        CROSS JOIN main.works w ON w.rowid=g.work_rowid
        WHERE g.author_key IN ({marks}) AND instr(w.metadata, '"avatar') > 0
        ORDER BY g.created_order DESC,g.work_rowid DESC""", keys):
        metadata = _decode(raw)
        if not isinstance(metadata, dict):
            continue
        if url := _avatar_address(metadata):
            return url
        author = metadata.get('author')
        if isinstance(author, dict) and not any(
            author.get(field) is not None and metadata.get(field) is not None
            and str(author[field]) != str(metadata[field]) for field in ('uid', 'sec_uid')
        ) and (url := _avatar_address(author)):
            return url
    return None


async def _avatar_bytes(gateway, url):
    async with gateway.stream(EgressPurpose.AUTHOR_AVATAR, 'GET', url,
                              headers={'Accept': ','.join(MIME_EXTENSIONS)},
                              max_redirects=0, timeout=5, max_bytes=_MAX_AVATAR_BYTES) as response:
        mime = response.headers.get('content-type', '').split(';', 1)[0].strip().lower()
        if response.status_code != 200 or mime not in MIME_EXTENSIONS:
            raise ValueError('头像不可用')
        data = bytearray()
        async for chunk in response.aiter_content():
            if len(data) + len(chunk) > _MAX_AVATAR_BYTES:
                raise ValueError('头像过大')
            data.extend(chunk)
        if not matches_image_signature(data[:64], MIME_EXTENSIONS[mime]):
            raise ValueError('头像格式无效')
        return bytes(data), mime


def _directory_keys(db, q, after, limit, registration, fts_enabled):
    sources, args = [], []
    typed = parse_author_key(q)
    if not q:
        sources.append("""SELECT DISTINCT author_key FROM libcache.catalog_gallery
            WHERE author_key>?""")
        args.append(after)
    elif not typed:
        fts = fts_enabled and db.execute('SELECT fts FROM libcache.catalog_index_state WHERE id=1').fetchone()[0]
        if fts and len(q) >= 3 and not any(char in q for char in ('%', '_', '\0')):
            sources.append("""SELECT DISTINCT g.author_key FROM libcache.catalog_fts f
                CROSS JOIN libcache.catalog_gallery g ON g.work_rowid=f.rowid
                WHERE f.author LIKE ? AND g.author_key IS NOT NULL""")
            args.append(f'%{q}%')
        else:
            sources.append("""SELECT DISTINCT author_key FROM libcache.catalog_gallery
                INDEXED BY catalog_gallery_by_name
                WHERE author_key IS NOT NULL AND instr(lower(author_name),lower(?))>0""")
            args.append(q)
    identities = [typed] if typed else [(kind, q) for kind, validate in (('uid', _uid), ('sec_uid', _sec_uid))
                                        if validate(q)]
    for kind, value in identities:
        if typed:
            bound = f'{kind}=?'
            args.append(value)
        else:
            bound = f'{kind}>=? AND {kind}<?'
            args.extend((value, value + '\U0010ffff'))
        sources.append(f"""SELECT DISTINCT coalesce('sec_uid:'||sec_uid,'uid:'||uid)
            FROM libcache.catalog_authors WHERE {bound}""")
    if not q:
        matched = list(registration)
    elif typed:
        matched = [q] if q in registration else []
    else:
        matched = [key for key, row in registration.items()
                   if q.casefold() in row['name'].casefold() or key.removeprefix('sec_uid:').startswith(q)]
    if matched:
        sources.append("""SELECT value FROM json_each(?) WHERE
            EXISTS (SELECT 1 FROM verified_author_profiles WHERE sec_uid=substr(value,9))
            OR EXISTS (SELECT 1 FROM libcache.catalog_gallery WHERE author_key=value)""")
        args.append(json.dumps(matched))

    # For an unambiguous cross-ID only, the UID-only key moves to its SEC UID.
    # A raw UID key always sorts after a SEC UID, so applying the raw bound above cannot drop a valid key.
    return [row[0] for row in db.execute(f"""
        WITH raw(key) AS ({' UNION '.join(sources)}), canonical(key) AS (
            SELECT CASE WHEN key GLOB 'uid:*' THEN coalesce((
                SELECT 'sec_uid:'||p.sec_uid FROM libcache.catalog_author_pairs p WHERE p.uid=substr(raw.key,5)
                    AND NOT EXISTS (SELECT 1 FROM libcache.catalog_author_pairs u WHERE u.uid=p.uid AND u.sec_uid!=p.sec_uid)
                    AND NOT EXISTS (SELECT 1 FROM libcache.catalog_author_pairs s WHERE s.sec_uid=p.sec_uid AND s.uid!=p.uid)
                ),key) ELSE key END FROM raw)
        SELECT DISTINCT key FROM canonical WHERE key>? ORDER BY key LIMIT ?
        """, (*args, after, limit))]


def register_library_author_routes(app, store, index, authorize, auth_seed):
    from fastapi import Depends, Query
    from fastapi.responses import JSONResponse, Response
    from .library_cursor import CursorMismatch, CursorState, LibraryCursor

    headers = {'Cache-Control': 'no-store'}
    avatar_gateway = EgressGateway()

    @app.get('/api/library/authors')
    def library_authors(
        q: str = Query(default='', max_length=200),
        cursor: str | None = None,
        limit: int = Query(default=30, ge=1, le=100),
        principal=Depends(authorize),
    ):
        try:
            with store.connect(read_only=True) as db:
                db.execute('BEGIN')
                generation = db.execute("SELECT value FROM settings WHERE key='library_cursor_generation'").fetchone()[0]
                codec = LibraryCursor(auth_seed, principal.admin_epoch, generation, ('author-directory', q))
                state = codec.decode(cursor) if cursor is not None else CursorState(0, None)
                reason = index.attach_gallery(db)
                if reason:
                    return JSONResponse({'items': [], 'page_state': 'index_pending',
                                         'next_cursor': codec.encode(state), 'index_reason': reason}, headers=headers)
                registration = _registrations(db)
                keys = _directory_keys(db, q.strip(), state.position[0] if state.position else '',
                                       limit + 1, registration, index.fts_enabled)
                items = [_author_overview(db, key, registration) for key in keys[:limit]]
                more = len(keys) > limit
                return JSONResponse({'items': items, 'page_state': 'more' if more else 'end',
                                     'next_cursor': codec.encode(state._replace(position=[keys[limit - 1]])) if more else None},
                                    headers=headers)
        except CursorMismatch as exc:
            return JSONResponse({'code': 'cursor_mismatch', 'detail': str(exc)}, status_code=422, headers=headers)

    def read_author(author_key):
        with store.connect(read_only=True) as db:
            db.execute('BEGIN')
            reason = index.attach_gallery(db)
            if reason:
                return None, None, reason
            registration = _registrations(db, with_avatars=True)
            item = _author_overview(db, author_key, registration)
            return item, _saved_avatar(db, item['author_key'], registration) if item else None, None

    @app.get('/api/library/authors/{author_key}')
    def library_author_detail(author_key: str, principal=Depends(authorize)):
        if not parse_author_key(author_key):
            return JSONResponse({'code': 'invalid_author_key', 'detail': '作者身份须为 uid:… 或 sec_uid:…'},
                                status_code=422, headers=headers)
        item, avatar, reason = read_author(author_key)
        if reason:
            return JSONResponse({'code': 'index_pending', 'index_reason': reason, 'detail': '作者目录暂未就绪'},
                                status_code=503, headers=headers)
        if item is None:
            return JSONResponse({'detail': '博主不存在'}, status_code=404, headers=headers)
        item['avatar_url'] = (f"/api/library/authors/{quote(item['author_key'], safe='')}/avatar"
                              if avatar and not _LOCAL_AVATAR.fullmatch(avatar) else avatar)
        return JSONResponse(item, headers=headers)

    @app.get('/api/library/authors/{author_key}/avatar', response_class=Response, responses={
        200: {'content': {mime: {'schema': {'type': 'string', 'format': 'binary'}} for mime in MIME_EXTENSIONS}},
        404: {'description': 'No known avatar'},
        502: {'description': 'Upstream image unavailable'},
        503: {'description': 'Author directory pending'},
    })
    async def library_author_avatar(author_key: str, principal=Depends(authorize)):
        if not parse_author_key(author_key):
            return JSONResponse({'code': 'invalid_author_key', 'detail': '作者身份须为 uid:… 或 sec_uid:…'},
                                status_code=422, headers=headers)
        _, avatar, reason = await run_blocking(read_author, author_key)
        if reason:
            return JSONResponse({'code': 'index_pending', 'index_reason': reason, 'detail': '作者目录暂未就绪'},
                                status_code=503, headers=headers)
        if not avatar or _LOCAL_AVATAR.fullmatch(avatar):
            return JSONResponse({'detail': '没有可用的作者头像'}, status_code=404, headers=headers)
        try:
            image, mime = await _avatar_bytes(avatar_gateway, avatar)
        except (EgressDenied, OSError, ValueError):
            return JSONResponse({'detail': '作者头像暂不可用'}, status_code=502, headers=headers)
        return Response(image, media_type=mime, headers=headers)
