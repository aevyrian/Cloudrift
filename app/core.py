import asyncio
import hashlib
import json
import tempfile
import time
from inspect import isawaitable
import os
import stat
import re
import sys
from contextlib import ExitStack
from copy import copy
from dataclasses import dataclass
from pathlib import Path
from http.cookies import SimpleCookie
from types import SimpleNamespace
from uuid import uuid4

from .blocking import run_blocking
from .disk_guard import DiskGuard, DiskLowError
from .fs_guard import mkdir_at, open_directory, open_directory_tree, private_directory, win_open, win_rename_new
from .maintenance import fsync_file_and_parent
from .store import private_path
from .net_guard import EgressDenied, EgressGateway, EgressHTTPError, EgressPurpose, EgressTransportError, extract_and_validate_douyin_inputs, validate_proxy
from .redaction import SecretRegistry, redact_text


CORE_COMMIT = "473c90ff70c663cfb69310fff2b8d5192f200661"
_SECRET_KEYS = ("cookie", "cookie_tiktok", "proxy", "proxy_tiktok", "twc_tiktok")
_VENDOR_SOURCE = Path(__file__).resolve().parents[1] / "vendor" / "TikTokDownloader"


class DownloadBlocked(RuntimeError):
    pass


class CommentBlocked(RuntimeError):
    pass


@dataclass(frozen=True)
class AuthorParseIssue:
    message: str
    work_id: str | None


def _comment_id(value, empty=False):
    if empty and (value is None or value == '' or value == '0' or type(value) is int and value == 0):
        return ''
    if type(value) is int:
        value = str(value)
    if not isinstance(value, str) or not re.fullmatch(r'\d{1,32}', value) or int(value) == 0:
        raise ValueError('评论编号无效')
    return value


def _comment_number(value):
    if type(value) is not int or not 0 <= value <= 2**63 - 1:
        raise ValueError('评论数值无效')
    return value


def _comment_item(item, root_id):
    if not isinstance(item, dict):
        raise ValueError('评论结构无效')
    user = item.get('user')
    target = item.get('reply_to_user')
    user = {} if user is None else user
    target = {} if target is None else target
    if not isinstance(user, dict) or not isinstance(target, (dict, str)):
        raise ValueError('评论用户信息无效')
    nickname = user.get('nickname', '')
    reply_to_user = target if isinstance(target, str) else target.get('nickname', '')
    nickname = '' if nickname is None else nickname
    reply_to_user = '' if reply_to_user is None else reply_to_user
    text = item.get('text', '')
    if not all(isinstance(value, str) for value in (nickname, reply_to_user, text)):
        raise ValueError('评论文字无效')
    if isinstance(target, dict) and target.get('uid'):
        uid = _comment_id(target['uid'])
        reply_to_user = f'{reply_to_user}（{uid}）' if reply_to_user else uid
    attachments = []

    def add_asset(kind, data):
        urls = data.get('url_list') if isinstance(data, dict) else None
        url = next((value for value in urls if isinstance(value, str) and 0 < len(value) <= 8192
                    and value.startswith('https://')), '') if isinstance(urls, list) else ''
        attachments.append({'kind': kind if url else 'unsupported', 'source_url': url,
                            'status': 'pending' if url else 'unsupported', 'error': '' if url else '附件地址不可用'})

    images = item.get('image_list')
    if images is not None:
        if not isinstance(images, list):
            raise ValueError('评论图片结构无效')
        for image in images:
            add_asset('image', image.get('origin_url') if isinstance(image, dict) else None)
    sticker = item.get('sticker')
    if sticker is not None:
        add_asset('sticker', sticker.get('static_url') if isinstance(sticker, dict) else None)
    if item.get('voice') or item.get('audio_comment') or item.get('voice_url'):
        attachments.append({'kind': 'unsupported', 'source_url': '', 'status': 'unsupported', 'error': '音频评论暂不支持'})
    return {'id': _comment_id(item.get('cid')), 'root_id': root_id or '',
            'reply_to_id': _comment_id(item.get('reply_to_reply_id'), empty=True), 'reply_to_user': reply_to_user,
            'nickname': nickname, 'text': text, 'created_at': _comment_number(item.get('create_time')),
            'likes': _comment_number(item.get('digg_count')),
            'reply_count': _comment_number(item.get('reply_comment_total', 0 if root_id else None)),
            'attachments': attachments}


def parse_comment_page(payload, cursor, root_id=''):
    if not isinstance(payload, dict):
        raise ValueError('评论结构无效')
    status = payload.get('status_code')
    if type(status) is not int or status != 0:
        message = payload.get('status_msg', '')
        if isinstance(message, str) and any(word in message.lower() for word in ('验证', '登录', '频繁', 'captcha', 'verify', 'login', 'rate limit')):
            raise CommentBlocked('评论访问需要登录、验证或暂时受限，请处理后重试')
        raise ValueError('评论接口返回失败')
    comments, more = payload.get('comments'), payload.get('has_more')
    next_cursor = _comment_number(payload.get('cursor'))
    if not isinstance(comments, list) or type(more) not in (int, bool) or more not in (0, 1):
        raise ValueError('评论分页结构无效')
    if more and (not comments or next_cursor <= cursor):
        raise ValueError('评论分页未正常推进')
    total = payload.get('total')
    if total is not None:
        total = _comment_number(total)
    return {'items': [_comment_item(item, root_id) for item in comments],
            'next_cursor': next_cursor, 'has_more': bool(more), 'total': total}


def download_directory(value, media_root):
    root = Path(media_root).resolve()
    path = Path(value.strip()) if value and value.strip() else root
    path = (root / path).resolve() if not path.is_absolute() else path.resolve()
    if not path.is_relative_to(root):
        raise ValueError("下载目录必须位于媒体挂载目录内；更换 NAS 磁盘请修改 Compose 的媒体挂载")
    return path


def _input_targets(value, kind):
    if kind not in {"auto", "detail", "author"}:
        raise ValueError("请选择作品或博主")
    targets = extract_and_validate_douyin_inputs(value)
    if kind == "auto":
        kind = "author" if any(item.kind == "user" for item in targets) else "detail"
    allowed = {"user", "short"} if kind == "author" else {"work", "short", "collection"}
    if any(item.kind not in allowed for item in targets) or (kind == "author" and len(targets) != 1):
        raise ValueError("每次提交一个博主主页，或只提交作品和合集")
    return kind, targets


