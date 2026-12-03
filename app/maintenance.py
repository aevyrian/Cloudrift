"""Bounded maintenance for application-owned scratch files and the SQLite WAL."""
import os
import sqlite3
import stat
import time
from collections import Counter
from collections.abc import Callable
from contextlib import ExitStack, closing, contextmanager
from pathlib import Path
from threading import Condition, RLock

from .fs_guard import open_directory_tree, win_open, win_unlink


def fsync_file_and_parent(file_fd_or_path: int | str | Path, parent_dir: Path | None = None) -> None:
    """An fd needs an explicit parent path to persist the directory entry on POSIX."""
    if isinstance(file_fd_or_path, int):
        os.fsync(file_fd_or_path)
    else:
        path = Path(file_fd_or_path)
        # Windows' FlushFileBuffers requires a writable handle.
        with path.open('rb+' if os.name == 'nt' else 'rb') as file:
            os.fsync(file.fileno())
        if parent_dir is None:
            parent_dir = path.parent
    if parent_dir is not None and os.name != 'nt':
        parent = os.open(parent_dir, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(parent)
        finally:
            os.close(parent)


def _env_int(name, default, minimum=0):
    try:
        value = int(os.environ.get(name, default))
        if value < minimum:
            raise ValueError
        return value
    except ValueError:
        raise ValueError(f'{name} must be an integer >= {minimum}') from None


def _absolute(path):
    return Path(os.path.abspath(path))


class LeaseRegistry:
    """In-process leases. Acquire before opening/creating a managed filename."""
    def __init__(self):
        self._paths = Counter()
        self._condition = Condition()
        self._candidates = {}
        self._deleting = set()

    @staticmethod
    def _key(path):
        return os.path.normcase(os.path.abspath(path))

    @contextmanager
    def lease(self, path: str | Path):
        key = self._key(path)
        with self._condition:
            self._condition.wait_for(lambda: key not in self._deleting)
            if key in self._candidates:
                self._candidates[key] = False
            self._paths[key] += 1
        try:
            yield
        finally:
            with self._condition:
                self._paths[key] -= 1
                if not self._paths[key]:
                    del self._paths[key]

    def is_leased(self, path: str | Path) -> bool:
        key = self._key(path)
        with self._condition:
            return key in self._paths

    def remove_if_unused(self, path: Path, is_referenced: Callable[[Path], bool], remove: Callable[[], bool]) -> bool:
        key = self._key(path)
        with self._condition:
            if key in self._paths or key in self._candidates:
                return False
            self._candidates[key] = True
        try:
            if is_referenced(path) is not False:
                return False
            with self._condition:
                # Even a lease released during lookup invalidates the result.
                if not self._candidates[key]:
                    return False
                self._deleting.add(key)
            return remove()
        finally:
            with self._condition:
                del self._candidates[key]
                if key in self._deleting:
                    self._deleting.remove(key)
                    self._condition.notify_all()


def _ordinary_file(info):
    return (stat.S_ISREG(info.st_mode) and info.st_ino and info.st_nlink == 1
            and not getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def _unchanged(info, expected, cutoff):
    # Windows can expose different ctime semantics via path stat and handle stat.
    identity_time = 'st_birthtime_ns' if os.name == 'nt' else 'st_ctime_ns'
    return (_ordinary_file(info) and os.path.samestat(info, expected) and info.st_size == expected.st_size
            and info.st_mtime_ns == expected.st_mtime_ns
            and getattr(info, identity_time) == getattr(expected, identity_time) and info.st_mtime < cutoff)


class SafeTempCleaner:
    def __init__(self, data_dir: Path, media_dir: Path, *, leases: LeaseRegistry | None = None,
                 download_root: Path | None = None):
        data, media = _absolute(data_dir), _absolute(media_dir)
        download = media if download_root is None else _absolute(media / download_root)
        if not download.is_relative_to(media) or any(part.casefold() == 'legacy' for part in download.relative_to(media).parts):
            raise ValueError('Download scratch root must be inside the managed media mount')
        self.leases = leases if leases is not None else LeaseRegistry()
        self.interval_s = _env_int('APP_GC_INTERVAL_S', 3600, 1)
        self.min_age_s = _env_int('APP_GC_MIN_AGE_S', 86400)
        self._roots = (media / '.cloudrift-transfer', download / '作品' / '.cloudrift-transfer',
                       data / 'playback-cache' / 'managed-v1', data / 'comment-exports',
                       data / 'comment-assets-staging')
        self._stats = dict(last_run_at=None, deleted_files=0, deleted_bytes=0, errors=0)
        self._lock = RLock()

    @staticmethod
    def _unlink(directory, fd, path, expected, cutoff):
        # Keep every ancestor pinned on Windows. POSIX deletion is relative to the opened directory.
        view = directory.lstat()
        if not stat.S_ISDIR(view.st_mode) or not os.path.samestat(view, os.fstat(fd)):
            return False
        if os.name == 'nt':
            if not _unchanged(path.lstat(), expected, cutoff):
                return False
            with os.fdopen(win_open(path, delete=True), 'rb') as file:
                if not _unchanged(os.fstat(file.fileno()), expected, cutoff):
                    return False
                win_unlink(file.fileno())
        else:
            current = os.stat(path.name, dir_fd=fd, follow_symlinks=False)
            if not _unchanged(current, expected, cutoff):
                return False
            os.unlink(path.name, dir_fd=fd)
        return True

    def _clean_root(self, directory, cutoff, is_referenced, stats):
        try:
            with ExitStack() as stack:
                fd = open_directory_tree(stack, directory)
                # Deliberately flat: directories within scratch roots are not themselves authorized.
                for entry in stack.enter_context(os.scandir(directory if os.name == 'nt' else fd)):
                    if entry.name.casefold().endswith('.owner'):
                        continue
                    try:
                        path = directory / entry.name
                        info = path.lstat() if os.name == 'nt' else entry.stat(follow_symlinks=False)
                        if not _ordinary_file(info) or info.st_mtime >= cutoff:
                            continue
                        if self.leases.remove_if_unused(path, is_referenced,
                                                        lambda: self._unlink(directory, fd, path, info, cutoff)):
                            stats['deleted_files'] += 1
                            stats['deleted_bytes'] += info.st_size
                    except FileNotFoundError:
                        continue
                    except Exception:
                        stats['errors'] += 1  # Fail closed on callback and filesystem errors.
        except FileNotFoundError:
            pass  # Unused scratch roots need not exist.
        except (OSError, ValueError):
            stats['errors'] += 1

    def clean(self, *, now: float | None = None,
              is_referenced_fn: Callable[[Path], bool] | None = None) -> dict:
        with self._lock:
            if is_referenced_fn is None:
                return self.snapshot()
            now = time.time() if now is None else now
            stats = dict(last_run_at=now, deleted_files=0, deleted_bytes=0, errors=0)
            for root in self._roots:
                self._clean_root(root, now - self.min_age_s, is_referenced_fn, stats)
            self._stats = stats
            return stats.copy()

    def snapshot(self) -> dict:
        with self._lock:
            return self._stats.copy()


class WalMaintainer:
    def __init__(self, db_path: Path):
        self._db = _absolute(db_path)
        self._wal = self._db.with_name(self._db.name + '-wal')
        self.auto_checkpoint_pages = _env_int('APP_WAL_AUTOCHECKPOINT_PAGES', 1000)
        self.interval_s = _env_int('APP_WAL_CHECK_INTERVAL_S', 60, 1)
        self._truncate_bytes = _env_int('APP_WAL_TRUNCATE_MIB', 64) * 1024 ** 2
        self._stats = dict(last_run_at=None, wal_bytes=None, log_pages=None, checkpointed_pages=None,
                           busy=False, consecutive_backlog=0, truncate_attempts=0, last_error=None)
        self._lock = RLock()

    def configure_connection(self, connection: sqlite3.Connection) -> None:
        """Apply autocheckpoint to each writer connection, not just the maintenance connection."""
        connection.execute(f'PRAGMA wal_autocheckpoint={self.auto_checkpoint_pages}')

    def _wal_bytes(self):
        try:
            return self._wal.stat().st_size
        except FileNotFoundError:
            return 0

    def checkpoint(self, *, is_idle_fn: Callable[[], bool] | None = None) -> dict:
        with self._lock:
            stats = self._stats | dict(last_run_at=time.time(), wal_bytes=None, log_pages=None,
                                       checkpointed_pages=None, busy=False, last_error=None)
            try:
                # mode=rw prevents a missing path from silently creating a fresh database.
                with closing(sqlite3.connect(self._db.as_uri() + '?mode=rw', uri=True, timeout=0)) as conn:
                    conn.execute('PRAGMA busy_timeout=0')
                    # Without this, closing the last connection can truncate the WAL outside an idle window.
                    conn.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, True)
                    busy, total, written = conn.execute('PRAGMA wal_checkpoint(PASSIVE)').fetchone()
                    stats.update(wal_bytes=self._wal_bytes(), log_pages=max(total, 0),
                                 checkpointed_pages=max(written, 0), busy=bool(busy),
                                 consecutive_backlog=(stats['consecutive_backlog'] + 1 if busy or total > written else 0))
                    if stats['wal_bytes'] > self._truncate_bytes and is_idle_fn is not None:
                        try:
                            idle = is_idle_fn()
                        except Exception:
                            idle = False
                            stats['last_error'] = 'idle_probe_failed'
                        if idle is True:
                            stats['truncate_attempts'] += 1
                            busy, total, written = conn.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()
                            stats.update(busy=bool(busy), wal_bytes=self._wal_bytes())
                            if not busy:
                                stats.update(log_pages=max(total, 0), checkpointed_pages=max(written, 0),
                                             consecutive_backlog=0)
            except sqlite3.Error as exc:
                busy = (getattr(exc, 'sqlite_errorcode', 0) & 0xff) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
                stats.update(busy=busy, last_error='sqlite_busy' if busy else 'checkpoint_failed')
                if busy and stats['log_pages'] is None:
                    stats['consecutive_backlog'] += 1
            except OSError:
                stats['last_error'] = 'wal_size_failed'
            self._stats = stats
            return stats.copy()

    def snapshot(self) -> dict:
        with self._lock:
            return self._stats.copy()


class MaintenanceRunner:
    def __init__(self, cleaner: SafeTempCleaner, wal: WalMaintainer):
        self.cleaner, self.wal = cleaner, wal
        self._gc_due = self._wal_due = float('-inf')
        self._lock = RLock()

    def tick(self, *, is_referenced_fn: Callable[[Path], bool] | None = None,
             is_idle_fn: Callable[[], bool] | None = None) -> dict:
        with self._lock:
            now = time.monotonic()
            if now >= self._gc_due and is_referenced_fn is not None:
                self.cleaner.clean(is_referenced_fn=is_referenced_fn)
                self._gc_due = time.monotonic() + self.cleaner.interval_s
            if now >= self._wal_due:
                self.wal.checkpoint(is_idle_fn=is_idle_fn)
                self._wal_due = time.monotonic() + self.wal.interval_s
            return self.snapshot()

    def snapshot(self) -> dict:
        with self._lock:
            return {'gc': self.cleaner.snapshot(), 'wal': self.wal.snapshot()}
