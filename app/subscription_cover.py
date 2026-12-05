"""Bounded, admin-only preview of the exact local video behind a subscription card."""

import os
import re
import struct
from pathlib import Path
from threading import BoundedSemaphore

from fastapi import Depends, HTTPException, Request, Response

from .fs_guard import open_regular_file
from .subscription_store import _local_path


MAX_PREVIEW_BYTES = 2 * 1024 * 1024
_MP4_TYPES = {'.mp4': 'video/mp4', '.m4v': 'video/mp4', '.mov': 'video/quicktime'}
_VIDEO_TYPES = _MP4_TYPES | {'.webm': 'video/webm'}
_WORK_ID = re.compile(r'[0-9]{1,32}')
_ROUTE = '/api/subscriptions/feed/{work_id}/video-preview'


def subscription_video_preview_url(work_id):
    return _ROUTE.format(work_id=work_id) if _WORK_ID.fullmatch(work_id) else None


def _file_for_preview(store, work_id):
    # Direct work identity only, with the video slot proven at subscription ingest.
    # Do not follow aliases, use author names or load full work metadata.
    with store.connect(read_only=True) as db:
        row = db.execute("""SELECT CASE WHEN json_valid(w.files) THEN
                        json_extract(w.files, '$[' || m.playback_index || ']') END
            FROM subscription_feed_items f
            JOIN subscription_feed_media m ON m.work_id=f.work_id
            JOIN works w ON w.id=f.work_id
            WHERE f.work_id=? AND f.source='subscription'
              AND typeof(m.playback_index)='integer' AND m.playback_index BETWEEN 0 AND 2147483647""",
                         (work_id,)).fetchone()
    return _local_path(row[0]) if row and isinstance(row[0], str) and ':' not in row[0] else None


def _read_at(handle, start, length):
    handle.seek(start)
    data = handle.read(length)
    if len(data) != length:
        raise ValueError('Video changed during preview')
    return data


def _mp4_prefix(handle, size):
    """Keep the first mdat offsets intact, including with bounded trailing moov metadata."""
    media = metadata = None
    start = 0
    for _ in range(32):
        if size - start < 8:
            return None
        length, kind = struct.unpack('>I4s', _read_at(handle, start, 8))
        if start == 0 and kind != b'ftyp':
            return None
        header = 8
        if length == 1:
            if size - start < 16:
                return None
            length, = struct.unpack('>Q', _read_at(handle, start + 8, 8))
            header = 16
        elif length == 0:
            length = size - start
        if length < header or length > size - start:
            return None
        if kind == b'mdat':
            if media is not None:
                return None
            media = (start, length, header)
        elif kind == b'moov':
            if metadata is not None:
                return None
            metadata = (start, length)
        elif kind == b'moof':
            # A partial fragment is not a reliable preview.
            return None
        if media and metadata:
            break
        start += length
    if not media or not metadata:
        return None
    media_start, media_len, header = media
    moov_start, moov_len = metadata
    trailing_moov_len = moov_len if moov_start > media_start else 0
    # A large header can't crowd out the frame payload.
    if media_start + trailing_moov_len > MAX_PREVIEW_BYTES // 2:
        return None
    keep = min(media_len, MAX_PREVIEW_BYTES - media_start - trailing_moov_len)
    if keep <= header:
        return None
    mdat_header = struct.pack('>I4sQ', 1, b'mdat', keep) if header == 16 else struct.pack('>I4s', keep, b'mdat')
    return b''.join((_read_at(handle, 0, media_start), mdat_header,
                     _read_at(handle, media_start + header, keep - header),
                     _read_at(handle, moov_start, trailing_moov_len) if trailing_moov_len else b''))


def _preview(path, suffix):
    with open_regular_file(path) as (handle, info):
        size = info.st_size
        if size <= 0:
            return None
        if size <= MAX_PREVIEW_BYTES or suffix == '.webm':
            data = _read_at(handle, 0, min(size, MAX_PREVIEW_BYTES))
        else:
            data = _mp4_prefix(handle, size)
        current = os.fstat(handle.fileno())
        if (current.st_size, current.st_mtime_ns, current.st_ctime_ns) != (size, info.st_mtime_ns, info.st_ctime_ns):
            return None
        return data


def register_subscription_preview_route(app, store, authorize, *, media_root):
    root = Path(media_root).absolute()
    slots = BoundedSemaphore(2)
    types = {mime: {'schema': {'type': 'string', 'format': 'binary'}} for mime in sorted(set(_VIDEO_TYPES.values()))}

    @app.get(_ROUTE, response_class=Response, responses={
        200: {'content': types}, 404: {'description': '本地预览不存在或不可用'}, 503: {'description': '预览繁忙'},
    })
    def subscription_video_preview(work_id: str, request: Request, principal=Depends(authorize)):
        headers = {'Cache-Control': 'private, no-store', 'X-Content-Type-Options': 'nosniff'}
        missing = HTTPException(404, '本地视频预览不可用', headers=headers)
        if not _WORK_ID.fullmatch(work_id) or request.query_params:
            raise missing
        if not slots.acquire(blocking=False):
            raise HTTPException(503, '本地视频预览暂不可用', headers=headers)
        try:
            relative = _file_for_preview(store, work_id)
            suffix = relative.suffix.lower() if relative else ''
            if suffix not in _VIDEO_TYPES:
                raise missing
            try:
                data = _preview(root.joinpath(*relative.parts), suffix)
            except (OSError, ValueError):
                raise missing from None
            if not data:
                raise missing
        finally:
            slots.release()
        return Response(data, media_type=_VIDEO_TYPES[suffix], headers=headers)