def normalize_input(value, kind="auto"):
    try:
        kind, targets = _input_targets(value, kind)
    except EgressDenied:
        raise ValueError("只接受有效的抖音 HTTPS 分享链接或作品编号") from None
    if isinstance(value, str) and re.fullmatch(r"[0-9]{19}", value.strip()):
        return kind, value.strip()
    return kind, "\n".join(dict.fromkeys(item.url for item in targets))


def scrub_legacy_core_settings_secrets(data_dir, existing_secrets=None, persist=None):
    """Commit imported values before atomically removing credentials from each old file."""
    root = Path(data_dir)
    result = dict(existing_secrets or {})
    imported = {}
    pending = []
    try:
        for path in (root / "core" / "settings.json", root / "settings.json"):
            private_path(path)
            try:
                with path.open(encoding="utf-8-sig") as source:
                    config = json.load(source)
            except FileNotFoundError:
                continue
            if not isinstance(config, dict):
                raise ValueError
            for key in _SECRET_KEYS[1:]:
                if key not in result and config.get(key):
                    imported.setdefault(key, config[key])
            cleared = dict.fromkeys(_SECRET_KEYS, "")
            if any(config.get(key) != "" for key in _SECRET_KEYS):
                pending.append((path, config | cleared))
        if imported:
            result.update(persist(imported) if persist is not None else imported)
        for path, config in pending:
            temporary = None
            try:
                with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, encoding="utf-8",
                                                 suffix=".tmp", delete=False) as output:
                    temporary = Path(output.name)
                    json.dump(config, output, ensure_ascii=False, indent=4)
                    output.flush()
                    os.fsync(output.fileno())
                os.replace(temporary, path)
            finally:
                if temporary is not None:
                    temporary.unlink(missing_ok=True)
    except (OSError, ValueError, RuntimeError):
        raise RuntimeError("旧下载核心设置无法安全读取或清理") from None
    return result


_IMAGES = {".jpg", ".jpeg", ".png", ".webp", ".avif", ".heic"}
_VIDEOS = {".mp4", ".m4v", ".mov", ".mkv", ".webm"}
_TRANSFER_DIR = ".cloudrift-transfer"
_TRANSFER_MARK = b"Cloudrift transfer v1\n"


def _output_directory(root, work_id):
    if not re.fullmatch(r"[0-9]{19}", work_id):
        raise RuntimeError("下载核心返回了无效的作品标识")
    directory = root / "作品" / work_id
    for path in (directory.parent, directory):
        try:
            info = path.lstat()
        except FileNotFoundError:
            break
        if not stat.S_ISDIR(info.st_mode) or getattr(info, 'st_file_attributes', 0) & 0x400:
            raise RuntimeError("下载路径冲突，保留原件，不跟随符号链接")
    return directory


def _ordinary_file(info):
    return stat.S_ISREG(info.st_mode) and not getattr(info, 'st_file_attributes', 0) & 0x400


def _output_files(directory):
    try:
        return list(directory.iterdir())
    except FileNotFoundError:
        return []


def verify_gallery_pages(item, files):
    kind = item.get('type')
    if kind not in {'图集', '实况'}:
        return
    urls = item.get('downloads')
    expected = len(urls) if isinstance(urls, list) else 0
    pages = set()
    allowed = _IMAGES | _VIDEOS if kind == '实况' else _IMAGES
    pattern = re.compile(re.escape(str(item['id'])) + r'_([1-9][0-9]*)')
    for file in files:
        path = Path(file)
        match = pattern.fullmatch(path.stem)
        if not match or path.suffix.lower() not in allowed or len(match[1]) > len(str(expected)):
            break
        page = int(match[1])
        if page > expected or page in pages:
            break
        pages.add(page)
    else:
        if expected and len(pages) == expected:
            return
    raise RuntimeError("图集文件的作品编号或页号不完整，已保留原件，任务不会标记完成")


def verified_files(media_root, item, *, durable=False):
    root = Path(media_root).resolve()
    directory = _output_directory(root, str(item.get("id", "")))
    kind = item.get("type")
    expected = len(item.get("downloads", [])) if kind in {"图集", "实况"} else 1
    allowed = _IMAGES | _VIDEOS if kind == "实况" else _IMAGES if kind == "图集" else _VIDEOS
    files = []
    for path in _output_files(directory):
        if path.suffix.lower() in allowed:
            info = path.lstat()
            if not _ordinary_file(info) or info.st_size <= 0:
                raise RuntimeError("媒体文件不完整或路径冲突，保留原件")
            if durable and not _durable_download(path):
                raise RuntimeError("媒体文件在核验时已变化，请重试")
            files.append(path)
    if expected < 1 or len(files) != expected:
        raise RuntimeError(f"作品文件尚未完整保存：预期 {expected} 个，实际 {len(files)} 个，可重试")
    verify_gallery_pages(item, files)
    files.sort(key=lambda p: [int(x) if x.isdigit() else x for x in re.split(r"(\d+)", p.name)])
    return [p.relative_to(root).as_posix() for p in files]


def _prepare_output(root, work_id):
    directory = _output_directory(root, work_id)
    for path in _output_files(directory):
        if path.suffix.lower() in _IMAGES | _VIDEOS:
            _durable_download(path)
    return directory


@dataclass(frozen=True, slots=True)
class TransferIdentity:
    library: os.stat_result
    stage: os.stat_result
    destination: os.stat_result


def _prepare_transfer(root, directory):
    if directory != _output_directory(root, directory.name):
        raise RuntimeError("下载路径异常，已保留既有原件")
    stage = directory.parent / _TRANSFER_DIR
    try:
        with ExitStack() as stack:
            root_fd = open_directory_tree(stack, root)
            library_fd = open_directory(stack, directory.parent, root_fd, create=True, mode=0o777)
            try:
                mkdir_at(stage, library_fd, 0o700)
            except FileExistsError:
                created = False
            else:
                created = True
            stage_fd = open_directory(stack, stage, library_fd)
            stage_info = os.fstat(stage_fd)
            if not private_directory(stage_info):
                raise RuntimeError("下载暂存目录权限异常，已保留既有原件")
            mode = 'xb' if created else 'rb'
            with open(stage / '.owner', mode, opener=lambda path, flags:
                      _open_transfer_entry(stage, stage_fd, Path(path).name, flags)) as file:
                if created:
                    file.write(_TRANSFER_MARK)
                elif file.read(len(_TRANSFER_MARK) + 1) != _TRANSFER_MARK:
                    raise RuntimeError("下载暂存目录归属不明，已保留既有原件")
            dest_fd = open_directory(stack, directory, library_fd, create=True, mode=0o777)
            return stage, TransferIdentity(os.fstat(library_fd), stage_info, os.fstat(dest_fd))
    except (OSError, ValueError) as exc:
        raise RuntimeError("下载暂存目录冲突，已保留既有原件") from exc


