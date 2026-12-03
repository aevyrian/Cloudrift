"""Generate bounded exports before sending the same open file descriptor."""

import json
import os
import re
import time
import zipfile
from codecs import BOM_UTF8
from contextlib import ExitStack, asynccontextmanager, contextmanager, nullcontext
from dataclasses import dataclass
from pathlib import Path
from shutil import copyfileobj
from threading import BoundedSemaphore
from uuid import uuid4

from anyio import wrap_file
from fastapi.responses import FileResponse

from .comment_assets import (EXPORT_NOTICE, export_csv_writer, open_asset, public_export_item,
                             write_export_csv_row)
from .comment_store import CommentEntryLimit, CommentStore
from .disk_guard import DiskGuard, DiskLowError
from .fs_guard import open_directory_tree, win_open, win_unlink
from .maintenance import LeaseRegistry, SafeTempCleaner


_SLOTS = BoundedSemaphore(2)
_LEASES = LeaseRegistry()
_SUFFIX = {'json': 'application/json', 'csv': 'text/csv; charset=utf-8', 'zip': 'application/zip'}
_TEMP_NAME = re.compile(r'export-[a-f0-9]{32}\.(?:json|csv|zip|tmp)')
_ASSET_NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,254}')
_STATUS_FIELDS = ('operation', 'integrity', 'saved_at', 'platform_total')
_CHUNK_SIZE = 64 * 1024
_JSON = json.JSONEncoder(ensure_ascii=False, separators=(',', ':'))


class ExportBusy(RuntimeError):
    """All in-process export slots, including downloads, are in use."""


class ExportLimit(RuntimeError):
    """The export exceeded its comment/attachment or scratch-byte budget."""


@dataclass(frozen=True)
class ExportLimits:
    batch_size: int = 500
    max_entries: int = 100_000
    max_bytes: int = 512 * 1024 * 1024

    def __post_init__(self):
        if (type(self.batch_size) is not int or not 1 <= self.batch_size <= 500
                or type(self.max_entries) is not int or self.max_entries < 1
                or type(self.max_bytes) is not int or self.max_bytes < 1):
            raise ValueError('评论导出限额无效')


def cleanup_comment_exports(data_dir, *, leases=None, min_age_seconds=86400):
    """Remove only stale files owned by this exporter, skipping live leases."""
    if min_age_seconds < 0:
        raise ValueError('清理时间阈值无效')
    root = Path(data_dir).resolve()
    cleaner = SafeTempCleaner(root, root, leases=leases if leases is not None else _LEASES)
    stats = {'deleted_files': 0, 'deleted_bytes': 0, 'errors': 0}
    cleaner._clean_root(root / 'comment-exports', time.time() - min_age_seconds,
                        lambda path: not _TEMP_NAME.fullmatch(path.name), stats)
    return stats['deleted_files']


def _unlink_owned(path, parent, fd):
    if os.name == 'nt':
        win_unlink(fd)
    else:
        try:
            current = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
            if os.path.samestat(os.fstat(fd), current):
                os.unlink(path.name, dir_fd=parent)
        except FileNotFoundError:
            pass


@contextmanager
def _temporary_file(directory, suffix, leases):
    path = directory / f'export-{uuid4().hex}.{suffix}'
    with ExitStack() as stack:
        stack.enter_context(leases.lease(path))
        parent = open_directory_tree(stack, directory, create=True)
        flags = os.O_RDWR | os.O_CREAT | os.O_EXCL
        if os.name == 'nt':
            fd = win_open(path, flags=flags, delete=True, share_delete=True)
        else:
            fd = os.open(path.name, flags | os.O_NOFOLLOW, 0o600, dir_fd=parent)
        stack.callback(os.close, fd)
        stack.callback(_unlink_owned, path, parent, fd)
        yield path, stack.enter_context(os.fdopen(fd, 'w+b', closefd=False))


class _BudgetFile:
    def __init__(self, output, budget):
        self.output, self.budget, self.size = output, budget, 0

    def __getattr__(self, name):
        return getattr(self.output, name)

    def write(self, data):
        end = self.output.tell() + len(data)
        growth = max(0, end - self.size)
        if growth and self.budget.used + growth > self.budget.limit:
            raise ExportLimit('评论导出超过临时文件字节上限')
        written = self.output.write(data)
        self.size += growth
        self.budget.used += growth
        return written


