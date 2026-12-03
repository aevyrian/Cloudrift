"""Tags attached to canonical work IDs; the existing favorites table owns favorite state."""
import time

MAX_TAGS = 100
MAX_TAG_LENGTH = 64


def ensure_schema(conn):
    conn.execute('''CREATE TABLE IF NOT EXISTS work_favorite_tags (
        work_id TEXT NOT NULL, tag TEXT NOT NULL, created_at INTEGER NOT NULL,
        PRIMARY KEY(work_id, tag))''')
    conn.execute('CREATE INDEX IF NOT EXISTS work_favorite_tags_tag ON work_favorite_tags(tag, work_id)')


def _tag(value):
    if not isinstance(value, str):
        raise ValueError('收藏标签无效')
    value = value.strip()
    if not 1 <= len(value) <= MAX_TAG_LENGTH or any(ord(c) < 32 or 127 <= ord(c) <= 159 for c in value):
        raise ValueError('收藏标签无效')
    return value


def add_work_tag(conn, work_id, tag):
    if not conn.in_transaction:
        conn.execute('BEGIN IMMEDIATE')
    tag = _tag(tag)
    if not conn.execute('SELECT 1 FROM works WHERE id=?', (work_id,)).fetchone():
        raise LookupError('作品不存在')
    if tag in (tags := list_work_tags(conn, work_id)):
        return False
    if len(tags) >= MAX_TAGS:
        raise ValueError('收藏标签数量超限')
    return bool(conn.execute('INSERT INTO work_favorite_tags VALUES (?, ?, ?)',
                             (work_id, tag, int(time.time()))).rowcount)


def remove_work_tag(conn, work_id, tag):
    return bool(conn.execute('DELETE FROM work_favorite_tags WHERE work_id=? AND tag=?',
                             (work_id, _tag(tag))).rowcount)


def replace_work_tags(conn, work_id, tags):
    tags = {_tag(value) for value in tags}
    if len(tags) > MAX_TAGS:
        raise ValueError('收藏标签数量超限')
    if not conn.in_transaction:
        conn.execute('BEGIN IMMEDIATE')
    if not conn.execute('SELECT 1 FROM works WHERE id=?', (work_id,)).fetchone():
        raise LookupError('作品不存在')
    old = set(list_work_tags(conn, work_id))
    conn.executemany('DELETE FROM work_favorite_tags WHERE work_id=? AND tag=?',
                     ((work_id, tag) for tag in old - tags))
    now = int(time.time())
    conn.executemany('INSERT INTO work_favorite_tags VALUES (?, ?, ?)',
                     ((work_id, tag, now) for tag in tags - old))
    return sorted(tags)


def list_work_tags(conn, work_id):
    return [row[0] for row in conn.execute('SELECT tag FROM work_favorite_tags WHERE work_id=? ORDER BY tag',
                                           (work_id,))]


def list_favorite_tags(conn):
    return [{'tag': tag, 'count': count} for tag, count in conn.execute('''
        SELECT t.tag, COUNT(*) FROM work_favorite_tags t
        JOIN favorites f ON f.work_id=t.work_id JOIN works w ON w.id=t.work_id
        GROUP BY t.tag ORDER BY t.tag''')]


def filter_favorite_works(conn, tag, *, limit=100, offset=0):
    if type(limit) is not int or type(offset) is not int or not 1 <= limit <= 100 or offset < 0:
        raise ValueError('收藏分页无效')
    return conn.execute('''SELECT w.*, 1 AS favorite FROM work_favorite_tags t
        JOIN favorites f ON f.work_id=t.work_id JOIN works w ON w.id=t.work_id
        WHERE t.tag=? ORDER BY f.created_at DESC, f.work_id DESC LIMIT ? OFFSET ?''',
                        (_tag(tag), limit, offset)).fetchall()
