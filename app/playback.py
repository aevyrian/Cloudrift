"""Read originals; publish complete browser copies only inside the private cache."""
import asyncio
import ctypes
import errno
import hashlib
import json
import logging
import math
import os
import re
import shutil
import stat
import tempfile
import threading
import time
from collections import OrderedDict
from contextlib import ExitStack, asynccontextmanager, contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path

from .blocking import run_blocking
from .disk_guard import DiskGuard, DiskLowError
from .fs_guard import (open_directory_tree, open_regular_file, private_directory, private_windows_directory,
                       win_open, win_rename_new, win_unlink)
from .maintenance import fsync_file_and_parent


def needs_compatibility(path, info):
    video=next((s for s in info.get('streams',[]) if s.get('codec_type')=='video'),None)
    if not video:
        raise RuntimeError('文件没有可读取的视频画面，原文件已保留')
    audio=[s.get('codec_name') for s in info['streams'] if s.get('codec_type')=='audio']
    return (path.suffix.lower() not in {'.mp4','.m4v','.mov'} or video.get('codec_name')!='h264'
            or video.get('pix_fmt') not in {'yuv420p','yuvj420p'} or any(c not in {'aac','mp3'} for c in audio))


def duration(info):
    value=info.get('format') or {}
    value=value.get('duration') if isinstance(value,dict) else None
    try:value=float(value) if not isinstance(value,bool) else 0
    except (TypeError,ValueError,OverflowError):return 0
    return value if math.isfinite(value) and value>=0 else 0


def _source_identity(info):
    # Windows path stat and handle fstat report different ctime semantics.
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns,
            None if os.name == 'nt' else info.st_ctime_ns)


@dataclass(frozen=True, slots=True)
class SourceSignature:
    path: Path
    stat_result: os.stat_result
    play_key: str

    @classmethod
    def capture(cls, path, stat_result=None):
        path = Path(path)
        info = path.stat() if stat_result is None else stat_result
        key = hashlib.sha256(f'compat-v2:{path}:{_source_identity(info)}'.encode()).hexdigest()
        return cls(path, info, key)


@dataclass(slots=True)
class _EncodeAttempt:
    started: bool = False
    finished: bool = False
    published: bool = False
    clients: int = 0


@dataclass(slots=True)
class PlaybackCopy:
    path: Path
    stat_result: os.stat_result
    attempt: _EncodeAttempt | None = None
    handle: object = None
    guard: ExitStack | None = None


_COPY_NAME = re.compile(r'([0-9a-f]{64})(\.part)?\.mp4')
_INCOMPLETE = '播放准备未完成，请重试；原文件已保留'
_UNOWNED = '播放缓存存在未登记的同名文件，已保留；请检查应用缓存目录后重试'
_OWNER_ATTR = 'user.cloudrift.cache.v1'
_DISK_MESSAGE = '播放缓存空间不足，请释放应用数据盘空间后重试；原文件已保留'
_SPACE_ERRORS = (b'no space left on device', b'disk quota exceeded',
                 b'not enough space on the disk', b'the disk is full')
_LOG = logging.getLogger(__name__)


def _file_id(info):
    return info.st_dev, info.st_ino


if os.name == 'nt':
    import msvcrt
else:
    import fcntl

    _renameat2 = getattr(ctypes.CDLL(None, use_errno=True), 'renameat2', None)
    if _renameat2 is not None:
        _renameat2.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
        _renameat2.restype = ctypes.c_int


def _publish_new(directory, root, part, final, fd):
    if os.name == 'nt':
        win_rename_new(fd, root / final)
    else:
        # RENAME_NOREPLACE keeps the compat-v1 inode single-linked and never truncates a collision.
        if _renameat2 is None:
            raise OSError(errno.ENOTSUP, 'Cache filesystem needs no-replace rename')
        if _renameat2(directory, os.fsencode(part), directory, os.fsencode(final), 1):
            code = ctypes.get_errno()
            raise OSError(code, os.strerror(code), final)


def _lock_part(fd):
    """A writer keeps the lock until its encoder and cleanup finish."""
    try:
        if os.name == 'nt':
            # Reserve one byte far past FFmpeg's maximum file size.
            os.lseek(fd, 1 << 40, os.SEEK_SET)
            try:
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            finally:
                os.lseek(fd, 0, os.SEEK_SET)
        else:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        if exc.errno in (errno.EAGAIN, errno.EACCES, errno.EDEADLK):
            return False
        raise
    return True