def _check_transfer(stage_fd, expected):
    info = os.fstat(stage_fd)
    if not private_directory(info) or not os.path.samestat(expected, info):
        raise RuntimeError("下载暂存目录已变化，已保留既有原件")


def _open_transfer_entry(stage, directory, name, flags, *, move=False, links=(1,)):
    if os.name == 'nt':
        fd = win_open(stage / name, flags=flags, delete=move)
    else:
        fd = os.open(name, (flags & ~os.O_TRUNC) | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=directory)
    try:
        info = os.fstat(fd)
        if not _ordinary_file(info) or info.st_nlink not in links:
            raise RuntimeError("下载临时文件异常，已保留既有原件")
        if flags & os.O_TRUNC:
            os.ftruncate(fd, 0)
        return fd
    except BaseException:
        os.close(fd)
        raise


def _open_transfer_dirs(stack, stage, identity):
    root_fd = open_directory_tree(stack, stage.parent.parent)
    library_fd = open_directory(stack, stage.parent, root_fd)
    stage_fd = open_directory(stack, stage, library_fd)
    if not os.path.samestat(identity.library, os.fstat(library_fd)):
        raise RuntimeError("下载目录已变化，已保留既有原件")
    _check_transfer(stage_fd, identity.stage)
    return root_fd, library_fd, stage_fd


def _open_stage_file(stage, identity, name, flags):
    path = Path(name)
    if path.parent != stage:
        raise RuntimeError("下载暂存路径异常，已保留既有原件")
    with ExitStack() as stack:
        _, _, stage_fd = _open_transfer_dirs(stack, stage, identity)
        return _open_transfer_entry(stage, stage_fd, path.name, flags)


def _download_receipt(info):
    changed = info.st_birthtime_ns if os.name == 'nt' else info.st_ctime_ns
    return f'v1:{info.st_dev}:{info.st_ino}:{info.st_size}:{info.st_mtime_ns}:{changed}\n'.encode('ascii')


def _pending_download_name(name, info):
    # Owner records are durable metadata, not GC-eligible transfer fragments.
    return f'.{name}.{info.st_dev}.{info.st_ino}.pending.owner'


def _pending_download_proof(fd, info):
    # Link/unlink can change ctime, so the recovery proof binds the actual bytes.
    with os.fdopen(fd, 'rb', closefd=False) as source:
        digest = hashlib.file_digest(source, 'sha256').hexdigest()
    if _download_receipt(os.fstat(fd)) != _download_receipt(info):
        raise ValueError
    return f'{info.st_size}:{info.st_mtime_ns}:{digest}\n'.encode('ascii')


def _download_proof_file(stage, stage_fd, name, mode):
    return open(stage / name, mode, opener=lambda path, flags:
                _open_transfer_entry(stage, stage_fd, Path(path).name, flags))


def _unlink_download_proof(stage, stage_fd, name):
    try:
        if os.name == 'nt':
            (stage / name).unlink()
        else:
            os.unlink(name, dir_fd=stage_fd)
    except FileNotFoundError:
        pass


def _write_download_proof(stage, stage_fd, name, proof):
    # A concurrent retry must not truncate an already committed receipt.
    scratch = f'.{uuid4().hex}.tmp'
    receipt = _download_proof_file(stage, stage_fd, scratch, 'xb')
    try:
        with receipt:
            receipt.write(proof)
            receipt.flush()
            fsync_file_and_parent(receipt.fileno())
        if os.name == 'nt':
            os.replace(stage / scratch, stage / name)
        else:
            os.replace(scratch, name, src_dir_fd=stage_fd, dst_dir_fd=stage_fd)
    finally:
        _unlink_download_proof(stage, stage_fd, scratch)


def _complete_download(stage, stage_fd, target, dest_fd, fd, info, partial_name):
    if os.name != 'nt':
        if info.st_nlink == 2:
            source = os.stat(partial_name, dir_fd=stage_fd, follow_symlinks=False)
            if not os.path.samestat(info, source):
                raise ValueError
            os.unlink(partial_name, dir_fd=stage_fd)
        fsync_file_and_parent(dest_fd)
        visible = os.stat(target.name, dir_fd=dest_fd, follow_symlinks=False)
        if not os.path.samestat(info, visible):
            raise ValueError
    final = os.fstat(fd)
    if final.st_nlink != 1 or (final.st_size, final.st_mtime_ns) != (info.st_size, info.st_mtime_ns):
        raise ValueError
    _write_download_proof(stage, stage_fd, f'.{target.name}.complete.owner', _download_receipt(final))
    if os.name != 'nt':
        fsync_file_and_parent(stage_fd)
    _unlink_download_proof(stage, stage_fd, _pending_download_name(target.name, info))


def _legacy_bmff_valid(source, size, image):
    boxes = set()
    offset = 0
    for _ in range(4096):
        source.seek(offset)
        head = source.read(8)
        if len(head) != 8:
            return False
        length, kind = int.from_bytes(head[:4], 'big'), head[4:]
        header_size = 8
        if length == 1:
            length, header_size = int.from_bytes(source.read(8), 'big'), 16
        elif length == 0:
            length = size - offset
        if not header_size <= length <= size - offset:
            return False
        if not offset and kind == b'ftyp':
            payload = length - header_size
            if payload < 8 or payload % 4:
                return False
            brands = source.read(min(payload, 1024))
            if image and not any(brands[i:i + 4] in (
                b'avif', b'avis', b'heic', b'heix', b'hevc', b'hevx', b'heim', b'heis', b'hevm', b'hevs', b'mif1', b'msf1'
            ) for i in (0, *range(8, len(brands), 4))):
                return False
        if length > header_size:
            boxes.add(kind)
        offset += length
        if offset == size:
            return (b'meta' in boxes or {b'moov', b'mdat'} <= boxes) if image else {b'moov', b'mdat'} <= boxes
    return False


