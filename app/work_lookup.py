"""Read-only identity resolution, independent of downloading or media discovery."""

import json
import os
import re
import sqlite3
import stat
from collections.abc import Sequence
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

from .legacy import recorded_downloads
from .store import AmbiguousAliasError, Store, UnverifiableAliasError, _legacy_created

__all__ = ['WorkLookup', 'lookup_work', 'lookup_works']

_MAX_IDS = 100
_ID_PATTERN = r'^[0-9]{19}$'
_DB_TIMEOUT = 0.2


@dataclass(frozen=True, slots=True)
class WorkLookup:
    work_id: str | None = None
    kind: str | None = None
    files: tuple[str, ...] = ()
    expected_count: int | None = None
    legacy_recorded: bool = False
    reason: str | None = None


def _unique_work_ids(work_ids: Sequence[str]) -> tuple[str, ...]:
    if len(work_ids) > _MAX_IDS or any(
        not isinstance(work_id, str) or not re.fullmatch(_ID_PATTERN, work_id) for work_id in work_ids
    ):
        raise ValueError('每批最多查询 100 个作品编号，编号必须是 19 位数字字符串')
    return tuple(dict.fromkeys(work_ids))


def _is_link(info):
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def _mount_info(root: Path):
    info = root.lstat()
    if (_is_link(info) or not stat.S_ISDIR(info.st_mode)
            or root.resolve(strict=True) != root or not os.access(root, os.R_OK | os.X_OK)):
        raise OSError('configured root cannot be verified')
    return info


def _primary_rows(store: Store, ids: tuple[str, ...]):
    placeholders = ','.join('(?)' for _ in ids)
    uri = Path(store.path).absolute().as_uri() + '?mode=ro'
    with closing(sqlite3.connect(uri, uri=True, timeout=_DB_TIMEOUT)) as db:
        db.row_factory = sqlite3.Row
        return db.execute(f"""
            WITH requested(id) AS (VALUES {placeholders})
            SELECT r.id AS requested_id, a.work_id AS alias_target, w.id, w.type, w.files,
                   CASE WHEN w.type IN ('图集', '实况') THEN w.metadata END AS media_metadata,
                   CASE WHEN a.id IS NOT NULL AND w.id IS NOT NULL THEN EXISTS (
                       SELECT 1 FROM work_aliases other WHERE other.work_id = w.id AND other.id != a.id
                   ) ELSE 0 END AS ambiguous
            FROM requested r
            LEFT JOIN works direct ON direct.id = r.id
            LEFT JOIN work_aliases a ON a.id = r.id AND direct.id IS NULL
            LEFT JOIN works w ON w.id = coalesce(direct.id, a.work_id)
        """, ids).fetchall()


def _legacy_records(root: str | Path | None, ids: tuple[str, ...]) -> tuple[set[str], str | None]:
    if root is None:
        return set(), None
    root = Path(root).absolute()
    try:
        _mount_info(root)
    except (OSError, RuntimeError, ValueError):
        return set(), 'legacy_mount_unavailable'
    try:
        info = (root / 'DouK-Downloader.db').lstat()
    except FileNotFoundError:
        return set(), None
    except OSError:
        return set(), 'legacy_database_unavailable'
    if _is_link(info) or not stat.S_ISREG(info.st_mode):
        return set(), 'legacy_database_unavailable'
    try:
        return recorded_downloads(root, ids, timeout=_DB_TIMEOUT), None
    except (OSError, RuntimeError, ValueError):
        return set(), 'legacy_database_unavailable'


def _decode_json(raw):
    try:
        return json.loads(raw)
    except (TypeError, ValueError, RecursionError):
        return None


def _resolve_row(row, recorded: bool, legacy_issue: str | None) -> WorkLookup:
    if row['ambiguous']:
        return WorkLookup(legacy_recorded=recorded, reason='ambiguous_alias')
    work_id, alias_target = row['id'], row['alias_target']
    if work_id is None:
        reason = 'alias_target_missing' if alias_target is not None else legacy_issue
        return WorkLookup(legacy_recorded=recorded, reason=reason)

    files = _decode_json(row['files'])
    if not isinstance(files, list) or not all(isinstance(file, str) and file for file in files):
        return WorkLookup(legacy_recorded=recorded, reason='manifest_invalid')
    if alias_target is not None and work_id.startswith('legacy-') and not _legacy_created(files[0] if files else None):
        return WorkLookup(legacy_recorded=recorded, reason='alias_unverifiable')

    kind = row['type']
    if kind in ('图集', '实况'):
        metadata = _decode_json(row['media_metadata'])
        downloads = metadata.get('downloads') if isinstance(metadata, dict) else None
        # Old scans only know what they found, not how many files the work should have.
        expected = (len(downloads) if isinstance(downloads, list) and downloads
                    and all(isinstance(url, str) and url.strip() for url in downloads) else None)
    else:
        expected = 1 if kind == '视频' else None
    return WorkLookup(work_id, kind, tuple(files), expected, recorded)


def lookup_works(
    store: Store, work_ids: Sequence[str], *, legacy_root: str | Path | None = None,
) -> dict[str, WorkLookup]:
    """Resolve unique platform IDs in one query per database without touching media."""
    ids = _unique_work_ids(work_ids)
    if not ids:
        return {}
    try:
        rows = _primary_rows(store, ids)
    except (OSError, sqlite3.Error, ValueError):
        return dict.fromkeys(ids, WorkLookup(reason='main_database_unavailable'))
    recorded, legacy_issue = _legacy_records(legacy_root, ids)
    return {row['requested_id']: _resolve_row(row, row['requested_id'] in recorded, legacy_issue) for row in rows}


def find_projected_work(db, work_id, projection):
    """Apply Store's direct/alias precedence to a narrow, internally supplied SELECT."""
    row = db.execute(f'{projection} WHERE w.id=?', (work_id,)).fetchone()
    if row is not None:
        return row
    row = db.execute(f'{projection} JOIN work_aliases a ON a.work_id=w.id WHERE a.id=?', (work_id,)).fetchone()
    if row is not None:
        if db.execute('SELECT 1 FROM work_aliases WHERE work_id=? AND id!=? LIMIT 1',
                      (row['id'], work_id)).fetchone():
            raise AmbiguousAliasError('此旧作品已关联多个作品编号，无法可靠区分，已停止，请核对后重试')
        if row['id'].startswith('legacy-'):
            first = db.execute("SELECT CASE WHEN json_valid(files) THEN json_extract(files,'$[0]') END "
                               "FROM works WHERE rowid=?", (row['rowid'],)).fetchone()[0]
            if not _legacy_created(first if isinstance(first, str) else None):
                raise UnverifiableAliasError('此旧作品存在无法识别时间的文件，无法可靠核对，请核对后重试')
    return row


def lookup_work(store: Store, work_id: str, *, legacy_root: str | Path | None = None) -> WorkLookup:
    """Single-ID equivalent of lookup_works."""
    return lookup_works(store, (work_id,), legacy_root=legacy_root)[work_id]
