"""Private, bounded storage for screenshots supplied by the authenticated client."""
import hashlib
import logging
import os
import re
import shutil
import sqlite3
import stat
import struct
import subprocess
import time
import zlib
from contextlib import ExitStack, closing, contextmanager, nullcontext, suppress
from io import BytesIO
from pathlib import Path
from uuid import uuid4

from .disk_guard import DiskGuard, DiskLowError
from .fs_guard import mkdir_at, open_directory, open_directory_tree, private_directory, private_windows_directory, win_open
from .maintenance import LeaseRegistry, fsync_file_and_parent

try:
    from PIL import Image
except (ImportError, OSError):
    Image = None

MAX_UPLOAD_BYTES = 48 * 1024
_MIN_UPLOAD_BYTES = 28  # A valid 1x1 lossless WebP fits in 28 bytes.
DEFAULT_MAX_BYTES = 256 * 1024 * 1024
MAX_DIMENSION = 2048
MAX_PIXELS = 1024 * 1024
MIME_TYPES = {'PNG': 'image/png', 'JPEG': 'image/jpeg', 'WEBP': 'image/webp'}
_PNG = b'\x89PNG\r\n\x1a\n'
_REL_PATH = re.compile(r'([0-9a-f]{2})/([0-9a-f]{64})-[0-9a-f]{32}\.img')
_COLS = ('event_id', 'rel_path', 'mime_type', 'size_bytes', 'sha256', 'width', 'height',
         'created_at', 'last_accessed_at')
_LOG = logging.getLogger(__name__)


class ThumbnailInvalid(ValueError):
    pass


class ThumbnailTooLarge(ValueError):
    pass


class ThumbnailNotFound(LookupError):
    pass


class ThumbnailUnavailable(RuntimeError):
    pass


class ThumbnailQuota(RuntimeError):
    pass


def ensure_schema(conn):
    conn.execute('''CREATE TABLE IF NOT EXISTS browse_history_thumbnails (
        event_id TEXT PRIMARY KEY, rel_path TEXT NOT NULL, mime_type TEXT NOT NULL,
        size_bytes INTEGER NOT NULL, sha256 TEXT NOT NULL, width INTEGER, height INTEGER,
        created_at INTEGER NOT NULL, last_accessed_at INTEGER NOT NULL)''')
    conn.execute('''CREATE INDEX IF NOT EXISTS browse_history_thumbnails_lru
        ON browse_history_thumbnails(last_accessed_at ASC, event_id ASC)''')
    conn.execute('''CREATE TABLE IF NOT EXISTS browse_history_thumbnail_gc (
        rel_path TEXT PRIMARY KEY, size_bytes INTEGER NOT NULL)''')


def queue_discard(conn, event_query, params):
    # The selector is internal SQL with bound values, never supplied by a request.
    condition = ' WHERE event_id IN (' + event_query + ')'
    conn.execute('INSERT OR IGNORE INTO browse_history_thumbnail_gc SELECT rel_path, size_bytes'
                 ' FROM browse_history_thumbnails' + condition, params)
    conn.execute('DELETE FROM browse_history_thumbnails' + condition, params)


def _png_dimensions(data):
    offset, dimensions, pixels = len(_PNG), None, False
    while offset + 12 <= len(data):
        length, kind = struct.unpack_from('>I4s', data, offset)
        end = offset + length + 12
        if end > len(data) or zlib.crc32(data[offset + 4:end - 4]) != struct.unpack_from('>I', data, end - 4)[0]:
            break
        if kind == b'IHDR' and offset == len(_PNG) and length == 13:
            dimensions = struct.unpack_from('>II', data, offset + 8)
        elif dimensions is None or kind in {b'IHDR', b'acTL', b'fcTL', b'fdAT'}:
            break
        elif kind == b'IDAT':
            pixels = True
        elif kind == b'IEND':
            if not length and end == len(data) and pixels:
                return dimensions
            break
        offset = end
    raise ThumbnailInvalid('PNG 截图不完整或格式无效')