class _ScratchSpace:
    def __init__(self, directory, leases, limit):
        self.directory, self.leases, self.limit = directory, leases, limit
        self.used = 0

    @contextmanager
    def open(self, suffix='tmp'):
        with _temporary_file(self.directory, suffix, self.leases) as (path, output):
            wrapped = _BudgetFile(output, self)
            try:
                yield path, wrapped
            finally:
                self.used -= wrapped.size


class PreparedExport:
    """A file-like handle that owns its scratch file, lease and admission slot."""
    def __init__(self, path, output, lifetime, media_type, filename):
        self.path, self._output, self._lifetime = path, output, lifetime
        self.media_type, self.filename = media_type, filename

    def __getattr__(self, name):
        return getattr(self._output, name)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def close(self):
        self._lifetime.close()


class ExportFileResponse(FileResponse):
    """Keep Starlette's range/HEAD semantics without ever opening a name."""
    def __init__(self, handle, *, media_type, filename=None, headers=None):
        self._handle = handle
        try:
            super().__init__(filename or 'comment-file', media_type=media_type, filename=filename,
                             headers=headers, stat_result=os.fstat(handle.fileno()))
        except BaseException:
            handle.close()
            raise

    async def __call__(self, scope, receive, send):
        try:
            if 'http.response.pathsend' in scope.get('extensions', {}):
                scope = {**scope, 'extensions': {key: value for key, value in scope['extensions'].items()
                                                  if key != 'http.response.pathsend'}}
            await super().__call__(scope, receive, send)
        finally:
            self._handle.close()

    @asynccontextmanager
    async def _open_file(self):
        yield wrap_file(self._handle)


def _write_json(output, value):
    for chunk in _JSON.iterencode(value):
        output.write(chunk.encode('utf-8'))


class _JsonArray:
    def __init__(self, output):
        self.output, self.first = output, True
        output.write(b'[')

    def append(self, value):
        if not self.first:
            self.output.write(b',')
        self.first = False
        _write_json(self.output, value)

    def finish(self):
        self.output.write(b']')


class _Utf8Csv:
    def __init__(self, output):
        self.output = output
        output.write(BOM_UTF8)

    def write(self, text):
        return self.output.write(text.encode('utf-8'))


def _copy(source, target):
    copyfileobj(source, target, length=_CHUNK_SIZE)


@contextmanager
def _zip_member(archive, name, *, compression=zipfile.ZIP_DEFLATED):
    info = zipfile.ZipInfo(name)
    info.compress_type = compression
    with archive.open(info, 'w', force_zip64=True) as target:
        yield target


