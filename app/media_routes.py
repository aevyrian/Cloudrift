"""Private media routes with one resolved source signature per request."""
import json
import re
import sqlite3
import threading
import time
from collections import OrderedDict
from contextlib import AsyncExitStack, asynccontextmanager, closing
from inspect import isawaitable
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, StrictInt, StrictStr

from anyio import wrap_file
from fastapi import Depends, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse

from .blocking import run_blocking
from .fs_guard import open_regular_file
from .media_signing import DEFAULT_TTL, build_signed_media_url, verify_media_signature
from .playback import PlaybackCopy, SourceSignature
from .redaction import safe_exception, redact_text
from .store import AmbiguousAliasError, UnverifiableAliasError, _legacy_created


class _LeasedFileResponse(FileResponse):
    def __init__(self, copy, headers, media_type='video/mp4'):
        super().__init__(copy.path, media_type=media_type, stat_result=copy.stat_result, headers=headers)
        self._handle = copy.handle

    async def __call__(self, scope, receive, send):
        # A pathsend extension would bypass the already verified descriptor.
        if 'http.response.pathsend' in scope.get('extensions', {}):
            extensions = {key: value for key, value in scope['extensions'].items() if key != 'http.response.pathsend'}
            scope = {**scope, 'extensions': extensions}
        await super().__call__(scope, receive, send)

    @asynccontextmanager
    async def _open_file(self):
        # The request's cache lease, not the response, owns this handle.
        yield wrap_file(self._handle)


def lookup_media_row(db, work_id):
    """Read only media columns using the main works/alias indexes and existing alias guards."""
    row = db.execute('SELECT id,files FROM works WHERE id=?', (work_id,)).fetchone()
    alias = row is None
    if alias:
        row = db.execute('SELECT w.id,w.files FROM work_aliases a JOIN works w ON w.id=a.work_id WHERE a.id=?',
                         (work_id,)).fetchone()
    if row is None:
        return None
    resolved_id, raw_files = row
    legacy = resolved_id.startswith('legacy-')
    if alias and db.execute('SELECT 1 FROM work_aliases WHERE work_id=? AND id!=? LIMIT 1',
                            (resolved_id, work_id)).fetchone():
        raise AmbiguousAliasError('此旧作品已关联多个作品编号，无法可靠区分，已停止，请核对后重试')
    files = json.loads(raw_files)
    if alias and legacy and not _legacy_created(files[0] if files else None):
        raise UnverifiableAliasError('此旧作品存在无法识别时间的文件，无法可靠核对，请核对后重试')
    return {'source': 'legacy' if legacy else 'download', 'files': files}


class MediaLookup:
    """Bounded work-to-files memoization, valid only for this read-only connection's data_version."""

    def __init__(self, database, lookup, *, ttl=2.0, capacity=256):
        self.path = Path(database).absolute()
        self.lookup = lookup
        self.ttl, self.capacity = ttl, capacity
        self._lock = threading.Lock()
        self._db = None
        self._identity = self._version = None
        self._entries = OrderedDict()

    def _connect(self):
        db = sqlite3.connect(self.path.as_uri() + '?mode=ro', uri=True, check_same_thread=False)
        db.row_factory = sqlite3.Row
        return db

    def _read(self, db, work_id):
        # Keep multi-statement alias resolution in one SQLite snapshot.
        db.execute('BEGIN')
        try:
            item = self.lookup(db, work_id)
            return {'source': item['source'], 'files': tuple(item['files'])} if item is not None else None
        finally:
            db.rollback()

    def _file_identity(self):
        info = self.path.stat()
        return info.st_dev, info.st_ino

    @staticmethod
    def _data_version(db):
        row = db.execute('PRAGMA data_version').fetchone()
        if row is None or not isinstance(row[0], int):
            raise sqlite3.DatabaseError('Cannot confirm media snapshot version')
        return row[0]

    def _discard(self):
        if self._db is not None:
            self._db.close()
            self._db = None
        self._identity = self._version = None
        self._entries.clear()

    def close(self):
        with self._lock:
            self._discard()

    def __call__(self, work_id):
        with self._lock:
            try:
                identity = self._file_identity()
                if self._db is None or identity != self._identity:
                    self._discard()
                    self._db = self._connect()
                    self._identity = identity
                version = self._data_version(self._db)
                if identity != self._file_identity():
                    raise sqlite3.DatabaseError('Main library file changed')
            except (OSError, sqlite3.Error):
                self._discard()
            else:
                if version != self._version:
                    self._entries.clear()
                    self._version = version
                entry = self._entries.pop(work_id, None)
                if entry is not None and time.monotonic() < entry[0]:
                    self._entries[work_id] = entry
                    return entry[1]
                try:
                    item = self._read(self._db, work_id)
                    if version == self._data_version(self._db) and identity == self._file_identity():
                        if self.capacity > 0:
                            self._entries[work_id] = time.monotonic() + self.ttl, item
                            if len(self._entries) > self.capacity:
                                self._entries.popitem(last=False)
                        return item
                except (OSError, sqlite3.Error):
                    pass
                self._discard()
            # Never use an expired or unverified mapping, even if version tracking fails.
            with closing(self._connect()) as fresh:
                return self._read(fresh, work_id)



