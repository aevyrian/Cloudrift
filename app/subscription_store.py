"""Confirmed subscription writes and bounded reads on the caller's SQLite connection."""

import base64
import json
import re
from pathlib import PurePosixPath

from .legacy import IMAGE, VIDEO
from .library_authors import parse_author_key


_MAX_INT = 2**63 - 1
_IMAGES = IMAGE | {'.heic'}
_DURATION = re.compile(r'([0-9]{1,5}):([0-5][0-9]):([0-5][0-9])')


def ensure_schema(conn):
    """Run after the Store's authors.favorite migration, without committing its transaction."""
    for ddl in (
        """CREATE TABLE IF NOT EXISTS subscription_feed_items (
            work_id TEXT PRIMARY KEY, author_key TEXT NOT NULL, author_id INTEGER,
            ingested_at INTEGER NOT NULL, source TEXT NOT NULL CHECK(source = 'subscription'), task_id INTEGER)""",
        """CREATE INDEX IF NOT EXISTS subscription_feed_order
            ON subscription_feed_items(ingested_at DESC, work_id DESC)""",
        """CREATE INDEX IF NOT EXISTS subscription_feed_author_order
            ON subscription_feed_items(author_key, ingested_at DESC, work_id DESC)""",
        """CREATE TABLE IF NOT EXISTS subscription_watermarks (
            author_id INTEGER PRIMARY KEY, last_ingested_at INTEGER NOT NULL,
            last_work_id TEXT NOT NULL, updated_at INTEGER NOT NULL)""",
        """CREATE TABLE IF NOT EXISTS subscription_feed_media (
            work_id TEXT PRIMARY KEY, duration_ms INTEGER, image_count INTEGER NOT NULL,
            cover_index INTEGER, playback_index INTEGER)""",
        """CREATE TABLE IF NOT EXISTS subscription_author_refs (
            id INTEGER PRIMARY KEY, local_id TEXT NOT NULL UNIQUE)""",
        """CREATE INDEX IF NOT EXISTS subscription_favorite_order
            ON authors(id DESC) WHERE favorite = 1""",
    ):
        conn.execute(ddl)


def _text_id(value):
    return isinstance(value, str) and 0 < len(value) <= 128 and '\0' not in value


def _valid_timestamp(value):
    return type(value) is int and 0 <= value <= _MAX_INT


def _author_key(value):
    key = parse_author_key(value)
    return key is not None and key[1].lower() != 'self'


def _task_number(task_id):
    if task_id is None or (type(task_id) is int and -2**63 <= task_id <= _MAX_INT):
        return task_id
    if isinstance(task_id, str) and re.fullmatch(r'[a-f0-9]{16}', task_id):
        return int.from_bytes(bytes.fromhex(task_id), 'big', signed=True)
    raise ValueError('订阅任务编号无效')


def _author_number(conn, author_id):
    if author_id is None or _valid_timestamp(author_id):
        return author_id
    if not _text_id(author_id):
        raise ValueError('订阅博主编号无效')
    # Current author IDs are TEXT hashes. Keep a stable mapping independent of the mutable authors.rowid.
    conn.execute('INSERT INTO subscription_author_refs(local_id) VALUES(?) ON CONFLICT(local_id) DO NOTHING',
                 (author_id,))
    return -conn.execute('SELECT id FROM subscription_author_refs WHERE local_id=?', (author_id,)).fetchone()[0]


def _decode_json(raw):
    try:
        return json.loads(raw)
    except (TypeError, ValueError, RecursionError):
        return None


def _duration_ms(metadata):
    if not isinstance(metadata, dict):
        return None
    for key, scale in (('duration_ms', 1), ('duration_s', 1000)):
        value = metadata.get(key)
        if type(value) in (int, float) and 0 <= value <= _MAX_INT // scale:
            milliseconds = round(value * scale)
            if milliseconds <= _MAX_INT:
                return milliseconds
    value = metadata.get('duration')
    match = _DURATION.fullmatch(value) if isinstance(value, str) else None
    if match:
        hours, minutes, seconds = map(int, match.groups())
        return (hours * 3600 + minutes * 60 + seconds) * 1000
    return None


