"""Rebuildable search/identity index. Readers must gate on the same main snapshot as their final query."""
import json
import math
import os
import re
import sqlite3
import stat
import threading
import time
from contextlib import closing, contextmanager
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import NamedTuple

from .legacy import IMAGE
from .store import _legacy_created
from .library_authors import (author_candidate_rowids, clear_author_evidence, create_author_schema,
                              extract_author_evidence, parse_author_key, replace_author_evidence)

__all__ = ['CatalogIndex', 'CandidatePage', 'required_like_fragment']

_APP_ID = 0x43524958
_INDEX_VERSION = 3
_BATCH_MAX = 500
_SIDECARS = ('', '-journal', '-wal', '-shm')
_RETRY_SECONDS = 300
_CORRUPT_CODES = (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB)
_MAIN_OBJECTS = ('catalog_index_clock', 'catalog_index_changes', 'catalog_index_works_insert',
                 'catalog_index_works_update', 'catalog_index_works_delete', 'catalog_index_works_replace')
_FIELDS = ('id', 'description', 'author', 'files', 'metadata', 'type', 'created_at')
MEDIA_KINDS = {'video': ('视频', 'video'), 'images': ('图集', '实况', 'images', 'image', 'live')}
_GALLERY_ASSETS = 'work_rowid,author_key,duration_s,image_count,cover_index,alias_eligible'
GALLERY_SORTS = {
    'newest': ('work_rowid', 'DESC'),
    'duration_desc': ('duration_s', 'DESC'),
    'title_asc': ('title_key', 'ASC'),
}
_LOWER_ASCII = str.maketrans('ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz')
_WORK_SELECT = 'SELECT rowid,' + ','.join(_FIELDS) + ' FROM main.works'


def _gallery_schema(db):
    db.execute("""CREATE TABLE catalog_gallery (
        work_rowid INTEGER PRIMARY KEY, media_type TEXT NOT NULL, title_key TEXT NOT NULL,
        duration_s NUMERIC NOT NULL, image_count INTEGER NOT NULL, cover_index INTEGER,
        alias_eligible INTEGER NOT NULL, author_key TEXT, author_name TEXT NOT NULL,
        created_at TEXT, created_order REAL)""")
    for sort, (column, direction) in GALLERY_SORTS.items():
        order = f'{column} {direction}'
        if sort != 'newest':
            order += f',work_rowid {direction}'
            db.execute(f'CREATE INDEX catalog_gallery_{sort} ON catalog_gallery({order})')
        db.execute(f'CREATE INDEX catalog_gallery_media_{sort} ON catalog_gallery(media_type,{order})')
    db.execute("""CREATE INDEX catalog_gallery_by_author ON catalog_gallery(author_key,created_order DESC,work_rowid DESC)
        WHERE author_key IS NOT NULL""")
    db.execute("""CREATE INDEX catalog_gallery_by_name ON catalog_gallery(author_name COLLATE NOCASE,author_key)
        WHERE author_key IS NOT NULL""")


def _created_order(value):
    try:
        # The importer and downloader write local time, while Store's fallback includes an offset.
        return datetime.fromisoformat(value).timestamp()
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _duration(metadata):
    seconds = metadata.get('duration_s')
    if type(seconds) in (int, float) and 0 <= seconds <= 2**63 - 1 and math.isfinite(seconds):
        return seconds
    duration = metadata.get('duration')
    if isinstance(duration, str) and re.fullmatch(r'[0-9]{1,5}:[0-5][0-9]:[0-5][0-9]', duration):
        hours, minutes, seconds = map(int, duration.split(':'))
        return hours * 3600 + minutes * 60 + seconds
    return -1


