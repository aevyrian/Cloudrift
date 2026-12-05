from . import favorite_store, history_store, history_thumbnails, subscription_store
from .redaction import SecretRegistry, redact_text
from .secret_settings import (
    PROTECTED_SETTING_KEYS, SECRET_ENCRYPTION_SENTINEL, SettingsCipher, migrate_settings_table,
    scrub_settings_pages,
)
from .security_store import SecurityStore
from .maintenance import WalMaintainer
import hashlib
import math
import json
import logging
import os
import stat
import re
import secrets
import sqlite3
import time
from calendar import monthrange
from contextlib import contextmanager
from datetime import datetime, timezone, timedelta
from itertools import chain
from pathlib import Path
from typing import NamedTuple
from urllib.parse import urlsplit

from .legacy import FILENAME, is_collection_path
from .library_authors import extract_author_evidence, parse_author_key

BEIJING = timezone(timedelta(hours=8))
FREQUENCIES = {"once": 129600, "daily": 1440, "three_days": 4320, "weekly": 10080,
               "monthly": 43200, "quarterly": 129600, "yearly": 525600}


TASK_BUCKETS = {
    'active': "status IN ('parsing','downloading')",
    'queued': "status='queued' AND NOT :paused AND retry_at<=:now",
    'scheduled': "status='queued' AND NOT :paused AND retry_at>:now",
    'confirmation': "status='awaiting_confirmation'",
    'paused': "status IN ('paused','rate_limited') OR (status='queued' AND :paused)",
    'history': "status NOT IN ('parsing','downloading','queued','awaiting_confirmation','paused','rate_limited')",
}
TASK_FIELDS = ('t.id,t.kind,t.link,t.status,t.message,t.completed,t.total,t.created_at,t.updated_at,'
               't.accept_quality,t.large_approved,t.deferred_size,t.retry_at,t.author_id,t.pause_origin,t.row_version,t.interruption_count')
ACTIVE_TASKS = {'parsing', 'downloading'}
RECOVERY_COOLDOWN_SECONDS = 30
OPEN_TASK_STATES = "('queued','parsing','downloading','paused','awaiting_confirmation','rate_limited')"
def _author_link_key(column):
    # Stored profile links can differ by share host, trailing slash and tracking query.
    path = f"rtrim(substr({column},1,instr({column}||'?','?')-1),'/')"
    marker = f"instr({path},'/user/')"
    return f"CASE WHEN {marker}>0 THEN 'sec_uid:'||substr({path},{marker}+6) ELSE {path} END"


AUTHOR_URL_KEY = _author_link_key('url')
TASK_LINK_KEY = _author_link_key('link')
TASK_IS_OPEN = f'(status IN {OPEN_TASK_STATES})'
WORK_UPSERT = (" ON CONFLICT(id) DO UPDATE SET files=excluded.files,metadata=excluded.metadata,"
               "description=excluded.description,author=excluded.author,author_id=excluded.author_id,type=excluded.type")


class TaskVersionMismatch(ValueError):
    def __init__(self):
        super().__init__('任务结果已变化，请刷新后再删除')


def author_target_id(url):
    match = re.fullmatch(r'/(?:share/)?user/([A-Za-z0-9_-]{1,128})/?', urlsplit(url).path)
    return match[1] if match else ''


_AUTHOR_MERGE_EVIDENCE = '_cloudrift_author_merge_evidence'


def _task_preview(raw):
    preview = json.loads(raw)
    if isinstance(preview, list) and preview and isinstance(preview[0], dict):
        evidence = preview[0].pop(_AUTHOR_MERGE_EVIDENCE, None)
        if isinstance(evidence, dict):
            return preview, evidence
    return preview, None


def author_batch(items, target='', *, strict=False):
    if strict and not target:
        return {}
    return {str(item['id']): item for item in items
            if re.fullmatch(r'[0-9]{19}', str(item.get('id', '')))
            and (item.get('sec_uid') == target if strict else
                 not target or target.lower() == 'self' or item.get('sec_uid') in (None, '', target))}


def gallery_page_count(item):
    urls = item.get('downloads')
    return len(urls) if item.get('type') in {'图集', '实况'} and isinstance(urls, list) else 0


def refresh_author_work(original, fresh):
    if fresh is None or gallery_page_count(fresh) < gallery_page_count(original):
        return original
    return fresh


class QueueState(NamedTuple):
    now: float
    paused: bool
    resume_at: float

    @property
    def cooldown(self):
        return self.resume_at if self.resume_at > self.now else 0

    @property
    def open(self):
        return not (self.paused or self.cooldown)


class AmbiguousAliasError(RuntimeError):
    pass


class UnverifiableAliasError(RuntimeError):
    pass


def period_end(start, minutes):
    current = datetime.fromtimestamp(start, BEIJING)
    months = {43200: 1, 129600: 3, 525600: 12}.get(minutes)
    if months:
        year, month = divmod(current.year * 12 + current.month - 1 + months, 12)
        return current.replace(year=year, month=month + 1, day=min(current.day, monthrange(year, month + 1)[1])).timestamp()
    return start + minutes * 60


def random_daytime(start, end):
    day = datetime.fromtimestamp(start, BEIJING).replace(hour=0, minute=0, second=0, microsecond=0)
    windows = []
    while day.timestamp() < end:
        lower, upper = max(start, day.replace(hour=8).timestamp()), min(end, day.replace(hour=18).timestamp())
        if upper > lower:
            windows.append((int(lower) + 1, int(upper)))
        day += timedelta(days=1)
    if not windows:
        following = datetime.fromtimestamp(start, BEIJING).replace(hour=8, minute=0, second=0, microsecond=0)
        if following.timestamp() <= start:
            following += timedelta(days=1)
        return following.timestamp() + secrets.randbelow(600)
    lower, upper = windows[secrets.randbelow(len(windows))]
    return lower + secrets.randbelow(max(1, upper - lower))


def next_day_retry(now):
    start = datetime.fromtimestamp(now, BEIJING).replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
    return int(random_daytime(start.timestamp(), (start + timedelta(days=1)).timestamp()))


def _legacy_created(file):
    match = FILENAME.fullmatch(Path(file).stem) if file else None
    if match:
        try:
            return datetime.strptime(match[1], '%Y-%m-%d %H.%M.%S').isoformat()
        except ValueError:
            pass
    return None


def stamp():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def random_work_permutation(seed, ceiling):
    start, step = seed % ceiling, (seed * 2 + 1) % ceiling or 1
    while math.gcd(step, ceiling) != 1:
        step = (step + 1) % ceiling or 1
    return start, step


def private_path(path, *, directory=False, create=False):
    """Restrict only known sensitive paths and never chmod a link target."""
    path = Path(path).absolute()
    if path.resolve() != path:
        raise RuntimeError(f'敏感数据路径异常，禁止符号链接：{path.name}')
    if create and directory:
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        flags = os.O_RDONLY | getattr(os, 'O_BINARY', 0) | getattr(os, 'O_NOFOLLOW', 0)
        if hasattr(os, 'fchmod') and hasattr(os, 'O_NOFOLLOW'):
            flags |= os.O_DIRECTORY if directory else os.O_NONBLOCK
            if create and not directory:
                flags |= os.O_CREAT
            fd = os.open(path, flags, 0o600)
            try:
                info = os.fstat(fd)
                if not (stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode) and info.st_nlink == 1):
                    raise RuntimeError(f'敏感数据路径异常：{path.name}')
                if stat.S_IMODE(info.st_mode) != (0o700 if directory else 0o600):
                    os.fchmod(fd, 0o700 if directory else 0o600)
            finally:
                os.close(fd)
        else:
            if create and not directory and not path.exists():
                with path.open('xb'):
                    pass
            info = path.lstat()
            if (stat.S_ISLNK(info.st_mode) or getattr(info, 'st_file_attributes', 0) & 0x400
                    or not (stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode) and info.st_nlink == 1)):
                raise RuntimeError(f'敏感数据路径异常：{path.name}')
            path.chmod(0o700 if directory else 0o600)
    except FileNotFoundError:
        if create:
            raise
    return path