def _jpeg_dimensions(data):
    offset, dimensions, scanning, has_scan = 2, None, False, False
    while offset < len(data):
        if scanning:
            offset = data.find(b'\xff', offset)
            if offset < 0:
                break
        elif data[offset] != 255:
            break
        while offset < len(data) and data[offset] == 255:
            offset += 1
        if offset == len(data):
            break
        marker = data[offset]
        offset += 1
        if scanning and (marker == 0 or 0xd0 <= marker <= 0xd7):
            continue
        scanning = False
        if marker == 0xd9:
            if dimensions and has_scan and offset == len(data):
                return dimensions
            break
        if marker in {0, 1, 0xd8} or 0xd0 <= marker <= 0xd7 or offset + 2 > len(data):
            break
        length = int.from_bytes(data[offset:offset + 2], 'big')
        if length < 2 or offset + length > len(data):
            break
        if marker in {0xc0, 0xc1, 0xc2}:
            if dimensions or length < 8:
                break
            height, width = struct.unpack_from('>HH', data, offset + 3)
            dimensions = (width, height)
        elif marker == 0xda:
            if not dimensions:
                break
            has_scan = scanning = True
        offset += length
    raise ThumbnailInvalid('JPEG 截图不完整或格式无效')


def _webp_dimensions(data):
    if int.from_bytes(data[4:8], 'little') != len(data) - 8:
        raise ThumbnailInvalid('WebP 截图不完整或格式无效')
    offset, canvas, frame = 12, None, None
    while offset + 8 <= len(data):
        kind, length = struct.unpack_from('<4sI', data, offset)
        start = offset + 8
        end = start + length + (length & 1)
        if end > len(data) or (length & 1 and data[end - 1]) or kind in {b'ANIM', b'ANMF'}:
            break
        if kind == b'VP8X':
            if offset != 12 or length != 10 or data[start] & 0x02:
                break
            canvas = tuple(1 + int.from_bytes(data[start + i:start + i + 3], 'little') for i in (4, 7))
        elif kind in {b'VP8 ', b'VP8L'}:
            if frame:
                break
            if kind == b'VP8 ' and length >= 10 and not data[start] & 1 and data[start + 3:start + 6] == b'\x9d\x01\x2a':
                frame = tuple(n & 0x3fff for n in struct.unpack_from('<HH', data, start + 6))
            elif kind == b'VP8L' and length >= 5 and data[start] == 0x2f:
                bits = struct.unpack_from('<I', data, start + 1)[0]
                if bits >> 29:
                    break
                frame = ((bits & 0x3fff) + 1, ((bits >> 14) & 0x3fff) + 1)
            else:
                break
        offset = end
    if offset == len(data) and frame and (canvas is None or canvas == frame):
        return frame
    raise ThumbnailInvalid('WebP 截图不完整或格式无效')


def _bitmap(data, ffmpeg):
    if len(data) > MAX_UPLOAD_BYTES:
        raise ThumbnailTooLarge('截图不能超过 48 KiB')
    if data.startswith(_PNG):
        kind, dimensions = 'PNG', _png_dimensions(data)
    elif data.startswith(b'\xff\xd8\xff'):
        kind, dimensions = 'JPEG', _jpeg_dimensions(data)
    elif data.startswith(b'RIFF') and data[8:12] == b'WEBP':
        kind, dimensions = 'WEBP', _webp_dimensions(data)
    else:
        raise ThumbnailInvalid('截图仅支持 JPEG、PNG 和 WebP')
    width, height = dimensions
    if not (1 <= width <= MAX_DIMENSION and 1 <= height <= MAX_DIMENSION and width * height <= MAX_PIXELS):
        raise ThumbnailInvalid('截图尺寸超限')
    if Image is not None:
        try:
            with Image.open(BytesIO(data), formats=[kind]) as image:
                if image.size != dimensions or getattr(image, 'n_frames', 1) != 1:
                    raise ThumbnailInvalid('截图必须是单幅位图')
                image.verify()
            with Image.open(BytesIO(data), formats=[kind]) as image:
                image.load()
        except (OSError, ValueError, SyntaxError, IndexError, struct.error, Image.DecompressionBombError) as exc:
            raise ThumbnailInvalid('截图位图数据无效') from exc
    else:
        # Cloudrift's existing FFmpeg runtime is used when Pillow is not installed.
        codec = {'PNG': 'png', 'JPEG': 'mjpeg', 'WEBP': 'webp'}[kind]
        try:
            result = subprocess.run(
                [ffmpeg, '-nostdin', '-hide_banner', '-v', 'error', '-xerror', '-protocol_whitelist', 'pipe',
                 '-f', 'image2pipe', '-c:v', codec, '-threads', '1', '-max_pixels', str(MAX_PIXELS),
                 '-err_detect', 'explode', '-i', 'pipe:0', '-map', '0:v:0', '-frames:v', '1',
                 '-c:v', 'rawvideo', '-threads', '1', '-f', 'framecrc', 'pipe:1'],
                input=data, capture_output=True, timeout=5, check=False)
        except FileNotFoundError as exc:
            raise ThumbnailUnavailable('截图解码器暂不可用') from exc
        except subprocess.TimeoutExpired as exc:
            raise ThumbnailInvalid('截图位图解码超时') from exc
        expected = f'#dimensions 0: {width}x{height}'.encode()
        lines = result.stdout.splitlines()
        if result.returncode or result.stderr or expected not in lines or not any(line.startswith(b'0,') for line in lines):
            raise ThumbnailInvalid('截图位图数据无效')
    return MIME_TYPES[kind], width, height


