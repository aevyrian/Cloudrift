"""History governance and favorite tags, with the legacy Sender POST contract."""
import hashlib
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Annotated

from fastapi import Depends, HTTPException, Path, Query, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, ValidationError, model_validator

from . import favorite_store, history_store
from .blocking import run_blocking
from .disk_guard import DiskLowError
from .history_thumbnails import (MAX_UPLOAD_BYTES, HistoryThumbnailStore, ThumbnailInvalid,
                                 ThumbnailNotFound, ThumbnailQuota, ThumbnailTooLarge, ThumbnailUnavailable)

_EVENT = r'^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'
EventId = Annotated[str, Path(pattern=_EVENT, min_length=36, max_length=36)]
WorkId = Annotated[str, Path(min_length=1, max_length=128)]
_THUMBNAIL_HEADERS = {
    'Cache-Control': 'private, no-store',
    'X-Content-Type-Options': 'nosniff',
    'Content-Security-Policy': "default-src 'none'; sandbox",
}


def browse_timestamp(value):
    if not re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{3}Z', value):
        raise ValueError('浏览时间格式无效')
    return datetime.strptime(value, '%Y-%m-%dT%H:%M:%S.%fZ').replace(tzinfo=timezone.utc)


class BrowseEvent(BaseModel):
    model_config = ConfigDict(extra='forbid')
    event_id: str = Field(pattern=r'^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$', min_length=36, max_length=36)
    work_id: str = Field(pattern=r'^[0-9]{19}$', min_length=19, max_length=19)
    url: str = Field(max_length=100)
    title: str = Field(default='', max_length=500)
    author_name: str = Field(default='', max_length=100)
    author_url: str = Field(default='', max_length=160)
    viewed_at: str = Field(min_length=24, max_length=24)
    metadata_revision: int = Field(default=0, ge=0, le=9007199254740991, strict=True)

    @model_validator(mode='after')
    def validate_event(self):
        if self.url not in (f'https://www.douyin.com/video/{self.work_id}', f'https://www.douyin.com/note/{self.work_id}'):
            raise ValueError('作品链接无效')
        if self.author_url and not re.fullmatch(r'https://www\.douyin\.com/user/[A-Za-z0-9_-]{6,128}', self.author_url):
            raise ValueError('博主链接无效')
        if browse_timestamp(self.viewed_at) > datetime.now(timezone.utc) + timedelta(days=1):
            raise ValueError('浏览时间无效')
        return self


class BrowseHistoryInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    items: list[BrowseEvent] = Field(min_length=1, max_length=100)


class HistoryPurgeInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    before_ts: StrictInt | Annotated[str, Field(min_length=24, max_length=24)] | None = None
    clear_all: StrictBool = False


class WorkTagsInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    tags: list[Annotated[str, Field(max_length=favorite_store.MAX_TAG_LENGTH)]] = Field(
        max_length=favorite_store.MAX_TAGS)


async def _validated_json(request, model):
    try:
        return model.model_validate_json(await request.body())
    except ValidationError as exc:
        raise HTTPException(422, '请求字段无效') from exc


async def _image_body(request):
    length = request.headers.get('content-length')
    if length is not None:
        if not re.fullmatch(r'[0-9]+', length):
            raise HTTPException(422, '截图长度无效')
        significant = length.lstrip('0')
        if len(significant) > len(str(MAX_UPLOAD_BYTES)) or int(significant or '0') > MAX_UPLOAD_BYTES:
            raise HTTPException(413, '截图不能超过 48 KiB')
    body = bytearray()
    async for chunk in request.stream():
        if len(chunk) > MAX_UPLOAD_BYTES - len(body):
            raise HTTPException(413, '截图不能超过 48 KiB')
        body.extend(chunk)
    return bytes(body)


