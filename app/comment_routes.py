"""Comment collection, archive and account HTTP routes."""

import json
import re
import sqlite3
import time
from contextlib import ExitStack
from pathlib import Path
from typing import Literal

from fastapi import Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, StrictBool

from .blocking import run_blocking
from .comment_accounts import AccountError
from .comment_assets import open_asset
from .comment_browser import BrowserError
from .comment_entry import register_comment_entry
from .comment_export import CommentExporter, ExportBusy, ExportFileResponse, ExportLimit
from .disk_guard import DiskLowError
from .media_signing import DEFAULT_TTL, build_signed_media_url, verify_media_signature
from .redaction import redact_text, safe_exception


_ASSET_TYPES = {'.jpg': 'image/jpeg', '.jpeg': 'image/jpeg', '.png': 'image/png', '.gif': 'image/gif',
                '.webp': 'image/webp', '.avif': 'image/avif', '.heic': 'image/heic', '.bmp': 'image/bmp'}
_ASSET_HEADERS = {'Cache-Control': 'private, no-store', 'X-Content-Type-Options': 'nosniff',
                  'Referrer-Policy': 'no-referrer', 'Content-Security-Policy': "default-src 'none'; sandbox"}


class CommentInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    action: Literal['save', 'update', 'continue'] = 'save'
    account_role: Literal['primary', 'secondary']
    allow_primary: StrictBool = False


