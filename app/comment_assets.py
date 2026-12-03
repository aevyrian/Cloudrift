"""Local comment attachments and bounded, credential-free image transfers."""

import asyncio
import csv
import hashlib
import io
import json
import os
import stat
from contextlib import ExitStack, contextmanager, nullcontext
from shutil import copyfileobj
import tempfile
import zipfile
from pathlib import Path, PurePosixPath
from uuid import uuid4

from .blocking import run_blocking
from .disk_guard import DiskGuard, DiskLowError
from .fs_guard import open_directory_tree, open_regular_file, win_open
from .maintenance import fsync_file_and_parent
from .net_guard import EgressGateway, EgressPurpose, EgressTransportError


MAX_IMAGE_BYTES = 20 * 1024 * 1024
MAX_OPERATION_BYTES = 200 * 1024 * 1024
MIME_EXTENSIONS = {'image/jpeg': 'jpg', 'image/png': 'png', 'image/gif': 'gif',
                   'image/webp': 'webp', 'image/avif': 'avif'}


class AssetLimit(RuntimeError):
    """The current manual operation has no attachment byte budget left."""


class AssetStorageError(RuntimeError):
    """Attachment storage failed; the collector must stop, retaining saved data."""


def _directory(data_root, name):
    root = Path(data_root).resolve()
    directory = root / name
    if directory.is_symlink():
        raise RuntimeError('附件目录不可用。')
    directory.mkdir(parents=True, exist_ok=True)
    if directory.resolve() != directory:
        raise RuntimeError('附件目录不可用。')
    return directory


def _asset_path(data_root, asset):
    relative = asset.get('relative_path')
    if asset.get('status') != 'saved' or not isinstance(relative, str) or '\\' in relative or ':' in relative:
        raise RuntimeError('本地附件不可用。')
    parts = PurePosixPath(relative).parts
    if len(parts) < 2 or parts[0] != 'comment-assets' or any(part in ('', '.', '..') for part in parts):
        raise RuntimeError('本地附件不可用。')
    return Path(data_root).resolve().joinpath(*parts)


@contextmanager
def open_asset(data_root, asset):
    path = _asset_path(data_root, asset)
    with ExitStack() as stack:
        try:
            directory = open_directory_tree(stack, path.parent)
            if os.name == 'nt':
                fd = win_open(path)
            else:
                fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
            stack.callback(os.close, fd)
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise ValueError
            source = stack.enter_context(os.fdopen(fd, 'rb', closefd=False))
        except (OSError, ValueError):
            raise RuntimeError('本地附件不可用。') from None
        yield path, source


def asset_path(data_root, asset):
    """Validate the existing path; use open_asset when reading its contents."""
    with open_asset(data_root, asset) as (path, _):
        return path


def matches_image_signature(header, extension):
    if extension == 'jpg':
        return header.startswith(b'\xff\xd8\xff')
    if extension == 'png':
        return header.startswith(b'\x89PNG\r\n\x1a\n')
    if extension == 'gif':
        return header[:6] in (b'GIF87a', b'GIF89a')
    if extension == 'webp':
        return header[:4] == b'RIFF' and header[8:12] == b'WEBP'
    if extension == 'avif':
        return header[4:8] == b'ftyp' and any(header[i:i + 4] in (b'avif', b'avis') for i in (8, *range(16, len(header) - 3, 4)))
    return False


def _save_asset(data_root, content, sha256, extension, disk_guard, leases):
    directory = _directory(data_root, 'comment-assets')
    staging = _directory(data_root, 'comment-assets-staging')
    temporary = staging / f'{uuid4().hex}.tmp'
    destination = directory / f'{sha256}.{extension}'
    with leases.lease(temporary) if leases is not None else nullcontext():
        if disk_guard is not None:
            disk_guard.check_space('data', len(content))
        # Acquire ownership with an exclusive open before installing cleanup.
        output = temporary.open('xb')
        try:
            with output:
                output.write(content)
                output.flush()
                fsync_file_and_parent(output.fileno())
            try:
                os.link(temporary, destination, follow_symlinks=False)
            except FileExistsError:
                with open_regular_file(destination) as (source, info):
                    if info.st_size != len(content) or hashlib.file_digest(source, 'sha256').hexdigest() != sha256:
                        raise
                    after = os.fstat(source.fileno())
                    if ((after.st_size, after.st_mtime_ns, after.st_ctime_ns) !=
                            (info.st_size, info.st_mtime_ns, info.st_ctime_ns)
                            or not os.path.samestat(info, destination.lstat())):
                        raise
        finally:
            temporary.unlink(missing_ok=True)
        if os.name != 'nt':
            with ExitStack() as dirs:
                for path in (directory, staging, directory.parent):
                    fsync_file_and_parent(open_directory_tree(dirs, path))
        return {'relative_path': destination.relative_to(directory.parent).as_posix(),
                'sha256': sha256, 'bytes': len(content)}