def _legacy_media_valid(source, size, image):
    head = source.read(32)
    if image:
        if head.startswith(b'\xff\xd8\xff') and size > 5:
            source.seek(-2, os.SEEK_END)
            return source.read(2) == b'\xff\xd9'
        if head.startswith(b'\x89PNG\r\n\x1a\n\0\0\0\rIHDR') and size > 45:
            source.seek(-12, os.SEEK_END)
            return source.read(12) == b'\0\0\0\0IEND\xaeB`\x82'
        if head[:4] == b'RIFF' and head[8:12] == b'WEBP':
            return (size > 20 and int.from_bytes(head[4:8], 'little') + 8 == size
                    and head[12:16] in {b'VP8 ', b'VP8L', b'VP8X'}
                    and 0 < int.from_bytes(head[16:20], 'little') <= size - 20)
        return head[4:8] == b'ftyp' and _legacy_bmff_valid(source, size, image=True)
    if head.startswith(b'\x1a\x45\xdf\xa3') and len(head) > 4 and head[4]:
        width = 9 - head[4].bit_length()
        header_end = 4 + width + (int.from_bytes(head[4:4 + width], 'big') & ((1 << (7 * width)) - 1))
        if header_end < size - 5:
            source.seek(header_end)
            return source.read(4) == b'\x18\x53\x80\x67'
        return False
    return head[4:8] in {b'ftyp', b'moov', b'mdat', b'free', b'wide', b'skip'} and _legacy_bmff_valid(
        source, size, image=False)


def _verify_legacy_download(path, fd, info, dest_fd, stage, stage_fd):
    # Upgrade compatibility verifies old files in place without minting a publish receipt.
    stem = re.escape(path.stem)
    trace = re.compile(rf'\.?{stem}(?:\.[a-z0-9]+)?\.part(?:\.resume)?'
                       rf'|\.{stem}\.[a-z0-9]+(?:\.\d+\.\d+\.pending|\.complete)\.owner', re.IGNORECASE)
    dirs = [(path.parent, dest_fd)]
    if stage_fd is not None:
        dirs.append((stage, stage_fd))
    if info.st_nlink != 1 or any(trace.fullmatch(name) for folder, dir_fd in dirs
                               for name in os.listdir(folder if os.name == 'nt' else dir_fd)):
        raise ValueError
    with os.fdopen(fd, 'rb', closefd=False) as source:
        if not _legacy_media_valid(source, info.st_size, path.suffix.lower() in _IMAGES):
            raise ValueError
    visible = path.lstat() if os.name == 'nt' else os.stat(path.name, dir_fd=dest_fd, follow_symlinks=False)
    if not os.path.samestat(visible, info) or _download_receipt(os.fstat(fd)) != _download_receipt(info):
        raise ValueError


def _durable_download(path):
    try:
        visible = path.lstat()
    except FileNotFoundError:
        return False
    try:
        if not _ordinary_file(visible) or visible.st_size <= 0:
            raise ValueError
        stage = path.parent.parent / _TRANSFER_DIR
        with ExitStack() as stack:
            library_fd = open_directory_tree(stack, stage.parent)
            dest_fd = open_directory(stack, path.parent, library_fd)
            fd = _open_transfer_entry(path.parent, dest_fd, path.name, os.O_RDONLY, links=(1, 2))
            stack.callback(os.close, fd)
            info = os.fstat(fd)
            if not os.path.samestat(visible, info):
                raise ValueError
            try:
                stage_fd = open_directory(stack, stage, library_fd)
            except FileNotFoundError:
                _verify_legacy_download(path, fd, info, dest_fd, stage, None)
                return True
            if not private_directory(os.fstat(stage_fd)):
                raise ValueError
            pending = _pending_download_name(path.name, info)
            try:
                with _download_proof_file(stage, stage_fd, pending, 'rb') as receipt:
                    proof = receipt.read(512)
            except FileNotFoundError:
                expected = _download_receipt(info)
                try:
                    with _download_proof_file(stage, stage_fd, f'.{path.name}.complete.owner', 'rb') as receipt:
                        if info.st_nlink != 1 or receipt.read(len(expected) + 1) != expected:
                            raise ValueError
                except FileNotFoundError:
                    _verify_legacy_download(path, fd, info, dest_fd, stage, stage_fd)
            else:
                source, _, record = proof.partition(b'\n')
                if (not re.fullmatch(rb'\.' + re.escape(path.stem.encode()) + rb'\.[A-Za-z0-9]+\.part', source)
                        or record != _pending_download_proof(fd, info)):
                    raise ValueError
                _complete_download(stage, stage_fd, path, dest_fd, fd, info, source.decode('ascii'))
    except (OSError, ValueError, RuntimeError) as exc:
        raise RuntimeError(f"下载路径冲突或文件完整性无法确认，已保留既有原件：{path.name}") from exc
    return True


def _publish_download(root, directory, stage, identity, partial, staged_target, opened=None):
    target = directory / staged_target.name
    if (directory != root / "作品" / directory.name or stage != directory.parent / _TRANSFER_DIR
            or partial.parent != stage or staged_target.parent != stage
            or not re.fullmatch(re.escape(directory.name) + r'(?:_[1-9][0-9]*)?\.[A-Za-z0-9]+', target.name)
            or not re.fullmatch(r'\.' + re.escape(target.stem) + r'\.[A-Za-z0-9]+\.part', partial.name)):
        raise RuntimeError("下载发布路径异常，已停止，保留原件")
    try:
        with ExitStack() as stack:
            root_fd, library_fd, stage_fd = _open_transfer_dirs(stack, stage, identity)
            dest_fd = open_directory(stack, directory, library_fd)
            if not os.path.samestat(identity.destination, os.fstat(dest_fd)):
                raise RuntimeError("下载目标目录已变化，已保留既有原件")
            flags = os.O_RDWR if opened is None else os.O_RDONLY
            fd = _open_transfer_entry(stage, stage_fd, partial.name, flags, move=True)
            stack.callback(os.close, fd)
            info = os.fstat(fd)
            if info.st_size <= 0 or (opened is not None and (not os.path.samestat(opened, info)
                    or (info.st_size, info.st_mtime_ns) != (opened.st_size, opened.st_mtime_ns))):
                raise RuntimeError("下载临时文件异常，已停止发布，保留原件")
            if opened is None:
                # Compatibility for callers that do not supply the vendored writer's synced stat.
                fsync_file_and_parent(fd)
            pending = _pending_download_name(target.name, info)
            proof = _pending_download_proof(fd, info)
            _write_download_proof(stage, stage_fd, pending, partial.name.encode('ascii') + b'\n' + proof)
            if os.name == 'nt':
                win_rename_new(fd, target)
            else:
                # Persist the recovery proof and its path before the target can become visible.
                for directory_fd in (stage_fd, library_fd, root_fd):
                    fsync_file_and_parent(directory_fd)
                _check_transfer(stage_fd, identity.stage)
                if sys.platform == 'linux':
                    # linkat follows only the procfs descriptor, not a mutable staging name.
                    os.link(f'/proc/self/fd/{fd}', target.name, dst_dir_fd=dest_fd, follow_symlinks=True)
                else:
                    visible = os.stat(partial.name, dir_fd=stage_fd, follow_symlinks=False)
                    if not os.path.samestat(info, visible):
                        raise RuntimeError("下载暂存文件在发布中发生变化，已保留文件待核对")
                    os.link(partial.name, target.name, src_dir_fd=stage_fd, dst_dir_fd=dest_fd, follow_symlinks=False)
                _check_transfer(stage_fd, identity.stage)
            published = os.fstat(fd)
            if (published.st_size, published.st_mtime_ns) != (info.st_size, info.st_mtime_ns):
                raise ValueError
            _complete_download(stage, stage_fd, target, dest_fd, fd, published, partial.name)
    except FileExistsError as exc:
        raise RuntimeError(f"下载发布冲突，已保留既有原件：{target.name}") from exc
    except (OSError, ValueError) as exc:
        raise RuntimeError("媒体文件无法安全发布，已保留原件与可用的临时文件") from exc