def _local_path(file):
    if not isinstance(file, str) or '://' in file or '\\' in file or '\0' in file or re.match(r'^[A-Za-z]:', file):
        return None
    path = PurePosixPath(file)
    return path if path.parts and not path.is_absolute() and '..' not in path.parts else None


def _media_snapshot(row):
    files = _decode_json(row[0]) if row else None
    error = '订阅动态必须关联已落库的本地作品'
    if not isinstance(files, list) or not files:
        raise ValueError(error)
    image_count, cover, playback = 0, None, None
    for index, file in enumerate(files):
        path = _local_path(file)
        if path is None:
            raise ValueError(error)
        suffix = path.suffix.lower()
        if suffix in _IMAGES:
            image_count += 1
            if cover is None:
                cover = index
        elif suffix in VIDEO and playback is None:
            playback = index
    duration = _duration_ms(_decode_json(row[1])) if playback is not None else None
    return duration, image_count, cover, playback


def record_subscription_ingested(conn, *, work_id, author_key, author_id, ingested_at, source, task_id=None):
    """Record a newly verified subscription download after its work INSERT, in that same transaction.

    The caller must prove subscription origin and new local media. A task finishing, a reconciliation
    of existing works, or a manual author check does not qualify. Returns False for an existing event.
    """
    if source != 'subscription':
        raise ValueError('非订阅追更入库不能记入订阅动态')
    if not _text_id(work_id) or work_id.startswith('legacy-') or not _author_key(author_key) or not _valid_timestamp(ingested_at):
        raise ValueError('订阅动态标识或时间无效')
    if not conn.in_transaction:
        raise ValueError('订阅动态必须在作品落库事务中记录')
    if conn.execute('SELECT 1 FROM subscription_feed_items WHERE work_id=?', (work_id,)).fetchone():
        return False
    task_id = _task_number(task_id)
    media = _media_snapshot(conn.execute('SELECT files,metadata FROM works WHERE id=?', (work_id,)).fetchone())
    author_id = _author_number(conn, author_id)
    inserted = conn.execute("""INSERT INTO subscription_feed_items(work_id,author_key,author_id,ingested_at,source,task_id)
        VALUES (?,?,?,?,?,?) ON CONFLICT(work_id) DO NOTHING""",
                            (work_id, author_key, author_id, ingested_at, source, task_id))
    if not inserted.rowcount:
        return False
    conn.execute('INSERT INTO subscription_feed_media VALUES (?,?,?,?,?)', (work_id, *media))
    if author_id is not None:
        conn.execute("""INSERT INTO subscription_watermarks(author_id,last_ingested_at,last_work_id,updated_at)
            VALUES (?,?,?,unixepoch())
            ON CONFLICT(author_id) DO UPDATE SET last_ingested_at=excluded.last_ingested_at,
                last_work_id=excluded.last_work_id, updated_at=excluded.updated_at
            WHERE (excluded.last_ingested_at,excluded.last_work_id)
                > (subscription_watermarks.last_ingested_at,subscription_watermarks.last_work_id)""",
                     (author_id, ingested_at, work_id))
    return True