def register_comment_routes(app, *, store, auth, comments, browser_comments, comment_batches,
                            data_dir=None, disk_guard=None, leases=None, export_limits=None):
    """Mount comment routes once; call the returned exporter's cleanup in app startup."""
    authorize = auth.require_admin
    sender_or_admin = auth.require_sender_or_admin
    registry = store.secret_registry
    exporter = CommentExporter(store, data_dir=data_dir, disk_guard=disk_guard, leases=leases, limits=export_limits)
    reader = exporter.comments
    register_comment_entry(app, store, authorize, comment_batches, sender_or_admin)

    @app.exception_handler(BrowserError)
    @app.exception_handler(AccountError)
    async def comment_error(request, exc):
        return JSONResponse({'detail': safe_exception(exc, registry=registry)}, status_code=exc.status_code,
                            headers={'Cache-Control': 'no-store'})

    async def request_files():
        with ExitStack() as stack:
            yield stack

    @app.get('/api/comment-assets/{asset_id}')
    @app.head('/api/comment-assets/{asset_id}')
    async def comment_image(asset_id: str, request: Request, files=Depends(request_files, scope='request')):
        def open_image():
            query = request.query_params
            if 'token' in query:
                auth.fail(request, 'media', '不接受 URL 查询密钥')
            if 'exp' in query or 'sig' in query:
                epoch = auth.store.current_admin_epoch()
                if epoch is None or not verify_media_signature(auth.seed, epoch, 'comment-asset', asset_id, 0,
                        query.get('exp'), query.get('sig'), query_items=query.multi_items()):
                    auth.fail(request, 'media', '媒体签名无效或已过期')
            else:
                authorize(request)
            asset = store.comment_asset(asset_id) if re.fullmatch(r'[a-f0-9]{32,64}', asset_id) else None
            if not asset or asset['status'] != 'saved':
                raise HTTPException(404, '本地评论附件不存在')
            raw = asset['relative_path']
            parts = raw.split('/') if isinstance(raw, str) else []
            if (len(parts) < 2 or parts[0] != 'comment-assets' or '\\' in raw or ':' in raw
                    or any(part in ('', '.', '..') for part in parts)):
                raise HTTPException(404, '本地评论附件不存在')
            media_type = _ASSET_TYPES.get(Path(parts[-1]).suffix.lower())
            if media_type is None:
                raise HTTPException(404, '媒体文件类型不支持')
            try:
                _, handle = files.enter_context(open_asset(exporter.root, asset))
            except RuntimeError:
                raise HTTPException(404, '媒体文件不存在或目录不可用') from None
            return ExportFileResponse(handle, media_type=media_type, headers=_ASSET_HEADERS)

        return await run_blocking(open_image)

    @app.get('/api/comment-accounts', dependencies=[Depends(sender_or_admin)])
    def comment_accounts():
        return store.comment_accounts.status()

    @app.post('/api/comment-accounts/secondary-cookie', dependencies=[Depends(authorize)])
    def comment_account_secondary_cookie(body: dict):
        if set(body) != {'cookie'}:
            raise HTTPException(422, '请提交小号 Cookie')
        browser_comments.expire()
        return store.comment_accounts.bind_cookie(body['cookie'])

    @app.post('/api/comment-accounts/bind')
    def comment_account_bind_start(body: dict, principal=Depends(authorize)):
        if set(body) != {'role'}:
            raise HTTPException(422, '账号角色无效')
        return store.comment_accounts.bind_start(body['role'], principal=principal)

    @app.get('/api/comment-accounts/bind/{nonce}')
    def comment_account_bind_view(nonce: str, principal=Depends(sender_or_admin)):
        return store.comment_accounts.bind_view(nonce, principal=principal)

    @app.post('/api/comment-accounts/bind/{nonce}')
    def comment_account_bind(nonce: str, body: dict, principal=Depends(sender_or_admin)):
        if set(body) != {'fingerprint'}:
            raise HTTPException(422, '账号身份无效')
        browser_comments.expire()
        return store.comment_accounts.bind(nonce, body['fingerprint'], principal=principal)

    @app.post('/api/comment-accounts/pause', dependencies=[Depends(authorize)])
    def comment_account_pause(body: dict):
        if body:
            raise HTTPException(422, '输入无效')
        return store.comment_accounts.pause()

    @app.post('/api/comment-accounts/resume', dependencies=[Depends(authorize)])
    def comment_account_resume(body: dict):
        if set(body) != {'acknowledge'}:
            raise HTTPException(422, '请确认已处理验证')
        return store.comment_accounts.resume(body['acknowledge'])

    @app.post('/api/comment-accounts/blocked')
    def comment_account_blocked(body: dict, request: Request, principal=Depends(sender_or_admin)):
        if set(body) != {'fingerprint'}:
            raise HTTPException(422, '账号身份无效')
        handoff = request.headers.get('X-Cloudrift-Comment-Handoff', '')
        client, _ = browser_identity(request)
        with browser_comments.lock:
            session = browser_comments.sessions.get(handoff)
            approved = bool(not principal.is_admin and session and session.get('primary_handoff') and
                            session.get('sender_token_id') == principal.token_id and
                            session.get('epoch') == principal.admin_epoch and session['expires_at'] > time.time())
            return store.comment_accounts.blocked(body['fingerprint'], principal=principal,
                                                  handoff=handoff, client=client, primary_approved=approved)

    def comment_target(work_id, *, expire=True):
        if not re.fullmatch(r'[A-Za-z0-9_-]{1,160}', work_id):
            raise HTTPException(404, '作品不存在')
        if expire:
            browser_comments.expire()
        real_id, exists, state = reader.target_state(work_id)
        if not exists and state['operation'] == 'unsaved':
            raise HTTPException(404, '作品不存在')
        return real_id, bool(real_id and exists), state

    @app.get('/api/works/{work_id}/comments/status', dependencies=[Depends(authorize)])
    def comment_status(work_id: str):
        real_id, can_save, state = comment_target(work_id, expire=False)
        return JSONResponse({'work_id': real_id, 'can_save': can_save, 'status': state},
                            headers={'Cache-Control': 'no-store'})

    @app.get('/api/works/{work_id}/comments')
    def list_comments(work_id: str, root_id: str = Query(default='', pattern=r'^(?:[0-9]{1,32})?$'),
                 offset: int = Query(default=0, ge=0), limit: int = Query(default=50, ge=1, le=50), principal=Depends(authorize)):
        real_id, can_save, state = comment_target(work_id)
        page = reader.page(real_id, root_id, offset, limit) if real_id else {'items': [], 'next_offset': None}
        for item in page['items']:
            for asset in item['attachments']:
                if asset['status'] == 'saved':
                    now = int(time.time())
                    asset.update(url=build_signed_media_url(auth.seed, principal.admin_epoch, 'comment-asset',
                                                            asset['id'], now=now), expires_at=now + DEFAULT_TTL)
                asset['error'] = redact_text(asset.get('error') or '', registry=registry)
        return JSONResponse({'work_id': real_id, 'can_save': can_save, 'status': state, **page},
                            headers={'Cache-Control': 'no-store'})

    @app.post('/api/works/{work_id}/comments', dependencies=[Depends(authorize)], status_code=202)
    def save_comments(work_id: str, body: CommentInput):
        real_id, can_save, _ = comment_target(work_id)
        if not can_save:
            raise HTTPException(409, '暂时无法识别原作品，不能保存评论')
        try:
            state = comments.queue(real_id, body.action, body.account_role, body.allow_primary)
        except RuntimeError as exc:
            raise HTTPException(409, safe_exception(exc, registry=registry)) from None
        return JSONResponse(state, status_code=202,
                            headers={'Cache-Control': 'no-store'})

    @app.post('/api/works/{work_id}/comments/browser')
    def start_browser_comments(work_id: str, body: CommentInput, principal=Depends(sender_or_admin)):
        if not principal.is_admin and (body.account_role != "secondary" or body.allow_primary):
            raise HTTPException(403, "Sender 只能发起小号评论")
        real_id, can_save, _ = comment_target(work_id)
        if not can_save:
            raise HTTPException(409, '暂时无法识别原作品，不能保存评论')
        return JSONResponse(browser_comments.start(real_id, body.action, body.account_role, body.allow_primary, principal=principal), headers={'Cache-Control': 'no-store'})

    def browser_identity(request):
        return request.headers.get('X-Cloudrift-Comment-Client', ''), request.headers.get('X-Cloudrift-Comment-Identity', '')

    @app.post('/api/works/{work_id}/comments/browser/{token}/claim')
    def claim_browser_comments(work_id: str, token: str, body: dict, principal=Depends(sender_or_admin)):
        if set(body) != {'fingerprint', 'client_id'} or not all(isinstance(v, str) for v in body.values()):
            raise HTTPException(422, '浏览器身份无效')
        return browser_comments.claim(work_id, token, body['fingerprint'], body['client_id'], principal=principal)

    @app.get('/api/works/{work_id}/comments/browser/{token}')
    def browser_comment_session(work_id: str, token: str, request: Request, principal=Depends(sender_or_admin)):
        return JSONResponse(browser_comments.get(work_id, token, *browser_identity(request), principal=principal), headers={'Cache-Control': 'no-store'})

    @app.post('/api/works/{work_id}/comments/browser/{token}/permit')
    def browser_comment_permit(work_id: str, token: str, body: dict, request: Request, principal=Depends(sender_or_admin)):
        if set(body) != {'root_id', 'cursor'}:
            raise HTTPException(422, '评论分页无效')
        return browser_comments.permit(work_id, token, *browser_identity(request), body['root_id'], body['cursor'], principal=principal)

    @app.post('/api/works/{work_id}/comments/browser/{token}/page')
    async def browser_comment_page(work_id: str, token: str, request: Request, principal=Depends(sender_or_admin)):
        parts, size = [], 0
        async for part in request.stream():
            size += len(part)
            if size > 2 * 1024 * 1024:
                raise HTTPException(413, '评论页面过大')
            parts.append(part)
        try:
            body = json.loads(b''.join(parts))
        except (ValueError, UnicodeError):
            raise HTTPException(422, '评论页面格式无效') from None
        if not isinstance(body, dict) or set(body) != {'root_id', 'cursor', 'payload', 'permit'}:
            raise HTTPException(422, '评论页面格式无效')
        return JSONResponse(await run_blocking(browser_comments.page, work_id, token, *browser_identity(request), body['root_id'], body['cursor'], body['payload'], body['permit'], principal=principal),
                            headers={'Cache-Control': 'no-store'})

    @app.post('/api/works/{work_id}/comments/browser/{token}/finish')
    def finish_browser_comments(work_id: str, token: str, body: dict, request: Request, principal=Depends(sender_or_admin)):
        if set(body) != {'status'} or not isinstance(body['status'], str):
            raise HTTPException(422, '结束状态无效')
        return JSONResponse(browser_comments.finish(work_id, token, *browser_identity(request), body['status'], principal=principal), headers={'Cache-Control': 'no-store'})

    @app.post('/api/works/{work_id}/comments/cancel', dependencies=[Depends(authorize)])
    def cancel_comments(work_id: str):
        real_id, _, state = comment_target(work_id)
        return JSONResponse(browser_comments.cancel(real_id) if real_id else state,
                            headers={'Cache-Control': 'no-store'})

    @app.get('/api/works/{work_id}/comments/export', dependencies=[Depends(authorize)])
    async def export_comments(work_id: str, format: Literal['json', 'csv', 'zip'] = 'json',
                              files=Depends(request_files, scope='request')):
        def prepare():
            real_id, _, _ = comment_target(work_id)
            if not real_id:
                raise HTTPException(409, '此作品尚无可导出的评论存档')
            try:
                handle = files.enter_context(exporter.prepare(real_id, format))
                return ExportFileResponse(handle, media_type=handle.media_type, filename=handle.filename,
                                          headers={'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff'})
            except ExportBusy as exc:
                raise HTTPException(429, str(exc), headers={'Cache-Control': 'no-store'}) from None
            except ExportLimit as exc:
                raise HTTPException(503, str(exc), headers={'Cache-Control': 'no-store'}) from None
            except (DiskLowError, OSError, RuntimeError, ValueError, sqlite3.Error):
                raise HTTPException(503, '评论导出暂时失败，请检查可用空间后重试',
                                    headers={'Cache-Control': 'no-store'}) from None

        return await run_blocking(prepare)

    return exporter