def _check_size(size, remaining_bytes):
    if size > MAX_IMAGE_BYTES:
        raise RuntimeError('附件超过单文件大小限制。')
    if size > remaining_bytes:
        raise AssetLimit('本次附件保存额度已用完，请继续保存。')


async def _download(source_url, data_root, remaining_bytes, gateway, disk_guard, leases):
    if disk_guard is not None:
        await run_blocking(disk_guard.check_space, 'data')
    content = bytearray()
    async with gateway.stream(
        EgressPurpose.COMMENT_ASSET, 'GET', source_url,
        headers={'Accept': 'image/jpeg,image/png,image/gif,image/webp,image/avif'},
        allow_cookies=False, max_redirects=3, timeout=15, max_bytes=min(MAX_IMAGE_BYTES, remaining_bytes),
    ) as response:
        if response.status_code != 200:
            raise RuntimeError('附件下载未成功。')
        extension = MIME_EXTENSIONS.get(response.headers.get('content-type', '').split(';')[0].strip().lower())
        if extension is None:
            raise RuntimeError('附件实际格式与类型不符。')
        length = response.headers.get('content-length')
        if length is not None:
            length = int(length)
            _check_size(length, remaining_bytes)
        async for chunk in response.aiter_content():
            _check_size(len(content) + len(chunk), remaining_bytes)
            content.extend(chunk)
        if length is not None and len(content) != length:
            raise RuntimeError('附件传输不完整。')
        if not content or not matches_image_signature(content[:64], extension):
            raise RuntimeError('附件实际格式与类型不符。')
    return await run_blocking(_save_asset, data_root, content, hashlib.sha256(content).hexdigest(), extension,
                              disk_guard, leases)


async def download_asset(source_url, data_root, remaining_bytes, *, gateway=None, disk_guard=None, leases=None):
    if not isinstance(remaining_bytes, int) or remaining_bytes <= 0:
        raise AssetLimit('本次附件保存额度已用完，请继续保存。')
    try:
        gateway = gateway if gateway is not None else EgressGateway()
        return await asyncio.wait_for(
            _download(source_url, data_root, min(remaining_bytes, MAX_OPERATION_BYTES), gateway, disk_guard, leases),
            timeout=15)
    except (AssetLimit, DiskLowError):
        raise
    except asyncio.CancelledError:
        raise
    except EgressTransportError as error:
        if error.curl_code == 63 and remaining_bytes < MAX_IMAGE_BYTES:
            raise AssetLimit('本次附件保存额度已用完，请继续保存。') from None
        raise RuntimeError('附件保存失败，来源、格式、大小或连接可能不可用。') from None
    except TimeoutError:
        raise RuntimeError('附件保存失败，来源、格式、大小或连接可能不可用。') from None
    except OSError as exc:
        if DiskGuard.is_enospc(exc):
            if disk_guard is not None:
                disk_guard.record_write_space_error('data', exc)
            raise DiskLowError('data', 'write_enospc', None, 0) from None
        raise AssetStorageError('附件写入失败，请检查磁盘空间和目录权限。') from None
    except Exception:
        # Network/library errors can include signed URLs; expose only fixed text.
        raise RuntimeError('附件保存失败，来源、格式、大小或连接可能不可用。') from None


def _safe_csv(value):
    text = '' if value is None else str(value)
    if text.lstrip(' \t\r\n').startswith(('=', '+', '-', '@')) or text.startswith(('\t', '\r', '\n')):
        return "'" + text
    return text


EXPORT_NOTICE = '本地累计保存，非当前线上完整镜像。'
_EXPORT_IDS = ('id', 'root_id', 'reply_to_id', 'reply_to_user')
_EXPORT_FIELDS = ('nickname', 'text', 'created_at', 'likes', 'first_saved_at', 'last_saved_at',
                  'reply_count', 'reply_target_missing')
_CSV_FIELDS = ('work_id', 'id', 'root_id', 'reply_to_id', 'reply_to_user', 'nickname', 'text',
               'created_at', 'likes', 'first_saved_at', 'last_saved_at', 'attachments')


