"""Bounded local-media verification for the browse-history API."""

import asyncio
import errno
import os
import sqlite3
import stat
import threading
import time
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Annotated, Literal, NotRequired, TypedDict

from fastapi import Depends, FastAPI, Response
from pydantic import BaseModel, ConfigDict, Field

from .legacy import IMAGE, VIDEO
from .store import Store
from .work_lookup import WorkLookup, _ID_PATTERN, _MAX_IDS, _is_link, _mount_info, _unique_work_ids, lookup_works

__all__ = ['AvailabilityItem', 'LocalAvailability', 'register_availability_routes']

_MAX_SECONDS = 2.0
_MAX_FILES = 256
_WORKERS = 2
_PROBE_SLOTS = threading.BoundedSemaphore(_WORKERS)
_PROBE_POOL = ThreadPoolExecutor(max_workers=_WORKERS, thread_name_prefix='local-availability')
_RELATIVE_OPEN = os.open in os.supports_dir_fd and hasattr(os, 'O_NOFOLLOW') and hasattr(os, 'O_DIRECTORY')
_FILE_FLAGS = os.O_RDONLY | getattr(os, 'O_BINARY', 0) | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
_ALLOWED_SUFFIXES = {'视频': VIDEO, '图集': IMAGE | {'.heic'}, '实况': VIDEO | IMAGE | {'.heic'}}
_MOUNT_ERRORS = {errno.EIO, errno.ENODEV, errno.ENOTCONN, errno.ENXIO, errno.ESTALE}


class AvailabilityItem(TypedDict):
    id: str
    status: Literal['saved', 'needs_verification', 'not_downloaded']
    work_id: NotRequired[str]
    reason: NotRequired[str]


class _AvailabilityResponse(TypedDict):
    items: list[AvailabilityItem]


class _AvailabilityInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    ids: list[Annotated[str, Field(strict=True, min_length=19, max_length=19, pattern=_ID_PATTERN)]] = Field(
        min_length=1, max_length=_MAX_IDS
    )


def _needs(work_id: str, reason: str) -> AvailabilityItem:
    return {'id': work_id, 'status': 'needs_verification', 'reason': reason}


def _path_parts(name: str) -> tuple[str, ...]:
    # Both the downloader and the old index persist relative POSIX paths.
    if len(name) > 4096 or any(char in name for char in ('\\', ':', '\0')):
        return ()
    parts = tuple(name.split('/'))
    if len(parts) > 64 or any(part in ('', '.', '..') for part in parts):
        return ()
    if os.name == 'nt' and any(part.endswith(('.', ' ')) or PureWindowsPath(part).is_reserved() for part in parts):
        return ()
    return parts


def _file_error(exc: OSError) -> str:
    if exc.errno in _MOUNT_ERRORS:
        return 'media_mount_unavailable'
    if exc.errno in (errno.ELOOP, errno.ENOTDIR):
        return 'unsafe_media_path'
    if isinstance(exc, FileNotFoundError):
        return 'media_missing'
    return 'media_unreadable'


def _check_file(root: Path, mount: os.stat_result, parts: tuple[str, ...]) -> tuple[str | None, tuple[int, int] | None]:
    with ExitStack() as opened:
        def open_fd(path, flags, parent=None):
            fd = os.open(path, flags, dir_fd=parent)
            opened.callback(os.close, fd)
            return fd

        parent = None
        try:
            if _RELATIVE_OPEN:
                dir_flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY
                parent = open_fd(root, dir_flags)
                root_now = os.fstat(parent)
            else:
                root_now = _mount_info(root)
            if not os.path.samestat(root_now, mount):
                return 'media_mount_unavailable', None
        except (OSError, RuntimeError, ValueError):
            return 'media_mount_unavailable', None

        path = root
        try:
            for part in parts[:-1]:
                path = path / part
                name = part if parent is not None else path
                info = os.stat(name, dir_fd=parent, follow_symlinks=False)
                if _is_link(info) or not stat.S_ISDIR(info.st_mode):
                    return 'unsafe_media_path', None
                if parent is not None:
                    # Anchor each open so a racing symlink cannot redirect a POSIX probe.
                    parent = open_fd(name, dir_flags, parent)
                    if not os.path.samestat(info, os.fstat(parent)):
                        return 'unsafe_media_path', None

            path = path / parts[-1]
            name = parts[-1] if parent is not None else path
            info = os.stat(name, dir_fd=parent, follow_symlinks=False)
            if _is_link(info) or not stat.S_ISREG(info.st_mode):
                return 'unsafe_media_path', None
            fd = open_fd(name, _FILE_FLAGS, parent)
            current = os.fstat(fd)
            if not stat.S_ISREG(current.st_mode) or not os.path.samestat(current, info):
                return 'unsafe_media_path', None
            visible = path.lstat()
            if (_is_link(visible) or not os.path.samestat(current, visible)
                    or path.resolve(strict=True) != path):
                return 'unsafe_media_path', None
            if current.st_size <= 0:
                return 'media_empty', None
            return None, (current.st_dev, current.st_ino) if current.st_ino else None
        except OSError as exc:
            return _file_error(exc), None
        except (RuntimeError, ValueError):
            return 'unsafe_media_path', None