def register_history_routes(app, *, store, auth, thumbnails=None, disk_guard=None, leases=None):
    if thumbnails is None:
        thumbnails = HistoryThumbnailStore(store.root, disk_guard=disk_guard, leases=leases)

    admin = [Depends(auth.require_admin)]

    @app.post('/api/browse-history', dependencies=[Depends(auth.require_sender_or_admin)])
    def record_browse_history(body: BrowseHistoryInput):
        try:
            return {'accepted': store.record_browse_history([item.model_dump() for item in body.items])}
        except ValueError as exc:
            raise HTTPException(422, '浏览记录标识冲突，请稍后重试') from exc

    @app.get('/api/browse-history', dependencies=admin)
    def browse_history(limit: int = Query(default=50, ge=1, le=100),
                       before: str | None = Query(default=None, max_length=61)):
        if before is not None:
            parts = before.split('|')
            if len(parts) != 2 or not re.fullmatch(_EVENT, parts[1]):
                raise HTTPException(422, '历史游标无效')
            try:
                browse_timestamp(parts[0])
            except ValueError as exc:
                raise HTTPException(422, '历史游标无效') from exc
        return JSONResponse(store.browse_history(limit, before), headers={'Cache-Control': 'no-store'})

    def save_thumbnail(event_id, data):
        try:
            with store.connect() as conn:
                saved = thumbnails.put(conn, event_id, data)
        except ThumbnailTooLarge as exc:
            raise HTTPException(413, str(exc)) from exc
        except ThumbnailInvalid as exc:
            raise HTTPException(422, str(exc)) from exc
        except ThumbnailNotFound as exc:
            raise HTTPException(404, str(exc)) from exc
        except (ThumbnailQuota, DiskLowError) as exc:
            raise HTTPException(507, '历史截图空间不足') from exc
        except (ThumbnailUnavailable, OSError, sqlite3.Error, ValueError) as exc:
            raise HTTPException(503, '历史截图暂不可保存') from exc
        return {key: saved[key] for key in ('event_id', 'mime_type', 'size_bytes', 'sha256', 'width', 'height', 'created_at')}

    @app.put('/api/browse-history/{event_id}/thumbnail', dependencies=admin)
    async def put_history_thumbnail(event_id: EventId, request: Request):
        return await run_blocking(save_thumbnail, event_id, await _image_body(request))

    @app.get('/api/browse-history/{event_id}/thumbnail', dependencies=admin)
    def get_history_thumbnail(event_id: EventId):
        # Intentionally Bearer-only; no URL token or generic media signature applies.
        try:
            with store.connect() as conn, thumbnails.open(conn, event_id) as (handle, metadata):
                data = handle.read(MAX_UPLOAD_BYTES + 1)
                if len(data) != metadata['size_bytes'] or hashlib.sha256(data).hexdigest() != metadata['sha256']:
                    raise ThumbnailNotFound('历史截图不存在')
        except ThumbnailNotFound as exc:
            raise HTTPException(404, str(exc)) from exc
        except (OSError, sqlite3.Error) as exc:
            raise HTTPException(503, '历史截图暂不可读取') from exc
        return Response(data, media_type=metadata['mime_type'], headers=_THUMBNAIL_HEADERS)

    @app.delete('/api/browse-history/{event_id}', dependencies=admin)
    def delete_history(event_id: EventId):
        with store.connect() as conn:
            return {'deleted': history_store.delete_history_event(conn, event_id, thumbnails=thumbnails)}

    def purge(body):
        try:
            with store.connect() as conn:
                return {'deleted': history_store.purge_history(conn, before_ts=body.before_ts,
                                                               clear_all=body.clear_all, thumbnails=thumbnails)}
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.post('/api/browse-history/purge', dependencies=admin)
    async def purge_history(request: Request):
        return await run_blocking(purge, await _validated_json(request, HistoryPurgeInput))

    def canonical_work(conn, work_id):
        try:
            work = store.find_work_row(conn, work_id)
        except ValueError as exc:
            raise HTTPException(422, '无法确认目标作品') from exc
        if work is None:
            raise HTTPException(404, '作品不存在')
        return work['id']

    @app.get('/api/works/{work_id}/tags', dependencies=admin)
    def get_work_tags(work_id: WorkId):
        with store.connect(read_only=True) as conn:
            return {'tags': favorite_store.list_work_tags(conn, canonical_work(conn, work_id))}

    def replace_tags(work_id, body):
        try:
            with store.connect() as conn:
                conn.execute('BEGIN IMMEDIATE')
                return {'tags': favorite_store.replace_work_tags(conn, canonical_work(conn, work_id), body.tags)}
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.put('/api/works/{work_id}/tags', dependencies=admin)
    async def put_work_tags(work_id: WorkId, request: Request):
        return await run_blocking(replace_tags, work_id, await _validated_json(request, WorkTagsInput))

    @app.get('/api/favorites/tags', dependencies=admin)
    def favorite_tags():
        with store.connect(read_only=True) as conn:
            return {'tags': favorite_store.list_favorite_tags(conn)}

    return thumbnails