class PlaybackCache:
    def __init__(self, root, limit=20*1024**3, *, disk_guard=None, leases=None, hardware_enabled=None):
        self.root = Path(root).absolute()
        self.disk_guard, self.leases = disk_guard, leases
        self._part_min_age = max(0, int(os.environ.get('APP_GC_MIN_AGE_S', 86400)))
        self._root_id = None
        with self._directory(create=True) as directory:
            self._root_id = _file_id(os.fstat(directory))
        self.limit=limit;self.records={};self.jobs={};self.encode_lock=asyncio.Lock();self.probe_lock=asyncio.Lock()
        self.generation = 0
        self.probes={};self.probe_condition=asyncio.Condition();self.active_probes=0;self.active_warm_probes=0
        self.probe_slots = asyncio.Semaphore(2)
        self.ffmpeg=os.environ.get('FFMPEG_PATH','ffmpeg');self.ffprobe=os.environ.get('FFPROBE_PATH','ffprobe')
        self.hardware=Path('/dev/dri/renderD128').is_char_device()
        self.hardware_enabled = hardware_enabled
        self.vaapi_available = False
        self._vaapi_probe_task = None
        self.qsv_requested = os.environ.get('PLAYBACK_HWACCEL', '').lower() == 'qsv'
        self.qsv_available = None
        self._disk_lock = threading.RLock()
        self._entries = OrderedDict()  # key -> (bytes, last-use ns)
        self._bytes = 0
        self._pins = {}
        self._touches = {}
        self._encoding = set()
        self._indexed = False
        self._index_task = self._touch_task = self._index_retry = None
        self._index_ready = asyncio.Event()
        self._index_delay = .25
        self._prune_pending = False
        self._prune_delay = .25
        self._prune_retry = self._prune_task = self._loop = None
        self._closing = False
        self._close_task = None
        self._processes = set()

    @staticmethod
    def _signature(source):
        return source if isinstance(source, SourceSignature) else SourceSignature.capture(source)

    def _output(self, key):
        return self.root / (key + '.mp4')

    def target(self, source):
        return self._output(self._signature(source).play_key)

    @contextmanager
    def _directory(self, *, create=False):
        if len(self.root.parts) < 2:
            raise ValueError('播放缓存目录无效')
        with ExitStack() as guard:
            fd = open_directory_tree(guard, self.root, create=create, security=self._root_id is not None)
            if self._root_id is not None:
                self._verify_directory(fd)
            yield fd

    def _verify_directory(self, directory, *, visible=False):
        info = os.fstat(directory)
        if (_file_id(info) != self._root_id or not private_directory(info)
                or os.name == 'nt' and not private_windows_directory(directory)):
            raise PermissionError('播放缓存目录已变化或不再私有')
        if visible:
            current = self.root.lstat()
            if not os.path.samestat(info, current) or not private_directory(current):
                raise PermissionError('播放缓存目录已变化或不再私有')

    def _open_entry(self, directory, name, *, write=False, create=False, share_delete=False, delete=False):
        flags = os.O_RDWR if write else os.O_RDONLY
        if create:
            flags |= os.O_CREAT | os.O_EXCL
        if os.name == 'nt':
            return win_open(self.root / name, flags=flags, share_delete=share_delete, delete=delete)
        return os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=directory)

    def _owner_path(self, info):
        # NTFS overwrite opens may drop alternate streams; keep the stamp outside the encoder file.
        return self.root / f'.cloudrift-v1-{info.st_dev:x}-{info.st_ino:x}-{info.st_birthtime_ns:x}.owner'

    def _owner_marker(self, name, info):
        # Bind the persistent mark to this inode and compat-v1 key, not just to its spelling.
        return f'{name[:64]}:{info.st_dev}:{info.st_ino}'.encode('ascii')

    def _stamp(self, name, fd, info):
        mark = self._owner_marker(name, info)
        if os.name == 'nt':
            with os.fdopen(win_open(self._owner_path(info), flags=os.O_RDWR | os.O_CREAT | os.O_EXCL), 'wb') as stream:
                stream.write(mark)
                stream.flush()
                fsync_file_and_parent(stream.fileno())
        else:
            os.setxattr(fd, _OWNER_ATTR, mark, os.XATTR_CREATE)

    def _matches_owner(self, name, fd, info):
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not info.st_ino:
            return False
        expected = self._owner_marker(name, info)
        try:
            if os.name == 'nt':
                with os.fdopen(win_open(self._owner_path(info)), 'rb') as stream:
                    marker_info = os.fstat(stream.fileno())
                    if not stat.S_ISREG(marker_info.st_mode) or marker_info.st_nlink != 1:
                        return False
                    value = stream.read(len(expected) + 1)
            else:
                value = os.getxattr(fd, _OWNER_ATTR)
        except (FileNotFoundError, ValueError):
            return False
        except OSError as exc:
            if exc.errno not in (getattr(errno, 'ENODATA', -1), getattr(errno, 'ENOATTR', -1)):
                raise
            return False
        return value == expected

    @contextmanager
    def _owned(self, directory, name, *, write=False, share_delete=False, delete=False):
        fd = None
        try:
            if os.name == 'nt' or stat.S_ISREG(self._stat_entry(directory, name).st_mode):
                fd = self._open_entry(directory, name, write=write, share_delete=share_delete, delete=delete)
        except (FileNotFoundError, IsADirectoryError, ValueError):
            pass
        except OSError as exc:
            if exc.errno != errno.ELOOP:
                raise
        if fd is None:
            yield None
            return
        try:
            info = os.fstat(fd)
            yield (fd, info) if self._matches_owner(name, fd, info) else None
        finally:
            os.close(fd)

    def _remember(self, key, size, used):
        previous = self._entries.pop(key, None)
        self._bytes += size - (previous[0] if previous else 0)
        self._entries[key] = size, used
        self._touches[key] = used

    def _stat_entry(self, directory, name):
        if os.name == 'nt':
            return (self.root / name).lstat()
        return os.stat(name, dir_fd=directory, follow_symlinks=False)

    def _unlink_matching(self, directory, name, expected):
        try:
            found = self._stat_entry(directory, name)
            if not os.path.samestat(found, expected) or not stat.S_ISREG(found.st_mode) or found.st_nlink != 1:
                return False
            self._verify_directory(directory, visible=True)
            if os.name == 'nt':
                with os.fdopen(win_open(self.root / name, share_delete=True, delete=True), 'rb') as stream:
                    current = os.fstat(stream.fileno())
                    if not os.path.samestat(current, expected) or current.st_nlink != 1:
                        return False
                    win_unlink(stream.fileno())
            else:
                # POSIX has no unlink-by-fd. The inode check and the private directory
                # are both required before deleting by name under our mutation lock.
                os.unlink(name, dir_fd=directory)
            return True
        except FileNotFoundError:
            return False

    def _remove_owned(self, directory, name, expected=None, *, stale_part=False, older_than=None):
        with self._owned(directory, name, write=stale_part and os.name == 'nt', share_delete=True) as owned:
            if owned is None or expected is not None and _file_id(owned[1]) != expected:
                return False
            if stale_part and not _lock_part(owned[0]):
                return False
            if older_than is not None and (os.fstat(owned[0]).st_mtime >= older_than
                    or self.leases is not None and self.leases.is_leased(self.root / name)):
                return False
            if not self._unlink_matching(directory, name, owned[1]):
                return False
            if os.name == 'nt':
                self._remove_windows_stamp(directory, name, owned[1])
            return True

    def _remove_windows_stamp(self, directory, name, info):
        path = self._owner_path(info)
        expected = self._owner_marker(name, info)
        with os.fdopen(win_open(path, share_delete=True), 'rb') as stream:
            marker = os.fstat(stream.fileno())
            if marker.st_nlink == 1 and stream.read(len(expected) + 1) == expected:
                self._unlink_matching(directory, path.name, marker)

    def _prune_locked(self, keep=None, *, retry=False):
        if not self._indexed or self._prune_pending and not retry:
            return
        try:
            if self._bytes > self.limit:
                with self._directory() as directory:
                    for key, (size, _) in tuple(self._entries.items()):
                        if key == keep or key in self._pins:
                            continue
                        self._remove_owned(directory, key + '.mp4')
                        self._bytes -= size
                        del self._entries[key]
                        self._touches.pop(key, None)
                        if self._bytes <= self.limit:
                            break
        except (OSError, ValueError) as exc:
            self._prune_pending = True
            _LOG.warning('Playback cache eviction deferred: %s', exc)
            if self._loop is not None and not self._closing:
                self._loop.call_soon_threadsafe(self._schedule_prune_retry)
        else:
            self._prune_pending = False

    def _schedule_prune_retry(self):
        if not self._closing and self._prune_pending and self._prune_retry is None and self._prune_task is None:
            self._prune_retry = asyncio.get_running_loop().call_later(self._prune_delay, self._retry_prune)
            self._prune_delay = min(60, self._prune_delay * 2)

    def _retry_prune(self):
        self._prune_retry = None
        if not self._closing:
            self._prune_task = asyncio.create_task(self._run_prune_retry())

    async def _run_prune_retry(self):
        def prune():
            with self._disk_lock:
                self._prune_locked(retry=True)

        try:
            await run_blocking(prune)
        finally:
            self._prune_task = None
            if self._prune_pending:
                self._schedule_prune_retry()
            else:
                self._prune_delay = .25

    def _inventory(self, keep=None):
        scanned = {}
        cutoff = time.time() - self._part_min_age
        with self._directory() as directory, os.scandir(self.root if os.name == 'nt' else directory) as names:
            for item in names:
                match = _COPY_NAME.fullmatch(item.name)
                if not match:
                    continue
                key, partial = match.groups()
                if partial:
                    with self._disk_lock:
                        if key not in self._encoding and key not in self.jobs:
                            self._remove_owned(directory, item.name, stale_part=True, older_than=cutoff)
                    continue
                with self._owned(directory, item.name) as owned:
                    if owned and owned[1].st_size > 0:
                        scanned[key] = owned[1].st_size, owned[1].st_mtime_ns
        ordered = OrderedDict(sorted(scanned.items(), key=lambda item: item[1][1]))
        total = sum(size for size, _ in ordered.values())
        with self._disk_lock:
            if self._indexed:
                return
            # Recent hits and publications outrank untouched items seen during the scan.
            for key, entry in self._entries.items():
                total -= ordered.pop(key, (0, 0))[0]
                ordered[key] = entry
                total += entry[0]
            self._entries, self._bytes = ordered, total
            self._indexed = True
            self._prune_locked(keep)

    def _schedule_index(self):
        if not self._closing and not self._indexed and self._index_task is None and self._index_retry is None:
            self._index_task = asyncio.create_task(self._run_inventory())

    async def _run_inventory(self):
        try:
            await run_blocking(self._inventory)
        except Exception as exc:
            if not self._closing:
                _LOG.warning('Playback cache inventory could not finish; retry in %gs: %s', self._index_delay, exc)
                self._index_retry = asyncio.get_running_loop().call_later(self._index_delay, self._retry_index)
                self._index_delay = min(60, self._index_delay * 2)
        else:
            self._index_delay = .25
            self._index_ready.set()
        finally:
            self._index_task = None

    def _retry_index(self):
        self._index_retry = None
        if not self._closing:
            self._schedule_index()

    def start(self, *, probe_hardware=False):
        """Start cache maintenance from the application event loop."""
        if self._closing:
            return
        self._loop = asyncio.get_running_loop()
        if probe_hardware and self.hardware and self._vaapi_probe_task is None:
            self._vaapi_probe_task = self._loop.create_task(self._cache_vaapi_probe())
        self._schedule_index()
        self._schedule_prune_retry()
        if self._touch_task is None:
            self._touch_task = asyncio.create_task(self._maintain())

    async def wait_index(self):
        self.start()
        if not self._indexed:
            await self._index_ready.wait()

    def _flush_touches(self):
        with self._disk_lock:
            keys = tuple(self._touches)
        for key in keys:
            with self._disk_lock:
                used = self._touches.pop(key, None)
                if used is None:
                    continue
                name = key + '.mp4'
                try:
                    with self._directory() as directory, self._owned(directory, name) as owned:
                        if owned:
                            os.utime(self.root / name if os.name == 'nt' else owned[0], ns=(used, used))
                except (OSError, ValueError):
                    pass  # Usage order still lives in memory; never break a playback on a touch.

    async def _maintain(self):
        while True:
            await asyncio.sleep(5)
            await run_blocking(self._flush_touches)
            self._schedule_index()

    def _ready_copy(self, key, *, touch=False):
        path = self._output(key)
        with self._directory() as directory, self._owned(directory, path.name) as owned:
            info = owned[1] if owned and owned[1].st_size else None
        if info and touch:
            self._remember(key, info.st_size, time.time_ns())
        return PlaybackCopy(path, info) if info else None

    def ready(self, source):
        key = self._signature(source).play_key
        with self._disk_lock:
            copy = self._ready_copy(key)
            return copy.path if copy else None

    def _partial_copy(self, key):
        record = self.records.get(key)
        job = self.jobs.get(key)
        if not record or not job or job.cancelling() or record.get('resetting') or record.get('error'):
            return None
        attempt = record['attempt']
        if not attempt.started or attempt.finished:
            return None
        path = self._output(key).with_suffix('.part.mp4')
        with self._directory() as directory, self._owned(directory, path.name) as owned:
            info = owned[1] if owned else None
        return PlaybackCopy(path, info, attempt) if info and info.st_size > 4096 else None

    def streaming(self, source):
        key = self._signature(source).play_key
        with self._disk_lock:
            copy = self._partial_copy(key)
            return copy.path if copy else None

    def _select_copy(self, key, attempt, owner):
        with self._disk_lock:
            copy = self._ready_copy(key, touch=True)
            if copy is None and attempt is not None:
                copy = self._partial_copy(key)
                if copy is not None and copy.attempt is not attempt:
                    return
            if copy is not None:
                # Completed responses and POSIX progressive responses read the checked inode.
                if copy.attempt is None or os.name != 'nt':
                    with ExitStack() as guard:
                        directory = guard.enter_context(self._directory())
                        owned = guard.enter_context(self._owned(directory, copy.path.name))
                        if owned is None or _file_id(owned[1]) != _file_id(copy.stat_result):
                            return
                        copy.handle = guard.enter_context(os.fdopen(os.dup(owned[0]), 'rb'))
                        copy.guard = guard.pop_all()
                self._pins[key] = self._pins.get(key, 0) + 1
                owner.append(copy)

    def _release_copy(self, key, copy):
        try:
            if copy.guard is not None:
                copy.guard.close()
        finally:
            with self._disk_lock:
                if self._pins[key] == 1:
                    del self._pins[key]
                    self._prune_locked()
                else:
                    self._pins[key] -= 1

    @asynccontextmanager
    async def lease(self, source):
        self.start()
        if not isinstance(source, SourceSignature):
            source = await run_blocking(self._signature, source)
        key = source.play_key
        record = self.records.get(key)
        job = self.jobs.get(key)
        attempt = None
        if record and job and not job.cancelling() and not record.get('resetting') and not record.get('error'):
            attempt = record.get('attempt')
        if attempt is not None:
            # Claim the running encoder before the file check can yield to a competing request.
            attempt.clients += 1
            record['clients'] = record.get('clients', 0) + 1
        owner = []  # Keep ownership even if cancellation arrives during blocking selection.
        try:
            await run_blocking(self._select_copy, key, attempt, owner)
            copy = owner[0] if owner else None
            if copy is not None and copy.attempt is not None and record['attempt'] is attempt:
                record['warm'] = False
            yield copy
        finally:
            try:
                if owner:
                    await run_blocking(self._release_copy, key, owner[0])
            finally:
                if attempt is not None:
                    attempt.clients -= 1
                    record['clients'] -= 1

    def _read_windows_part(self, key, copy, offset):
        with self._disk_lock:
            attempt = copy.attempt
            if attempt.finished and not attempt.published:
                raise RuntimeError(_INCOMPLETE)
            path = self._output(key) if attempt.published else copy.path
            try:
                with self._directory() as directory, self._owned(directory, path.name) as owned:
                    if owned is None or _file_id(owned[1]) != _file_id(copy.stat_result):
                        raise RuntimeError(_INCOMPLETE)
                    with os.fdopen(os.dup(owned[0]), 'rb') as reader:
                        reader.seek(offset)
                        return reader.read(256 * 1024), attempt.published
            except (FileNotFoundError, ValueError):
                raise RuntimeError(_INCOMPLETE) from None

    async def stream(self, source, *, copy=None):
        source = source if isinstance(source, SourceSignature) else await run_blocking(self._signature, source)
        if copy is None:
            async with self.lease(source) as claimed:
                if not claimed:
                    raise RuntimeError(_INCOMPLETE)
                async for chunk in self.stream(source, copy=claimed):
                    yield chunk
            return
        if copy.attempt is None:
            while chunk := await run_blocking(copy.handle.read, 256 * 1024):
                yield chunk
            return
        key = source.play_key
        offset = 0
        handle = copy.handle
        published = False
        while True:
            if handle is None:
                chunk, published = await run_blocking(self._read_windows_part, key, copy, offset)
            else:
                chunk = await run_blocking(handle.read, 256 * 1024)
            if chunk:
                offset += len(chunk)
                yield chunk
            elif published:
                return
            elif copy.attempt.published:
                # The preceding POSIX read may have reached EOF just before the last write.
                published = True
            elif copy.attempt.finished:
                raise RuntimeError(_INCOMPLETE)
            else:
                await asyncio.sleep(.1)

    @contextmanager
    def _source_input(self, source):
        with open_regular_file(source.path) as (handle, info):
            if _source_identity(info) != _source_identity(source.stat_result):
                raise RuntimeError('原文件在准备期间发生变化，请重新打开作品')
            if os.name != 'nt':
                fd = handle.fileno()
                yield Path(f'/proc/self/fd/{fd}'), {'pass_fds': (fd,)}
            else:
                with self._directory(create=True) as directory:
                    self._verify_directory(directory, visible=True)
                    with tempfile.TemporaryDirectory(prefix='input-', dir=self.root) as temporary:
                        target = Path(temporary) / ('input' + source.path.suffix)
                        with target.open('xb') as dest:
                            shutil.copyfileobj(handle, dest, 1024 * 1024)
                        yield target, {}

    async def probe(self, path, **process_options):
        async with self.probe_slots:
            if process_options:  # Already-open managed output probe.
                return await self._probe(path, **process_options)
            source = next((entry.get('source') for entry in self.probes.values() if entry.get('task') is asyncio.current_task()), None)
            source = source or await run_blocking(self._signature, path)
            guard = ExitStack()
            try:
                safe_path, options = await run_blocking(guard.enter_context, self._source_input(source))
                return await self._probe(safe_path, **options)
            finally:
                await run_blocking(guard.close)

    async def _probe(self, path, **process_options):
        proc=None
        try:
            proc=await self._spawn_process(self.ffprobe,'-v','error','-protocol_whitelist','file,pipe','-format_whitelist','mov,mp4,m4a,3gp,3g2,mj2,matroska,webm,avi,mpegts,flv',
                '-show_entries','stream=codec_type,codec_name,pix_fmt,width,height:format=duration','-of','json',str(path),
                stdout=asyncio.subprocess.PIPE,stderr=asyncio.subprocess.DEVNULL,**process_options)
            stdout,_=await asyncio.wait_for(proc.communicate(),30)
            if proc.returncode:raise RuntimeError('文件暂时无法读取，原文件已保留；请稍后重试播放')
            return json.loads(stdout)
        except FileNotFoundError as exc:
            raise RuntimeError('播放兼容组件尚未就绪，请更新本项目镜像后重试') from exc
        except asyncio.TimeoutError as exc:
            raise RuntimeError('读取这个视频超时，请稍后重试播放；原文件已保留') from exc
        finally:
            await self._reap_process(proc)

    async def _spawn_process(self, *args, **kwargs):
        if self._closing:
            raise asyncio.CancelledError
        proc = await asyncio.create_subprocess_exec(*args, **kwargs)
        self._processes.add(proc)
        if self._closing:
            self._kill_process(proc)
        return proc

    @staticmethod
    def _kill_process(proc):
        if proc.returncode is None:
            with suppress(ProcessLookupError):
                proc.kill()

    async def _reap_process(self, proc):
        if proc is not None:
            running = proc.returncode is None
            self._kill_process(proc)
            # A full asyncio pipe can stay paused even after the process has exited.
            if isinstance(proc, asyncio.subprocess.Process) and any(
                    pipe is not None and not pipe.at_eof() for pipe in (proc.stdout, proc.stderr)):
                await proc.communicate()
            elif running:
                await proc.wait()
            self._processes.discard(proc)

    async def probe_record(self, path, key, entry):
        started=False
        try:
            async with self.probe_condition:
                await self.probe_condition.wait_for(lambda: self.active_probes<2 and (
                    not entry['warm'] or (not self.active_warm_probes and not any(
                        not item['warm'] and not item['started'] for item in self.probes.values()))))
                entry['started']=True;started=True;was_warm=entry['warm']
                self.active_probes+=1;self.active_warm_probes+=int(was_warm)
                self.probe_condition.notify_all()
            info=await self.probe(path)
            record={'compatible':needs_compatibility(path,info),'duration':duration(info),'progress':0}
            record=self.records.setdefault(key,record)
            self.trim_records(key)
            return record
        finally:
            async with self.probe_condition:
                if started:self.active_probes-=1;self.active_warm_probes-=int(was_warm)
                if self.probes.get(key) is entry:self.probes.pop(key)
                self.probe_condition.notify_all()

    def _touch_ready(self, source):
        key = self._signature(source).play_key
        with self._disk_lock:
            return self._ready_copy(key, touch=True) is not None

    def _forget_job(self, key, job):
        if self.jobs.get(key) is job:
            self.jobs.pop(key)

    @staticmethod
    def _has_clients(record):
        attempt = record.get('attempt')
        return attempt.clients > 0 if attempt is not None else bool(record.get('clients'))

    def _preempt_warm(self, key):
        cancelled = []
        for old, job in self.jobs.items():
            record = self.records[old]
            if old != key and record.get('warm') and not self._has_clients(record):
                if not job.cancelling():
                    job.cancel()
                cancelled.append((old, job))
        return cancelled

    async def prepare(self, source, force=False, retry=False, warm=False):
        if self._closing:
            raise asyncio.CancelledError
        self.start()
        generation = self.generation
        source = source if isinstance(source, SourceSignature) else await run_blocking(self._signature, source)
        path, key = source.path, source.play_key
        output = self._output(key)
        if not warm and key in self.jobs:
            self.records[key]['warm'] = False
        if await run_blocking(self._touch_ready, source):
            return {'status':'ready','mode':'compatible'}
        if not warm:
            self._preempt_warm(key)
        record=self.records.get(key)
        while record is None:
            async with self.probe_condition:
                if generation != self.generation:
                    raise asyncio.CancelledError
                record=self.records.get(key)
                entry=self.probes.get(key) if record is None else None
                stale=entry['task'] if entry is not None and entry['task'].cancelling() else None
                if record is None and entry is None:
                    if len(self.probes)>=16 or (warm and sum(item['warm'] for item in self.probes.values())>=8):
                        return {'status':'waiting','progress':None}
                    entry={'warm':warm,'started':False,'waiters':0,'source':source}
                    self.probes[key]=entry
                    entry['task']=asyncio.create_task(self.probe_record(path,key,entry))
                    entry['task'].add_done_callback(lambda task: None if task.cancelled() else task.exception())
                elif entry is not None and stale is None and not warm:
                    entry['warm']=False
                    self.probe_condition.notify_all()
                task=entry['task'] if entry is not None and stale is None else None
                if task is not None:entry['waiters']+=1
            if stale is not None:
                try:await asyncio.shield(stale)
                except asyncio.CancelledError:
                    if asyncio.current_task().cancelling():raise
                except Exception:pass
                continue
            if task is not None:
                try:record=await asyncio.shield(task)
                finally:
                    async with self.probe_condition:
                        entry['waiters']-=1
                        if not entry['waiters'] and not task.done():
                            task.cancel()
                            if not entry['started'] and self.probes.get(key) is entry:
                                self.probes.pop(key);self.probe_condition.notify_all()
        async with self.probe_lock:
            had_job = key in self.jobs
            ready = await run_blocking(self._touch_ready, source)
            if generation != self.generation:
                raise asyncio.CancelledError
            if ready:
                return {'status':'ready','mode':'compatible'}
            record=self.records.setdefault(key,record)
            self.trim_records(key)
            record['requested']=time.monotonic()
            if key not in self.jobs or not warm:record['warm']=warm
            if not force and not record['compatible']:return {'status':'ready','mode':'original'}
            if retry:record.pop('error',None)
            if record.get('error'):return {'status':'failed','message':record['error']}
            streaming = await run_blocking(self.streaming, source) if key in self.jobs else None
            if generation != self.generation:
                raise asyncio.CancelledError
            if had_job and key not in self.jobs:
                ready = await run_blocking(self._touch_ready, source)
                if generation != self.generation:
                    raise asyncio.CancelledError
                if ready:
                    return {'status':'ready','mode':'compatible'}
                if record.get('error'):
                    return {'status':'failed','message':record['error']}
                streaming = None
            if streaming:
                return {'status':'ready','mode':'compatible','streaming':True}
            if key not in self.jobs:
                if not warm:
                    cancelled = self._preempt_warm(key)
                    if cancelled:
                        await asyncio.gather(*(job for _, job in cancelled), return_exceptions=True)
                        for old, job in cancelled:
                            self._forget_job(old, job)
                    if generation != self.generation:
                        raise asyncio.CancelledError
                if len(self.jobs)>=3:return {'status':'waiting','progress':None}
                record['progress'] = 0
                record['attempt'] = _EncodeAttempt()
                job = self.jobs[key] = asyncio.create_task(self.convert(source, output, record))
                job.add_done_callback(lambda task: self._forget_job(key, task))
            return {'status':'preparing','progress':record['progress']}

    def trim_records(self, key):
        # shortcut: Keep only recent probes; scan the library only on explicit user request.
        if len(self.records)>512:
            for old in list(self.records):
                if old!=key and old not in self.jobs:
                    del self.records[old];break

    def _discard_part(self, temporary, identity):
        with self._disk_lock, self._directory() as directory:
            self._remove_owned(directory, temporary.name, expected=identity)

    def _check_space(self, source, temporary):
        expected = min(self.limit, 2 * 1024**3, max(source.stat_result.st_size * 4, 64 * 1024**2))
        if self.disk_guard is not None:
            self.disk_guard.check_space('data', expected)
            return
        with self._directory() as directory:
            if os.name == 'nt':
                free = shutil.disk_usage(self.root).free
            else:
                usage = os.fstatvfs(directory)
                free = usage.f_bavail * usage.f_frsize
        if free < expected + 2 * 1024**3:
            raise RuntimeError(_DISK_MESSAGE)

    def _write_space_error(self, exc):
        if DiskGuard.is_enospc(exc):
            if self.disk_guard is not None:
                self.disk_guard.record_write_space_error('data', exc)
            return DiskLowError('data', 'write_enospc', None, 0)
        return None

    def _reserve_part(self, temporary, identity, reservation=None):
        if temporary.parent != self.root or not _COPY_NAME.fullmatch(temporary.name) or not temporary.name.endswith('.part.mp4'):
            raise ValueError('播放临时路径无效')
        with self._disk_lock, self._directory() as directory:
            try:
                self._stat_entry(directory, temporary.name.removesuffix('.part.mp4') + '.mp4')
            except FileNotFoundError:
                pass
            else:
                raise RuntimeError(_UNOWNED)
            def create():
                return self._open_entry(directory, temporary.name, write=True, create=True, share_delete=True)

            try:
                fd = create()
            except FileExistsError as exc:
                if not self._remove_owned(directory, temporary.name, stale_part=True):
                    raise RuntimeError(_UNOWNED) from exc
                try:
                    fd = create()
                except FileExistsError as collision:
                    raise RuntimeError(_UNOWNED) from collision
            with ExitStack() as guard:
                guard.callback(os.close, fd)
                info = os.fstat(fd)
                try:
                    if reservation is not None and not _lock_part(fd):
                        raise PermissionError('播放缓存分片正在使用')
                    self._stamp(temporary.name, fd, info)
                except OSError:
                    self._unlink_matching(directory, temporary.name, info)
                    raise
                identity.append(_file_id(info))
                if reservation is not None:
                    reservation.enter_context(guard.pop_all())
                    return fd

    def _reset_part(self, temporary):
        if temporary.parent != self.root:
            raise RuntimeError(_UNOWNED)
        with self._disk_lock, self._directory() as directory, self._owned(directory, temporary.name, write=True) as owned:
            if owned is None:
                raise RuntimeError(_UNOWNED)
            os.ftruncate(owned[0], 0)

    @contextmanager
    def _encoder_output(self, temporary, reservation=None):
        if temporary.parent != self.root:
            raise RuntimeError(_UNOWNED)
        with self._directory() as directory, self._owned(directory, temporary.name, write=True) as owned:
            if owned is None:
                raise RuntimeError(_UNOWNED)
            # FFmpeg keeps using the verified inode even if the Linux directory is moved.
            if os.name == 'nt':
                yield temporary, {}
            else:
                fd = owned[0] if reservation is None else reservation
                if not os.path.samestat(os.fstat(fd), owned[1]):
                    raise RuntimeError(_UNOWNED)
                # Inherit the same locked inode so an orphaned encoder still protects it.
                yield Path(f'/proc/self/fd/{fd}'), {'pass_fds': (fd,)}

    @staticmethod
    def _validate_source(source):
        try:
            with open_regular_file(source.path) as (_, info):
                if _source_identity(info) == _source_identity(source.stat_result):
                    return
        except (OSError, ValueError, RuntimeError):
            pass
        raise RuntimeError('原文件在准备期间发生变化，请重新打开作品')

    async def convert(self, source, output, record):
        source = source if isinstance(source, SourceSignature) else await run_blocking(self._signature, source)
        if output != self._output(source.play_key):
            raise ValueError('播放副本路径无效')
        temporary=output.with_suffix('.part.mp4')
        attempt = record.get('attempt')
        identity = []
        reservation = ExitStack()
        try:
            async with self.encode_lock:
                self._encoding.add(source.play_key)
                if self.leases is not None:
                    reservation.enter_context(self.leases.lease(temporary))
                await run_blocking(self._check_space, source, temporary)
                record['_part_lease'] = await run_blocking(self._reserve_part, temporary, identity, reservation)
                if attempt is not None:
                    attempt.started = True
                record['_verified_input'] = source
                await self.encode(source.path,temporary,record)
                if self.disk_guard is not None:
                    await run_blocking(self.disk_guard.check_space, 'data')
                await run_blocking(self.publish, temporary, output, source=source, _attempt=attempt,
                                   _identity=identity[0])
                self._schedule_index()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if isinstance(exc, DiskLowError) or self._write_space_error(exc):
                record['error'] = _DISK_MESSAGE
            else:
                record['error']=str(exc) if isinstance(exc,RuntimeError) else '播放准备失败，请稍后重试；原文件已保留'
        finally:
            if attempt is not None:
                attempt.finished = True
            try:
                if identity:
                    await run_blocking(self._discard_part, temporary, identity[0])
            except (OSError, ValueError):
                _LOG.warning('Playback temporary file cleanup deferred', exc_info=True)
            finally:
                record.pop('_part_lease', None)
                record.pop('_verified_input', None)
                reservation.close()
                self._encoding.discard(source.play_key)
                self._forget_job(source.play_key, asyncio.current_task())

    @staticmethod
    def _qsv_device():
        return ['-init_hw_device', 'vaapi=va:/dev/dri/renderD128', '-init_hw_device', 'qsv=qs@va',
                '-filter_hw_device', 'qs']

    async def _probe_qsv(self):
        return await self._probe_encoder(self._qsv_device(), 'h264_qsv', 'format=nv12,hwupload=extra_hw_frames=16')

    async def _probe_vaapi(self):
        device = ['-init_hw_device', 'vaapi=va:/dev/dri/renderD128', '-filter_hw_device', 'va']
        return await self._probe_encoder(device, 'h264_vaapi', 'format=nv12,hwupload')

    async def _cache_vaapi_probe(self):
        self.vaapi_available = await self._probe_vaapi()

    async def _probe_encoder(self, device, encoder, upload_filter):
        proc = None
        try:
            proc = await self._spawn_process(
                self.ffmpeg, '-nostdin', '-v', 'error', *device, '-f', 'lavfi',
                '-i', 'color=s=64x64:r=1', '-vf', upload_filter,
                '-frames:v', '1', '-c:v', encoder, '-f', 'null', '-',
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
            return await asyncio.wait_for(proc.wait(), 10) == 0
        except (OSError, asyncio.TimeoutError):
            return False
        finally:
            await self._reap_process(proc)

    async def encode(self, path, temporary, record):
        hardware = self.hardware and not record.get('software')
        if hardware and self.hardware_enabled is not None:
            hardware = await run_blocking(self.hardware_enabled)
        if hardware:
            if self.qsv_requested and self.qsv_available is None:
                self.qsv_available = await self._probe_qsv()
            if self.qsv_requested and self.qsv_available:
                hardware = 'qsv'
            else:
                if self._vaapi_probe_task is not None:
                    if self._vaapi_probe_task.done() and not self.vaapi_available:
                        self._vaapi_probe_task = asyncio.create_task(self._cache_vaapi_probe())
                    await asyncio.shield(self._vaapi_probe_task)
                hardware = self.vaapi_available or (self._vaapi_probe_task is None and not self.qsv_requested)
        try:await self._encode(path,temporary,record,hardware)
        except (RuntimeError, asyncio.TimeoutError):
            if not hardware:raise
            record['software'] = True
            if self._has_clients(record):
                raise RuntimeError('核显转换暂时失败，请点重试播放；将改用软件兼容，原文件已保留')
            # Do not admit a new reader between the check and deleting the failed GPU part.
            record['resetting'] = True
            try:
                await run_blocking(self._reset_part, temporary)
            finally:
                record.pop('resetting', None)
            record['progress']=0
            await self._encode(path,temporary,record,False)
    async def _encode(self, path, temporary, record, hardware=False):
        guard = ExitStack()
        try:
            destination, process_options = await run_blocking(
                guard.enter_context, self._encoder_output(temporary, record.get('_part_lease')))
            source = record.get('_verified_input') or await run_blocking(self._signature, path)
            source_path, source_options = await run_blocking(guard.enter_context, self._source_input(source))
            if source_options:
                process_options = {'pass_fds': process_options.get('pass_fds', ()) + source_options['pass_fds']}
            await self._encode_to(source_path, temporary, record, hardware, destination, process_options)
        finally:
            await run_blocking(guard.close)

    async def _encode_to(self, path, temporary, record, hardware, destination, process_options):
        proc = stderr = None
        try:
            device=['-hwaccel','vaapi','-hwaccel_device','/dev/dri/renderD128','-hwaccel_output_format','vaapi'] if hardware else []
            scale='w=min(1920\\,iw):h=min(1920\\,ih):force_original_aspect_ratio=decrease:force_divisible_by=2'
            video=['-vf','scale_vaapi='+scale+':format=nv12','-c:v','h264_vaapi','-qp','23'] if hardware else [
                '-vf','scale='+scale,'-c:v','libx264','-preset','ultrafast','-crf','23','-pix_fmt','yuv420p','-threads','2','-filter_threads','1']
            if hardware == 'qsv':
                device = self._qsv_device()
                video = ['-vf', 'scale='+scale+',format=nv12,hwupload=extra_hw_frames=16',
                         '-c:v', 'h264_qsv', '-global_quality', '23']
            proc=await self._spawn_process(self.ffmpeg,'-nostdin','-hide_banner','-loglevel','error','-xerror',
                '-protocol_whitelist','file,pipe','-format_whitelist','mov,mp4,m4a,3gp,3g2,mj2,matroska,webm,avi,mpegts,flv','-threads','2',*device,'-i',str(path),'-map','0:v:0','-map','0:a:0?',*video,
                '-g','30','-bf','0',
                '-c:a','aac','-b:a','128k','-map_metadata','-1','-movflags','+frag_keyframe+empty_moov+default_base_moof',
                '-frag_duration','500000','-flush_packets','1','-fs',str(min(self.limit,2*1024**3)),
                '-progress','pipe:1','-nostats','-y','-f','mp4',str(destination),
                stdout=asyncio.subprocess.PIPE,stderr=asyncio.subprocess.PIPE,**process_options)
            async def disk_failure():
                carry, full = b'', False
                while proc.stderr is not None and (chunk := await proc.stderr.read(4096)):
                    sample = carry + chunk.lower()
                    full = full or any(marker in sample for marker in _SPACE_ERRORS)
                    carry = sample[-64:]
                return full

            stderr = asyncio.create_task(disk_failure())
            async def progress():
                check_at = 0
                while line:=await proc.stdout.readline():
                    now = time.monotonic()
                    if not self._has_clients(record) and now-record['requested']>10:raise asyncio.CancelledError
                    if self.disk_guard is not None and now >= check_at:
                        await run_blocking(self.disk_guard.check_space, 'data')
                        check_at = now + 1
                    if line.startswith(b'out_time_us=') and record['duration']:
                        value=line.strip().split(b'=',1)[1]
                        if value.isdigit():record['progress']=min(99,int(value)/(record['duration']*10000))
                await proc.wait()
            await asyncio.wait_for(progress(),max(60,min(1800,record['duration']*5)) if record['duration'] else 1800)
            if await stderr:
                raise self._write_space_error(OSError(errno.ENOSPC, _DISK_MESSAGE))
            if proc.returncode:raise RuntimeError('这个视频暂时无法转换，请重试播放；原文件已保留')
            info=await self.probe(destination, **process_options);output_duration=duration(info)
            if needs_compatibility(temporary,info) or output_duration<=0 or (record['duration'] and abs(output_duration-record['duration'])>max(.25,record['duration']*.01)):
                raise RuntimeError('播放副本完整性检查未通过，未替换原文件，请重试')
        except FileNotFoundError as exc:
            raise RuntimeError('播放兼容组件尚未就绪，请更新本项目镜像后重试') from exc
        finally:
            if stderr is not None:
                stderr.cancel()
                await asyncio.gather(stderr, return_exceptions=True)
            await self._reap_process(proc)

    def prune(self, keep):
        """Explicit initial inventory for callers outside the async application."""
        if not self._indexed:
            self._inventory(keep.stem)
        else:
            with self._disk_lock:
                self._prune_locked(keep.stem)

    def publish(self, temporary, output, *, source=None, _attempt=None, _identity=None):
        temporary, output = Path(temporary), Path(output)
        match = _COPY_NAME.fullmatch(output.name)
        if (output.parent != self.root or not match or match[2] or
                temporary != output.with_suffix('.part.mp4')):
            raise ValueError('播放副本路径无效')
        with self._directory() as directory, self._owned(
                directory, temporary.name, write=True, share_delete=True, delete=os.name == 'nt') as owned:
            if not owned or not owned[1].st_size or (_identity is not None and _file_id(owned[1]) != _identity):
                raise RuntimeError('播放副本未完整生成，请重试')
            fd, info = owned
            if os.name != 'nt':
                os.fchmod(fd, 0o600)
            fsync_file_and_parent(fd)
            if source is not None:
                self._validate_source(source)
            with self._disk_lock:
                if _file_id(self._stat_entry(directory, temporary.name)) != _file_id(info):
                    raise RuntimeError('播放副本未完整生成，请重试')
                self._verify_directory(directory, visible=True)
                try:
                    _publish_new(directory, self.root, temporary.name, output.name, fd)
                except FileExistsError as exc:
                    raise RuntimeError(_UNOWNED) from exc
                if os.name != 'nt':
                    try:
                        fsync_file_and_parent(directory)
                    except OSError:
                        self._unlink_matching(directory, output.name, info)
                        raise
                if _attempt is not None:
                    _attempt.published = True
                key = output.stem
                self._remember(key, info.st_size, time.time_ns())
                self._prune_locked(key)

    async def close(self):
        await self.shutdown()

    async def shutdown(self, timeout_s=20.0):
        if self._close_task is None:
            self._closing = True
            self.generation += 1
            self._close_task = asyncio.create_task(self._drain())
        done, _ = await asyncio.wait({self._close_task}, timeout=timeout_s)
        if done:
            self._close_task.result()
        else:
            _LOG.warning('Playback shutdown timed out; remaining cleanup is draining')

    async def _drain(self):
        for proc in tuple(self._processes):
            self._kill_process(proc)
        if self._vaapi_probe_task is not None:
            self._vaapi_probe_task.cancel()
            await asyncio.gather(self._vaapi_probe_task, return_exceptions=True)
        self._index_ready.set()
        if self._index_retry is not None:
            self._index_retry.cancel()
            self._index_retry = None
        if self._prune_retry is not None:
            self._prune_retry.cancel()
            self._prune_retry = None
        if self._prune_task is not None:
            self._prune_task.cancel()
            await asyncio.gather(self._prune_task, return_exceptions=True)
        entries=list(self.probes.items());probes=[entry['task'] for _,entry in entries]
        for probe in probes:
            if not probe.cancelling():probe.cancel()
        await asyncio.gather(*probes,return_exceptions=True)
        for key,entry in entries:
            if self.probes.get(key) is entry:self.probes.pop(key)
        jobs=list(self.jobs.values())
        for job in jobs:
            if not job.cancelling():job.cancel()
        await asyncio.gather(*jobs,return_exceptions=True)
        for key, job in list(self.jobs.items()):
            if job.done():
                self.jobs.pop(key)
        if self._touch_task is not None:
            self._touch_task.cancel()
            await asyncio.gather(self._touch_task, return_exceptions=True)
            self._touch_task = None
        if self._index_task is not None:
            self._index_task.cancel()
            await asyncio.gather(self._index_task, return_exceptions=True)
            self._index_task = None
        await asyncio.gather(*(self._reap_process(proc) for proc in tuple(self._processes)), return_exceptions=True)
        await run_blocking(self._flush_touches)