class Store:
    def __init__(self, root=None, *, db_path=None, data_dir=None, cipher: SettingsCipher | None = None,
                 security_store: SecurityStore | None = None, preset_token=None, preset_token_loader=None,
                 secret_registry=None):
        if db_path is None and root is not None and Path(root).suffix in {'.sqlite3', '.sqlite', '.db'} and not Path(root).is_dir():
            db_path, root = root, None
        self.root = private_path(data_dir or root or Path(db_path).parent, directory=True, create=True)
        self.cipher = cipher
        self.secret_registry = secret_registry or SecretRegistry()
        for name in ('core', 'core/Cache', 'playback-cache', 'comment-assets', 'comment-exports'):
            private_path(self.root / name, directory=True)
        self.path = private_path(Path(db_path) if db_path is not None else self.root / 'library.sqlite3', create=True)
        self.wal = WalMaintainer(self.path)
        for name in ('access.key', 'core/settings.json', 'core/DouK-Downloader.db',
                     'core/TikTokDownloader.db', 'search_index.sqlite3', 'library.sqlite3'):
            for suffix in ('', '-wal', '-shm', '-journal') if name.endswith(('.sqlite3', '.db')) else ('',):
                if name != 'library.sqlite3' or suffix:
                    private_path(self.root / (name + suffix))
        with self.connect() as db:
            self._enable_wal(db)
            db.executescript("""
                CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS readiness_probe (
                    id INTEGER PRIMARY KEY CHECK(id=1), tick INTEGER NOT NULL CHECK(tick IN (0,1)));
                CREATE TABLE IF NOT EXISTS tasks (
                    id TEXT PRIMARY KEY, kind TEXT NOT NULL, link TEXT NOT NULL,
                    status TEXT NOT NULL, message TEXT NOT NULL DEFAULT '',
                    completed INTEGER NOT NULL DEFAULT 0, total INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                    accept_quality INTEGER NOT NULL DEFAULT 0, large_approved INTEGER NOT NULL DEFAULT 0,
                    deferred_size INTEGER NOT NULL DEFAULT 0, retry_at INTEGER NOT NULL DEFAULT 0,
                    preview TEXT NOT NULL DEFAULT '[]', author_id TEXT);
                CREATE INDEX IF NOT EXISTS task_state ON tasks(status,created_at);
                CREATE TABLE IF NOT EXISTS works (
                    id TEXT PRIMARY KEY, description TEXT, author TEXT, author_id TEXT,
                    type TEXT, created_at TEXT, files TEXT NOT NULL, metadata TEXT NOT NULL);
                CREATE INDEX IF NOT EXISTS work_author ON works(author_id);
                CREATE INDEX IF NOT EXISTS work_author_name ON works(author);
                CREATE INDEX IF NOT EXISTS work_identity ON works(author_id,created_at,type);
                CREATE TABLE IF NOT EXISTS legacy_scan_stage (
                    scan_id TEXT NOT NULL, id TEXT NOT NULL, description TEXT, author TEXT, author_id TEXT,
                    type TEXT, created_at TEXT, files TEXT NOT NULL, metadata TEXT NOT NULL,
                    PRIMARY KEY(scan_id,id));
                CREATE TABLE IF NOT EXISTS work_aliases (id TEXT PRIMARY KEY, work_id TEXT NOT NULL);
                CREATE INDEX IF NOT EXISTS work_alias_target ON work_aliases(work_id);
                CREATE TABLE IF NOT EXISTS favorites (work_id TEXT PRIMARY KEY, created_at TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS browse_history (
                    event_id TEXT PRIMARY KEY, work_id TEXT NOT NULL, url TEXT NOT NULL,
                    title TEXT NOT NULL, author_name TEXT NOT NULL, author_url TEXT NOT NULL,
                    viewed_at TEXT NOT NULL, metadata_revision INTEGER NOT NULL DEFAULT 0);
                CREATE INDEX IF NOT EXISTS browse_history_time ON browse_history(viewed_at DESC,event_id DESC);
                CREATE TABLE IF NOT EXISTS comment_jobs (
                    work_id TEXT PRIMARY KEY, operation TEXT NOT NULL, integrity TEXT NOT NULL,
                    reason TEXT NOT NULL, token TEXT NOT NULL, checkpoint TEXT NOT NULL,
                    requests INTEGER NOT NULL DEFAULT 0, new_comments INTEGER NOT NULL DEFAULT 0,
                    active_seconds REAL NOT NULL DEFAULT 0, asset_bytes INTEGER NOT NULL DEFAULT 0,
                    platform_total INTEGER, saved_at TEXT, updated_at TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS comments (
                    work_id TEXT NOT NULL, id TEXT NOT NULL, root_id TEXT NOT NULL,
                    reply_to_id TEXT NOT NULL, reply_to_user TEXT NOT NULL, nickname TEXT NOT NULL,
                    text TEXT NOT NULL, created_at INTEGER NOT NULL, likes INTEGER NOT NULL,
                    platform_reply_count INTEGER NOT NULL, first_saved_at TEXT NOT NULL, last_saved_at TEXT NOT NULL,
                    PRIMARY KEY(work_id,id));
                CREATE INDEX IF NOT EXISTS comment_order ON comments(work_id,root_id);
                CREATE TABLE IF NOT EXISTS comment_assets (
                    id TEXT PRIMARY KEY, work_id TEXT NOT NULL, comment_id TEXT NOT NULL,
                    kind TEXT NOT NULL, source_url TEXT NOT NULL, relative_path TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL, error TEXT NOT NULL DEFAULT '', sha256 TEXT NOT NULL DEFAULT '',
                    bytes INTEGER NOT NULL DEFAULT 0, refresh_pending INTEGER NOT NULL DEFAULT 0);
                CREATE INDEX IF NOT EXISTS comment_assets_work ON comment_assets(work_id,comment_id,status);
                CREATE TABLE IF NOT EXISTS authors (
                    id TEXT PRIMARY KEY, name TEXT NOT NULL, url TEXT NOT NULL UNIQUE,
                    enabled INTEGER NOT NULL DEFAULT 0, interval_minutes INTEGER NOT NULL DEFAULT 60,
                    last_checked REAL, next_check REAL NOT NULL DEFAULT 0, last_error TEXT NOT NULL DEFAULT '');
                CREATE TABLE IF NOT EXISTS verified_author_profiles (sec_uid TEXT PRIMARY KEY) WITHOUT ROWID;
                CREATE TABLE IF NOT EXISTS author_count_cache (
                    sec_uid TEXT PRIMARY KEY, count INTEGER NOT NULL, nickname TEXT NOT NULL, fetched_at REAL NOT NULL
                ) WITHOUT ROWID;
                CREATE INDEX IF NOT EXISTS author_count_cache_age ON author_count_cache(fetched_at);
            """)
            db.execute('BEGIN IMMEDIATE')
            db.execute('INSERT OR IGNORE INTO readiness_probe VALUES (1,0)')
            db.execute('CREATE INDEX IF NOT EXISTS favorites_order ON favorites(created_at DESC,work_id DESC)')
            db.execute("""INSERT OR IGNORE INTO settings VALUES
                ('library_cursor_generation', '"' || lower(hex(randomblob(16))) || '"')""")
            task_columns = {row[1] for row in db.execute('PRAGMA table_info(tasks)')}
            for column in ('large_approved', 'deferred_size', 'retry_at', 'row_version', 'interruption_count',
                           'subscription_origin', 'author_merge_pending'):
                if column not in task_columns:
                    db.execute(f'ALTER TABLE tasks ADD COLUMN {column} INTEGER NOT NULL DEFAULT 0')
            if 'pause_origin' not in task_columns:
                db.execute("ALTER TABLE tasks ADD COLUMN pause_origin TEXT NOT NULL DEFAULT ''")
            db.execute("""UPDATE tasks SET deferred_size=total,
                pause_origin=CASE WHEN (SELECT value FROM settings WHERE key='queue_paused')='true' THEN 'global' ELSE '' END,
                status=CASE WHEN (SELECT value FROM settings WHERE key='queue_paused')='true' THEN 'paused' ELSE 'queued' END,
                message='大任务已排到普通任务之后'
                WHERE kind='author' AND status='awaiting_confirmation' AND total>1000
                  AND large_approved=0 AND message LIKE '将下载%请确认是否继续。'""")
            columns = {row[1] for row in db.execute('PRAGMA table_info(authors)')}
            for name, kind in (("starred", "INTEGER NOT NULL DEFAULT 0"), ("favorite", "INTEGER NOT NULL DEFAULT 0"), ("schedule_until", "REAL NOT NULL DEFAULT 0"), ("last_result", "TEXT NOT NULL DEFAULT ''")):
                if name not in columns:
                    db.execute(f'ALTER TABLE authors ADD COLUMN {name} {kind}')
            subscription_store.ensure_schema(db)
            history_store.ensure_schema(db)
            history_thumbnails.ensure_schema(db)
            favorite_store.ensure_schema(db)
            if 'metadata_revision' not in {row[1] for row in db.execute('PRAGMA table_info(browse_history)')}:
                db.execute('ALTER TABLE browse_history ADD COLUMN metadata_revision INTEGER NOT NULL DEFAULT 0')
            if 'refresh_pending' not in {row[1] for row in db.execute('PRAGMA table_info(comment_assets)')}:
                db.execute('ALTER TABLE comment_assets ADD COLUMN refresh_pending INTEGER NOT NULL DEFAULT 0')
                db.execute("UPDATE comment_assets SET status='saved',refresh_pending=1 WHERE status='pending' AND relative_path!='' AND sha256!=''")
            if 'channel' not in {row[1] for row in db.execute('PRAGMA table_info(comment_jobs)')}:
                db.execute("ALTER TABLE comment_jobs ADD COLUMN channel TEXT NOT NULL DEFAULT 'core'")
            columns = {row[1] for row in db.execute('PRAGMA table_info(comment_jobs)')}
            for name in ('account_role', 'account_fingerprint', 'client_id'):
                if name not in columns:
                    db.execute(f"ALTER TABLE comment_jobs ADD COLUMN {name} TEXT NOT NULL DEFAULT ''")
        self._install_polling_schema()
        self.security_store = security_store or SecurityStore(self.path, self.root)
        bootstrap_options = {'preset_token_loader': preset_token_loader} if preset_token_loader else {}
        self.bootstrap_state = self.security_store.bootstrap(preset_token=preset_token, **bootstrap_options)
        with self.connect() as db:
            migrate_settings_table(db, self.cipher)
        self.remember_secrets(self.settings(*PROTECTED_SETTING_KEYS))

        from .comment_accounts import CommentAccounts
        self.comment_accounts = CommentAccounts(self)
        if self.cipher is not None:
            with self.connect() as db:
                scrub_settings_pages(db)

    @staticmethod
    def _enable_wal(db):
        # SQLite can return BUSY immediately while another process switches journal modes.
        deadline = time.monotonic() + 15
        while True:
            try:
                db.execute('PRAGMA journal_mode=WAL').fetchone()
                return
            except sqlite3.OperationalError as exc:
                if exc.sqlite_errorcode not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED) or time.monotonic() >= deadline:
                    raise
                time.sleep(0.02)

    def _install_polling_schema(self):
        # SQLite triggers also cover writes made by a rolled-back 1.4.13 process.
        def summary(row):
            items = f"json_each(CASE WHEN json_valid({row}.preview) THEN {row}.preview ELSE '[]' END)"
            return f"""(SELECT json_group_array(json(CASE WHEN type='object' THEN value ELSE '{{}}' END))
                        FROM (SELECT value,type FROM {items} LIMIT 5)),
                       (SELECT json_group_array(CASE WHEN type='object' THEN COALESCE(json_extract(value,'$.nickname'),'') ELSE '' END)
                        FROM {items})"""

        with self.connect() as db:
            db.executescript(f"""
                BEGIN IMMEDIATE;
                CREATE TABLE IF NOT EXISTS task_poll_version (
                    id INTEGER PRIMARY KEY CHECK (id=1), epoch TEXT NOT NULL, revision INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS task_preview_summary (
                    id TEXT PRIMARY KEY, preview TEXT NOT NULL, nicknames TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS comment_counts (
                    work_id TEXT PRIMARY KEY, total INTEGER NOT NULL, replies INTEGER NOT NULL);
                CREATE INDEX IF NOT EXISTS task_queued_due ON tasks(retry_at) WHERE status='queued';
                CREATE INDEX IF NOT EXISTS task_live_link ON tasks(link,kind)
                    WHERE status IN ('queued','parsing','downloading','paused','awaiting_confirmation','rate_limited');
                CREATE INDEX IF NOT EXISTS task_author_link ON tasks(link) WHERE kind='author';
                CREATE INDEX IF NOT EXISTS task_author_id ON tasks(author_id) WHERE kind='author';
                CREATE INDEX IF NOT EXISTS sender_author_url_key ON authors(({AUTHOR_URL_KEY}));
                CREATE INDEX IF NOT EXISTS sender_task_link_state ON tasks(({TASK_LINK_KEY}),{TASK_IS_OPEN},created_at)
                    WHERE kind='author';
                CREATE INDEX IF NOT EXISTS sender_task_author_state ON tasks(author_id,{TASK_IS_OPEN},created_at)
                    WHERE kind='author' AND author_id IS NOT NULL;
                CREATE INDEX IF NOT EXISTS comment_job_active ON comment_jobs(operation)
                    WHERE operation IN ('queued','running');
                CREATE INDEX IF NOT EXISTS comment_pending_asset ON comment_assets(work_id)
                    WHERE status='pending' OR refresh_pending=1;
                INSERT INTO task_preview_summary
                    SELECT t.id,{summary('t')} FROM tasks t WHERE NOT EXISTS (SELECT 1 FROM task_poll_version)
                    ON CONFLICT(id) DO NOTHING;
                INSERT INTO comment_counts
                    SELECT work_id,COUNT(*),SUM(root_id!='') FROM comments WHERE NOT EXISTS (SELECT 1 FROM task_poll_version)
                    GROUP BY work_id ON CONFLICT(work_id) DO NOTHING;
                INSERT OR IGNORE INTO task_poll_version VALUES (1,lower(hex(randomblob(8))),0);
                CREATE TRIGGER IF NOT EXISTS task_summary_insert AFTER INSERT ON tasks BEGIN
                    INSERT OR REPLACE INTO task_preview_summary VALUES (NEW.id,{summary('NEW')});
                    UPDATE task_poll_version SET revision=revision+1 WHERE id=1;
                END;
                CREATE TRIGGER IF NOT EXISTS task_summary_preview AFTER UPDATE OF preview ON tasks
                    WHEN OLD.preview IS NOT NEW.preview BEGIN
                    INSERT OR REPLACE INTO task_preview_summary VALUES (NEW.id,{summary('NEW')});
                END;
                CREATE TRIGGER IF NOT EXISTS task_summary_update AFTER UPDATE ON tasks BEGIN
                    UPDATE task_poll_version SET revision=revision+1 WHERE id=1;
                END;
                -- Also version old writers that do not set row_version, even for same-status writes.
                DROP TRIGGER IF EXISTS task_row_version_update;
                CREATE TRIGGER task_row_version_update AFTER UPDATE ON tasks
                    WHEN NEW.row_version=OLD.row_version BEGIN
                    UPDATE tasks SET row_version=row_version+1 WHERE id=NEW.id;
                END;
                CREATE TRIGGER IF NOT EXISTS task_pause_origin_cleanup AFTER UPDATE OF status ON tasks
                    WHEN NEW.status!='paused' AND NEW.pause_origin!='' BEGIN
                    UPDATE tasks SET pause_origin='' WHERE id=NEW.id;
                END;
                -- Rows predating the rollback guard cannot prove that a configuration pause is still temporary.
                UPDATE tasks SET pause_origin=CASE WHEN message='已暂停，已保存内容保留' THEN 'manual' ELSE '' END,
                    message=CASE WHEN message='正在更新抖音登录信息，更新后继续'
                                 THEN '上次配置暂停来源无法确认，请核对后单项继续' ELSE message END
                    WHERE status='paused' AND pause_origin='configuration'
                      AND NOT EXISTS (SELECT 1 FROM sqlite_schema WHERE name='task_pause_rollback_write');
                DROP TRIGGER IF EXISTS task_pause_legacy_intent;
                CREATE TRIGGER IF NOT EXISTS task_pause_rollback_write AFTER UPDATE OF status ON tasks
                    WHEN NEW.status='paused' AND NEW.pause_origin=OLD.pause_origin
                         AND NEW.pause_origin IN ('','global','configuration') BEGIN
                    UPDATE tasks SET pause_origin=CASE WHEN NEW.message='已暂停，已保存内容保留' THEN 'manual' ELSE '' END
                        WHERE id=NEW.id AND pause_origin!=CASE WHEN NEW.message='已暂停，已保存内容保留' THEN 'manual' ELSE '' END;
                END;
                CREATE TRIGGER IF NOT EXISTS task_summary_delete AFTER DELETE ON tasks BEGIN
                    DELETE FROM task_preview_summary WHERE id=OLD.id;
                    UPDATE task_poll_version SET revision=revision+1 WHERE id=1;
                END;
                CREATE TRIGGER IF NOT EXISTS comment_counts_insert AFTER INSERT ON comments BEGIN
                    INSERT INTO comment_counts VALUES (NEW.work_id,1,(NEW.root_id!=''))
                    ON CONFLICT(work_id) DO UPDATE SET total=total+1,replies=replies+excluded.replies;
                END;
                CREATE TRIGGER IF NOT EXISTS comment_counts_delete AFTER DELETE ON comments BEGIN
                    UPDATE comment_counts SET total=total-1,replies=replies-(OLD.root_id!='') WHERE work_id=OLD.work_id;
                END;
                CREATE TRIGGER IF NOT EXISTS comment_counts_move AFTER UPDATE OF root_id ON comments
                    WHEN OLD.root_id!=NEW.root_id BEGIN
                    UPDATE comment_counts SET replies=replies+(NEW.root_id!='')-(OLD.root_id!='') WHERE work_id=NEW.work_id;
                END;
                COMMIT;
            """)

    def _decode_setting(self, key, value):
        if self.cipher and key in PROTECTED_SETTING_KEYS:
            if not self.cipher.is_encrypted_envelope(value):
                from .secret_settings import SecretDecryptionError
                raise SecretDecryptionError("Plaintext protected setting found after encryption was enabled")
            value = self.cipher.decrypt_value(key, value)
        return json.loads(value)

    def remember_secrets(self, values):
        cookies = [values[k] for k in ('cookie', 'cookie_tiktok') if isinstance(values.get(k), str)]
        proxies = [values[k] for k in ('proxy', 'proxy_tiktok') if isinstance(values.get(k), str)]
        secrets = [values[k] for k in PROTECTED_SETTING_KEYS if isinstance(values.get(k), str)]
        self.secret_registry.update(secrets, cookies=cookies, proxies=proxies)

    def _settings(self, db, *keys):
        sql = f"SELECT key,value FROM settings WHERE key IN ({','.join('?' for _ in keys)})"
        return {row['key']: self._decode_setting(row['key'], row['value']) for row in db.execute(sql, keys)}

    def settings(self, *keys, read_only=False, timeout=15):
        connection = self.connect(read_only=True, timeout=timeout) if read_only else self.connect()
        with connection as db:
            return self._settings(db, *keys)

    def _queue_state(self, db, now=None):
        values = self._settings(db, 'queue_paused', 'queue_resume_at')
        return QueueState(time.time() if now is None else now, bool(values.get('queue_paused')),
                          values.get('queue_resume_at', 0))

    @staticmethod
    def _media_due(db, queue, author_only=False, queued_only=False, ordered=False):
        kind = "kind='author' AND " if author_only else ""
        if not queued_only and db.execute(f"SELECT 1 FROM tasks WHERE {kind}status IN ('parsing','downloading') LIMIT 1").fetchone():
            return True
        if not queue.open:
            return None
        order = " ORDER BY (deferred_size>0),deferred_size,created_at,rowid" if ordered else ""
        return db.execute(f"SELECT id FROM tasks INDEXED BY task_queued_due WHERE {kind}status='queued' AND retry_at<=?{order} LIMIT 1",
                          (queue.now,)).fetchone()

    def _comment_download_blocked(self, db, queue):
        return not queue.open or bool(self._media_due(db, queue))

    @contextmanager
    def connect(self, *, read_only=False, timeout=15):
        path = self.path.absolute().as_uri() + '?mode=ro' if read_only else self.path
        db = sqlite3.connect(path, timeout=timeout, uri=read_only)
        db.row_factory = sqlite3.Row
        try:
            if not read_only:
                self.wal.configure_connection(db)
            with db:
                yield db
        finally:
            db.close()

    def probe_read_write(self):
        uri = self.path.as_uri() + '?mode=rw'
        db = sqlite3.connect(uri, uri=True, timeout=.15)
        try:
            self.wal.configure_connection(db)
            with db:
                db.execute('BEGIN IMMEDIATE')
                row = db.execute('SELECT tick FROM readiness_probe WHERE id=1').fetchone()
                return bool(row and db.execute('UPDATE readiness_probe SET tick=? WHERE id=1',
                                               (1 - row[0],)).rowcount == 1)
        finally:
            db.close()

    def active_transfer_paths(self, download_root=None):
        """Protected work directories, relative to the download root unless it is supplied."""
        root = Path(download_root) if download_root is not None else Path()
        library = root / '作品'
        with self.connect(read_only=True) as db:
            rows = db.execute("""SELECT preview,status,retry_at,completed,interruption_count
                FROM tasks WHERE status IN ('parsing','downloading')
                OR status IN ('paused','rate_limited')
                OR (status='queued' AND (retry_at>0 OR interruption_count>0 OR preview!='[]'))""").fetchall()
        protected = set()
        for row in rows:
            ids = {str(item.get('id', '')) for item in json.loads(row['preview']) if isinstance(item, dict)}
            ids = {work_id for work_id in ids if re.fullmatch(r'[0-9]{19}', work_id)}
            if not ids and (row['status'] in ACTIVE_TASKS or row['retry_at']
                            or row['completed'] or row['interruption_count']):
                # Before parsing publishes its IDs, a retry may still own older scratch files.
                protected.add(library / '.cloudrift-transfer')
                protected.add(root / '.cloudrift-transfer')
            protected.update(library / work_id for work_id in ids)
        return protected

    def is_idle_for_wal_truncate(self):
        with self.connect(read_only=True) as db:
            db.execute('BEGIN')
            return not (self._media_due(db, self._queue_state(db)) or db.execute(
                "SELECT 1 FROM comment_jobs WHERE operation IN ('running','browser') LIMIT 1").fetchone())

    def setting(self, key, default=None):
        return self.settings(key).get(key, default)

    def set_setting(self, key, value):
        self.set_settings({key: value})

    def import_legacy_core_secrets(self, values):
        values = {key: value for key, value in values.items() if key in PROTECTED_SETTING_KEYS and key != 'cookie'}
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            db.executemany('INSERT INTO settings VALUES (?,?) ON CONFLICT(key) DO NOTHING',
                           ((key, self._encode_setting(key, value)) for key, value in values.items()))
            saved = self._settings(db, *values)
        self.remember_secrets(saved)
        return saved

    def _encode_setting(self, key, value):
        serialized = json.dumps(value, ensure_ascii=False)
        if self.cipher and key in PROTECTED_SETTING_KEYS:
            return self.cipher.encrypt_value(key, serialized)
        return serialized

    @staticmethod
    def _auth_matches(db, epoch, token_id=None):
        row = db.execute('SELECT epoch FROM admin_credentials WHERE id=1').fetchone()
        return bool(row and row[0] == epoch and (token_id is None or db.execute(
            "SELECT 1 FROM scoped_tokens WHERE id=? AND scope='sender' AND revoked_at IS NULL",
            (token_id,)).fetchone()))

    def principal_active(self, principal, *, db=None):
        if db is None:
            with self.connect(read_only=True) as connection:
                return self.principal_active(principal, db=connection)
        return self._auth_matches(db, principal.admin_epoch, principal.token_id)

    def set_settings(self, values, *, expected=None, expected_admin_epoch=None, expected_sender_token_id=None):
        if set(values) & {'access_token', 'admin_key_set', SECRET_ENCRYPTION_SENTINEL}:
            raise ValueError('不能直接修改安全状态')
        self.remember_secrets(values)
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            if expected_admin_epoch is not None and not self._auth_matches(
                    db, expected_admin_epoch, expected_sender_token_id):
                return False
            if expected:
                current = self._settings(db, *expected)
                if any(current.get(key, '') != value for key, value in expected.items()):
                    return False
            encoded = [(key, self._encode_setting(key, value)) for key, value in values.items()]
            db.executemany("INSERT INTO settings VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", encoded)
            if 'cookie' in values:
                self.comment_accounts.reconcile_primary(db, values['cookie'])
        return True

    @staticmethod
    def task_dict(row, *, include_author_merge=False):
        if not row:
            return None
        result = dict(row)
        result.pop('subscription_origin', None)
        merge_pending = result.pop('author_merge_pending', 0)
        if "preview" in result:
            result["preview"], evidence = _task_preview(result["preview"])
            if include_author_merge:
                result.update(author_merge_pending=bool(merge_pending), author_merge_evidence=evidence)
        if "preview_nicknames" in result:
            result["preview_nicknames"] = json.loads(result["preview_nicknames"])
        result["accept_quality"] = bool(result["accept_quality"])
        result["large_approved"] = bool(result["large_approved"])
        return result

    @staticmethod
    def _insert_task(db, link, kind, queue, accept_quality=False, author_id=None, preview=None, *,
                     subscription_origin=False):
        now = stamp()
        return db.execute("""INSERT INTO tasks
            (id,kind,link,status,message,created_at,updated_at,accept_quality,preview,author_id,pause_origin,subscription_origin)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?) RETURNING *""",
            (secrets.token_hex(8), kind, link, 'paused' if queue.paused else 'queued',
             '已暂停，已保存内容保留' if queue.paused else '', now, now, int(accept_quality),
             json.dumps(preview or [], ensure_ascii=False), author_id, 'global' if queue.paused else '',
             int(subscription_origin))).fetchone()

    def create_task(self, link, kind, accept_quality=False, author_id=None, preview=None):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            queue = self._queue_state(db)
            row = db.execute(f"""SELECT * FROM tasks WHERE link=? AND kind=? AND status IN {OPEN_TASK_STATES}
                ORDER BY created_at LIMIT 1""", (link, kind)).fetchone()
            if row:
                if kind == 'author' and preview:
                    row = db.execute("""UPDATE tasks SET preview=?,updated_at=? WHERE id=? AND preview='[]' RETURNING *""",
                                     (json.dumps(preview, ensure_ascii=False), stamp(), row['id'])).fetchone() or row
            else:
                row = self._insert_task(db, link, kind, queue, accept_quality, author_id, preview)
            return self._describe_task(row, queue)

    @staticmethod
    def _task_actions(task):
        status = task['status']
        actions = []
        if status in {'queued', 'parsing', 'downloading', 'paused'}:
            actions.append('pause')
        if status in {'paused', 'rate_limited'} and task.get('pause_source') != 'configuration':
            actions.append('resume')
        if status == 'awaiting_confirmation':
            actions.append('confirm')
        if status in {'failed', 'interrupted', 'cancelled'}:
            actions.append('retry')
        if status not in {'completed', 'no_update', 'cancelled'}:
            actions.append('cancel')
        if status in {'completed', 'no_update', 'failed', 'interrupted', 'cancelled'}:
            actions.append('delete')
        return actions

    @classmethod
    def _describe_task(cls, row, queue, *, include_author_merge=False):
        task = cls.task_dict(row, include_author_merge=include_author_merge)
        if not task:
            return None
        status, origin = task['status'], task.pop('pause_origin')
        source = origin if origin in {'global', 'manual', 'configuration', 'disk_low'} else 'legacy'
        paused = {'paused': source, 'rate_limited': 'rate_limit'}.get(status)
        if not paused and queue.paused and status == 'queued':
            paused = 'global'
        if status == 'queued':
            scheduled = task['retry_at'] > queue.now
            bucket = 'paused' if paused else 'scheduled' if scheduled else 'queued'
            reason = ('retry_scheduled' if scheduled else 'global_pause' if paused
                      else 'queue_cooldown' if queue.cooldown else 'large_deferred' if task['deferred_size'] else 'queued')
        else:
            bucket = ('active' if status in ACTIVE_TASKS else 'paused' if paused
                      else 'confirmation' if status == 'awaiting_confirmation' else 'history')
            reason = 'disk_low' if paused == 'disk_low' else status
        return task | {'display_bucket': bucket, 'task_reason': reason, 'pause_source': paused,
                       'queue_resume_at': queue.cooldown, 'allowed_actions': cls._task_actions(task | {'pause_source': paused})}

    def task(self, task_id, *, include_author_merge=False):
        with self.connect() as db:
            db.execute('BEGIN')
            row = db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
            return self._describe_task(row, self._queue_state(db), include_author_merge=include_author_merge)

    def tasks(self, summary=False):
        with self.connect(read_only=summary) as db:
            db.execute('BEGIN')
            queue = self._queue_state(db)
            fields = TASK_FIELDS + ',s.preview,s.nicknames AS preview_nicknames' if summary else 't.*'
            table = 'tasks t JOIN task_preview_summary s ON s.id=t.id' if summary else 'tasks t'
            rows = db.execute(f"""
                WITH picked AS MATERIALIZED (
                    SELECT rowid FROM tasks INDEXED BY task_state WHERE status NOT IN ('completed','no_update')
                    UNION ALL SELECT rowid FROM (
                        SELECT rowid FROM tasks WHERE status='completed' ORDER BY created_at DESC,rowid DESC LIMIT 300
                    )
                    UNION ALL SELECT rowid FROM (
                        SELECT rowid FROM tasks WHERE status='no_update' ORDER BY created_at DESC,rowid DESC LIMIT 300
                    )
                )
                SELECT {fields} FROM {table} JOIN picked p ON p.rowid=t.rowid
                ORDER BY t.created_at DESC,t.rowid DESC
            """)
            return [self._describe_task(row, queue) for row in rows]

    def sender_author_state(self, sec_uid, author_id, url_key):
        def rows_for(field, value, is_open):
            if not value:
                return ()
            limit = '' if is_open else 'LIMIT 10'
            return db.execute(f"""SELECT {TASK_FIELDS},t.rowid AS sort_rowid FROM tasks t
                WHERE t.kind='author' AND ({field})=? AND {TASK_IS_OPEN}=?
                ORDER BY t.created_at DESC,t.rowid DESC {limit}""", (value, is_open))

        with self.connect(read_only=True) as db:
            db.execute('BEGIN')
            for field, value in ((AUTHOR_URL_KEY, f'sec_uid:{sec_uid}' if sec_uid else None),
                                 ('id', author_id), (AUTHOR_URL_KEY, url_key)):
                if not value:
                    continue
                author = self._author_dict(db.execute(
                    f"SELECT * FROM authors WHERE ({field})=? ORDER BY rowid DESC LIMIT 1", (value,)).fetchone())
                key, linked_id = (None, value) if field == 'id' else (value, None)
                target = ''
                if author:
                    target = author_target_id(author['url'])
                    key = f'sec_uid:{target}' if target else author['url'].split('?', 1)[0].rstrip('/')
                    linked_id = author['id']
                live, history = ({row['id']: row for match in ((TASK_LINK_KEY, key), ('author_id', linked_id))
                                  for row in rows_for(*match, state)} for state in (1, 0))
                if not (author or live or history):
                    continue
                order = lambda row: (row['created_at'], row['sort_rowid'])
                recent = sorted(history.values(), key=order, reverse=True)[:10]
                rows = sorted([*live.values(), *recent], key=order, reverse=True)
                queue = self._queue_state(db) if rows else None
                tasks = []
                for row in rows:
                    task = self._describe_task(dict(row), queue)
                    task.pop('sort_rowid')
                    tasks.append(task)
                if not target:
                    if key and key.startswith('sec_uid:'):
                        target = key[8:]
                    else:
                        target = next((uid for row in rows if (uid := author_target_id(row['link']))), '')
                return author, tasks, target
        fallback = sec_uid or (url_key[8:] if url_key and url_key.startswith('sec_uid:') else None)
        return None, [], fallback

    def read_author_count(self, sec_uid, cutoff):
        with self.connect(read_only=True, timeout=0.1) as db:
            row = db.execute("""SELECT count,nickname,fetched_at FROM author_count_cache
                WHERE sec_uid=? AND fetched_at>?""", (sec_uid, cutoff)).fetchone()
            return tuple(row) if row else None

    def save_author_count(self, sec_uid, profile, now, cutoff, *, confirmed=False):
        with self.connect(timeout=0.2) as db:
            db.execute("""INSERT INTO author_count_cache VALUES (?,?,?,?)
                ON CONFLICT(sec_uid) DO UPDATE SET count=excluded.count,nickname=excluded.nickname,
                fetched_at=excluded.fetched_at WHERE excluded.fetched_at>=author_count_cache.fetched_at""",
                       (sec_uid, profile['count'], profile.get('nickname', ''), now))
            db.execute("DELETE FROM author_count_cache WHERE fetched_at<=?", (cutoff,))
            if confirmed:
                db.execute('INSERT OR IGNORE INTO verified_author_profiles VALUES (?)', (sec_uid,))

    def task_page(self, bucket, offset, limit, since, *, disk_low=False):
        with self.connect() as db:
            db.execute('BEGIN')
            queue = self._queue_state(db)
            epoch, revision = db.execute('SELECT epoch,revision FROM task_poll_version WHERE id=1').fetchone()
            due = db.execute("SELECT MAX(retry_at) FROM tasks INDEXED BY task_queued_due WHERE status='queued' AND retry_at<=?", (queue.now,)).fetchone()[0]
            version = f"{epoch}.{revision}.{due or 0}.{int(queue.paused)}.{queue.cooldown}.{bucket or 'all'}.{offset}.{limit}.{int(disk_low)}"
            if since == version:
                return {'version': version, 'not_modified': True}
            params = {'now': queue.now, 'paused': queue.paused, 'limit': limit, 'offset': offset}
            counts = dict.fromkeys(TASK_BUCKETS, 0)
            case = ' '.join(f"WHEN {where} THEN '{name}'" for name, where in TASK_BUCKETS.items())
            for name, count in db.execute(f'SELECT CASE {case} END AS bucket,COUNT(*) FROM tasks GROUP BY bucket', params):
                counts[name] = count
            total = counts[bucket] if bucket else sum(counts.values())
            where = TASK_BUCKETS[bucket] if bucket else '1'
            rows = db.execute(f"""SELECT {TASK_FIELDS},s.preview FROM tasks t JOIN task_preview_summary s ON s.id=t.id
                                 WHERE {where} ORDER BY t.created_at DESC,t.rowid DESC LIMIT :limit OFFSET :offset""",
                              params)
            return {'version': version, 'not_modified': False, 'bucket_counts': counts, 'total': total,
                    'items': [self._describe_task(row, queue) for row in rows],
                    'next_offset': offset + limit if offset + limit < total else None,
                    'queue_paused': queue.paused, 'queue_resume_at': queue.cooldown,
                    'download_busy': bool(self._media_due(db, queue))}

    @staticmethod
    def _extend_queue_cooldown(db, deadline, *, rate_limited=False):
        keys = ('queue_resume_at', 'queue_rate_limit_until') if rate_limited else ('queue_resume_at',)
        db.executemany("""INSERT INTO settings VALUES (?,?)
            ON CONFLICT(key) DO UPDATE SET value=excluded.value
            WHERE CAST(settings.value AS REAL) < CAST(excluded.value AS REAL)""",
                       ((key, json.dumps(deadline)) for key in keys))

    def extend_queue_cooldown(self, deadline, *, rate_limited=False):
        with self.connect() as db:
            self._extend_queue_cooldown(db, deadline, rate_limited=rate_limited)

    def _check_author_batch(self, db, task_id, row, expected, *, preview_update=False, pause_seconds=0):
        # Both preview updates and terminal/retry decisions hold BEGIN IMMEDIATE.
        if not row or row['status'] not in ACTIVE_TASKS:
            return False
        preview, evidence = _task_preview(row['preview'])
        if (preview, bool(row['author_merge_pending']), evidence) == expected:
            return True
        if not preview_update:
            paused = self._queue_state(db).paused
            db.execute('UPDATE tasks SET status=?,pause_origin=?,message=?,updated_at=? WHERE id=?',
                       ('paused' if paused else 'queued', 'global' if paused else '',
                        '已合并原批次，等待继续核对', stamp(), task_id))
            if pause_seconds:
                self._extend_queue_cooldown(db, time.time() + pause_seconds)
        return False

    def update_task(self, task_id, pause_seconds=0, *, expected_statuses=(), expected_author_batch=None,
                    author_merge_evidence=None, **values):
        allowed = {"status", "message", "completed", "total", "accept_quality", "large_approved", "preview"}
        if not values or not set(values) <= allowed:
            raise ValueError("任务更新字段无效")
        if "preview" in values:
            preview = values["preview"]
            if author_merge_evidence and preview:
                # Keep the existing preview-array shape for SQL summaries and rollback readers.
                preview = [{**preview[0], _AUTHOR_MERGE_EVIDENCE: author_merge_evidence}, *preview[1:]]
            values["preview"] = json.dumps(preview, ensure_ascii=False)
        values["updated_at"] = stamp()
        with self.connect() as db:
            if expected_author_batch is not None:
                db.execute('BEGIN IMMEDIATE')
                row = db.execute('SELECT status,preview,author_merge_pending FROM tasks WHERE id=?', (task_id,)).fetchone()
                if not self._check_author_batch(db, task_id, row, expected_author_batch,
                                                preview_update='preview' in values, pause_seconds=pause_seconds):
                    return False
                if 'preview' in values and row['author_merge_pending']:
                    values['author_merge_pending'] = 0
            if values.get('status') not in {None, 'paused'}:
                values['pause_origin'] = ''
            condition = f" AND status IN ({','.join('?' for _ in expected_statuses)})" if expected_statuses else ''
            updated = db.execute("UPDATE tasks SET " + ",".join(f"{key}=?" for key in values) + " WHERE id=?" + condition,
                                 (*values.values(), task_id, *expected_statuses)).rowcount
            if updated and pause_seconds:
                self._extend_queue_cooldown(db, time.time() + pause_seconds)
            return bool(updated)

    def author_downloaded(self, link):
        with self.connect() as db:
            return db.execute("SELECT 1 FROM tasks WHERE link=? AND kind='author' AND status='completed' LIMIT 1", (link,)).fetchone() is not None

    def defer_large_task(self, task_id, count):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            current = db.execute("SELECT rowid,created_at FROM tasks WHERE id=? AND status='parsing'", (task_id,)).fetchone()
            if current is None:
                return True
            earlier = db.execute("""SELECT 1 FROM tasks WHERE status='queued' AND id!=? AND retry_at<=?
                AND (deferred_size=0 OR deferred_size<? OR
                     (deferred_size=? AND (created_at,rowid)<(?,?))) LIMIT 1""",
                (task_id, time.time(), count, count, current['created_at'], current['rowid'])).fetchone()
            if earlier:
                db.execute("UPDATE tasks SET status='queued',deferred_size=?,message=?,updated_at=? WHERE id=?",
                           (count, f'大任务（{count} 个待下载），等待普通任务和较小的大任务完成', stamp(), task_id))
                return True
            db.execute("UPDATE tasks SET deferred_size=? WHERE id=?", (count, task_id))
            return False

    def schedule_task_retry(self, task_id, reason, completed=None, pause_seconds=0, *, expected_author_batch=None):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT status,retry_at,completed,preview,author_merge_pending FROM tasks WHERE id=?",
                             (task_id,)).fetchone()
            if not row or row['status'] not in ('parsing', 'downloading', 'failed', 'interrupted'):
                return False
            if expected_author_batch is not None and not self._check_author_batch(
                    db, task_id, row, expected_author_batch, pause_seconds=pause_seconds):
                return False
            now = time.time()
            if row['retry_at']:
                status, retry_at = 'cancelled', row['retry_at']
                message = f'自动补跑仍失败，已取消。错误：{reason}'
            else:
                status = 'paused' if self._queue_state(db, now).paused else 'queued'
                retry_at = next_day_retry(now)
                when = datetime.fromtimestamp(retry_at, BEIJING).strftime('%m-%d %H:%M')
                message = f'计划 {when} 自动补跑一次。原错误：{reason}'
            db.execute("UPDATE tasks SET status=?,retry_at=?,completed=?,message=?,updated_at=?,pause_origin=? WHERE id=?",
                       (status,retry_at,row['completed'] if completed is None else completed,message[:1600],stamp(),
                        'global' if status == 'paused' else '',task_id))
            if pause_seconds:
                self._extend_queue_cooldown(db, now + pause_seconds)
        if status == 'cancelled':
            logging.getLogger(__name__).warning("任务 %s 自动补跑失败：%s", task_id, reason)
        return True

    def claim_task(self):
        with self.connect() as db:
            if not self._media_due(db, self._queue_state(db), queued_only=True):
                return None
            db.execute("BEGIN IMMEDIATE")
            queue = self._queue_state(db)
            row = self._media_due(db, queue, queued_only=True, ordered=True)
            if not row:
                return None
            task = db.execute("""UPDATE tasks SET status='parsing',pause_origin='',message='正在解析作品',updated_at=?,row_version=row_version+1
                                 WHERE id=? RETURNING *""", (stamp(), row['id'])).fetchone()
            return self._describe_task(task, queue)

    def delete_task(self, task_id, *, expected_version=None):
        condition = ' AND row_version=?' if expected_version is not None else ''
        args = (task_id, expected_version) if expected_version is not None else (task_id,)
        with self.connect() as db:
            deleted = db.execute("DELETE FROM tasks WHERE id=? AND status IN ('completed','no_update','failed','interrupted','cancelled')" + condition,
                                 args).rowcount
            if not deleted:
                if expected_version is not None:
                    row = db.execute('SELECT row_version FROM tasks WHERE id=?', (task_id,)).fetchone()
                    if row and row['row_version'] != expected_version:
                        raise TaskVersionMismatch()
                raise ValueError('任务已变化或不存在，请刷新后再删除')

    @staticmethod
    def _check_selection(row, selection):
        if selection and (not row or any(row[key] != value for key, value in selection.items())):
            raise ValueError('任务已变化，不再符合本次筛选')

    def batch_task_ids(self, selection):
        where = ' AND '.join(f'{key}=?' for key in ('status', 'kind') if key in selection)
        values = tuple(selection[key] for key in ('status', 'kind') if key in selection)
        with self.connect() as db:
            ids = [row[0] for row in db.execute(f"SELECT id FROM tasks WHERE {where} ORDER BY rowid LIMIT 1001", values)]
        if len(ids) > 1000:
            raise ValueError('筛选命中超过 1000 项，请缩小范围或提交明确编号')
        return ids

    def pause_task(self, task_id, *, source='manual', selection=None):
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT * FROM tasks WHERE id=?', (task_id,)).fetchone()
            self._check_selection(row, selection)
            eligible = ACTIVE_TASKS if source != 'manual' else ACTIVE_TASKS | {'queued', 'paused'}
            if not row or row['status'] not in eligible:
                if source != 'manual':
                    return None
                raise ValueError('只有排队或进行中的任务可以暂停')
            message = {'configuration': '正在更新抖音登录信息，更新后继续',
                       'disk_low': '磁盘空间不足，已保留下载进度，空间恢复后继续'}.get(source, '已暂停，已保存内容保留')
            if row['retry_at'] or row['deferred_size']:
                message = row['message']
            updated = db.execute("""UPDATE tasks SET status='paused',pause_origin=?,message=?,updated_at=?,row_version=row_version+1
                                    WHERE id=? RETURNING *""", (source, message, stamp(), task_id)).fetchone()
            return self._describe_task(updated, self._queue_state(db))

    def resume_task(self, task_id, *, source=None, selection=None):
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT * FROM tasks WHERE id=?', (task_id,)).fetchone()
            self._check_selection(row, selection)
            if source and (not row or row['status'] != 'paused' or row['pause_origin'] != source):
                return None
            if not row or row['status'] not in ('paused', 'rate_limited'):
                raise ValueError('只有暂停的任务可以继续')
            if source is None and row['pause_origin'] == 'configuration':
                raise ValueError('正在更新下载设置，请稍后继续')
            duplicate = db.execute("SELECT 1 FROM tasks WHERE link=? AND kind=? AND id!=? AND status IN ('queued','parsing','downloading','paused','awaiting_confirmation','rate_limited') LIMIT 1", (row['link'], row['kind'], task_id)).fetchone()
            if duplicate:
                raise ValueError('同一链接已有进行中的任务，请等待它完成')
            queue = self._queue_state(db)
            status = 'paused' if source and queue.paused else 'queued'
            message = row['message'] if row['retry_at'] or row['deferred_size'] or row['status'] == 'rate_limited' else '已继续，等待队列处理'
            updated = db.execute("UPDATE tasks SET status=?,pause_origin=?,message=?,updated_at=?,row_version=row_version+1 WHERE id=? RETURNING *",
                                 (status, 'global' if status == 'paused' else '', message, stamp(), task_id)).fetchone()
            return self._describe_task(updated, queue)

    def pause_queue(self):
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            db.execute("INSERT INTO settings VALUES ('queue_paused','true') ON CONFLICT(key) DO UPDATE SET value='true'")
            return [row[0] for row in db.execute("""UPDATE tasks SET status='paused',pause_origin='global',updated_at=?
                WHERE status IN ('queued','parsing','downloading') RETURNING id""", (stamp(),))]

    def resume_queue(self):
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            db.execute("INSERT INTO settings VALUES ('queue_paused','false') ON CONFLICT(key) DO UPDATE SET value='false'")
            return [row[0] for row in db.execute("""UPDATE tasks SET status='queued',pause_origin='',updated_at=?
                WHERE status='paused' AND pause_origin='global' RETURNING id""", (stamp(),))]

    def resume_disk_paused(self):
        with self.connect() as db:
            if not db.execute("SELECT 1 FROM tasks WHERE status='paused' AND pause_origin='disk_low' LIMIT 1").fetchone():
                return []
            db.execute('BEGIN IMMEDIATE')
            paused = self._queue_state(db).paused
            return [row[0] for row in db.execute("""UPDATE tasks SET status=?,pause_origin=?,updated_at=?,
                message=CASE WHEN retry_at>0 OR deferred_size>0 THEN message ELSE '磁盘空间已恢复，等待队列处理' END
                WHERE status='paused' AND pause_origin='disk_low' RETURNING id""",
                ('paused' if paused else 'queued', 'global' if paused else '', stamp()))]

    def confirm_task(self, task_id):
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            queue = self._queue_state(db)
            row = db.execute("""UPDATE tasks SET status=?,pause_origin=?,message='已确认，等待队列处理',
                                accept_quality=1,updated_at=?,row_version=row_version+1 WHERE id=? AND status='awaiting_confirmation' RETURNING *""",
                             ('paused' if queue.paused else 'queued', 'global' if queue.paused else '', stamp(), task_id)).fetchone()
            if not row:
                raise ValueError('该任务没有等待确认')
            return self._describe_task(row, queue)

    def cancel_task(self, task_id, *, strict=False, selection=None, delete_version=None):
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT * FROM tasks WHERE id=?', (task_id,)).fetchone()
            self._check_selection(row, selection)
            if not row:
                raise ValueError('任务不存在')
            if delete_version is not None:
                if row['row_version'] != delete_version:
                    raise TaskVersionMismatch()
                if row['status'] in {'failed', 'interrupted'}:
                    return self._describe_task(row, self._queue_state(db))
            if row['status'] in {'completed', 'no_update', 'cancelled'}:
                if strict:
                    raise ValueError('任务已结束或不存在')
            else:
                row = db.execute("""UPDATE tasks SET status='cancelled',pause_origin='',message='已取消，已保存作品和断点文件保留',
                                    updated_at=?,row_version=row_version+1 WHERE id=? RETURNING *""", (stamp(), task_id)).fetchone()
            return self._describe_task(row, self._queue_state(db))

    def requeue_task(self, task_id, existing_task_id=None, *, selection=None):
        if existing_task_id is not None and (not isinstance(existing_task_id, str) or not re.fullmatch(r'[0-9a-f]{16}', existing_task_id)):
            raise ValueError('接续任务编号无效')
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            task = db.execute('SELECT * FROM tasks WHERE id=?', (task_id,)).fetchone()
            self._check_selection(task, selection)
            if not task:
                raise ValueError('任务不存在')
            if task['status'] not in {'failed', 'interrupted', 'cancelled'}:
                raise ValueError('只有失败、中断或取消的任务可重试')
            previous = re.match(r'^已由同链接任务 #([0-9a-f]{16}) 接续，已保存内容保留。原结果：', task['message'])
            if previous:
                if existing_task_id is not None and existing_task_id != previous[1]:
                    raise ValueError('该任务已由其他任务接续')
                linked = db.execute('SELECT * FROM tasks WHERE id=? AND link=? AND kind=? AND id!=?',
                                    (previous[1], task['link'], task['kind'], task_id)).fetchone()
                if not linked:
                    raise ValueError('接续任务已不存在，请重新提交链接')
                return self._describe_task(linked, self._queue_state(db))
            if existing_task_id is not None:
                duplicate = db.execute(f"""SELECT * FROM tasks WHERE id=? AND link=? AND kind=? AND id!=? AND
                    (status IN {OPEN_TASK_STATES} OR status='completed' OR (kind='author' AND status='no_update'))""",
                    (existing_task_id, task['link'], task['kind'], task_id)).fetchone()
                if not duplicate:
                    raise ValueError('指定的接续任务不存在、不匹配或未完成')
            else:
                duplicate = db.execute("SELECT * FROM tasks WHERE link=? AND kind=? AND id!=? AND status IN ('queued','parsing','downloading','paused','awaiting_confirmation','rate_limited') ORDER BY created_at,rowid LIMIT 1", (task['link'], task['kind'], task_id)).fetchone()
            queue = self._queue_state(db)
            if duplicate and task['kind'] == 'author':
                target = author_target_id(task['link'])
                short = not target
                latest, _ = _task_preview(duplicate['preview'])
                if short:
                    owners = {owner if isinstance(owner, str) else ''
                              for owner in (item.get('sec_uid') for item in author_batch(latest).values())}
                    if len(owners) == 1:
                        target = next(iter(owners)) or ''
                    if target.lower() == 'self' or not parse_author_key(f'sec_uid:{target}'):
                        target = ''
                original_items, _ = _task_preview(task['preview'])
                original = author_batch(original_items, target, strict=short)
                successor = author_batch(latest, target, strict=short)
                if short and not original:
                    # Without a confirmed match, let the old task verify its own redirect.
                    duplicate = None
                elif original:
                    merged = {work_id: refresh_author_work(original.get(work_id, item), item)
                              for work_id, item in (original | successor).items()}
                    finished = duplicate['status'] in {'completed', 'no_update'}
                    status = ('paused' if queue.paused else 'queued') if finished else duplicate['status']
                    duplicate = db.execute("""UPDATE tasks SET preview=?,status=?,pause_origin=?,retry_at=?,
                        author_merge_pending=1,message=?,updated_at=?,row_version=row_version+1 WHERE id=? RETURNING *""",
                        (json.dumps(list(merged.values()), ensure_ascii=False), status,
                         ('global' if queue.paused else '') if finished else duplicate['pause_origin'],
                         0 if finished else duplicate['retry_at'],
                         '已合并原批次，等待继续核对' if finished else duplicate['message'],
                         stamp(), duplicate['id'])).fetchone()
            if duplicate:
                message = f"已由同链接任务 #{duplicate['id']} 接续，已保存内容保留。原结果：{task['message']}"
                db.execute("UPDATE tasks SET status='cancelled',message=?,updated_at=? WHERE id=?", (message, stamp(), task_id))
                return self._describe_task(duplicate, queue)
            paused = queue.paused
            db.execute("""UPDATE tasks SET status=?,message=?,completed=CASE WHEN kind='author' THEN completed ELSE 0 END,
                        retry_at=0,updated_at=?,pause_origin=? WHERE id=?""",
                       ('paused' if paused else 'queued', '已暂停，已保存内容保留' if paused else '已加入重试队列', stamp(), 'global' if paused else '', task_id))
        return self.task(task_id)

    def recover(self, automatic=False, *, configuration_abandoned=False, task_id=None, cooldown_until=0):
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            paused = self._queue_state(db).paused
            if configuration_abandoned:
                db.execute("""UPDATE tasks SET status=?,pause_origin=?,updated_at=?,
                            message=CASE WHEN message='正在更新抖音登录信息，更新后继续' THEN '' ELSE message END
                            WHERE status='paused' AND pause_origin='configuration'""",
                           ('paused' if paused else 'queued', 'global' if paused else '', stamp()))
            status = ('paused' if paused else 'queued') if automatic else 'interrupted'
            message = '上次运行中断，已保存内容保留' if automatic else '上次运行中断，可点击重试'
            changed = db.execute("""UPDATE tasks SET status=?,pause_origin=?,message=?,updated_at=?,
                interruption_count=interruption_count+1 WHERE status IN ('parsing','downloading')
                AND (? IS NULL OR id=?)""",
                (status, 'global' if status == 'paused' else '', message, stamp(), task_id, task_id)).rowcount
            if changed and configuration_abandoned:
                self._extend_queue_cooldown(db, time.time() + RECOVERY_COOLDOWN_SECONDS)
            if cooldown_until:
                self._extend_queue_cooldown(db, cooldown_until, rate_limited=True)

    def save_work(self, item, files, *, subscription_task_id=None, resolved_short_author=''):
        if subscription_task_id is None:
            self.save_works([(item, files)])
            return
        work_id = str(item['id'])
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            task = db.execute("""SELECT link,author_id FROM tasks
                WHERE id=? AND kind='author' AND subscription_origin=1""", (subscription_task_id,)).fetchone()
            target = author_target_id(task['link']) if task else ''
            if (task and not target and resolved_short_author
                    and urlsplit(task['link']).hostname == 'v.douyin.com'):
                # The worker supplies a validated landing identity after strict short-link batch checks.
                # Do not let a later redirect rebind a registration that already has confirmed receipts.
                bound = db.execute("""SELECT f.author_key FROM subscription_author_refs r
                    JOIN subscription_watermarks w ON w.author_id=-r.id
                    JOIN subscription_feed_items f ON f.work_id=w.last_work_id
                    WHERE r.local_id=?""", (task['author_id'],)).fetchone()
                if not bound or bound['author_key'] == f'sec_uid:{resolved_short_author}':
                    target = resolved_short_author
            author_key = f'sec_uid:{target}'
            is_new_subscription_work = (
                target and target.lower() != 'self' and target == item.get('sec_uid')
                and parse_author_key(author_key) and not work_id.startswith('legacy-')
                and db.execute('SELECT 1 FROM works WHERE id=?', (work_id,)).fetchone() is None
            )
            db.execute("INSERT INTO works VALUES (?,?,?,?,?,?,?,?)" + WORK_UPSERT,
                       next(self._work_values([(item, files)])))
            if is_new_subscription_work:
                subscription_store.record_subscription_ingested(
                    db, work_id=work_id, author_key=author_key, author_id=task['author_id'],
                    ingested_at=int(time.time()), source='subscription', task_id=subscription_task_id,
                )

    def save_works(self, records):
        with self.connect() as db:
            db.executemany("INSERT INTO works VALUES (?,?,?,?,?,?,?,?)" + WORK_UPSERT,
                           self._work_values(records))

    @staticmethod
    def _work_values(records):
        for item, files in records:
            yield (str(item["id"]), item.get("desc", ""), item.get("nickname", "未知作者"),
                   item.get("sec_uid") or item.get("uid") or "", item.get("type", ""), item.get("create_time") or stamp(),
                   json.dumps(files, ensure_ascii=False), json.dumps(item, ensure_ascii=False))

    @staticmethod
    def _save_legacy_state(db, state):
        db.execute("INSERT INTO settings VALUES ('legacy_scan',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                   (json.dumps(state, ensure_ascii=False),))

    def _owns_legacy_scan(self, db, scan_id):
        state = self._settings(db, 'legacy_scan').get('legacy_scan', {})
        return (state.get('status'), state.get('scan_id')) == ('scanning', scan_id)

    def begin_legacy_scan(self, state):
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            db.execute('DELETE FROM legacy_scan_stage')
            self._save_legacy_state(db, state)

    def save_legacy_scan_batch(self, records, state):
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            scan_id = state['scan_id']
            if not self._owns_legacy_scan(db, scan_id):
                raise ValueError('旧库扫描代次已变化')
            db.executemany('INSERT INTO legacy_scan_stage VALUES (?,?,?,?,?,?,?,?,?)',
                           ((scan_id, *values) for values in self._work_values(records)))
            self._save_legacy_state(db, state)

    def finish_legacy_scan(self, scan_id, state, validate):
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            if not self._owns_legacy_scan(db, scan_id):
                raise ValueError('旧库扫描代次已变化')
            validate()
            if db.execute('SELECT count(*) FROM legacy_scan_stage WHERE scan_id=?', (scan_id,)).fetchone()[0] != state['indexed_works']:
                raise ValueError('旧库暂存索引不完整')
            if state['indexed_works']:
                db.execute("""INSERT INTO works SELECT id,description,author,author_id,type,created_at,files,metadata
                              FROM legacy_scan_stage WHERE scan_id=? ORDER BY rowid""" + WORK_UPSERT, (scan_id,))
                self._prune_legacy(db, scan_id)
            db.execute('DELETE FROM legacy_scan_stage WHERE scan_id=?', (scan_id,))
            self._save_legacy_state(db, state)
            validate()

    def discard_legacy_scan(self, state):
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            scan_id = state['scan_id']
            db.execute('DELETE FROM legacy_scan_stage WHERE scan_id=?', (scan_id,))
            if self._owns_legacy_scan(db, scan_id):
                self._save_legacy_state(db, state)

    def correct_legacy_collection_authors(self):
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            rows = db.execute("""SELECT id,files FROM works WHERE id GLOB 'legacy-*'
                AND json_valid(files) AND json_valid(metadata)
                AND (author_id!='' OR COALESCE(json_extract(metadata,'$.uid'),'')!='')""")
            for work_id, raw_files in rows:
                files = json.loads(raw_files)
                if isinstance(files, list) and any(isinstance(file, str) and is_collection_path(file) for file in files):
                    db.execute("UPDATE works SET author_id='',metadata=json_remove(metadata,'$.uid') WHERE id=?", (work_id,))

    def has_legacy_works(self):
        with self.connect() as db:
            return db.execute("SELECT 1 FROM works WHERE id GLOB 'legacy-*' LIMIT 1").fetchone() is not None

    def legacy_count(self):
        with self.connect() as db:
            return db.execute("SELECT COUNT(*) FROM works WHERE id GLOB 'legacy-*'").fetchone()[0]

    @staticmethod
    def _prune_legacy(db, scan_id):
        db.execute("DELETE FROM works WHERE id GLOB 'legacy-*' AND json_extract(metadata,'$._legacy_scan') IS NOT ?", (scan_id,))

    def prune_legacy(self, scan_id):
        with self.connect() as db:
            self._prune_legacy(db, scan_id)

    @staticmethod
    def work_dict(row):
        if not row:
            return None
        result = dict(row)
        result["files"] = json.loads(result["files"])
        result.pop("metadata")
        result["source"] = "legacy" if result["id"].startswith("legacy-") else "download"
        result['favorite'] = bool(result.get('favorite',False))
        return result

    @staticmethod
    def find_work_row(db, work_id, *, include_favorite=False):
        fields = 'w.rowid,w.*'
        if include_favorite:
            fields += ',EXISTS(SELECT 1 FROM favorites WHERE work_id=w.id) AS favorite'
        row = db.execute(f'SELECT {fields} FROM works w WHERE w.id=?', (work_id,)).fetchone()
        if row is None:
            row = db.execute(f'SELECT {fields} FROM work_aliases a JOIN works w ON w.id=a.work_id WHERE a.id=?',
                             (work_id,)).fetchone()
            if row and db.execute("SELECT 1 FROM work_aliases WHERE work_id=? AND id!=? LIMIT 1",
                                  (row['id'], work_id)).fetchone():
                raise AmbiguousAliasError('此旧作品已关联多个作品编号，无法可靠区分，已停止，请核对后重试')
            if row and row['id'].startswith('legacy-'):
                files = json.loads(row['files'])
                if not _legacy_created(files[0] if files else None):
                    raise UnverifiableAliasError('此旧作品存在无法识别时间的文件，无法可靠核对，请核对后重试')
        return row

    def work(self, work_id):
        with self.connect() as db:
            result = self.work_dict(self.find_work_row(db, work_id))
        if result:
            result.pop('rowid')
        return result

    def link_work(self, work_id, local_id):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM work_aliases WHERE work_id=? AND id!=? LIMIT 1",(local_id,work_id)).fetchone():
                raise AmbiguousAliasError('此旧作品已关联另一作品编号，无法可靠区分，已停止，请核对后重试')
            db.execute("INSERT INTO work_aliases VALUES (?,?) ON CONFLICT(id) DO UPDATE SET work_id=excluded.work_id",(work_id,local_id))

    @staticmethod
    def legacy_date_known(files):
        return bool(files and _legacy_created(files[0]))

    def _audit_snapshot(self, db, keys, legacy):
        ids = json.dumps(list(dict.fromkeys(key[0] for key in keys)))
        direct = {row[0]: row[1] for row in db.execute(
            "SELECT w.id,w.files FROM json_each(?) k JOIN works w ON w.id=k.value", (ids,))}
        aliases = {row[0]: (row[1], row[2], tuple(row[3:])) for row in db.execute(
            """SELECT a.id,a.work_id,w.files,w.author_id,w.created_at,w.type FROM json_each(?) k
               JOIN work_aliases a ON a.id=k.value LEFT JOIN works w ON w.id=a.work_id""", (ids,))}
        candidates = {}
        revision = (None, None)
        if legacy:
            state = self._settings(db, 'legacy_scan').get('legacy_scan', {})
            revision = (state.get('status'), state.get('scan_id', state.get('started_at')))
            identities = list(dict.fromkeys(key[1:] for key in keys if key[1] and key[2]))
            if identities and revision[0] == 'completed':
                for row in db.execute(
                    """SELECT w.author_id,w.created_at,w.type,w.id,w.files FROM json_each(?) k
                       JOIN works w ON w.author_id=json_extract(k.value,'$[0]')
                        AND w.created_at=json_extract(k.value,'$[1]') AND w.type=json_extract(k.value,'$[2]')
                       WHERE w.id GLOB 'legacy-*' ORDER BY w.rowid""", (json.dumps(identities),)):
                    files = json.loads(row[4])
                    if files and _legacy_created(files[0]) and not any(is_collection_path(file) for file in files):
                        candidates.setdefault(tuple(row[:3]), []).append({'id': row[3], 'files': files})
        targets = {target for target, *_ in aliases.values()}
        targets.update(work['id'] for group in candidates.values() for work in group)
        owners = {}
        if targets:
            for row in db.execute(
                """SELECT a.work_id,a.id FROM json_each(?) k JOIN work_aliases a ON a.work_id=k.value
                   ORDER BY a.work_id,a.id""", (json.dumps(sorted(targets)),)):
                owners.setdefault(row[0], []).append(row[1])
        return revision, direct, aliases, candidates, owners

    def audit_snapshot(self, keys, legacy):
        with self.connect(read_only=True) as db:
            db.execute('BEGIN')
            return self._audit_snapshot(db, keys, legacy)

    def audit_unidentified(self, uids, revision):
        with self.connect(read_only=True) as db:
            db.execute('BEGIN')
            state = self._settings(db, 'legacy_scan').get('legacy_scan', {})
            if revision != (state.get('status'), state.get('scan_id', state.get('started_at'))):
                return None
            if len(uids) == 1:
                uid, = uids
                return {uid} if self.legacy_unidentified(uid, db=db) else set()
            unknown = set()
            for uid, file in db.execute(
                """SELECT w.author_id,json_extract(w.files,'$[0]') FROM json_each(?) k
                   JOIN works w ON w.author_id=k.value WHERE w.id GLOB 'legacy-*'""", (json.dumps(list(uids)),)):
                if uid not in unknown and _legacy_created(file) is None and not is_collection_path(file):
                    unknown.add(uid)
            return unknown

    def commit_audit(self, keys, legacy, expected, decisions):
        writes = any(isinstance(result, str) for result in decisions)
        with self.connect(read_only=not writes) as db:
            db.execute('BEGIN IMMEDIATE' if writes else 'BEGIN')
            if self._audit_snapshot(db, keys, legacy) != expected:
                return None
            owners = {target: set(ids) for target, ids in expected[4].items()}
            for i, ((work_id, *_), target) in enumerate(zip(keys, decisions)):
                if not isinstance(target, str):
                    continue
                if owners.get(target, set()) - {work_id}:
                    decisions[i] = False
                    continue
                old = expected[2].get(work_id)
                if old:
                    owners[old[0]].discard(work_id)
                db.execute("INSERT INTO work_aliases VALUES (?,?) ON CONFLICT(id) DO UPDATE SET work_id=excluded.work_id",
                           (work_id, target))
                owners.setdefault(target, set()).add(work_id)
                decisions[i] = True
            return decisions

    def legacy_matches(self, uid, created, kind):
        with self.connect() as db:
            rows=db.execute("SELECT * FROM works WHERE author_id=? AND created_at=? AND type=? AND id GLOB 'legacy-*'",(uid,created,kind)).fetchall()
        matches = [self.work_dict(row) for row in rows]
        return [work for work in matches if work['files'] and _legacy_created(work['files'][0])
                and not any(is_collection_path(file) for file in work['files'])]

    def legacy_unidentified(self, uid, *, db=None):
        if db is None:
            with self.connect(read_only=True) as connection:
                return self.legacy_unidentified(uid, db=connection)
        rows = db.execute("SELECT json_extract(files,'$[0]') FROM works WHERE author_id=? AND id GLOB 'legacy-*'", (uid,))
        return any(_legacy_created(row[0]) is None and not is_collection_path(row[0]) for row in rows)

    def set_favorite(self, work_id, favorite):
        work=self.work(work_id)
        if not work:
            raise ValueError('作品不存在')
        with self.connect() as db:
            if favorite:
                db.execute('INSERT OR IGNORE INTO favorites VALUES (?,?)',(work['id'],stamp()))
            else:
                db.execute('DELETE FROM favorites WHERE work_id=?',(work['id'],))

    @staticmethod
    def _comment_work_id(db, local_id):
        if re.fullmatch(r'[0-9]{19}', local_id or ''):
            return local_id
        rows = db.execute('SELECT id FROM work_aliases WHERE work_id=? LIMIT 2', (local_id,)).fetchall()
        return rows[0][0] if len(rows) == 1 and re.fullmatch(r'[0-9]{19}', rows[0][0]) else None

    def comment_work_id(self, local_id):
        with self.connect() as db:
            return self._comment_work_id(db, local_id)

    def comment_target_state(self, work_id):
        with self.connect() as db:
            db.execute('BEGIN')
            real_id = self._comment_work_id(db, work_id)
            exists = bool(db.execute('SELECT 1 FROM works WHERE id=?', (work_id,)).fetchone())
            if not exists:
                row = db.execute("""SELECT w.id, CASE WHEN w.id GLOB 'legacy-*' THEN json_extract(w.files,'$[0]') END
                    FROM works w JOIN work_aliases a ON a.work_id=w.id WHERE a.id=?
                    AND NOT EXISTS(SELECT 1 FROM work_aliases b WHERE b.work_id=w.id AND b.id!=a.id)""",
                                 (work_id,)).fetchone()
                exists = bool(row and (not row[0].startswith('legacy-') or _legacy_created(row[1])))
            state = self._comment_state(db, real_id or '')
        return real_id, exists, state

    def _comment_state(self, db, work_id):
        job = db.execute('SELECT operation,channel,account_role,integrity,reason,saved_at,platform_total FROM comment_jobs WHERE work_id=?', (work_id,)).fetchone()
        counts = db.execute('SELECT total,replies FROM comment_counts WHERE work_id=?', (work_id,)).fetchone() or (0, 0)
        paused = db.execute("SELECT value FROM settings WHERE key='comment_queue_paused'").fetchone()
        return {'operation': job['operation'] if job else 'unsaved', 'channel': job['channel'] if job else 'core', 'account_role': job['account_role'] if job else '', 'integrity': job['integrity'] if job else 'unsaved',
                'reason': redact_text(job['reason'], registry=self.secret_registry) if job else '', 'total': counts[0], 'replies': counts[1],
                'saved_at': job['saved_at'] if job else None, 'platform_total': job['platform_total'] if job else None,
                'queue_paused': bool(json.loads(paused[0])) if paused else False}

    def comment_state(self, work_id):
        with self.connect() as db:
            db.execute('BEGIN')
            return self._comment_state(db, work_id)

    @staticmethod
    def _comment_items(db, work_id, root_id=None, offset=0, limit=None, internal=False):
        query = '''SELECT c.*, (SELECT COUNT(*) FROM comments r WHERE r.work_id=c.work_id AND r.root_id=c.id) AS reply_count,
                   (c.reply_to_id!='' AND NOT EXISTS(SELECT 1 FROM comments p WHERE p.work_id=c.work_id AND p.id=c.reply_to_id)) AS reply_target_missing
                   FROM comments c WHERE c.work_id=?'''
        args = [work_id]
        if root_id is not None:
            query += ' AND c.root_id=?'
            args.append(root_id)
        query += ' ORDER BY c.rowid'
        if limit is not None:
            query += ' LIMIT ? OFFSET ?'
            args.extend((limit, offset))
        items = {row['id']: dict(row) for row in db.execute(query, args)}
        if not items:
            return []
        for value in items.values():
            value.pop('platform_reply_count')
            value['reply_target_missing'] = bool(value['reply_target_missing'])
            value['attachments'] = []
        fields = '*' if internal else 'id,kind,status,error,comment_id'
        assets_sql, args = f'SELECT {fields} FROM comment_assets WHERE work_id=?', [work_id]
        if root_id is not None or limit is not None:
            assets_sql += f" AND comment_id IN ({','.join('?' for _ in items)})"
            args.extend(items)
        for row in db.execute(assets_sql + ' ORDER BY rowid', args):
            asset = dict(row)
            comment_id = row['comment_id'] if internal else asset.pop('comment_id')
            if comment_id in items:
                items[comment_id]['attachments'].append(asset)
        return list(items.values())

    def comment_page(self, work_id, root_id='', offset=0, limit=50):
        with self.connect() as db:
            db.execute('BEGIN')
            items = self._comment_items(db, work_id, root_id, offset, limit + 1)
        return {'items': items[:limit], 'next_offset': offset + limit if len(items) > limit else None}

    def comment_snapshot(self, work_id):
        with self.connect() as db:
            db.execute('BEGIN')
            result = {'work_id': work_id, 'status': self._comment_state(db, work_id),
                      'items': self._comment_items(db, work_id, internal=True)}
        return result

    def comment_asset(self, asset_id):
        with self.connect() as db:
            row = db.execute('SELECT * FROM comment_assets WHERE id=?', (asset_id,)).fetchone()
        return dict(row) if row else None

    @staticmethod
    def _comment_job(row):
        if not row:
            return None
        value = dict(row)
        value['checkpoint'] = json.loads(value['checkpoint'])
        return value

    def comment_job(self, work_id):
        with self.connect() as db:
            return self._comment_job(db.execute('SELECT * FROM comment_jobs WHERE work_id=?', (work_id,)).fetchone())

    def comment_queue(self, work_id, action, browser=False, account_role=None, allow_primary=False, db=None):
        if not re.fullmatch(r'[0-9]{19}', work_id or '') or action not in {'save', 'update', 'continue'}:
            raise ValueError('作品或评论操作无效')
        if db is None:
            with self.connect() as db:
                db.execute('BEGIN IMMEDIATE')
                return self.comment_queue(work_id, action, browser, account_role, allow_primary, db=db)
        from .comment_accounts import AccountError, cookie_fingerprint
        if not browser and account_role != 'primary':
            raise AccountError(409, '小号评论请使用浏览器')
        fingerprint = None
        if not browser:
            salt = self.comment_accounts._get(db, 'comment_identity_salt')
            fingerprint = cookie_fingerprint(self.comment_accounts._get(db, 'cookie', '') or '', salt)
            if not fingerprint:
                raise AccountError(409, '后台账号身份无法确认')
        bound = self.comment_accounts.check(db, account_role, fingerprint, allow_primary)
        if not browser and db.execute("SELECT 1 FROM comment_jobs WHERE account_fingerprint=? AND operation IN ('browser','queued','running') LIMIT 1", (bound,)).fetchone():
            raise AccountError(409, '该账号已有评论任务，请先停止')
        row = db.execute('SELECT * FROM comment_jobs WHERE work_id=?', (work_id,)).fetchone()
        if row and row['operation'] == 'browser':
            raise RuntimeError('评论正在保存，请先停止')
        if row and row['operation'] in ('queued', 'running') and browser:
            raise RuntimeError('评论正在保存，请先停止')
        if row and row['operation'] in ('queued', 'running'):
            return self._comment_job(row)
        if action == 'continue':
            db.execute("UPDATE comment_assets SET refresh_pending=1 WHERE work_id=? AND status='saved' AND error!='' AND source_url!=''", (work_id,))
        checkpoint = json.loads(row['checkpoint']) if row else {'cursor': 0, 'root_done': False, 'replies': []}
        if action in ('save', 'update') or (checkpoint['root_done'] and not checkpoint['replies']):
            checkpoint = {'cursor': 0, 'root_done': False, 'replies': []}
        token = secrets.token_hex(16)
        db.execute('''INSERT INTO comment_jobs(work_id,operation,integrity,reason,token,checkpoint,updated_at,channel,account_role,account_fingerprint,client_id)
                      VALUES (?,?,'unsaved','',?,?,?,?,?,?,'') ON CONFLICT(work_id) DO UPDATE SET
                      operation=excluded.operation,channel=excluded.channel,reason='',token=excluded.token,checkpoint=excluded.checkpoint,
                      account_role=excluded.account_role,account_fingerprint=excluded.account_fingerprint,client_id='',
                      requests=0,new_comments=0,active_seconds=0,asset_bytes=0,platform_total=NULL,updated_at=excluded.updated_at''',
                   (work_id, 'browser' if browser else 'queued', token, json.dumps(checkpoint), stamp(), 'browser' if browser else 'core', account_role, '' if browser else bound))
        return self._comment_job(db.execute('SELECT * FROM comment_jobs WHERE work_id=?', (work_id,)).fetchone())

    def comment_cancel(self, work_id):
        with self.connect() as db:
            db.execute("UPDATE comment_jobs SET operation='stopped',reason='已停止，已保存内容保留',updated_at=? WHERE work_id=? AND operation IN ('queued','running','browser')", (stamp(), work_id))

    def comment_recover(self, db=None):
        if db is None:
            with self.connect() as connection:
                return self.comment_recover(connection)
        db.execute("UPDATE comment_jobs SET operation='interrupted',reason='服务中断，已保存内容保留',updated_at=? WHERE operation IN ('running','browser')", (stamp(),))

    def _comment_claim_candidate(self, db):
        queue = self._queue_state(db)
        if (self._comment_download_blocked(db, queue)
                or self._settings(db, 'comment_queue_paused').get('comment_queue_paused')):
            return None
        for operation in ('running', 'queued'):
            row = db.execute("""SELECT * FROM comment_jobs WHERE operation IN ('queued','running') AND operation=?
                             ORDER BY rowid LIMIT 1""", (operation,)).fetchone()
            if row:
                return row
        return None

    def comment_claim(self):
        with self.connect() as db:
            row = self._comment_claim_candidate(db)
            if not row or row['operation'] == 'running':
                return self._comment_job(row)
            db.execute('BEGIN IMMEDIATE')
            row = self._comment_claim_candidate(db)
            if row and row['operation'] == 'queued':
                row = db.execute("""UPDATE comment_jobs SET operation='running',updated_at=?
                                 WHERE work_id=? RETURNING *""", (stamp(), row['work_id'])).fetchone()
            return self._comment_job(row)

    def comment_media_busy(self):
        with self.connect() as db:
            db.execute('BEGIN')
            return bool(self._media_due(db, self._queue_state(db)))

    def _eligible_comment_request(self, db, work_id, token, now, reserve):
        job = db.execute('SELECT operation,token,channel,account_role,account_fingerprint FROM comment_jobs WHERE work_id=?',
                         (work_id,)).fetchone()
        if not job or job['operation'] != 'running' or job['token'] != token:
            return None
        values = self._settings(db, 'comment_queue_paused', 'comment_next_request_at')
        if (values.get('comment_queue_paused') or (reserve and now < values.get('comment_next_request_at', 0))
                or self._comment_download_blocked(db, self._queue_state(db, now))):
            return None
        return job

    def _comment_account_matches(self, db, job):
        from .comment_accounts import AccountError, cookie_fingerprint
        try:
            self.comment_accounts.check(db, job['account_role'], job['account_fingerprint'], allow_primary=True)
            if job['channel'] == 'core':
                config = self._settings(db, 'cookie', 'comment_identity_salt')
                return cookie_fingerprint(config.get('cookie') or '', config.get('comment_identity_salt')) == job['account_fingerprint']
        except AccountError:
            return False
        return True

    def comment_request_begin(self, work_id, token, now, reserve=True):
        with self.connect() as db:
            db.execute('BEGIN')
            job = self._eligible_comment_request(db, work_id, token, now, reserve)
            if not job:
                return False
            if self._comment_account_matches(db, job):
                if not reserve:
                    return True
                if not self.comment_accounts.request_ready(db, job['account_fingerprint'], now):
                    return False
            db.commit()
            db.execute('BEGIN IMMEDIATE')
            queue_now = max(now, time.time())
            job = self._eligible_comment_request(db, work_id, token, queue_now, reserve)
            if not job:
                return False
            if not self._comment_account_matches(db, job):
                db.execute("UPDATE comment_jobs SET operation='interrupted',reason='账号身份已变更或评论已暂停',updated_at=? WHERE work_id=? AND token=?", (stamp(), work_id, token))
                return False
            if reserve:
                if not self.comment_accounts.reserve(db, job['account_fingerprint'])['ready']:
                    return False
                db.execute("INSERT INTO settings VALUES ('comment_next_request_at',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (json.dumps(queue_now + 3),))
            return True

    def comment_block(self, work_id, token):
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            result = db.execute("""UPDATE comment_jobs SET operation=CASE WHEN operation='stopped' THEN 'stopped' ELSE 'failed' END,
                                integrity='partial',reason=CASE WHEN operation='stopped' THEN '已停止；评论访问受限，队列已暂停'
                                ELSE '评论访问需要登录、验证或暂时受限，请处理后重试' END,updated_at=?
                                WHERE work_id=? AND token=? AND operation IN ('running','stopped')""", (stamp(), work_id, token))
            if result.rowcount:
                db.execute("INSERT INTO settings VALUES ('comment_queue_paused','true') ON CONFLICT(key) DO UPDATE SET value='true'")

    def comment_commit_page(self, work_id, token, items, checkpoint, platform_total, elapsed, *, principal=None):
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            if principal is not None and not self.principal_active(principal, db=db):
                return False
            job = db.execute('SELECT * FROM comment_jobs WHERE work_id=?', (work_id,)).fetchone()
            if not job or job['token'] != token or (job['channel'] == 'browser' and job['operation'] != 'browser') or (job['channel'] == 'core' and job['operation'] not in ('running', 'stopped', 'queued')):
                return False
            seen = {}
            for item in items:
                if item['id'] in seen and seen[item['id']] != item['root_id']:
                    raise ValueError('评论归属冲突，已保留原存档')
                seen[item['id']] = item['root_id']
                existing = db.execute('SELECT root_id FROM comments WHERE work_id=? AND id=?', (work_id, item['id'])).fetchone()
                if item['id'] == item['root_id'] or (existing and existing['root_id'] != item['root_id']):
                    raise ValueError('评论归属冲突，已保留原存档')
            if job['channel'] == 'browser':
                ids = {item['id'] for item in items}
                existing = sum(bool(db.execute('SELECT 1 FROM comments WHERE work_id=? AND id=?', (work_id, item_id)).fetchone()) for item_id in ids)
                if job['requests'] >= 200 or job['new_comments'] + len(ids) - existing > 2000:
                    raise ValueError('已达到本次保存上限，可继续保存')
            new_count, now = 0, stamp()
            for item in items:
                values = (work_id, item['id'], item['root_id'], item['reply_to_id'], item['reply_to_user'], item['nickname'],
                          item['text'], item['created_at'], item['likes'], item['reply_count'], now, now)
                inserted = db.execute('INSERT OR IGNORE INTO comments VALUES (?,?,?,?,?,?,?,?,?,?,?,?)', values).rowcount
                new_count += inserted
                if not inserted:
                    db.execute('''UPDATE comments SET root_id=?,reply_to_id=?,reply_to_user=?,nickname=?,text=?,created_at=?,likes=?,
                                  platform_reply_count=?,last_saved_at=? WHERE work_id=? AND id=?''',
                               (*values[2:10], now, work_id, item['id']))
                for index, asset in enumerate(item['attachments']):
                    asset_id = hashlib.sha256(f"{work_id}\0{item['id']}\0{index}".encode()).hexdigest()[:32]
                    db.execute('''INSERT INTO comment_assets(id,work_id,comment_id,kind,source_url,status,error) VALUES (?,?,?,?,?,?,?)
                                  ON CONFLICT(id) DO UPDATE SET
                                  kind=CASE WHEN comment_assets.status='saved' THEN comment_assets.kind ELSE excluded.kind END,
                                  source_url=CASE WHEN comment_assets.status='saved' AND excluded.source_url='' THEN comment_assets.source_url ELSE excluded.source_url END,
                                  status=CASE WHEN comment_assets.status='saved' THEN 'saved'
                                              WHEN comment_assets.source_url!=excluded.source_url OR comment_assets.kind!=excluded.kind THEN excluded.status
                                              WHEN comment_assets.status='missing' AND excluded.status='pending' THEN 'pending' ELSE comment_assets.status END,
                                  refresh_pending=CASE WHEN comment_assets.status='saved' AND excluded.status!='pending' THEN 0
                                      WHEN comment_assets.status='saved' AND (comment_assets.source_url!=excluded.source_url OR comment_assets.kind!=excluded.kind OR comment_assets.error!='') THEN 1
                                      ELSE comment_assets.refresh_pending END,
                                  error=CASE WHEN comment_assets.status='saved' AND excluded.status!='pending' THEN '新图片暂不支持，已保留本地副本'
                                             WHEN comment_assets.status='saved' THEN comment_assets.error
                                             WHEN comment_assets.source_url!=excluded.source_url OR comment_assets.kind!=excluded.kind THEN excluded.error
                                             WHEN comment_assets.status='missing' AND excluded.status='pending' THEN '' ELSE comment_assets.error END''',
                               (asset_id, work_id, item['id'], asset['kind'], asset['source_url'], asset['status'], asset['error']))
            db.execute("UPDATE comment_jobs SET checkpoint=?,requests=requests+1,new_comments=new_comments+?,active_seconds=active_seconds+?,integrity='partial',saved_at=?,platform_total=COALESCE(?,platform_total),updated_at=? WHERE work_id=? AND token=?",
                       (json.dumps(checkpoint), new_count, elapsed, now, platform_total, now, work_id, token))
            return True

    def comment_next_asset(self, work_id):
        with self.connect() as db:
            row = db.execute("SELECT * FROM comment_assets WHERE work_id=? AND (status='pending' OR refresh_pending=1) ORDER BY rowid LIMIT 1", (work_id,)).fetchone()
        return dict(row) if row else None

    def comment_commit_asset(self, work_id, token, asset_id, result, elapsed, error=''):
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            job = db.execute('SELECT token,operation FROM comment_jobs WHERE work_id=?', (work_id,)).fetchone()
            if not job or job['token'] != token or job['operation'] not in ('running', 'stopped'):
                return False
            db.execute('''UPDATE comment_assets SET
                       status=CASE WHEN ? AND status='saved' THEN status WHEN ? THEN 'missing' ELSE 'saved' END,
                       relative_path=CASE WHEN ? AND status='saved' THEN relative_path ELSE ? END,
                       sha256=CASE WHEN ? AND status='saved' THEN sha256 ELSE ? END,
                       bytes=CASE WHEN ? AND status='saved' THEN bytes ELSE ? END,
                       error=CASE WHEN ? AND status='saved' THEN '图片更新失败，已保留本地副本，可继续保存' ELSE ? END,
                       refresh_pending=0 WHERE id=? AND work_id=? AND (status='pending' OR refresh_pending=1)''',
                       (bool(error), bool(error), bool(error), result.get('relative_path', ''), bool(error), result.get('sha256', ''),
                        bool(error), result.get('bytes', 0), bool(error), error, asset_id, work_id))
            db.execute('UPDATE comment_jobs SET active_seconds=active_seconds+?,asset_bytes=asset_bytes+?,saved_at=?,updated_at=? WHERE work_id=? AND token=?',
                       (elapsed, result.get('bytes', 0), stamp(), stamp(), work_id, token))
            return True

    def comment_end(self, work_id, token, operation, reason, finished=False, *, principal=None):
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            if principal is not None and not self.principal_active(principal, db=db):
                return None
            job = db.execute('SELECT token,operation FROM comment_jobs WHERE work_id=?', (work_id,)).fetchone()
            if not job or job['token'] != token or job['operation'] not in ('running', 'browser'):
                return
            missing = db.execute("SELECT 1 FROM comment_assets WHERE work_id=? AND (status!='saved' OR refresh_pending=1 OR error!='') LIMIT 1", (work_id,)).fetchone()
            integrity = 'finished-visible' if finished and not missing else 'partial'
            if finished and missing:
                old_image = db.execute("SELECT 1 FROM comment_assets WHERE work_id=? AND status='saved' AND error!='' LIMIT 1", (work_id,)).fetchone()
                reason = '部分图片更新失败，已保留本地副本，可继续保存' if old_image else '评论已保存，部分附件未保存或不受支持'
            db.execute('UPDATE comment_jobs SET operation=?,integrity=?,reason=?,updated_at=? WHERE work_id=? AND token=?',
                       (operation, integrity, reason, stamp(), work_id, token))

    def comment_browser_finish(self, work_id, token, *, principal=None):
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            if principal is not None and not self.principal_active(principal, db=db):
                return False
            job = self._comment_job(db.execute('SELECT * FROM comment_jobs WHERE work_id=?', (work_id,)).fetchone())
            if not job or job['token'] != token or job['operation'] != 'browser' or job['channel'] != 'browser':
                return False
            if not job['checkpoint']['root_done'] or job['checkpoint']['replies']:
                raise ValueError('评论尚未遍历完成')
            db.execute("UPDATE comment_jobs SET operation='queued',reason='',updated_at=? WHERE work_id=? AND token=?", (stamp(), work_id, token))
            return True

    def record_browse_history(self, items):
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            for item in items:
                existing = db.execute('SELECT work_id,url,viewed_at FROM browse_history WHERE event_id=?', (item['event_id'],)).fetchone()
                if existing and tuple(existing) != (item['work_id'], item['url'], item['viewed_at']):
                    raise ValueError('浏览记录标识冲突，请稍后重试')
                db.execute('''INSERT INTO browse_history(event_id,work_id,url,title,author_name,author_url,viewed_at,metadata_revision)
                              VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(event_id) DO UPDATE SET
                              title=COALESCE(NULLIF(excluded.title,''),browse_history.title),
                              author_name=COALESCE(NULLIF(excluded.author_name,''),browse_history.author_name),
                              author_url=COALESCE(NULLIF(excluded.author_url,''),browse_history.author_url),
                              metadata_revision=excluded.metadata_revision
                              WHERE excluded.metadata_revision > browse_history.metadata_revision''',
                           (item['event_id'], item['work_id'], item['url'], item['title'], item['author_name'],
                            item['author_url'], item['viewed_at'], item['metadata_revision']))
        return len(items)

    def browse_history(self, limit, before=None):
        with self.connect() as db:
            total = db.execute('SELECT COUNT(*) FROM browse_history').fetchone()[0]
            where = 'WHERE (viewed_at,event_id) < (?,?)' if before else ''
            args = (*before.split('|'), limit + 1) if before else (limit + 1,)
            rows = db.execute('SELECT * FROM browse_history ' + where +
                              ' ORDER BY viewed_at DESC,event_id DESC LIMIT ?', args).fetchall()
        items = [dict(row) for row in rows[:limit]]
        next_cursor = items[-1]['viewed_at'] + '|' + items[-1]['event_id'] if len(rows) > limit else None
        return {'items': items, 'total': total, 'next_cursor': next_cursor}

    def library(self, q="", author="", offset=0, limit=30, seed=None, ceiling=None, favorite=False):
        where, args = ["1=1"], []
        if favorite:
            where.append('id IN (SELECT work_id FROM favorites)')
        if q:
            where.append("(description LIKE ? OR author LIKE ? OR id=? OR id=(SELECT work_id FROM work_aliases WHERE id=?))")
            args.extend((f"%{q}%", f"%{q}%", q, q))
        if author:
            where.append("(author_id=? OR author=?)")
            args.extend((author, author))
        clause = " AND ".join(where)
        with self.connect() as db:
            total = db.execute("SELECT COUNT(*) FROM works WHERE " + clause, args).fetchone()[0]
            select='SELECT *,EXISTS(SELECT 1 FROM favorites WHERE work_id=works.id) AS favorite FROM works'
            if seed is not None and not q and not author and not favorite:
                maximum=db.execute('SELECT COALESCE(MAX(rowid),0) FROM works').fetchone()[0]
                ceiling=min(ceiling or maximum,maximum)
                rows=[]; cursor=offset
                if ceiling:
                    # 遍历索引行号的置换，避免对几十万作品全表随机排序。
                    start,step=random_work_permutation(seed,ceiling)
                    while len(rows)<limit and cursor<ceiling:
                        ids=[1+(start+i*step)%ceiling for i in range(cursor,min(cursor+limit-len(rows),ceiling))]
                        cursor+=len(ids)
                        found={r['rid']:r for r in db.execute(select.replace('SELECT *,','SELECT rowid AS rid,*,')+' WHERE rowid IN ('+','.join('?' for _ in ids)+')',ids)}
                        rows.extend(found[i] for i in ids if i in found)
                result={'next_offset':cursor,'ceiling':ceiling,'has_more':cursor<ceiling}
            else:
                rows=db.execute(select+' WHERE '+clause+' ORDER BY rowid DESC LIMIT ? OFFSET ?',(*args,limit,offset)).fetchall()
                result={'next_offset':offset+len(rows),'ceiling':None,'has_more':offset+len(rows)<total}
        items=[self.work_dict(row) for row in rows]
        for item in items:item.pop('rid',None)
        return {"items":items,"total":total,**result}

    def author_history(self):
        authors={a['url']:{**a,'registered':True} for a in self.authors()}
        with self.connect() as db:
            tasks=db.execute("SELECT * FROM tasks WHERE kind='author' ORDER BY created_at DESC,rowid DESC").fetchall()
        for row in tasks:
            task=self.task_dict(row);url=task['link']
            if url not in authors:
                authors[url]={'id':hashlib.sha256(url.encode()).hexdigest()[:16],'url':url,'name':'博主信息待获取','enabled':False,'interval_minutes':1440,'last_checked':task['updated_at'],'next_check':0,'last_error':'','registered':False}
            entry=authors[url]
            if 'last_task' not in entry:
                entry['last_task']=task['status']
                if task['preview'] and not entry['registered']:entry['name']=task['preview'][0].get('nickname') or entry['name']
                if task['status']=='failed':entry['last_error']=task['message']
        return sorted(authors.values(),key=lambda a:not a['enabled'])

    def confirm_author_identity(self, sec_uid):
        with self.connect() as db:
            db.execute('INSERT OR IGNORE INTO verified_author_profiles VALUES (?)', (sec_uid,))

    def confirmed_author_identities(self, targets):
        if not targets:
            return set()
        with self.connect(read_only=True) as db:
            confirmed = {row[0] for row in db.execute("""SELECT sec_uid FROM verified_author_profiles
                WHERE sec_uid IN (SELECT value FROM json_each(?))""", (json.dumps(sorted(targets)),))}
            for target in targets - confirmed:
                rows = db.execute("""SELECT id,files,metadata FROM works
                    WHERE author_id=? AND id NOT GLOB 'legacy-*'""", (target,))
                if any((evidence := extract_author_evidence(*row)) and evidence.sec_uid == target for row in rows):
                    confirmed.add(target)
        return confirmed

    def known_author_name(self, url):
        with self.connect() as db:
            row = db.execute("SELECT name FROM authors WHERE url=? AND name NOT IN ('','待获取作者','博主信息待获取')", (url,)).fetchone()
            if not row:
                row = db.execute("""SELECT json_extract(s.preview,'$[0].nickname') AS name FROM tasks t
                    JOIN task_preview_summary s ON s.id=t.id WHERE t.kind='author' AND t.link=?
                    AND name IS NOT NULL AND name!='' ORDER BY t.created_at DESC,t.rowid DESC LIMIT 1""", (url,)).fetchone()
            return row[0] if row else ''

    def fill_author_name(self, name, *, task_ids=(), author_ids=()):
        with self.connect() as db:
            db.executemany("UPDATE tasks SET preview=?,updated_at=? WHERE id=? AND kind='author' AND preview='[]'",
                           [(json.dumps([{'nickname': name}], ensure_ascii=False), stamp(), task_id) for task_id in task_ids])
            db.executemany("UPDATE authors SET name=? WHERE id=? AND name IN ('','待获取作者','博主信息待获取')",
                           [(name, author_id) for author_id in author_ids])

    def save_author(self, author_id, url, name="", enabled=False, interval_minutes=129600):
        with self.connect() as db:
            old = db.execute("SELECT id FROM authors WHERE url=?", (url,)).fetchone()
            if old:
                author_id = old[0]
            db.execute("INSERT INTO authors(id,name,url,enabled,interval_minutes) VALUES(?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET name=CASE WHEN excluded.name='待获取作者' THEN authors.name ELSE excluded.name END,enabled=excluded.enabled,interval_minutes=excluded.interval_minutes,next_check=0,schedule_until=0",
                       (author_id, name or "待获取作者", url, int(enabled), interval_minutes))
        return self.author(author_id)

    def authors(self, *, due_at=None):
        query = "SELECT * FROM authors"
        args = ()
        if due_at is not None:
            query += " WHERE enabled != 0 AND next_check <= ?"
            args = (due_at,)
        with self.connect() as db:
            rows = [dict(r) for r in db.execute(query + " ORDER BY rowid DESC", args)]
        return [self._author_dict(row) for row in rows]

    @staticmethod
    def _author_dict(row):
        if not row:
            return None
        return dict(row) | {name: bool(row[name]) for name in ('enabled', 'starred', 'favorite')}

    def author(self, author_id):
        with self.connect() as db:
            return self._author_dict(db.execute('SELECT * FROM authors WHERE id=?', (author_id,)).fetchone())

    def author_by_url(self, url):
        with self.connect() as db:
            return self._author_dict(db.execute('SELECT * FROM authors WHERE url=?', (url,)).fetchone())

    def patch_author(self, author_id, **values):
        if not values or not set(values) <= {"enabled", "interval_minutes", "name", "last_checked", "next_check", "last_error", "last_result", "starred", "favorite", "schedule_until"}:
            raise ValueError("博主更新字段无效")
        with self.connect() as db:
            db.execute("UPDATE authors SET " + ",".join(f"{key}=?" for key in values) + " WHERE id=?", (*values.values(), author_id))
        return self.author(author_id)

    def due_authors(self):
        return self.authors(due_at=time.time())

    @staticmethod
    def _author_schedule(author, now, reset=False):
        start = now + 60 if reset else max(now + 60, author['schedule_until'])
        end = period_end(start, author['interval_minutes'])
        return random_daytime(start, end), end

    def mark_author_scheduled(self, author_id, reset=False):
        author = self.author(author_id)
        if author:
            next_check, end = self._author_schedule(author, time.time(), reset)
            self.patch_author(author_id, next_check=next_check, schedule_until=end)

    def _next_unblocked_author(self, db, queue):
        if not queue.open or self._media_due(db, queue, author_only=True):
            return None
        due = db.execute("SELECT * FROM authors WHERE enabled!=0 AND next_check<=? ORDER BY next_check,rowid",
                         (queue.now,))
        first = due.fetchone()
        if not first:
            return None
        open_ids, open_links, open_targets = set(), set(), set()
        for task in db.execute(f"SELECT author_id,link FROM tasks WHERE kind='author' AND status IN {OPEN_TASK_STATES}"):
            open_ids.add(task['author_id'])
            open_links.add(task['link'])
            target = author_target_id(task['link'])
            if target:
                open_targets.add(target)
        for author in chain((first,), due):
            if (author['id'] not in open_ids and author['url'] not in open_links
                    and author_target_id(author['url']) not in open_targets):
                return author
        return None

    def enqueue_due_author(self, now):
        with self.connect() as db:
            if not self._next_unblocked_author(db, self._queue_state(db, now)):
                return
            db.execute('BEGIN IMMEDIATE')
            queue = self._queue_state(db, now)
            author = self._next_unblocked_author(db, queue)
            if author:
                self._insert_task(db, author['url'], 'author', queue, author_id=author['id'],
                                  subscription_origin=True)
                next_check, end = self._author_schedule(author, now)
                db.execute("UPDATE authors SET next_check=?,schedule_until=? WHERE id=?", (next_check, end, author['id']))

    def migrate_subscription_schedule(self):
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            if db.execute("SELECT 1 FROM settings WHERE key='quarterly_schedule_v1'").fetchone():
                return
            now = time.time() + 60
            end = period_end(now, 129600)
            for row in db.execute('SELECT id FROM authors').fetchall():
                db.execute('UPDATE authors SET interval_minutes=129600,next_check=?,schedule_until=? WHERE id=?',
                           (random_daytime(now, end), end, row['id']))
            db.execute("INSERT INTO settings VALUES ('quarterly_schedule_v1','true')")
            db.execute("INSERT INTO settings VALUES ('interval_minutes','129600') ON CONFLICT(key) DO UPDATE SET value='129600'")

    def stats(self):
        with self.connect() as db:
            return {table: db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] for table in ("works", "tasks", "authors")}
