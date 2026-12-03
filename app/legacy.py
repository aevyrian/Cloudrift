import asyncio
import errno
import hashlib
import os
import re
import secrets
import sqlite3
import stat
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import closing
from datetime import datetime
from pathlib import Path, PurePosixPath


VIDEO = {'.mp4', '.mov', '.m4v', '.webm', '.mkv'}
IMAGE = {'.jpg', '.jpeg', '.png', '.webp', '.avif'}
EXCLUDED = {'Cache', 'Data', '@eaDir', '@Recycle'}
FILENAME = re.compile(r'^(\d{4}-\d{2}-\d{2} \d{2}\.\d{2}\.\d{2})-(视频|图集|实况)-(.+)$')
PUBLISHED_DIRECTORY = re.compile(r'UID([0-9]{1,32})_(.+)_发布作品')
_COLLECTION_DIRECTORY = re.compile(r'(?:UID[^_]+_.+_)?(?:喜欢|收藏)(?:作品)?')
LEGACY_COMPARISON_BYTES = 512 * 1024 * 1024


_AUDIT_POOL = ThreadPoolExecutor(max_workers=2, thread_name_prefix='legacy-audit')
_AUDIT_SLOTS = threading.BoundedSemaphore(2)


class ForegroundPlaybackGate:
    """Thread-safe request lifetime and optional playback heartbeat signal."""
    def __init__(self):
        self._lock = threading.Lock()
        self._active = 0
        self._until = 0.0

    def enter(self) -> None:
        with self._lock:
            self._active += 1

    def exit(self) -> None:
        with self._lock:
            self._active = max(0, self._active - 1)

    def mark_active(self, seconds: float = 2.0) -> None:
        with self._lock:
            self._until = max(self._until, time.monotonic() + seconds)

    def is_foreground_busy(self) -> bool:
        with self._lock:
            return self._active > 0 or time.monotonic() < self._until


async def audit_io(function, /, *args):
    while not _AUDIT_SLOTS.acquire(blocking=False):
        await asyncio.sleep(0.01)
    try:
        future = _AUDIT_POOL.submit(function, *args)
    except BaseException:
        _AUDIT_SLOTS.release()
        raise
    future.add_done_callback(lambda _: _AUDIT_SLOTS.release())
    return await asyncio.wrap_future(future)


class AuditFiles:
    """Task-local path resolution and one explicit stat per canonical ordinary file."""
    def __init__(self):
        self._lock = threading.Lock()
        self._paths = {}
        self._stats = {}

    def _once(self, cache, key, lookup):
        with self._lock:
            future = cache.get(key)
            first = future is None
            if first:
                future = cache[key] = Future()
        if first:
            try:
                future.set_result(lookup())
            except BaseException as exc:
                future.set_exception(exc)
        return future.result()

    @staticmethod
    def _resolve(root, name):
        if not isinstance(name, str):
            return None
        try:
            path = Path(os.path.realpath(root / name, strict=True))
            return path if path.is_relative_to(root) else None
        except (FileNotFoundError, NotADirectoryError, RuntimeError, ValueError):
            return None
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                return None
            raise RuntimeError('媒体文件暂时无法核对，请检查挂载和权限') from exc

    @staticmethod
    def _stat(path):
        try:
            info = path.stat(follow_symlinks=False)
            return info if stat.S_ISREG(info.st_mode) and info.st_size > 0 else None
        except (FileNotFoundError, NotADirectoryError):
            return None
        except OSError as exc:
            raise RuntimeError('媒体文件暂时无法核对，请检查挂载和权限') from exc

    def complete(self, root, files):
        return self.identity(root, files) is not None

    def identity(self, root, files):
        if not root or not files:
            return None
        identities = []
        for name in files:
            path = self._once(self._paths, (root, name), lambda: self._resolve(root, name))
            if path is None:
                return None
            info = self._once(self._stats, path, lambda: self._stat(path))
            if info is None:
                return None
            identities.append((path, info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns))
        return tuple(identities)


def legacy_mount_identity(root):
    if not root:
        raise ValueError('旧库未配置')
    info = root.stat(follow_symlinks=False)
    if not stat.S_ISDIR(info.st_mode) or getattr(info, 'st_file_attributes', 0) & 0x400:
        raise ValueError('旧库不可访问，请检查只读挂载和磁盘连接')
    if os.name == 'posix' and root == Path('/legacy') and Path('/proc/self/mountinfo').exists():
        # Linux bind mounts can share a device number with their parent.
        with open('/proc/self/mountinfo', encoding='utf-8') as mounts:
            mount = next((line.split(' ', 5)[0] for line in mounts if line.split(' ', 5)[4] == '/legacy'), None)
        if mount is None:
            raise ValueError('旧库只读挂载不可用')
    else:
        mount = None
    return info.st_dev, info.st_ino, mount


def recorded_download(root, work_id):
    return bool(recorded_downloads(root, [work_id]))


