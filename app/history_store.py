"""Additive history governance, independent of the optional screenshot directory."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import time

from . import history_thumbnails

RETENTION_SETTING = 'browse_history_retention_days'
MAX_RETENTION_DAYS = 36500


def ensure_schema(conn):
    conn.execute('''CREATE TABLE IF NOT EXISTS browse_history_tombstones (
        event_id TEXT PRIMARY KEY, deleted_at INTEGER NOT NULL)''')
    conn.execute('''CREATE TRIGGER IF NOT EXISTS browse_history_ignore_tombstoned
        BEFORE INSERT ON browse_history
        WHEN EXISTS (SELECT 1 FROM browse_history_tombstones WHERE event_id=NEW.event_id)
        BEGIN SELECT RAISE(IGNORE); END''')


def is_tombstoned(conn, event_id):
    return conn.execute('SELECT 1 FROM browse_history_tombstones WHERE event_id=?',
                        (event_id,)).fetchone() is not None


def get_retention_days(conn):
    row = conn.execute('SELECT value FROM settings WHERE key=?', (RETENTION_SETTING,)).fetchone()
    try:
        days = int(row[0]) if row else 0
    except (TypeError, ValueError):
        return 0
    return days if 0 <= days <= MAX_RETENTION_DAYS else 0


def set_retention_days(conn, days):
    if type(days) is not int or not 0 <= days <= MAX_RETENTION_DAYS:
        raise ValueError('浏览历史保留天数无效')
    conn.execute('''INSERT INTO settings VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value''',
                 (RETENTION_SETTING, str(days)))


def _utc_string(value):
    return value.astimezone(timezone.utc).isoformat(timespec='milliseconds').replace('+00:00', 'Z')


def _cutoff(value):
    if type(value) is int:
        try:
            return _utc_string(datetime.fromtimestamp(value, timezone.utc))
        except (OverflowError, OSError, ValueError):
            raise ValueError('浏览历史清理时间无效') from None
    if isinstance(value, str):
        try:
            parsed = datetime.strptime(value, '%Y-%m-%dT%H:%M:%S.%fZ').replace(tzinfo=timezone.utc)
            if _utc_string(parsed) == value:
                return value
        except ValueError:
            pass
    raise ValueError('浏览历史清理时间无效')


def _reap(conn, thumbnails):
    if thumbnails is None:
        # Store.root must be passed explicitly when the database lives outside the data directory.
        main = next((row[2] for row in conn.execute('PRAGMA database_list') if row[1] == 'main'), '')
        if main and conn.execute('SELECT 1 FROM browse_history_thumbnail_gc LIMIT 1').fetchone():
            thumbnails = history_thumbnails.HistoryThumbnailStore(Path(main).parent)
    if thumbnails is not None:
        thumbnails.reap(conn)


def delete_history_event(conn, event_id, *, thumbnails=None):
    if not conn.in_transaction:
        conn.execute('BEGIN IMMEDIATE')
    conn.execute('INSERT OR IGNORE INTO browse_history_tombstones VALUES (?, ?)',
                 (event_id, int(time.time())))
    history_thumbnails.queue_discard(conn, 'SELECT ?', (event_id,))
    deleted = conn.execute('DELETE FROM browse_history WHERE event_id=?', (event_id,)).rowcount
    _reap(conn, thumbnails)
    return bool(deleted)


def purge_history(conn, *, before_ts=None, clear_all=False, thumbnails=None):
    if (before_ts is None) == (not clear_all):
        raise ValueError('请选择按时间清理或清空全部历史')
    condition, args = ('', ()) if clear_all else ('WHERE viewed_at < ?', (_cutoff(before_ts),))
    if not conn.in_transaction:
        conn.execute('BEGIN IMMEDIATE')
    conn.execute('''INSERT OR IGNORE INTO browse_history_tombstones
        SELECT event_id, ? FROM browse_history ''' + condition, (int(time.time()), *args))
    history_thumbnails.queue_discard(conn, 'SELECT event_id FROM browse_history ' + condition, args)
    deleted = conn.execute('DELETE FROM browse_history ' + condition, args).rowcount
    _reap(conn, thumbnails)
    return deleted


def purge_expired_history(conn, *, now=None, thumbnails=None):
    if not conn.in_transaction:
        conn.execute('BEGIN IMMEDIATE')
    days = get_retention_days(conn)
    if not days:
        return 0
    now = now or datetime.now(timezone.utc)
    return purge_history(conn, before_ts=_utc_string(now - timedelta(days=days)), thumbnails=thumbnails)