def public_export_item(source):
    item = {key: str(source.get(key) or '') for key in _EXPORT_IDS}
    item.update({key: source[key] for key in _EXPORT_FIELDS if key in source})
    item['attachments'] = []
    return item


def export_csv_writer(output):
    writer = csv.DictWriter(output, fieldnames=_CSV_FIELDS)
    writer.writeheader()
    return writer


def write_export_csv_row(writer, work_id, item):
    row = {key: _safe_csv(item.get(key, '')) for key in _CSV_FIELDS}
    row['work_id'] = _safe_csv(work_id)
    row['attachments'] = _safe_csv(';'.join(asset['relative_path'] for asset in item['attachments'] if asset['relative_path']))
    writer.writerow(row)


def _export_document(snapshot, data_root, zipped):
    status = snapshot.get('status') or {}
    document = {'format_version': 1, 'work_id': str(snapshot['work_id']),
                'notice': EXPORT_NOTICE,
                'status': {key: status[key] for key in ('operation', 'integrity', 'saved_at', 'platform_total') if key in status},
                'items': []}
    files, missing = {}, []
    for source in snapshot.get('items', []):
        item = public_export_item(source)
        for asset in source.get('attachments', []):
            attachment = {'id': str(asset.get('id', '')), 'kind': asset.get('kind', 'unsupported'),
                          'status': asset.get('status', 'missing'), 'relative_path': ''}
            try:
                path = asset_path(data_root, asset)
            except RuntimeError:
                attachment['status'] = 'unsupported' if asset.get('status') == 'unsupported' else 'missing'
                attachment['error'] = '附件未保存或当前不可用。'
                missing.append({'comment_id': item['id'], 'asset_id': attachment['id'], 'status': attachment['status']})
            else:
                name = 'assets/' + path.name if zipped else path.relative_to(Path(data_root).resolve()).as_posix()
                attachment['relative_path'] = name
                files[name] = path
            item['attachments'].append(attachment)
        document['items'].append(item)
    document['status']['total'] = len(document['items'])
    document['status']['replies'] = sum(bool(item['root_id']) for item in document['items'])
    document['missing_attachments'] = missing
    return document, files


def _write_csv(output, document):
    writer = export_csv_writer(output)
    for item in document['items']:
        write_export_csv_row(writer, document['work_id'], item)


def export_snapshot(snapshot, data_root, format):
    """Return the original temporary handle, positioned at the start; the caller owns it."""
    if format not in ('json', 'csv', 'zip'):
        raise ValueError('不支持的导出格式。')
    output = None
    try:
        document, files = _export_document(snapshot, data_root, format == 'zip')
        directory = _directory(data_root, 'comment-exports')
        output = tempfile.TemporaryFile(dir=directory, suffix='.' + format)
        if format == 'json':
            with open(output.fileno(), 'w', encoding='utf-8', closefd=False) as text:
                json.dump(document, text, ensure_ascii=False, indent=2)
        elif format == 'csv':
            with open(output.fileno(), 'w', encoding='utf-8-sig', newline='', closefd=False) as text:
                _write_csv(text, document)
        else:
            with zipfile.ZipFile(output, 'w', compression=zipfile.ZIP_DEFLATED, allowZip64=True) as archive:
                archive.writestr('comments.json', json.dumps(document, ensure_ascii=False, indent=2))
                csv_output = io.StringIO(newline='')
                _write_csv(csv_output, document)
                archive.writestr('comments.csv', csv_output.getvalue().encode('utf-8-sig'))
                archive.writestr('README.txt', document['notice'] + '\nIDs are strings in JSON; import CSV IDs as text.\n'
                                 + 'missing attachments: ' + json.dumps(document['missing_attachments'], ensure_ascii=False))
                for name, path in files.items():
                    asset = {'status': 'saved', 'relative_path': path.relative_to(Path(data_root).resolve()).as_posix()}
                    with open_asset(data_root, asset) as (_, source), archive.open(name, 'w', force_zip64=True) as target:
                        copyfileobj(source, target)
        mime = {'json': 'application/json', 'csv': 'text/csv; charset=utf-8', 'zip': 'application/zip'}[format]
        work_id = str(snapshot['work_id'])
        label = work_id if work_id.isascii() and work_id.isdigit() else 'archive'
        output.seek(0)
        return output, mime, f'comments-{label}.{format}'
    except BaseException as exc:
        if output is not None:
            output.close()
        if not isinstance(exc, Exception):
            raise
        raise RuntimeError('评论导出失败，本地存档未修改。') from None