class CommentExporter:
    def __init__(self, store, *, data_dir=None, disk_guard=None, leases=None, limits=None):
        self.comments = CommentStore(store)
        self.root = Path(store.root if data_dir is None else data_dir).resolve()
        self.disk_guard = disk_guard
        self.leases = leases if leases is not None else _LEASES
        self.limits = limits if limits is not None else ExportLimits()

    def cleanup(self, *, min_age_seconds=86400):
        return cleanup_comment_exports(self.root, leases=self.leases, min_age_seconds=min_age_seconds)

    def _attachment(self, asset, archive):
        item = {'id': str(asset.get('id', '')), 'kind': asset.get('kind', 'unsupported'),
                'status': asset.get('status', 'missing'), 'relative_path': ''}
        with ExitStack() as stack:
            try:
                path, source = stack.enter_context(open_asset(self.root, asset))
                relative = path.relative_to(self.root)
                if archive is not None and (len(relative.parts) != 2 or not _ASSET_NAME.fullmatch(path.name)):
                    raise RuntimeError
            except RuntimeError:
                item['status'] = 'unsupported' if asset.get('status') == 'unsupported' else 'missing'
                item['error'] = '附件未保存或当前不可用。'
                return item
            if archive is None:
                item['relative_path'] = relative.as_posix()
            else:
                name = 'assets/' + path.name
                if name not in archive.NameToInfo:
                    with _zip_member(archive, name, compression=zipfile.ZIP_STORED) as target:
                        _copy(source, target)
                item['relative_path'] = name
            return item

    def _document(self, work_id, *, json_output=None, csv_output=None, missing_output=None, archive=None):
        window = self.comments.export_window(work_id)
        rows = (export_csv_writer(_Utf8Csv(csv_output)) if csv_output is not None else None)
        if json_output is not None:
            json_output.write(b'{"format_version":1,"work_id":')
            _write_json(json_output, work_id)
            json_output.write(b',"notice":')
            _write_json(json_output, EXPORT_NOTICE)
            json_output.write(b',"items":')
            items = _JsonArray(json_output)
            missing = _JsonArray(missing_output)
        total = replies = 0
        for batch in self.comments.iter_batches(work_id, batch_size=self.limits.batch_size,
                                                 window=window, max_entries=self.limits.max_entries):
            for source in batch:
                item = public_export_item(source)
                for asset in source['attachments']:
                    attachment = self._attachment(asset, archive)
                    item['attachments'].append(attachment)
                    if json_output is not None and not attachment['relative_path']:
                        missing.append({'comment_id': item['id'], 'asset_id': attachment['id'],
                                        'status': attachment['status']})
                if rows is not None:
                    write_export_csv_row(rows, work_id, item)
                if json_output is not None:
                    items.append(item)
                total += 1
                replies += bool(item['root_id'])
        if json_output is not None:
            items.finish()
            status = {key: window.status[key] for key in _STATUS_FIELDS}
            status.update(total=total, replies=replies)
            json_output.write(b',"status":')
            _write_json(json_output, status)
            json_output.write(b',"missing_attachments":')
            missing.finish()
            missing_output.seek(0)
            _copy(missing_output, json_output)
            json_output.write(b'}')

    def _zip(self, output, work_id, scratch):
        # zipfile keeps central-directory metadata, bounded by the attachment entry limit.
        with (zipfile.ZipFile(output, 'w', compression=zipfile.ZIP_DEFLATED) as archive,
              scratch.open() as (_, missing)):
            with scratch.open() as (_, csv_output):
                with scratch.open() as (_, json_output):
                    # One traversal keeps ZIP members consistent even while comments change.
                    self._document(work_id, json_output=json_output, csv_output=csv_output,
                                   missing_output=missing, archive=archive)
                    json_output.seek(0)
                    with _zip_member(archive, 'comments.json') as target:
                        _copy(json_output, target)
                csv_output.seek(0)
                with _zip_member(archive, 'comments.csv') as target:
                    _copy(csv_output, target)
            with _zip_member(archive, 'README.txt') as target:
                target.write((EXPORT_NOTICE + '\nIDs are strings in JSON; import CSV IDs as text.\n'
                              + 'missing attachments: ').encode('utf-8'))
                missing.seek(0)
                _copy(missing, target)

    def prepare(self, work_id, format='json'):
        """Build the export; the caller owns and must close the returned handle."""
        if format not in _SUFFIX:
            raise ValueError('不支持的导出格式。')
        work_id = str(work_id)
        if not _SLOTS.acquire(blocking=False):
            raise ExportBusy('评论导出繁忙，请稍后重试')
        with ExitStack() as lifetime:
            lifetime.callback(_SLOTS.release)
            reservation = (self.disk_guard.reserve('data', self.limits.max_bytes) if self.disk_guard is not None
                           else nullcontext())
            try:
                with reservation:
                    scratch = _ScratchSpace(self.root / 'comment-exports', self.leases, self.limits.max_bytes)
                    path, output = lifetime.enter_context(scratch.open(format))
                    if format == 'zip':
                        self._zip(output, work_id, scratch)
                    elif format == 'csv':
                        self._document(work_id, csv_output=output)
                    else:
                        with scratch.open() as (_, missing):
                            self._document(work_id, json_output=output, missing_output=missing)
                    output.seek(0)
            except CommentEntryLimit:
                raise ExportLimit('评论导出超过评论及附件条目上限') from None
            except OSError as exc:
                if DiskGuard.is_enospc(exc):
                    if self.disk_guard is not None:
                        self.disk_guard.record_write_space_error('data', exc)
                    raise DiskLowError('data', 'write_enospc', None, 0) from None
                raise
            label = work_id if work_id.isascii() and work_id.isdigit() else 'archive'
            return PreparedExport(path, output, lifetime.pop_all(), _SUFFIX[format], f'comments-{label}.{format}')