def _event_hash(event_id):
    return hashlib.sha256(event_id.encode()).hexdigest()


def _last_access(conn):
    row = conn.execute('''SELECT last_accessed_at FROM browse_history_thumbnails
        ORDER BY last_accessed_at DESC, event_id DESC LIMIT 1''').fetchone()
    return max(time.time_ns(), row[0] + 1 if row else 0)


class HistoryThumbnailStore:
    def __init__(self, data_dir, *, max_bytes=None, disk_guard=None, leases=None):
        self.root = Path(data_dir).absolute() / 'history-thumbnails'
        self.max_bytes = int(os.environ.get('APP_HISTORY_THUMBNAILS_MAX_BYTES', DEFAULT_MAX_BYTES)
                             if max_bytes is None else max_bytes)
        if self.max_bytes < 0:
            raise ValueError('截图限额不能为负数')
        self.disk_guard = disk_guard
        self.leases = leases if leases is not None else LeaseRegistry()
        self.ffmpeg = os.environ.get('FFMPEG_PATH', 'ffmpeg')
        self._root_id = None

    @staticmethod
    def _private(fd, *, read_only=False):
        info = os.fstat(fd)
        if read_only and os.name != 'nt':
            private = (stat.S_ISDIR(info.st_mode) and info.st_ino != 0 and info.st_uid == os.geteuid()
                       and info.st_mode & 0o777 in (0o500, 0o700))
        else:
            private = private_directory(info) and (os.name != 'nt' or private_windows_directory(fd))
        if not private:
            raise PermissionError('截图目录不私有')

    @staticmethod
    def _fsync_root_parent(parent):
        if os.name != 'nt':
            os.fsync(parent)

    def _directory(self, stack, *, create=False, read_only=False):
        parent = open_directory_tree(stack, self.root.parent)
        fd = open_directory(stack, self.root, parent, create=create, security=os.name == 'nt')
        self._private(fd, read_only=read_only)
        info = os.fstat(fd)
        identity = info.st_dev, info.st_ino
        if self._root_id is not None and identity != self._root_id:
            raise PermissionError('截图目录已变化')
        if create:
            self._fsync_root_parent(parent)
        self._root_id = identity
        return fd, parent

    def is_available(self):
        if Image is None and shutil.which(self.ffmpeg) is None:
            return False
        uri = (self.root.parent / 'library.sqlite3').as_uri() + '?mode=rw'
        try:
            with closing(sqlite3.connect(uri, uri=True, timeout=.15)) as conn, conn, self._reserve(_MIN_UPLOAD_BYTES):
                # Retry already committed cleanup, but don't evict any active screenshot for a probe.
                self.reap(conn)
                self._make_room(conn, _MIN_UPLOAD_BYTES, None, dry_run=True)
                self._probe_writable()
            return True
        except (DiskLowError, OSError, sqlite3.Error, ThumbnailQuota, ValueError):
            return False

    def _probe_writable(self):
        with ExitStack() as stack:
            root, _ = self._directory(stack, create=True)
            names = os.listdir(self.root if os.name == 'nt' else root)
            if os.name == 'nt':
                names = [name.lower() for name in names]
            shards = {name for name in names if re.fullmatch(r'[0-9a-f]{2}', name)}
            scratch = None
            if len(shards) < 256:
                # An event may also need a new shard. Don't leave empty shards after a probe.
                scratch = self.root / ('.probe-' + uuid4().hex)
                mkdir_at(scratch, root, 0o700)
                shards.add(scratch.name)
            try:
                if os.name != 'nt':
                    os.fsync(root)
                for name in sorted(shards):
                    with ExitStack() as pins:
                        folder = self.root / name
                        fd = open_directory(pins, folder, root, security=os.name == 'nt')
                        self._private(fd)
                        target = folder / ('.probe-' + uuid4().hex)
                        self._write(target, fd, bytes(_MIN_UPLOAD_BYTES), probe=True)
            finally:
                if scratch is not None:
                    if os.name == 'nt':
                        scratch.rmdir()
                    else:
                        os.rmdir(scratch.name, dir_fd=root)

    @contextmanager
    def _shard(self, rel_path, *, create=False, read_only=False):
        match = _REL_PATH.fullmatch(rel_path)
        if match is None or not match[2].startswith(match[1]):
            raise ValueError('截图存储路径无效')
        path = self.root / rel_path
        with ExitStack() as stack:
            root, parent = self._directory(stack, create=create, read_only=read_only)
            folder = open_directory(stack, path.parent, root, create=create, security=os.name == 'nt')
            self._private(folder, read_only=read_only)
            if create and os.name != 'nt':
                os.fsync(root)
            yield path, folder, parent

    def _publish(self, rel_path, data):
        with self._shard(rel_path, create=True) as (path, directory, _):
            self._write(path, directory, data)

    @staticmethod
    def _remove(path, directory):
        if os.name == 'nt':
            path.unlink()
        else:
            os.unlink(path.name, dir_fd=directory)

    def _write(self, path, directory, data, *, probe=False):
        part = path.with_name('.' + uuid4().hex + '.part')
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        if os.name == 'nt':
            fd = win_open(part, flags=flags)
        else:
            fd = os.open(part.name, flags | os.O_NOFOLLOW, 0o600, dir_fd=directory)
        published = False
        try:
            with os.fdopen(fd, 'wb') as handle:
                handle.write(data)
                handle.flush()
                fsync_file_and_parent(handle.fileno())
            if os.name == 'nt':
                os.rename(part, path)
            else:
                os.replace(part.name, path.name, src_dir_fd=directory, dst_dir_fd=directory)
            published = True
            if os.name != 'nt':
                os.fsync(directory)
            if probe:
                self._remove(path, directory)
        except BaseException:
            with suppress(OSError):
                self._remove(path if published else part, directory)
            raise

    def _unlink(self, rel_path):
        with suppress(FileNotFoundError):
            with self._shard(rel_path) as (path, directory, _):
                self._remove(path, directory)
                if os.name != 'nt':
                    os.fsync(directory)
        return True

    def _discard(self, rel_path):
        try:
            return self.leases.remove_if_unused(self.root / rel_path, lambda _: False,
                                                lambda: self._unlink(rel_path))
        except (OSError, ValueError):
            _LOG.warning('历史截图清理暂未完成，将重试')
            return False

    def reap(self, conn):
        if not conn.in_transaction:
            conn.execute('BEGIN IMMEDIATE')
        pending = conn.execute('SELECT rel_path FROM browse_history_thumbnail_gc').fetchall()
        for (rel_path,) in pending:
            if self._discard(rel_path):
                conn.execute('DELETE FROM browse_history_thumbnail_gc WHERE rel_path=?', (rel_path,))

    @staticmethod
    def _metadata(conn, event_id):
        row = conn.execute('SELECT ' + ','.join(_COLS) + ' FROM browse_history_thumbnails WHERE event_id=?',
                           (event_id,)).fetchone()
        return dict(zip(_COLS, row)) if row else None

    @contextmanager
    def _verified(self, metadata, *, read_only=False):
        rel_path = metadata['rel_path']
        expected = _event_hash(metadata['event_id'])
        if (metadata['mime_type'] not in MIME_TYPES.values() or not 1 <= metadata['size_bytes'] <= MAX_UPLOAD_BYTES
                or not rel_path.startswith(f'{expected[:2]}/{expected}-')):
            raise ThumbnailNotFound('历史截图不存在')
        with ExitStack() as stack:
            try:
                stack.enter_context(self.leases.lease(self.root / rel_path))
                path, directory, parent = stack.enter_context(self._shard(rel_path, read_only=read_only))
                if os.name == 'nt':
                    fd = win_open(path, share_delete=True)
                else:
                    fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
                handle = stack.enter_context(os.fdopen(fd, 'rb'))
                info = os.fstat(fd)
                if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                        or info.st_size != metadata['size_bytes']
                        or hashlib.sha256(handle.read(MAX_UPLOAD_BYTES + 1)).hexdigest() != metadata['sha256']):
                    raise ThumbnailNotFound('历史截图不存在')
                handle.seek(0)
            except (OSError, ValueError) as exc:
                raise ThumbnailNotFound('历史截图不存在') from exc
            # A parent sync failure is a 503, not a missing thumbnail or quota rejection.
            try:
                self._fsync_root_parent(parent)
            except OSError:
                if read_only:
                    raise
                raise ThumbnailUnavailable('历史截图目录同步失败') from None
            yield handle

    @contextmanager
    def open(self, conn, event_id):
        if not conn.in_transaction:
            conn.execute('BEGIN IMMEDIATE')
        metadata = self._metadata(conn, event_id)
        if not metadata or not conn.execute('SELECT 1 FROM browse_history WHERE event_id=?', (event_id,)).fetchone():
            raise ThumbnailNotFound('历史截图不存在')
        with self._verified(metadata, read_only=True) as handle:
            conn.execute('UPDATE browse_history_thumbnails SET last_accessed_at=? WHERE event_id=?',
                         (_last_access(conn), event_id))
            yield handle, metadata

    def _reserve(self, size):
        if size > self.max_bytes:
            raise ThumbnailQuota('历史截图空间不足')
        return self.disk_guard.reserve('data', size) if self.disk_guard is not None else nullcontext()

    def _make_room(self, conn, size, replacing, *, dry_run=False):
        def usage(table):
            return conn.execute(f'SELECT COALESCE(SUM(size_bytes), 0) FROM {table}').fetchone()[0]

        pending = usage('browse_history_thumbnail_gc')
        used = usage('browse_history_thumbnails') + pending
        # Do not stack temporary overages while a previous eviction still needs cleanup.
        if pending and used > self.max_bytes:
            raise ThumbnailQuota('历史截图空间不足')
        if replacing:
            if not dry_run:
                queue_discard(conn, 'SELECT ?', (replacing['event_id'],))
            used -= replacing['size_bytes']
        needed = used + size - self.max_bytes
        if needed <= 0:
            return replacing is not None
        candidates = conn.execute('''SELECT event_id, rel_path, size_bytes FROM browse_history_thumbnails
            ORDER BY last_accessed_at ASC, event_id ASC''').fetchall()
        for event_id, rel_path, size_bytes in candidates:
            if not self.leases.is_leased(self.root / rel_path):
                if not dry_run:
                    queue_discard(conn, 'SELECT ?', (event_id,))
                needed -= size_bytes
                if needed <= 0:
                    return True
        raise ThumbnailQuota('历史截图空间不足')

    def put(self, conn, event_id, data):
        kind, width, height = _bitmap(data, self.ffmpeg)
        if conn.in_transaction:
            raise RuntimeError('截图保存需要独立的数据库事务')
        rel_path = None
        try:
            with conn:
                conn.execute('BEGIN IMMEDIATE')
                if not conn.execute('SELECT 1 FROM browse_history WHERE event_id=?', (event_id,)).fetchone():
                    raise ThumbnailNotFound('浏览历史不存在，请先上报历史事件')
                if existing := self._metadata(conn, event_id):
                    try:
                        with self._verified(existing):
                            return existing
                    except ThumbnailNotFound:
                        pass
                with self._reserve(len(data)):
                    self.reap(conn)
                    cleanup = self._make_room(conn, len(data), existing)
                    event_key = _event_hash(event_id)
                    candidate = f'{event_key[:2]}/{event_key}-{uuid4().hex}.img'
                    self._publish(candidate, data)
                    rel_path = candidate
                metadata = (event_id, rel_path, kind, len(data), hashlib.sha256(data).hexdigest(),
                            width, height, int(time.time()), _last_access(conn))
                conn.execute('INSERT INTO browse_history_thumbnails VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)', metadata)
        except BaseException as exc:
            if rel_path is not None:
                self._discard(rel_path)
            if self.disk_guard is not None and DiskGuard.is_enospc(exc):
                self.disk_guard.record_write_space_error('data', exc)
                raise ThumbnailQuota('历史截图空间不足') from exc
            raise
        if cleanup:
            # Evicted files are safe to remove only after the new metadata commits.
            try:
                with conn:
                    self.reap(conn)
            except sqlite3.Error:
                _LOG.warning('历史截图清理暂未完成，将重试')
        return dict(zip(_COLS, metadata))