def _gallery_assets(work_id, files_json, metadata_json, kind, evidence):
    try:
        files = json.loads(files_json)
    except (TypeError, ValueError, RecursionError):
        files = None
    images = [i for i, file in enumerate(files) if isinstance(file, str)
              and PurePosixPath(file).suffix.lower() in IMAGE | {'.heic'}] if isinstance(files, list) else []
    first = files[0] if isinstance(files, list) and files else None
    alias_eligible = work_id.startswith('legacy-') and isinstance(first, str) and bool(_legacy_created(first))
    duration = -1
    if kind in MEDIA_KINDS['video']:
        try:
            metadata = json.loads(metadata_json)
        except (TypeError, ValueError, RecursionError):
            metadata = None
        if isinstance(metadata, dict):
            duration = _duration(metadata)
    key = (f'sec_uid:{evidence.sec_uid}' if evidence.sec_uid else f'uid:{evidence.uid}') if evidence else None
    return key, duration, len(images), images[0] if images else None, alias_eligible


def gallery_assets(db, rowids, cached):
    marks = ','.join('?' for _ in rowids)
    if cached:
        return {row[0]: tuple(row)[1:] for row in db.execute(
            f'SELECT {_GALLERY_ASSETS} FROM libcache.catalog_gallery WHERE work_rowid IN ({marks})', rowids)}
    # During backfill only the requested page needs JSON, and large unrelated metadata stays in SQLite.
    raw = "CASE WHEN json_valid(metadata) THEN metadata ELSE '{}' END"
    fields = ('id', 'uid', 'sec_uid', 'duration_s', 'duration')
    fields_sql = ','.join(f"'{key}',({raw}) -> '$.{key}'" for key in fields)
    metadata = f"""json_patch(json_object({fields_sql}),
        CASE WHEN json_type(({raw}),'$._legacy_scan') IS NULL THEN '{{}}' ELSE '{{"_legacy_scan":1}}' END)"""
    rows = db.execute(f'SELECT rowid,id,files,{metadata},type FROM works WHERE rowid IN ({marks})', rowids)
    return {rid: _gallery_assets(work_id, files, meta, kind, extract_author_evidence(work_id, files, meta))
            for rid, work_id, files, meta, kind in rows}


class CandidatePage(NamedTuple):
    ready: bool
    rowids: tuple[int, ...] = ()
    has_more: bool = False
    reason: str = ''


class _State(NamedTuple):
    generation: str
    schema_version: int
    consumed_seq: int
    snapshot_seq: int
    cursor: int | None
    ceiling: int | None
    complete: bool
    fts: bool


class _ForeignIndex(ValueError):
    pass


class _IndexBudgetExceeded(Exception):
    pass


def required_like_fragment(pattern: str) -> str | None:
    """Extract a necessary literal from a SQLite LIKE pattern without an ESCAPE clause."""
    if not isinstance(pattern, str):
        return None
    # SQLite LIKE stops reading the pattern at NUL. MATCH uses a quoted phrase, not LIKE syntax.
    fragment = max(re.split(r'[%_]', pattern.partition('\x00')[0]), key=len)
    return fragment[:128] if len(fragment) >= 3 else None


def _integer_env(name, default, low, high):
    try:
        value = int(os.getenv(name, default))
    except ValueError:
        return default
    return value if low <= value <= high else default


def _sqlite_code(error):
    return getattr(error, 'sqlite_errorcode', 0) & 0xff


def _record_change(old, new):
    # Sequence and pruning are part of the works transaction, including on 1.4.13.
    return f"""UPDATE catalog_index_clock SET revision=revision+1 WHERE id=1;
        INSERT INTO catalog_index_changes
            SELECT revision,{old},{new} FROM catalog_index_clock WHERE id=1;
        DELETE FROM catalog_index_changes
            WHERE seq<=(SELECT revision-capacity FROM catalog_index_clock WHERE id=1);"""