class _UnreadyEgressGateway(EgressGateway):
    def _open(self, *args, **kwargs):
        raise EgressDenied("egress_denied")


_UNREADY_EGRESS = _UnreadyEgressGateway()


class Core:
    def __init__(self, data_dir, media_dir, legacy_media_dir=None, *, egress_gateway=None,
                 secret_registry=None, runtime_secrets_provider=None, legacy_secrets_persister=None,
                 disk_guard=None, leases=None, service_mode=True):
        source = os.environ.get("APP_CORE", _VENDOR_SOURCE)
        if legacy_media_dir is not None:  # Older callers supplied the vendor directory first.
            source, data_dir, media_dir = data_dir, media_dir, legacy_media_dir
        self.source = Path(source).resolve()
        self.data_dir = Path(data_dir).absolute() / "core"
        self.disk_guard, self.leases, self.service_mode = disk_guard, leases, service_mode
        self._injected_gateway = egress_gateway
        self.egress_ready = runtime_secrets_provider is None
        self.egress_gateway = _UNREADY_EGRESS
        if self.egress_ready:
            self.egress_gateway = egress_gateway if egress_gateway is not None else EgressGateway()
        self.secret_registry = secret_registry if secret_registry is not None else SecretRegistry()
        self.runtime_secrets_provider = runtime_secrets_provider
        self.legacy_secrets_persister = legacy_secrets_persister
        self._legacy_secrets = {}
        self.media_root = Path(media_dir).resolve()
        self.media_dir = self.media_root
        self.app = None
        self.parser = None
        self.request_delay = 6.0
        self.download_slots = asyncio.Semaphore(4)
        self.media_blocked = asyncio.Event()
        self.refresh_lock = asyncio.Lock()
        self._anonymous_visitor_lock = asyncio.Lock()
        self._anonymous_visitor = None
        self._anonymous_visitor_blocked_until = 0
        self._transfer_lock = asyncio.Lock()
        self._active_transfers = set()
        self.parse_issues = []
        self.ready = False
        self.error = ""

    def _prepare_directories(self, download_dir):
        directory = download_directory(download_dir, self.media_root)
        private_path(self.data_dir, directory=True, create=True)
        directory.mkdir(parents=True, exist_ok=True)
        return directory

    def _write_start_settings(self):
        settings = self.app.settings.read()
        settings.update(root=str(self.media_dir), folder_name="作品", name_format="id",
                        folder_mode=True, download=True, music=False, dynamic_cover=False, static_cover=False,
                        storage_format="", original_quality=True, tiktok_platform=False)
        self.app.settings.update(settings)

    async def start(self, cookie=None, download_dir="", *, proxy=None, runtime_secrets=None):
        self.egress_ready = False
        self.egress_gateway = _UNREADY_EGRESS
        await self.close()
        self.media_dir = await run_blocking(self._prepare_directories, download_dir)
        supplied = self.runtime_secrets_provider() if self.runtime_secrets_provider is not None else {}
        if isawaitable(supplied):
            supplied = await supplied
        supplied = dict(supplied or {}) | dict(runtime_secrets or {})
        if cookie is not None:
            supplied["cookie"] = cookie
        if proxy is not None:
            supplied["proxy"] = proxy
        secrets = await run_blocking(scrub_legacy_core_settings_secrets, self.data_dir.parent, supplied,
                                     self.legacy_secrets_persister)
        if self.legacy_secrets_persister is None:
            self._legacy_secrets.update((k, v) for k, v in secrets.items() if k in _SECRET_KEYS[1:])
            secrets = self._legacy_secrets | secrets
        selected_proxy = secrets.get("proxy")
        if isinstance(selected_proxy, dict) and selected_proxy:
            selected_proxy = selected_proxy.get("https://")
            if not isinstance(selected_proxy, str) or not selected_proxy:
                raise EgressDenied("proxy_invalid")
        if selected_proxy in ("", {}):
            selected_proxy = None
        if "proxy" in secrets:
            secrets["proxy"] = selected_proxy
        if isinstance(secrets.get("proxy_tiktok"), dict):
            secrets["proxy_tiktok"] = secrets["proxy_tiktok"].get("https://")

        def cookie_text(value):
            if isinstance(value, dict):
                return "; ".join(f"{key}={item}" for key, item in value.items())
            return value

        # Register structured proxy credentials only after gateway validation.
        self.secret_registry.update(
            [secrets.get("twc_tiktok")],
            cookies=[value for key in ("cookie", "cookie_tiktok", "twc_tiktok")
                     if (value := cookie_text(secrets.get(key)))],
        )
        gateway = self._injected_gateway
        if "proxy" in secrets and isinstance(gateway, EgressGateway):
            # Wave 1 binds proxy at construction, with no public per-request setter.
            # Reuse the injected transport and policy without mutating the original.
            current_proxy = gateway._proxy
            if current_proxy is None or current_proxy.url != selected_proxy:
                validated = await run_blocking(validate_proxy, selected_proxy, resolver=gateway._resolver)
                if validated != current_proxy:
                    gateway = copy(gateway)
                    gateway._proxy = validated
        elif selected_proxy is not None and gateway is not None:
            raise EgressDenied("proxy_invalid")
        self.egress_gateway = gateway if gateway is not None else await run_blocking(EgressGateway, proxy_url=selected_proxy)
        self.egress_ready = True
        proxies = [self.egress_gateway._proxy.url] if isinstance(self.egress_gateway, EgressGateway) and self.egress_gateway._proxy else []
        if secrets.get("proxy_tiktok"):
            # TikTok networking is disabled in the embedded kernel, but scrub its legacy values from logs.
            try:
                self.secret_registry.update(proxies=[secrets["proxy_tiktok"]])
            except (TypeError, ValueError):
                self.secret_registry.update([secrets["proxy_tiktok"]])
        self.secret_registry.update(proxies=proxies)
        if str(self.source) not in sys.path:
            sys.path.insert(0, str(self.source))
        from src.application import TikTokDownloader
        from src.application.main_server import APIServer
        bootstrap_registry = SecretRegistry()
        self.app = await TikTokDownloader(
            embedded=True, service_mode=self.service_mode, settings_root=self.data_dir,
            egress_gateway=self.egress_gateway,
            egress_purposes=EgressPurpose, egress_denied=EgressDenied,
            egress_network_errors=(EgressHTTPError, EgressTransportError, TimeoutError),
            runtime_secrets=secrets, secret_registry=self.secret_registry,
            bootstrap_registry=bootstrap_registry,
            log_sanitizer=lambda text: redact_text(
                redact_text(text, registry=self.secret_registry), registry=bootstrap_registry),
        ).__aenter__()
        try:
            self.app.check_config()
            await run_blocking(self._write_start_settings)
            await self.app.check_settings(False)
            self.parser = APIServer(self.app.parameter, self.app.database, server_mode=True)
        except BaseException:
            await self.close()
            raise
        self.ready = True
        self.error = ""

    async def close(self):
        self.ready = False
        if self.app:
            app, self.app = self.app, None
            app.event_cookie.set()
            await app.__aexit__(None, None, None)
            if app.params_task:
                await asyncio.to_thread(app.params_task.join, 5)
        self.parser = None

    async def cookie_account(self, cookie):
        try:
            if str(self.source) not in sys.path:
                sys.path.insert(0, str(self.source))
            from src.custom import DATA_HEADERS, IMPERSONATE, USERAGENT
            from src.encrypt import DouYinParams
            from src.interface.template import API
            from src.tools import cookie_str_to_dict

            class Silent:
                def __getattr__(self, name):
                    return lambda *args, **kwargs: None

            current = self.app.parameter if self.ready and self.app and self.app.parameter else None
            allowed = {'accept', 'accept-encoding', 'content-type', 'referer', 'user-agent', 'x-tt-argus'}
            headers = {key: value for key, value in (current.headers if current else DATA_HEADERS).items() if key.lower() in allowed}
            params = SimpleNamespace(headers=headers, logger=Silent(), console=Silent(),
                                     douyin_params=current.douyin_params if current else DouYinParams(),
                                     max_retry=0, timeout=5, client=None,
                                     impersonate=current.impersonate if current else IMPERSONATE,
                                     user_agent=current.user_agent if current else USERAGENT)
            query = API(params, cookie=cookie)
            query.api = 'https://www.douyin.com/aweme/v1/web/user/profile/self/'
            query.set_referer('https://www.douyin.com/user/self')
            credentials = {key.lower(): value for key, value in cookie_str_to_dict(cookie).items()}
            values = {key: value for key, value in query.generate_params().items() if key.lower() not in {'mstoken', 'uifid', 'webid'}}
            values['uifid'] = credentials.get('uifid', '')
            values['msToken'] = credentials.get('mstoken', '')
            signed = query.deal_url_params(query.api, values)
            self.secret_registry.update(cookies=[cookie])
            response = await self.egress_gateway.request(
                EgressPurpose.METADATA, "GET", query.api, params=signed, headers=query.headers,
                timeout=5, allow_cookies=True, max_redirects=0)
            if response.status_code != 200 or not response.content:
                return None
            data = response.json()
            if not isinstance(data, dict) or type(data.get('status_code')) is not int or data['status_code'] != 0:
                return None
            user = data.get('user')
            if not isinstance(user, dict):
                return None
            def clean(value):
                return ''.join(c for c in value if ord(c) >= 32 and ord(c) != 127).strip()[:100] if isinstance(value, str) else ''
            nickname, unique_id = clean(user.get('nickname')), clean(user.get('unique_id'))
            return {'nickname': nickname, 'unique_id': unique_id} if nickname or unique_id else None
        except EgressDenied:
            raise
        except Exception:
            return None

    async def author_profile(self, sec_uid):
        try:
            if str(self.source) not in sys.path:
                sys.path.insert(0, str(self.source))
            from src.custom import DATA_HEADERS, PARAMS_HEADERS, IMPERSONATE, USERAGENT
            from src.encrypt import DouYinParams, TtWid
            from src.interface.user import User

            class Silent:
                def __getattr__(self, name):
                    return lambda *args, **kwargs: None

            def require_available():
                if time.monotonic() < self._anonymous_visitor_blocked_until:
                    raise DownloadBlocked('访客资料查询处于限流冷却')

            def check_risk_control(response):
                if response.status_code == 429 or any(message in response.text for message in ('请完成验证', '访问过于频繁')):
                    self._anonymous_visitor_blocked_until = time.monotonic() + 300
                    raise DownloadBlocked('访客资料查询触发验证或限流')

            def require_anonymous_response(response):
                check_risk_control(response)
                if response.status_code != 200 or not response.content:
                    raise ValueError

            allowed = {'accept', 'accept-encoding', 'content-type', 'referer'}
            headers = {key: value for key, value in DATA_HEADERS.items() if key.lower() in allowed}
            registration_headers = {key: value for key, value in PARAMS_HEADERS.items() if key.lower() in allowed}
            async def visitor_session(rejected=None):
                async with self._anonymous_visitor_lock:
                    require_available()
                    cached = self._anonymous_visitor
                    if cached and cached is not rejected and cached[0] > time.monotonic():
                        return cached
                    self._anonymous_visitor = None
                    registration = await self.egress_gateway.request(
                        EgressPurpose.BOOTSTRAP, "POST", TtWid.API, data=TtWid.DATA, headers=registration_headers,
                        timeout=5, max_redirects=0)
                    require_anonymous_response(registration)
                    cookies = SimpleCookie()
                    cookies.load(registration.headers.get('Set-Cookie', ''))
                    visitor = cookies.get('ttwid')
                    if not visitor or not visitor.value or len(visitor.value) > 2048:
                        raise ValueError
                    age = visitor['max-age']
                    ttl = min(3600, int(age)) if age.isdecimal() and len(age) <= 10 else 3600
                    self._anonymous_visitor = (time.monotonic() + ttl, visitor.OutputString().split(';', 1)[0])
                    return self._anonymous_visitor

            params = SimpleNamespace(headers=headers, logger=Silent(), console=Silent(), douyin_params=DouYinParams(),
                                     max_retry=0, timeout=5, client=None, impersonate=IMPERSONATE, user_agent=USERAGENT)
            query = User(params, sec_user_id=sec_uid)
            query.params = {key: value for key, value in query.params.items()
                            if key.lower() not in {'mstoken', 'uifid', 'webid'}} | {'msToken': '', 'uifid': ''}
            query.set_referer(None)
            async def fetch(visitor):
                require_available()
                signed = query.deal_url_params(query.api, query.generate_params())
                return await self.egress_gateway.request(
                    EgressPurpose.METADATA, "GET", query.api, params=signed,
                    headers=query.headers | {"Cookie": visitor[1]},
                    allow_cookies=True, timeout=5, max_redirects=0)

            visitor = await visitor_session()
            response = await fetch(visitor)
            if response.status_code == 401:
                check_risk_control(response)
                visitor = await visitor_session(rejected=visitor)
                response = await fetch(visitor)
                if response.status_code == 401 and self._anonymous_visitor is visitor:
                    self._anonymous_visitor = None
            require_anonymous_response(response)
            payload = response.json()
            user = payload.get('user') if isinstance(payload, dict) else None
            count = user.get('aweme_count') if isinstance(user, dict) else None
            if not isinstance(user, dict) or user.get('sec_uid') != sec_uid or type(count) is not int or not 0 <= count <= 2**53 - 1:
                raise ValueError
            nickname = user.get('nickname')
            nickname = ''.join(c for c in nickname if ord(c) >= 32 and ord(c) != 127).strip()[:100] if isinstance(nickname, str) else ''
            return {'count': count, 'nickname': nickname, 'sec_uid': sec_uid}
        except (DownloadBlocked, EgressDenied):
            raise
        except Exception:
            raise RuntimeError('无法获取博主作品数量') from None

    async def author_count(self, sec_uid):
        return (await self.author_profile(sec_uid))['count']

    async def comment_page(self, work_id, cursor=0, root_id=None):
        if not isinstance(work_id, str) or not re.fullmatch(r'\d{19}', work_id):
            raise ValueError('无法识别原作品编号')
        cursor = _comment_number(cursor)
        root_id = _comment_id(root_id, empty=True)
        if not self.ready or not self.app or not self.app.parameter:
            raise RuntimeError('下载核心尚未就绪')
        if not any(key.lower() == 'cookie' and value for key, value in self.app.parameter.headers.items()):
            raise CommentBlocked('请先配置抖音 Cookie，再保存评论')
        try:
            from src.interface.comment import Comment, Reply
            params = self.app.parameter
            if root_id:
                query = Reply(params, detail_id=work_id, comment_id=root_id, pages=1, cursor=cursor, count=20)
            else:
                query = Comment(params, detail_id=work_id, pages=1, cursor=cursor, count=20)
            query.set_referer(None)
            values = query.generate_params()
            if 'msToken' in values:
                values['msToken'] = values.pop('msToken')
            signed = query.deal_url_params(query.api, values)
            response = await self.egress_gateway.request(
                EgressPurpose.METADATA, "GET", query.api, params=signed, headers=query.headers,
                allow_cookies=True, timeout=12, max_redirects=0)
            if response.status_code in (301, 302, 303, 307, 308, 401, 403, 429):
                raise CommentBlocked('评论访问需要登录、验证或暂时受限，请处理后重试')
            if response.status_code != 200 or not response.content:
                raise ValueError('评论接口响应无效')
            try:
                payload = response.json()
            except Exception:
                if any(word in response.text.lower() for word in ('验证码', '验证', '登录', '频繁', 'captcha', 'verify', 'login', 'rate limit')):
                    raise CommentBlocked('评论访问需要登录、验证或暂时受限，请处理后重试') from None
                raise ValueError('评论接口响应无效') from None
            return parse_comment_page(payload, cursor, root_id)
        except (CommentBlocked, EgressDenied):
            raise
        except Exception:
            raise RuntimeError('读取评论失败，请检查网络或稍后重试') from None

    async def parse(self, link, kind, earliest=None):
        if not self.ready:
            raise RuntimeError("下载核心尚未就绪，请检查设置和服务日志")
        kind, targets = _input_targets(link, kind)
        from src.custom.function import metadata_delay
        from src.tools.error import RequestBlocked
        if kind == "author":
            self.parse_issues = []
        token = metadata_delay.set(self.request_delay)
        try:
            return await self._parse(link, kind, earliest, targets=targets)
        except RequestBlocked as exc:
            raise DownloadBlocked(str(exc)) from None
        finally:
            metadata_delay.reset(token)

    async def _parse(self, link, kind, earliest, *, targets=None):
        if targets is None:
            kind, targets = _input_targets(link, kind)
        from src.models import Account, Detail
        resolved = []
        for target in targets:
            if target.kind == "short":
                landing = await self.egress_gateway.resolve_share_url(target.url)
                (target,) = extract_and_validate_douyin_inputs(landing)
                if target.kind == "short":
                    raise EgressDenied("share_unrecognized")
            resolved.append(target)
        if any((target.kind == "user") != (kind == "author") for target in resolved):
            raise ValueError("分享链接的类型与所选下载类型不符")
        result = []
        for target_kind, identifier in dict.fromkeys((target.kind, target.id) for target in resolved):
            if target_kind == "user":
                response = await self.parser.handle_account(Account(sec_user_id=identifier, tab="post", earliest=earliest, source=False))
                if response.data is None:
                    raise RuntimeError("未取得博主作品，请检查 Cookie、主页权限和网络；不会把失败当作没有更新")
                result.extend(response.data if isinstance(response.data, list) else [response.data])
            elif target_kind == "collection":
                items = await self.parser.deal_mix_detail(mix_id=True, id_=identifier, api=True, source=False)
                if not items:
                    raise RuntimeError("未取得合集作品")
                result.extend(items)
            else:
                response = await self.parser.handle_detail(Detail(detail_id=identifier, source=False))
                if response.data is None:
                    raise RuntimeError("未取得作品数据，请检查 Cookie、作品是否可见和网络")
                result.append(response.data)
        unique = {}
        for item in result:
            work_id = item.get("id") if isinstance(item, dict) else None
            if type(work_id) is int:
                work_id = str(work_id)
            if not isinstance(work_id, str) or not re.fullmatch(r"[0-9]{19}", work_id):
                work_id = None
            if work_id is None or item.get("type") not in ("视频", "图集", "实况"):
                if kind != "author":
                    raise RuntimeError("解析结果缺少有效作品标识，或作品类型暂不支持")
                self.parse_issues.append(AuthorParseIssue("有作品缺少有效标识，或类型暂不支持", work_id))
                continue
            if not item.get("downloads"):
                if kind != "author":
                    raise RuntimeError("解析结果缺少可下载地址")
                item = {**item, "downloads": []}
            unique[work_id] = item
        return list(unique.values())

    async def download(self, item):
        if not self.ready:
            raise RuntimeError("下载核心尚未就绪")
        from src.tools.error import MediaHTTPError
        if item.get("downloads"):
            try:
                return await self._download(item)
            except MediaHTTPError as exc:
                if exc.status_code != 404:
                    raise
        fresh = await self._refresh_download_item(item)
        files = await self._download(fresh)
        item['downloads'] = fresh['downloads']
        return files

    async def _refresh_download_item(self, item):
        async with self.refresh_lock:
            if self.media_blocked.is_set():
                raise DownloadBlocked("媒体服务器触发限流（HTTP 429）")
            fresh, = await self.parse(str(item["id"]), "detail")
        old_urls = item.get("downloads")
        new_urls = fresh["downloads"]
        if (str(fresh["id"]) != str(item["id"]) or fresh["type"] != item["type"]
                or old_urls == new_urls
                or (isinstance(old_urls, list) and old_urls and
                    (not isinstance(new_urls, list) or len(old_urls) != len(new_urls)))):
            raise RuntimeError("重新获取后没有可用的新媒体地址，或作品内容已变更")
        return fresh

    async def _download(self, item):
        try:
            return await self._download_item(item)
        except DiskLowError:
            raise
        except (OSError, RuntimeError) as exc:
            self._raise_media_disk_low(exc)
            raise

    def _raise_media_disk_low(self, exc):
        if DiskGuard.is_enospc(exc):
            if self.disk_guard is not None:
                self.disk_guard.record_write_space_error('media', exc)
            raise DiskLowError('media', 'write_enospc', None, 0) from exc

    async def _download_item(self, item):
        try:
            files = await run_blocking(verified_files, self.media_dir, item, durable=True)
        except DiskLowError:
            raise
        except RuntimeError:
            directory = await run_blocking(_prepare_output, self.media_dir, str(item["id"]))
            # 图集中断后作品级记录可能存在，清掉它才能让原下载器补齐缺失图片。
            from src.tools.error import RequestBlocked
            downloader = copy(self.parser.downloader)
            downloader.semaphore = self.download_slots
            downloader.media_blocked = self.media_blocked
            if self.disk_guard is not None:
                downloader.disk_guard = lambda size: self.disk_guard.check_space('media', size)
                await run_blocking(self.disk_guard.check_space, 'media')
            downloader.disk_space_error = self._raise_media_disk_low
            downloader.disk_low_errors = (DiskLowError,)
            downloader.verify_existing = _durable_download
            await downloader.recorder.delete_id(str(item["id"]))
            downloader.last_error = ''
            conflicts = []
            if hasattr(downloader, 'request_file'):
                async with self._transfer_lock:
                    stage, stage_info = await run_blocking(_prepare_transfer, self.media_dir, directory)
                original_request_file = downloader.request_file

                async def guarded_request_file(url, temp, target, *args, **kwargs):
                    if target.parent != directory or not re.fullmatch(
                            directory.name + r'(?:_[1-9][0-9]*)?\.[A-Za-z0-9]+', target.name):
                        raise RuntimeError("下载路径异常，已停止，保留原件")
                    staged_target = stage / target.name
                    partial = stage / f'.{target.name}.part'
                    if partial in self._active_transfers:
                        raise RuntimeError("同一下载文件已有活动传输，保留暂存文件")
                    with ExitStack() as stack:
                        self._active_transfers.add(partial)
                        stack.callback(self._active_transfers.discard, partial)
                        if self.leases is not None:
                            stack.enter_context(self.leases.lease(partial))
                            stack.enter_context(self.leases.lease(partial.with_name(partial.name + '.resume')))
                        return await original_request_file(url, stage / temp.name, staged_target, *args, **kwargs)

                def open_partial(path, flags):
                    try:
                        return _open_stage_file(stage, stage_info, path, flags)
                    except FileNotFoundError:
                        raise
                    except (OSError, RuntimeError) as exc:
                        self._raise_media_disk_low(exc)
                        conflict = RuntimeError("下载暂存路径异常，已保留既有原件")
                        conflicts.append(conflict)
                        raise conflict from exc

                def publish(partial, target, opened=None):
                    try:
                        _publish_download(self.media_dir, directory, stage, stage_info, partial, target, opened)
                    except RuntimeError as exc:
                        self._raise_media_disk_low(exc)
                        conflicts.append(exc)
                        raise

                downloader.request_file = guarded_request_file
                downloader.save_file = publish
                downloader.partial_opener = open_partial
            try:
                success = await downloader.run([item.copy()], type_="detail", tiktok=False)
            except DiskLowError:
                raise
            except RequestBlocked as exc:
                raise DownloadBlocked(str(exc)) from None
            if conflicts:
                raise conflicts[0]
            if success is not True:
                reason = downloader.last_error or '下载器未提供具体原因'
                raise RuntimeError(f"下载未完成：{reason}。已保存作品保留，重试会重新解析地址并跳过已有作品")
            files = await run_blocking(verified_files, self.media_dir, item, durable=True)
        return [(self.media_dir / file).relative_to(self.media_root).as_posix() for file in files]