def _encode_cursor(scope, *position):
    raw = json.dumps([scope, position], ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    return base64.urlsafe_b64encode(raw).decode('ascii').rstrip('=')


def _page_position(cursor, limit, scope, *validators):
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError('分页条数无效')
    if cursor is None:
        return None
    try:
        if not isinstance(cursor, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,2048}', cursor):
            raise ValueError
        raw = base64.b64decode(cursor + '=' * (-len(cursor) % 4), altchars=b'-_', validate=True)
        actual_scope, position = json.loads(raw)
        if (actual_scope == scope and isinstance(position, list) and len(position) == len(validators)
                and all(check(value) for check, value in zip(validators, position))
                and cursor == _encode_cursor(scope, *position)):
            return position
    except (ValueError, TypeError, RecursionError):
        pass
    raise ValueError('分页游标无效或筛选条件已变化')


def _rows(conn, statement, args):
    result = conn.execute(statement, args)
    columns = tuple(column[0] for column in result.description)
    return [dict(zip(columns, row)) for row in result]


def _page(rows, limit, scope, *fields):
    has_more = len(rows) > limit
    items = rows[:limit]
    return {'items': items, 'has_more': has_more,
            'next_cursor': _encode_cursor(scope, *(items[-1][field] for field in fields)) if has_more else None}


def list_subscription_feed(conn, *, author_key=None, cursor=None, limit=30):
    if author_key is not None and not _author_key(author_key):
        raise ValueError('作者身份须为 uid:… 或 sec_uid:…')
    scope = ['feed', author_key]
    position = _page_position(cursor, limit, scope, _valid_timestamp, _text_id)
    filters, args = [], []
    if author_key is not None:
        filters.append('f.author_key=?')
        args.append(author_key)
    if position is not None:
        filters.append('(f.ingested_at,f.work_id)<(?,?)')
        args.extend(position)
    where = 'WHERE ' + ' AND '.join(filters) if filters else ''
    rows = _rows(conn, f"""SELECT f.work_id, f.author_key, f.ingested_at,
        coalesce(w.description,'') AS title, coalesce(w.author,'') AS author_name, coalesce(w.type,'') AS media_type,
        m.duration_ms, coalesce(m.image_count,0) AS image_count, m.cover_index, m.playback_index,
        EXISTS(SELECT 1 FROM favorites WHERE work_id=f.work_id) AS favorite
        FROM subscription_feed_items f CROSS JOIN works w ON w.id=f.work_id
        LEFT JOIN subscription_feed_media m ON m.work_id=f.work_id
        {where}
        ORDER BY f.ingested_at DESC,f.work_id DESC LIMIT ?""", (*args, limit + 1))
    page = _page(rows, limit, scope, 'ingested_at', 'work_id')
    for row in page['items']:
        row['favorite'] = bool(row['favorite'])
    return page


def list_favorite_authors(conn, *, starred=None, q=None, cursor=None, limit=50):
    if starred is not None and type(starred) is not bool:
        raise ValueError('星标筛选无效')
    if q is not None and (not isinstance(q, str) or len(q) > 100):
        raise ValueError('搜索词无效')
    q = (q or '').strip()
    scope = ['favorites', starred, q]
    position = _page_position(cursor, limit, scope, _text_id)
    filters, args = ['a.favorite=1'], []
    if starred is not None:
        filters.append('a.starred=?')
        args.append(int(starred))
    if q:
        pattern = '%' + q.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_') + '%'
        filters.append("(a.name LIKE ? ESCAPE '\\' OR a.url LIKE ? ESCAPE '\\')")
        args.extend((pattern, pattern))
    if position is not None:
        filters.append('a.id<?')
        args.extend(position)
    where = ' AND '.join(filters)
    rows = _rows(conn, f"""SELECT a.id, a.name, a.url, a.enabled, a.favorite, a.starred, a.interval_minutes,
        a.last_checked, a.next_check, a.last_error, w.last_ingested_at, w.last_work_id, w.updated_at,
        f.author_key
        FROM authors a LEFT JOIN subscription_author_refs r ON r.local_id=a.id
        LEFT JOIN subscription_watermarks w ON w.author_id=CASE WHEN r.id IS NOT NULL THEN -r.id
            WHEN a.id=CAST(CAST(a.id AS INTEGER) AS TEXT) AND CAST(a.id AS INTEGER)>=0 THEN CAST(a.id AS INTEGER) END
        LEFT JOIN subscription_feed_items f ON f.work_id=w.last_work_id
        WHERE {where} ORDER BY a.id DESC LIMIT ?""", (*args, limit + 1))
    page = _page(rows, limit, scope, 'id')
    for row in page['items']:
        for field in ('enabled', 'favorite', 'starred'):
            row[field] = bool(row[field])
        watermark = {field: row.pop(field) for field in ('last_ingested_at', 'last_work_id', 'updated_at')}
        row['watermark'] = watermark if watermark['last_work_id'] is not None else None
    return page