_MEDIA_TYPES = {
    '.mp4': 'video/mp4', '.m4v': 'video/mp4', '.mov': 'video/quicktime', '.webm': 'video/webm',
    '.mkv': 'video/x-matroska', '.avi': 'video/x-msvideo', '.ts': 'video/mp2t', '.flv': 'video/x-flv',
    '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg', '.png': 'image/png', '.webp': 'image/webp',
    '.gif': 'image/gif', '.avif': 'image/avif', '.heic': 'image/heic', '.bmp': 'image/bmp',
    '.mp3': 'audio/mpeg', '.m4a': 'audio/mp4', '.wav': 'audio/wav', '.ogg': 'audio/ogg',
}
_FILE_HEADERS = {'Cache-Control': 'private, no-store', 'X-Content-Type-Options': 'nosniff', 'Referrer-Policy': 'no-referrer'}


def signed_media(seed, epoch, kind, work_id, index=0, *, now=None):
    now = int(time.time()) if now is None else now
    return {'url': build_signed_media_url(seed, epoch, kind, work_id, index, now=now),
            'expires_at': now + DEFAULT_TTL}


def signed_work_files(seed, epoch, work_id, files):
    result, now = [], int(time.time())
    for index, file in enumerate(files):
        try:
            item = signed_media(seed, epoch, 'work-original', work_id, index, now=now)
        except ValueError:
            # Invalid historical identifiers cannot be granted a signed capability.
            continue
        result.append({'name': Path(file).name, 'playback_url': f'/api/media/{work_id}/{index}/playback', **item})
    return result


class MediaSignInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    kind: Literal['work-original', 'work-compatible', 'comment-asset']
    work_id: str
    index: StrictInt | StrictStr