def recorded_downloads(root, work_ids, *, timeout=5):
    work_ids = tuple(dict.fromkeys(work_ids))
    if not work_ids:
        return set()
    path = Path(root)/'DouK-Downloader.db'
    if not path.exists():
        return set()
    if not path.resolve().is_relative_to(Path(root).resolve()):
        raise RuntimeError('旧下载记录路径异常，已停止以免重复下载')
    try:
        with closing(sqlite3.connect(path.as_uri()+'?mode=ro',uri=True,timeout=timeout)) as db:
            found = set()
            for start in range(0, len(work_ids), 900):
                batch = work_ids[start:start + 900]
                placeholders = ','.join('?' for _ in batch)
                found.update(row[0] for row in db.execute(
                    f'SELECT ID FROM download_data WHERE ID IN ({placeholders})', batch))
            return found
    except sqlite3.Error as exc:
        raise RuntimeError('旧下载记录暂时无法读取，已停止以免重复下载，恢复后可重试') from exc


def identical_legacy_copies(root, matches, is_foreground_busy=None):
    if len(matches) < 2 or not matches[0]['files']:
        return matches
    root = Path(root).resolve()
    try:
        paths = [[root / name for name in work['files']] for work in matches]
        if any(len(files) != len(paths[0]) for files in paths):
            return matches
        total = 0
        signatures = []

        def identity(info):
            return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)

        for files in paths:
            copies = []
            for index, path in enumerate(files):
                if (not path.resolve().is_relative_to(root) or path.is_symlink()
                        or path.suffix.lower() != paths[0][index].suffix.lower()):
                    return matches
                before = path.stat()
                if not stat.S_ISREG(before.st_mode) or before.st_size <= 0:
                    return matches
                total += before.st_size
                # shortcut: large duplicate candidates remain unresolved; use a background comparison if needed.
                if total > LEGACY_COMPARISON_BYTES:
                    return matches
                digest = hashlib.sha256()
                fd = os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_BINARY', 0) | getattr(os, 'O_NONBLOCK', 0))
                with os.fdopen(fd, 'rb') as source:
                    opened = os.fstat(source.fileno())
                    if identity(before) != identity(opened):
                        return matches
                    for index, block in enumerate(iter(lambda: source.read(1024 * 1024), b''), 1):
                        digest.update(block)
                        if index % 8 == 0 and is_foreground_busy and is_foreground_busy():
                            time.sleep(0.025)
                    after = os.fstat(source.fileno())
                final = path.stat(follow_symlinks=False)
                if (not stat.S_ISREG(final.st_mode) or not path.resolve().is_relative_to(root)
                        or identity(opened) != identity(after) or identity(opened) != identity(final)):
                    return matches
                copies.append((opened.st_size, digest.digest()))
            signatures.append(copies)
        return [matches[0]] if all(value == signatures[0] for value in signatures[1:]) else matches
    except (OSError, ValueError):
        return matches


def is_collection_path(file):
    return bool(file and any(_COLLECTION_DIRECTORY.fullmatch(part)
                             for part in PurePosixPath(file.replace('\\', '/')).parts[:-1]))


def directory_works(root, folder, names, state, stopped, checkpoint=None):
    groups = {}
    relative = folder.relative_to(root)
    collection = is_collection_path((relative / '_').as_posix())
    parent = None if collection else PUBLISHED_DIRECTORY.fullmatch(folder.name)
    for name in sorted(names):
        if stopped.is_set():
            return
        path = folder / name
        if checkpoint:
            checkpoint()
        if name.startswith('.') or path.suffix.lower() not in VIDEO | IMAGE:
            continue
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or getattr(info, 'st_file_attributes', 0) & 0x400:
            continue
        state['scanned_files'] += 1
        if not info.st_size:
            state['skipped_files'] += 1
            continue
        state['total_bytes'] += info.st_size
        match = FILENAME.fullmatch(path.stem)
        kind = match[2] if match else ('视频' if path.suffix.lower() in VIDEO else '图集')
        base = re.sub(r'_\d+$', '', path.stem) if kind in {'图集', '实况'} else path.stem
        key = (relative / base).as_posix()
        page = re.search(r'_(\d+)$', path.stem) if kind in {'图集', '实况'} else None
        if key not in groups:
            tail = match[3] if match else base
            author = parent[2] if parent else tail.split('-', 1)[0] if match else '未知作者' if collection else folder.name
            description = tail[len(author)+1:] if tail.startswith(author+'-') else tail
            if kind in {'图集', '实况'}:
                description = re.sub(r'_\d+$', '', description)
            try:
                created = datetime.strptime(match[1], '%Y-%m-%d %H.%M.%S').isoformat() if match else datetime.fromtimestamp(info.st_mtime).isoformat()
            except ValueError:
                created = datetime.fromtimestamp(info.st_mtime).isoformat()
            groups[key] = ({'id': 'legacy-'+hashlib.sha256(key.encode()).hexdigest()[:24],
                            'nickname': author, 'uid': parent[1] if parent else '',
                            'desc': description, 'type': kind, 'create_time': created}, [])
        groups[key][1].append((int(page[1]) if page else 0, name, (relative / name).as_posix()))
    for item, pages in groups.values():
        yield item, [page[2] for page in sorted(pages)]