def _hooks():
    relevant = ' OR '.join(f'OLD.{field} IS NOT NEW.{field}' for field in _FIELDS)
    return (
        ('catalog_index_works_insert', 'AFTER INSERT', '', 'NULL', 'NEW.rowid'),
        ('catalog_index_works_update', 'AFTER UPDATE', f'WHEN OLD.rowid IS NOT NEW.rowid OR {relevant}',
         'OLD.rowid', 'NEW.rowid'),
        ('catalog_index_works_delete', 'AFTER DELETE', '', 'OLD.rowid', 'NULL'),
        # REPLACE's implicit delete need not fire DELETE triggers when recursive_triggers is off.
        ('catalog_index_works_replace', 'BEFORE INSERT', 'WHEN EXISTS (SELECT 1 FROM works WHERE id=NEW.id)',
         '(SELECT rowid FROM works WHERE id=NEW.id)', 'NULL'),
    )


class CatalogIndex:
    """One worker per Store lifecycle. The files are independent of the application schema."""

    def __init__(self, main_path: str | Path, *, index_path: str | Path | None = None,
                 fts_enabled: bool | None = None, batch_size: int = 500,
                 change_capacity: int | None = None, max_bytes: int | None = None,
                 poll_interval: float = 0.75):
        self.main_path = Path(main_path).resolve()
        self.index_path = (Path(index_path) if index_path is not None
                           else self.main_path.with_name('search_index.sqlite3')).absolute()
        main_files = {Path(str(self.main_path) + suffix) for suffix in _SIDECARS}
        if any(Path(str(self.index_path) + suffix).resolve() in main_files for suffix in _SIDECARS):
            raise ValueError('旁库不能与主库或其附属文件重叠')
        self.fts_enabled = (os.getenv('APP_CATALOG_FTS', '1').strip().lower() not in {'0', 'false', 'off', 'no'}
                            if fts_enabled is None else fts_enabled)
        self.change_capacity = (_integer_env('APP_CATALOG_CHANGE_CAPACITY', 65536, 1, 1_000_000)
                                if change_capacity is None else change_capacity)
        self.max_bytes = (_integer_env('APP_CATALOG_INDEX_MAX_BYTES', 512 * 1024**2, 4096, 1 << 40)
                          if max_bytes is None else max_bytes)
        if not 1 <= batch_size <= _BATCH_MAX or self.change_capacity < 1 or self.max_bytes < 4096 or poll_interval <= 0:
            raise ValueError('无效的旁库批量、容量或轮询间隔')
        self.batch_size = batch_size
        self.poll_interval = poll_interval
        self._fts_supported = None
        self._fts_retry_at = self._gallery_retry_at = self._retry_at = 0.0
        self._last_author_rebuild = float("-inf")
        self._fts_reason = ''
        self._worker_reason = ''
        self._lifecycle = threading.Lock()
        self._writer = threading.Lock()
        self._stopped = threading.Event()
        self._broken = threading.Event()
        self._thread = None

    @staticmethod
    def _connect(path, mode, timeout=0.15):
        return sqlite3.connect(path.as_uri() + f'?mode={mode}', uri=True, timeout=timeout, isolation_level=None)

    def _validate_side_paths(self):
        for suffix in _SIDECARS:
            path = Path(str(self.index_path) + suffix)
            try:
                info = path.lstat()
                if info.st_nlink > 1 or not stat.S_ISREG(info.st_mode):
                    raise _ForeignIndex('旁库路径不是独占文件')
            except FileNotFoundError:
                pass

    @staticmethod
    def _probe_fts():
        with closing(sqlite3.connect(':memory:')) as db:
            try:
                db.execute("CREATE VIRTUAL TABLE probe USING fts5(value, tokenize='trigram')")
                db.execute("INSERT INTO probe VALUES ('甲乙丙ABC')")
                return db.execute("SELECT 1 FROM probe WHERE probe MATCH '乙丙a'").fetchone() == (1,)
            except sqlite3.Error:
                return False

    def ensure_main_hooks(self) -> bool:
        """Install only core-SQL bookkeeping, without rewriting works or requiring FTS."""
        def inspect(db):
            found = db.execute(
                "SELECT COUNT(*) FROM main.sqlite_schema WHERE name IN (?,?,?,?,?,?)", _MAIN_OBJECTS).fetchone()[0]
            if found != len(_MAIN_OBJECTS):
                return None
            trigger = db.execute("SELECT sql FROM main.sqlite_schema WHERE name='catalog_index_works_update'").fetchone()[0]
            if any(f'OLD.{field} IS NOT NEW.{field}' not in trigger for field in _FIELDS):
                return None
            return db.execute('SELECT capacity FROM main.catalog_index_clock WHERE id=1').fetchone()

        try:
            with closing(self._connect(self.main_path, 'rw')) as db, db:
                if inspect(db) == (self.change_capacity,):
                    return True
                db.execute('BEGIN IMMEDIATE')
                clock = inspect(db)
                if clock is None:
                    db.execute("""CREATE TABLE IF NOT EXISTS catalog_index_clock (
                        id INTEGER PRIMARY KEY CHECK(id=1), generation TEXT NOT NULL,
                        revision INTEGER NOT NULL, capacity INTEGER NOT NULL)""")
                    db.execute("""CREATE TABLE IF NOT EXISTS catalog_index_changes (
                        seq INTEGER PRIMARY KEY, old_rowid INTEGER, new_rowid INTEGER)""")
                    db.execute('DELETE FROM catalog_index_changes')
                    db.execute('INSERT OR REPLACE INTO catalog_index_clock VALUES (1,lower(hex(randomblob(16))),0,?)',
                               (self.change_capacity,))
                    for name, event, when, old, new in _hooks():
                        db.execute(f'DROP TRIGGER IF EXISTS {name}')
                        db.execute(f'CREATE TRIGGER {name} {event} ON works {when} '
                                   f'BEGIN {_record_change(old, new)} END')
                elif clock != (self.change_capacity,):
                    db.execute('UPDATE catalog_index_clock SET capacity=? WHERE id=1', (self.change_capacity,))
                    db.execute('DELETE FROM catalog_index_changes WHERE seq<='
                               '(SELECT revision-capacity FROM catalog_index_clock WHERE id=1)')
            return True
        except (sqlite3.Error, OSError):
            return False

    def start(self) -> None:
        """Start asynchronous backfill/catch-up. Main storage can be used immediately."""
        with self._lifecycle:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stopped.clear()
            self._thread = threading.Thread(target=self._run, name='cloudrift-catalog-index', daemon=True)
            self._thread.start()

    def stop(self, timeout: float | None = 5.0) -> None:
        """Request shutdown and wait for the current short batch (or until timeout)."""
        with self._lifecycle:
            self._stopped.set()
            if self._thread is not None:
                self._thread.join(timeout)

    def _run(self):
        while not self._stopped.is_set():
            changed = self.sync_once()
            self._stopped.wait(min(0.01, self.poll_interval) if changed else self.poll_interval)

    @contextmanager
    def _main_snapshot(self, main_db):
        if main_db is not None:
            if not main_db.in_transaction:
                raise ValueError('main_db requires an explicit read transaction')
            yield main_db
        else:
            with closing(self._connect(self.main_path, 'ro')) as db, db:
                db.execute('BEGIN')
                yield db

    @staticmethod
    def _source(db):
        row = db.execute('SELECT generation,revision,capacity FROM main.catalog_index_clock WHERE id=1').fetchone()
        if row is None:
            raise sqlite3.OperationalError('missing catalog index clock')
        return row[0], db.execute('PRAGMA main.schema_version').fetchone()[0], row[1], row[2]

    @staticmethod
    def _owner(db, *, initialize=False, allow_empty=False):
        app_id = db.execute('PRAGMA application_id').fetchone()[0]
        if app_id == _APP_ID:
            return
        if not (initialize or allow_empty) or app_id or db.execute('SELECT 1 FROM sqlite_schema LIMIT 1').fetchone():
            raise _ForeignIndex('旁库路径已被其他数据库使用')
        if initialize:
            db.execute(f'PRAGMA application_id={_APP_ID}')

    @staticmethod
    def _state(db, schema='main'):
        row = db.execute(f"""SELECT generation,schema_version,consumed_seq,snapshot_seq,scan_cursor,scan_ceiling,complete,fts
            FROM {schema}.catalog_index_state WHERE id=1""").fetchone()
        return _State(*row) if row else None

    @contextmanager
    def _side_snapshot(self):
        self._validate_side_paths()
        if not self.index_path.exists():
            raise FileNotFoundError(self.index_path)
        if self.index_path.stat().st_size > self.max_bytes:
            raise _IndexBudgetExceeded
        with closing(self._connect(self.index_path, 'ro', 0.05)) as db, db:
            db.execute('BEGIN')
            self._owner(db)
            if db.execute('PRAGMA user_version').fetchone()[0] != _INDEX_VERSION:
                self._broken.set()
                raise sqlite3.OperationalError('index upgrade pending')
            yield db

    @staticmethod
    def _has_gallery(db, schema='main'):
        return db.execute(f"SELECT 1 FROM {schema}.sqlite_schema WHERE name='catalog_gallery'").fetchone() is not None

    def attach_gallery(self, db):
        """Attach once per short-lived read-only request and pin it to the same main revision."""
        try:
            source = self._source(db)
        except (sqlite3.Error, OSError, ValueError):
            return 'main_snapshot_unavailable'
        if self._broken.is_set():
            return 'rebuilding'
        timeout = db.execute('PRAGMA busy_timeout').fetchone()[0]
        try:
            self._validate_side_paths()
            if self.index_path.stat().st_size > self.max_bytes:
                raise _IndexBudgetExceeded
            db.execute('PRAGMA busy_timeout=50')
            db.execute('ATTACH DATABASE ? AS libcache', (self.index_path.as_uri() + '?mode=ro',))
            if db.execute('PRAGMA libcache.application_id').fetchone()[0] != _APP_ID:
                raise _ForeignIndex
            if db.execute('PRAGMA libcache.user_version').fetchone()[0] != _INDEX_VERSION:
                self._broken.set()
                return 'rebuilding'
            reason = self._readiness(self._state(db, 'libcache'), source)
            return reason or ('' if self._has_gallery(db, 'libcache') else 'index_budget')
        except (sqlite3.Error, OSError, _ForeignIndex, _IndexBudgetExceeded) as error:
            return self._side_read_error(error)
        finally:
            db.execute(f'PRAGMA busy_timeout={timeout}')

    @staticmethod
    def _readiness(state, source):
        if state is None or not state.complete:
            return 'building'
        if (state.generation, state.schema_version, state.consumed_seq) != source[:3] or state.snapshot_seq != source[2]:
            return 'stale'
        return ''

    def status(self, *, main_db: sqlite3.Connection | None = None) -> dict:
        source = state = None
        reason = ''
        try:
            with self._main_snapshot(main_db) as db:
                source = self._source(db)
        except (sqlite3.Error, OSError, ValueError):
            reason = 'main_snapshot_unavailable'
        if source is not None:
            if self._broken.is_set():
                reason = 'rebuilding'
            else:
                try:
                    with self._side_snapshot() as side:
                        state = self._state(side)
                        reason = self._readiness(state, source)
                except (sqlite3.Error, OSError, _ForeignIndex, _IndexBudgetExceeded) as error:
                    reason = self._side_read_error(error)
        fts_reason = self._fts_unavailable()
        return {
            'running': self._thread is not None and self._thread.is_alive(),
            'fts_enabled': self.fts_enabled,
            'fts_supported': self._fts_supported,
            'fts_ready': not (reason or fts_reason) and bool(state and state.fts),
            'authors_ready': not reason,
            'reason': reason or self._worker_reason,
            'fts_reason': fts_reason or reason or ('' if state and state.fts else 'building'),
            'main_seq': source[2] if source else None,
            'indexed_seq': state.consumed_seq if state else None,
            'data_snapshot_seq': state.snapshot_seq if state else None,
            'backfill_rowid': state.cursor if state else None,
            'backfill_ceiling': state.ceiling if state else None,
        }

    def _fts_unavailable(self):
        if not self.fts_enabled:
            return 'fts_disabled'
        if self._fts_supported is None:
            return 'fts_not_probed'
        if not self._fts_supported:
            return 'fts_unsupported'
        return self._fts_reason

    def _side_read_error(self, error):
        if isinstance(error, _IndexBudgetExceeded):
            return 'index_budget'
        if isinstance(error, _ForeignIndex):
            return 'index_path_in_use'
        if isinstance(error, FileNotFoundError):
            return 'index_missing'
        if _sqlite_code(error) in (*_CORRUPT_CODES, sqlite3.SQLITE_ERROR):
            self._broken.set()
            return 'rebuilding'
        return 'index_unavailable'

    def _candidates(self, query, *, main_db, limit, before_rowid, fts):
        if type(limit) is not int or not 1 <= limit <= _BATCH_MAX:
            raise ValueError(f'候选上限须在 1 到 {_BATCH_MAX} 之间')
        if before_rowid is not None and (type(before_rowid) is not int or not -(1 << 63) <= before_rowid < (1 << 63)):
            raise ValueError('候选游标须为 SQLite rowid')
        if self._broken.is_set():
            return CandidatePage(False, reason='rebuilding')
        try:
            with self._main_snapshot(main_db) as main:
                source = self._source(main)
                try:
                    with self._side_snapshot() as side:
                        state = self._state(side)
                        reason = self._readiness(state, source)
                        if reason or (fts and not state.fts):
                            return CandidatePage(False, reason=reason or 'building')
                        rows = query(side, limit + 1)
                        return CandidatePage(True, rows[:limit], len(rows) > limit)
                except (sqlite3.Error, OSError, _ForeignIndex, _IndexBudgetExceeded) as error:
                    return CandidatePage(False, reason=self._side_read_error(error))
        except (sqlite3.Error, OSError, ValueError):
            return CandidatePage(False, reason='main_snapshot_unavailable')

    def fts_candidates(self, like_pattern: str, *, before_rowid: int | None = None, limit: int = 500,
                       main_db: sqlite3.Connection | None = None) -> CandidatePage:
        """Recall only. Recheck the old LIKE and handle exact IDs/aliases separately in the same main_db."""
        reason = self._fts_unavailable()
        fragment = required_like_fragment(like_pattern)
        if reason or not fragment:
            return CandidatePage(False, reason=reason or 'no_trigram')
        phrase = '"' + fragment.replace('"', '""') + '"'
        bound = '' if before_rowid is None else ' AND rowid<?'
        params = (phrase,) if before_rowid is None else (phrase, before_rowid)

        def fetch(db, cap):
            return tuple(row[0] for row in db.execute(
                f'SELECT rowid FROM catalog_fts WHERE catalog_fts MATCH ?{bound} ORDER BY rowid DESC LIMIT ?',
                (*params, cap)))

        return self._candidates(fetch, main_db=main_db, limit=limit, before_rowid=before_rowid, fts=True)

    def author_candidates(self, author_key: str, *, before_rowid: int | None = None, limit: int = 500,
                          main_db: sqlite3.Connection | None = None) -> CandidatePage:
        """Ready=False means the identity index cannot be used, not that the author has no works."""
        if parse_author_key(author_key) is None:
            return CandidatePage(False, reason='invalid_author_key')
        return self._candidates(lambda db, cap: author_candidate_rowids(
            db, author_key, before_rowid=before_rowid, limit=cap),
            main_db=main_db, limit=limit, before_rowid=before_rowid, fts=False)

    def _discard_side(self):
        self._validate_side_paths()
        if self.index_path.exists():
            try:
                with closing(self._connect(self.index_path, 'ro')) as db:
                    self._owner(db, allow_empty=True)
            except sqlite3.Error as error:
                if _sqlite_code(error) not in _CORRUPT_CODES:
                    raise
        for suffix in _SIDECARS:
            Path(str(self.index_path) + suffix).unlink(missing_ok=True)

    def sync_once(self) -> bool:
        """Run one checkpointed batch, returning whether progress was made. Safe for offline tooling."""
        with self._writer:
            now = time.monotonic()
            if now < self._retry_at:
                return False
            if not self.ensure_main_hooks():
                self._worker_reason = 'main_hooks_unavailable'
                return False
            if self.fts_enabled and self._fts_supported is None:
                self._fts_supported = self._probe_fts()
            want_fts = self.fts_enabled and self._fts_supported and now >= self._fts_retry_at
            want_gallery = now >= self._gallery_retry_at
            try:
                if self._broken.is_set():
                    self._discard_side()
                    self._broken.clear()
                changed = self._sync_batch(bool(want_fts), want_gallery)
                self._worker_reason = ''
                if want_fts:
                    self._fts_reason = ''
                return changed
            except (sqlite3.Error, OSError, _ForeignIndex, _IndexBudgetExceeded) as error:
                if isinstance(error, _IndexBudgetExceeded) or _sqlite_code(error) == sqlite3.SQLITE_FULL:
                    self._worker_reason = 'index_budget'
                    if want_fts:
                        self._fts_retry_at = now + _RETRY_SECONDS
                        self._fts_reason = 'index_budget'
                    elif want_gallery:
                        self._gallery_retry_at = now + _RETRY_SECONDS
                    elif now - self._last_author_rebuild < _RETRY_SECONDS:
                        self._retry_at = now + _RETRY_SECONDS
                    else:
                        self._last_author_rebuild = now
                    self._broken.set()
                    try:
                        self._discard_side()
                        self._broken.clear()
                        return now >= self._retry_at
                    except (sqlite3.Error, OSError, _ForeignIndex):
                        return False
                self._worker_reason = self._side_read_error(error)
                return False

    def _changes(self, main, source, state):
        count = min(source[2] - state.consumed_seq, self.batch_size)
        if count == 0:
            return {}
        log = main.execute("""SELECT seq,old_rowid,new_rowid FROM main.catalog_index_changes
            WHERE seq>? AND seq<=? ORDER BY seq LIMIT ?""", (state.consumed_seq, source[2], count)).fetchall()
        if len(log) != count or log[0][0] != state.consumed_seq + 1 or log[-1][0] != state.consumed_seq + count:
            return None
        dirty = dict.fromkeys(rid for event in log for rid in event[1:] if rid is not None)
        keys = tuple(dirty)
        for start in range(0, len(keys), _BATCH_MAX):
            group = keys[start:start + _BATCH_MAX]
            marks = ','.join('?' for _ in group)
            dirty.update((row[0], row) for row in main.execute(f'{_WORK_SELECT} WHERE rowid IN ({marks})', group))
        return dirty

    def _read_batch(self, main, state, want_fts):
        source = self._source(main)
        generation, cookie, revision, capacity = source
        reset = (state is None or (state.generation, state.schema_version) != source[:2]
                 or not state.consumed_seq <= state.snapshot_seq <= revision
                 or revision - state.consumed_seq > capacity or (want_fts and not state.fts))
        changes = {} if reset else self._changes(main, source, state)
        if reset or changes is None:
            reset = True
            ceiling = main.execute('SELECT MAX(rowid) FROM main.works').fetchone()[0]
            state = _State(generation, cookie, revision, revision, None, ceiling, ceiling is None, want_fts)
            changes = {}
        cursor, complete = state.cursor, state.complete
        scanned = []
        if not complete:
            after = '' if cursor is None else ' AND rowid>?'
            params = (state.ceiling,) if cursor is None else (state.ceiling, cursor)
            scanned = main.execute(f'{_WORK_SELECT} WHERE rowid<=?{after} ORDER BY rowid LIMIT ?',
                                   (*params, self.batch_size)).fetchall()
            cursor = scanned[-1][0] if scanned else cursor
            complete = len(scanned) < self.batch_size or cursor == state.ceiling
        # Rows can be newer than the last consumed event, so neither watermark alone proves readiness.
        consumed_seq = min(revision, state.consumed_seq + self.batch_size)
        batch = {row[0]: row for row in scanned}
        batch.update(changes)
        return _State(generation, cookie, consumed_seq, revision, cursor, state.ceiling, complete, want_fts), batch, reset

    def _sync_batch(self, want_fts, want_gallery):
        self._validate_side_paths()
        with closing(self._connect(self.index_path, 'rwc')) as side, side:
            side.execute('BEGIN IMMEDIATE')
            self._owner(side, initialize=True)
            version = side.execute('PRAGMA user_version').fetchone()[0]
            if version not in (0, _INDEX_VERSION):
                self._broken.set()
                return False
            page_size = side.execute('PRAGMA page_size').fetchone()[0]
            pages = self.max_bytes // page_size
            if side.execute('PRAGMA page_count').fetchone()[0] > pages:
                raise _IndexBudgetExceeded
            side.execute(f'PRAGMA max_page_count={pages}')
            if version == 0:
                side.execute("""CREATE TABLE catalog_index_state (
                    id INTEGER PRIMARY KEY CHECK(id=1), generation TEXT NOT NULL, schema_version INTEGER NOT NULL,
                    consumed_seq INTEGER NOT NULL, snapshot_seq INTEGER NOT NULL,
                    scan_cursor INTEGER, scan_ceiling INTEGER, complete INTEGER NOT NULL,
                    fts INTEGER NOT NULL)""")
                create_author_schema(side)
                side.execute(f'PRAGMA user_version={_INDEX_VERSION}')
            previous = self._state(side)
            layout_changed = want_gallery != self._has_gallery(side)
            if layout_changed:
                if want_gallery:
                    _gallery_schema(side)
                else:
                    side.execute('DROP TABLE catalog_gallery')
            with self._main_snapshot(None) as main:
                current, batch, reset = self._read_batch(main, None if layout_changed else previous, want_fts)
            if not reset and not batch and current == previous:
                return False
            if reset:
                clear_author_evidence(side)
                if want_gallery:
                    side.execute('DELETE FROM catalog_gallery')
                if want_fts:
                    side.execute('DROP TABLE IF EXISTS catalog_fts')
                    side.execute("CREATE VIRTUAL TABLE catalog_fts USING fts5(description,author,tokenize='trigram')")
            for rid, row in batch.items():
                if want_fts:
                    if not reset:
                        side.execute('DELETE FROM catalog_fts WHERE rowid=?', (rid,))
                    if row is not None:
                        side.execute('INSERT INTO catalog_fts(rowid,description,author) VALUES (?,?,?)', (rid, row[2], row[3]))
                evidence = extract_author_evidence(row[1], row[4], row[5]) if row else None
                replace_author_evidence(side, rid, evidence)
                if want_gallery:
                    if row is None:
                        side.execute('DELETE FROM catalog_gallery WHERE work_rowid=?', (rid,))
                    else:
                        _, work_id, title, name, files, metadata, kind, created = row
                        key, duration, images, cover, alias = _gallery_assets(work_id, files, metadata, kind, evidence)
                        media = next((group for group, kinds in MEDIA_KINDS.items() if kind in kinds), '')
                        side.execute('INSERT OR REPLACE INTO catalog_gallery VALUES (?,?,?,?,?,?,?,?,?,?,?)',
                                     (rid, media, (title or '').translate(_LOWER_ASCII), duration, images,
                                      cover, alias, key, name or '', created, _created_order(created) if key else None))
            side.execute('INSERT OR REPLACE INTO catalog_index_state VALUES (1,?,?,?,?,?,?,?,?)', current)
            return True