class LocalAvailability:
    def __init__(
        self, store: Store, media_root: str | Path, legacy_root: str | Path | None = None,
        *, timeout: float = _MAX_SECONDS, max_files: int = _MAX_FILES,
        legacy_index_ready: Callable[[], bool] | None = None,
    ) -> None:
        if not 0 < timeout <= _MAX_SECONDS or not 0 < max_files <= _MAX_FILES:
            raise ValueError('本地文件核验预算无效')
        self.store = store
        self.media_root = Path(media_root).absolute()
        self.legacy_root = Path(legacy_root).absolute() if legacy_root is not None else None
        self.timeout, self.max_files = timeout, max_files
        self.legacy_index_ready = legacy_index_ready

    async def check(self, work_ids: Sequence[str]) -> list[AvailabilityItem]:
        """Return one status per input ID, retaining order and duplicates."""
        work_ids = tuple(work_ids)
        ids = _unique_work_ids(work_ids)
        if not ids:
            return []
        if not _PROBE_SLOTS.acquire(blocking=False):
            return [_needs(work_id, 'check_budget_exceeded') for work_id in work_ids]

        completed: dict[str, AvailabilityItem] = {}
        deadline = time.monotonic() + self.timeout
        try:
            future = _PROBE_POOL.submit(self._check_batch, ids, deadline, completed)
        except RuntimeError:
            _PROBE_SLOTS.release()
            return [_needs(work_id, 'check_budget_exceeded') for work_id in work_ids]
        # A request timing out must not return the slot while a mount call is still stuck.
        future.add_done_callback(lambda _: _PROBE_SLOTS.release())
        try:
            await asyncio.wait_for(asyncio.wrap_future(future), max(0, deadline - time.monotonic()))
        except TimeoutError:
            pass
        snapshot = completed.copy()
        return [snapshot[work_id] if work_id in snapshot else _needs(work_id, 'check_budget_exceeded')
                for work_id in work_ids]

    def _check_batch(self, ids: tuple[str, ...], deadline: float, completed: dict[str, AvailabilityItem]) -> None:
        # Sample before lookup so a newly published index cannot validate an older miss.
        pending = False
        if self.legacy_root is not None and self.legacy_index_ready is not None:
            try:
                pending = self.legacy_index_ready() is not True
            except (OSError, RuntimeError, ValueError, sqlite3.Error):
                pending = True
        looked_up = lookup_works(self.store, ids, legacy_root=self.legacy_root)
        mounts: dict[Path, os.stat_result | None] = {}
        remaining = self.max_files

        def mount_info(root: Path | None) -> os.stat_result | None:
            if root is None:
                return None
            if root not in mounts:
                try:
                    mounts[root] = _mount_info(root)
                except (OSError, RuntimeError, ValueError):
                    mounts[root] = None
            return mounts[root]

        for platform_id in ids:
            if time.monotonic() >= deadline:
                break
            work = looked_up[platform_id]
            if work.reason:
                item = _needs(platform_id, work.reason)
            elif work.work_id is None:
                if work.legacy_recorded:
                    item = _needs(platform_id, 'legacy_record_only')
                elif pending:
                    item = _needs(platform_id, 'legacy_index_pending')
                elif not mount_info(self.media_root):
                    item = _needs(platform_id, 'media_mount_unavailable')
                else:
                    item = {'id': platform_id, 'status': 'not_downloaded'}
            else:
                root = self.legacy_root if work.work_id.startswith('legacy-') else self.media_root
                mount = mount_info(root)
                if root is None or mount is None:
                    item = _needs(platform_id, 'media_mount_unavailable')
                else:
                    reason, spent = _verify_manifest(work, root, mount, remaining, deadline)
                    remaining -= spent
                    item = (_needs(platform_id, reason) if reason else
                            {'id': platform_id, 'status': 'saved', 'work_id': work.work_id})
            if time.monotonic() < deadline:
                completed[platform_id] = item


def _verify_manifest(
    work: WorkLookup, root: Path, mount: os.stat_result, remaining: int, deadline: float,
) -> tuple[str | None, int]:
    allowed = _ALLOWED_SUFFIXES.get(work.kind)
    if allowed is None:
        return 'manifest_invalid', 0
    if not work.files:
        return 'media_missing', 0
    if work.expected_count is None:
        return 'expected_count_unknown', 0
    if len(work.files) != work.expected_count:
        return 'media_count_mismatch', 0
    if len(work.files) > remaining:
        return 'check_budget_exceeded', 0
    if len({os.path.normcase(file) for file in work.files}) != len(work.files):
        return 'manifest_invalid', 0

    seen = set()
    for spent, file in enumerate(work.files, 1):
        if time.monotonic() >= deadline:
            return 'check_budget_exceeded', spent - 1
        parts = _path_parts(file)
        if not parts:
            return 'unsafe_media_path', spent - 1
        if PurePosixPath(parts[-1]).suffix.lower() not in allowed:
            return 'manifest_invalid', spent - 1
        reason, identity = _check_file(root, mount, parts)
        if reason:
            return reason, spent
        if identity is not None:
            if identity in seen:
                return 'manifest_invalid', spent
            seen.add(identity)
    return None, len(work.files)


def register_availability_routes(
    app: FastAPI, store: Store, authorize: Callable, *, media_root: str | Path,
    legacy_root: str | Path | None = None, legacy_index_ready: Callable[[], bool] | None = None,
) -> None:
    service = LocalAvailability(store, media_root, legacy_root, legacy_index_ready=legacy_index_ready)

    @app.post('/api/works/availability', dependencies=[Depends(authorize)])
    async def work_availability(body: _AvailabilityInput, response: Response) -> _AvailabilityResponse:
        response.headers['Cache-Control'] = 'no-store'
        return {'items': await service.check(body.ids)}