class _ScanInterrupted(Exception):
    pass


class LegacyIndex:
    def __init__(self, store, root=None, *, is_foreground_busy=None):
        self.store = store
        self.root = Path(root).absolute() if root else None
        self.is_foreground_busy = is_foreground_busy or (lambda: False)
        self.stopped = threading.Event()
        self._worker_lock = threading.Lock()
        self.task = None
        self.state = store.setting('legacy_scan', {'status': 'idle', 'scanned_files': 0, 'indexed_works': 0})

    def status(self):
        return {**self.state, 'configured': self.root is not None, 'root': str(self.root or '')}

    def start(self):
        if not self.root:
            raise ValueError('旧库目录尚未挂载')
        if (self.task and not self.task.done()) or self._worker_lock.locked():
            return self.status()
        self.stopped.clear()
        self.state = {**self.state, 'status': 'scanning', 'error': ''}
        self.task = asyncio.create_task(asyncio.to_thread(self.scan))
        return self.status()

    def cancel(self):
        self.stopped.set()
        return self.status()

    async def close(self):
        self.cancel()
        if self.task:
            await asyncio.shield(self.task)

    def scan(self):
        if not self._worker_lock.acquire(blocking=False):
            return
        try:
            self._scan()
        finally:
            self._worker_lock.release()

    def _scan(self):
        scan_id = secrets.token_hex(12)
        state = {'status': 'scanning', 'scanned_files': 0, 'indexed_works': 0, 'skipped_files': 0,
                 'directories': 0, 'total_bytes': 0, 'started_at': time.time(), 'error': '', 'scan_id': scan_id}
        batch = []
        entries, last_publish = 0, time.monotonic()
        initial = None

        def check_cancelled():
            if self.stopped.is_set():
                raise _ScanInterrupted()

        def validate():
            check_cancelled()
            if legacy_mount_identity(self.root) != initial:
                raise ValueError('旧库挂载在扫描中发生变化，保留已有索引')

        def publish():
            nonlocal last_publish
            state['updated_at'] = time.time()
            self.store.save_legacy_scan_batch(batch, state)
            self.state = dict(state)
            batch.clear()
            last_publish = time.monotonic()

        def checkpoint():
            nonlocal entries
            check_cancelled()
            entries += 1
            busy = self.is_foreground_busy()
            if entries >= (32 if busy else 128):
                entries = 0
                validate()
                if time.monotonic() - last_publish >= 2:
                    publish()
                if busy and self.stopped.wait(0.025):
                    raise _ScanInterrupted()

        def walk_error(exc):
            raise exc

        try:
            self.store.begin_legacy_scan(state)
            check_cancelled()
            initial = legacy_mount_identity(self.root)
            self.state = dict(state)
            for folder, dirs, names in os.walk(self.root, followlinks=False, onerror=walk_error):
                check_cancelled()
                folder = Path(folder)
                if folder.resolve(strict=True) != folder:
                    raise ValueError('旧库目录在扫描中发生变化')
                excluded = EXCLUDED | ({'Cloudrift', '作品'} if folder == self.root else set())
                allowed = []
                for name in dirs:
                    checkpoint()
                    if name not in excluded and not name.startswith('.') and not (folder / name).is_symlink():
                        if not getattr((folder / name).lstat(), 'st_file_attributes', 0) & 0x400:
                            allowed.append(name)
                dirs[:] = sorted(allowed)
                state['directories'] += 1
                for item, files in directory_works(self.root, folder, names, state, self.stopped, checkpoint):
                    check_cancelled()
                    item['_legacy_scan'] = scan_id
                    batch.append((item, files))
                    state['indexed_works'] += 1
                    if len(batch) >= (64 if self.is_foreground_busy() else 192):
                        validate()
                        publish()
                        if self.is_foreground_busy() and self.stopped.wait(0.025):
                            raise _ScanInterrupted()
            validate()
            if not state['indexed_works'] and self.store.has_legacy_works():
                raise ValueError('旧库为空或未挂载，保留现有索引，请检查磁盘后重试')
            if batch:
                publish()
            state.update(status='completed', updated_at=time.time())
            self.store.finish_legacy_scan(scan_id, state, validate)
        except _ScanInterrupted:
            state.update(status='interrupted', indexed_works=self.state.get('indexed_works', 0))
        except Exception as exc:
            state.update(status='failed', indexed_works=self.state.get('indexed_works', 0),
                         error=f'扫描中止（{type(exc).__name__}）：{str(exc)[:250]}；已建目录保留，可重新扫描')
        finally:
            state['updated_at'] = time.time()
            if state['status'] != 'completed':
                try:
                    self.store.discard_legacy_scan(state)
                except (OSError, sqlite3.Error):
                    state.update(status='failed', error='索引状态保存失败，请检查磁盘后重新扫描')
            self.state = dict(state)