def register_media_routes(app, *, playback, lookup_media, auth, store, media_root, legacy_root=None,
                          on_foreground_enter=None, on_foreground_exit=None, serve_comment_assets=True):
    media_root = Path(media_root).absolute()
    legacy_root = Path(legacy_root).absolute() if legacy_root else None
    authorize = auth.require_admin

    def source_path(work_id, index):
        item = lookup_media(work_id)
        if not item or index < 0 or index >= len(item['files']):
            raise HTTPException(404, '媒体不存在')
        root = legacy_root if item['source'] == 'legacy' else media_root
        if root is None:
            raise HTTPException(404, '旧库目录未挂载')
        relative = Path(item['files'][index])
        if relative.anchor or '..' in relative.parts or ':' in str(relative):
            raise HTTPException(404, '媒体文件不存在或目录不可用')
        return root / relative

    def asset_path(asset_id, work_id=None):
        asset = store.comment_asset(asset_id) if re.fullmatch(r'[a-f0-9]{32,64}', asset_id) else None
        if (not asset or asset['status'] != 'saved'
                or (work_id is not None and store.comment_work_id(work_id) != asset['work_id'])):
            raise HTTPException(404, '本地评论附件不存在')
        raw = asset['relative_path']
        if not isinstance(raw, str) or '\\' in raw or ':' in raw:
            raise HTTPException(404, '本地评论附件不存在')
        parts = raw.split('/')
        if len(parts) < 2 or parts[0] != 'comment-assets' or any(p in ('', '.', '..') for p in parts):
            raise HTTPException(404, '本地评论附件不存在')
        return store.root.joinpath(*parts)

    def open_media(stack, path, *, image_only=False):
        media_type = _MEDIA_TYPES.get(path.suffix.lower(), '')
        if not media_type or (image_only and not media_type.startswith('image/')):
            raise HTTPException(404, '媒体文件类型不支持')
        try:
            handle, info = stack.enter_context(open_regular_file(path))
        except (OSError, ValueError):
            raise HTTPException(404, '媒体文件不存在或目录不可用') from None
        return PlaybackCopy(path, info, handle=handle), media_type

    async def call(callback):
        if callback is not None:
            result = callback()
            if isawaitable(result):
                await result

    async def resources():
        async with AsyncExitStack() as stack:
            yield stack

    async def foreground(stack):
        await call(on_foreground_enter)
        stack.push_async_callback(call, on_foreground_exit)

    def validate_transfer(request, kind, work_id, index=0):
        query = request.query_params
        if 'token' in query:
            auth.fail(request, 'media', '不接受 URL 查询密钥')
        if 'exp' in query or 'sig' in query:
            epoch = auth.store.current_admin_epoch()
            if epoch is None or not verify_media_signature(auth.seed, epoch, kind, work_id, index,
                    query.get('exp'), query.get('sig'), query_items=query.multi_items()):
                auth.fail(request, 'media', '媒体签名无效或已过期')
        else:
            authorize(request)

    def authorize_work_transfer(request: Request):
        query = request.query_params
        compatible = query.get('compatible', '').lower() in {'1', 'true', 'on', 'yes'}
        kind = 'work-compatible' if compatible else 'work-original'
        validate_transfer(request, kind, request.path_params['work_id'], request.path_params['index'])
        return compatible

    def authorize_playback(request: Request):
        if set(request.query_params) & {'token', 'exp', 'sig'}:
            auth.fail(request, 'media', '不接受 URL 查询密钥或媒体签名')
        return authorize(request)

    @app.get('/api/media/{work_id}/{index}/playback')
    async def prepare_playback(work_id: str, index: int, force: bool = False,
                               retry: bool = False, warm: bool = False, principal=Depends(authorize_playback),
                               stack=Depends(resources, scope='request')):
        if not warm:
            await foreground(stack)
        try:
            path = await run_blocking(source_path, work_id, index)
            copy, content_type = await run_blocking(open_media, stack, path)
            if not content_type.startswith('video/'):
                raise HTTPException(404, '不是可转换的视频')
            source = SourceSignature.capture(path, copy.stat_result)
            result = await playback.prepare(source, force=force, retry=retry, warm=warm)
        except RuntimeError as exc:
            result = {'status': 'failed', 'message': safe_exception(exc, registry=store.secret_registry)}
        if result['status'] == 'ready':
            kind = 'work-compatible' if result['mode'] == 'compatible' else 'work-original'
            result.update(signed_media(auth.seed, principal.admin_epoch, kind, work_id, index))
        if 'message' in result:
            result['message'] = redact_text(result['message'], registry=store.secret_registry)
        return JSONResponse(result, headers={'Cache-Control': 'no-store'})

    @app.get('/api/media/{work_id}/{index}')
    @app.head('/api/media/{work_id}/{index}')
    async def media(work_id: str, index: int, request: Request, compatible=Depends(authorize_work_transfer),
                    stack=Depends(resources, scope='request')):
        await foreground(stack)
        path = await run_blocking(source_path, work_id, index)
        original, content_type = await run_blocking(open_media, stack, path)
        if not compatible:
            return _LeasedFileResponse(original, _FILE_HEADERS, content_type)
        source = SourceSignature.capture(path, original.stat_result)
        copy = await stack.enter_async_context(playback.lease(source))
        if copy is None:
            raise HTTPException(409, '播放副本尚未准备好，请重新打开作品')
        if copy.attempt is not None:
            if request.method == 'HEAD':
                return Response(media_type='video/mp4', headers=_FILE_HEADERS)
            return StreamingResponse(playback.stream(source, copy=copy), media_type='video/mp4', headers=_FILE_HEADERS)
        return _LeasedFileResponse(copy, _FILE_HEADERS)

    if serve_comment_assets:
        @app.get('/api/comment-assets/{asset_id}')
        @app.head('/api/comment-assets/{asset_id}')
        async def comment_image(asset_id: str, request: Request, stack=Depends(resources, scope='request')):
            await run_blocking(validate_transfer, request, 'comment-asset', asset_id)
            path = await run_blocking(asset_path, asset_id)
            copy, content_type = await run_blocking(lambda: open_media(stack, path, image_only=True))
            return _LeasedFileResponse(copy, _FILE_HEADERS | {'Content-Security-Policy': "default-src 'none'; sandbox"},
                                       content_type)

    @app.post('/api/media/sign')
    async def renew_media(body: MediaSignInput, principal=Depends(authorize), stack=Depends(resources, scope='request')):
        kind, work_id, index = body.kind, body.work_id, body.index
        if kind == 'comment-asset':
            if not isinstance(index, str):
                raise HTTPException(422, '附件编号无效')
            path = await run_blocking(asset_path, index, work_id)
            await run_blocking(lambda: open_media(stack, path, image_only=True))
            work_id, index = index, 0
        else:
            if type(index) is not int or not 0 <= index <= 2**31 - 1:
                raise HTTPException(422, '媒体序号无效')
            path = await run_blocking(source_path, work_id, index)
            copy, content_type = await run_blocking(open_media, stack, path)
            if kind == 'work-compatible':
                source = SourceSignature.capture(path, copy.stat_result)
                lease = await stack.enter_async_context(playback.lease(source))
                if not content_type.startswith('video/') or lease is None:
                    raise HTTPException(404, '兼容副本不存在')
        return signed_media(auth.seed, principal.admin_epoch, kind, work_id, index)
