"""Application authentication and credential management."""
from fastapi import Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field

from .auth_limiter import AdminAuthGuard, AuthRateLimiter, resolve_client_key
from .security import AuthValidationError, Principal, parse_scoped_token
from .security_store import AuthConflictError, AuthNotFoundError


class AuthRateLimited(Exception):
    def __init__(self, seconds):
        self.seconds = seconds


class AdminKeyInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    key: str = Field(min_length=6, max_length=20)


class ScopedTokenInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    name: str = Field(min_length=1, max_length=64)
    scope: str


class Authentication:
    def __init__(self, store, trusted_proxy_cidrs):
        self.store = store
        self.seed = store.auth_seed
        self.trusted_proxy_cidrs = trusted_proxy_cidrs
        self.limiter = AuthRateLimiter()
        self.guard = AdminAuthGuard(store, self.seed, limiter=self.limiter)

    def client_key(self, request):
        return resolve_client_key(request.client.host if request.client else None,
                                  ','.join(request.headers.getlist('x-forwarded-for')),
                                  self.trusted_proxy_cidrs)

    def check(self, client, category):
        result = self.limiter.check(client, category)
        if not result.allowed:
            raise AuthRateLimited(result.retry_after)

    def fail(self, request, category='admin', detail='认证凭据无效或已失效'):
        client = self.client_key(request)
        self.check(client, category)
        self.limiter.record_failure(client, category)
        raise HTTPException(401, detail)

    def authenticate(self, request: Request) -> Principal:
        values = request.headers.getlist('authorization')
        scheme, _, raw = values[0].partition(' ') if len(values) == 1 else ('', '', '')
        if scheme.lower() != 'bearer' or not raw or len(raw) > 4096:
            self.fail(request)
        category = 'admin'
        if parse_scoped_token(raw) is not None:
            category = 'sender'
            epoch = self.store.current_admin_epoch()
            item = self.store.authenticate_scoped_token(raw) if epoch is not None else None
            if item is not None:
                if self.store.current_admin_epoch() != epoch:
                    self.fail(request, category)
                return Principal('sender', epoch, item['id'], frozenset({item['scope']}))
            # Legacy administrators could choose any key, including this format.
            # The bounded admin verifier is the only fallback for a nonmatching scoped token.
        client = self.client_key(request)
        result = self.guard.verify(raw, client_key=client, category=category)
        if result.retry_after:
            raise AuthRateLimited(result.retry_after)
        if result.admin_epoch is None:
            if self.store.is_setup_required():
                self.fail(request, category)
            raise HTTPException(401, '认证凭据无效或已失效')
        return Principal('admin', result.admin_epoch)

    def require_admin(self, request: Request) -> Principal:
        principal = self.authenticate(request)
        if not principal.is_admin:
            raise HTTPException(403, '需要管理员权限')
        return principal

    def require_sender_or_admin(self, request: Request) -> Principal:
        principal = self.authenticate(request)
        if not principal.has_scope('sender'):
            raise HTTPException(403, '需要 Sender 权限')
        return principal


def register_auth_routes(app, auth, version, remember_key, *, history_thumbnails_available=lambda: False):
    store = auth.store
    admin = auth.require_admin

    @app.exception_handler(AuthRateLimited)
    async def rate_limited(request, exc):
        return JSONResponse({'code': 'auth_rate_limited', 'detail': '认证尝试过多，请稍后重试'},
                            status_code=429, headers={'Retry-After': str(exc.seconds)})

    @app.get('/api/auth')
    def auth_status():
        return {'setup_required': store.is_setup_required()}

    @app.post('/api/auth/setup')
    def setup(body: AdminKeyInput, request: Request):
        client = auth.client_key(request)
        auth.check(client, 'setup')
        try:
            epoch = store.complete_setup(body.key)
        except (AuthConflictError, AuthValidationError) as exc:
            auth.limiter.record_failure(client, 'setup')
            raise HTTPException(exc.status_code, str(exc)) from None
        auth.limiter.record_success(client, 'setup')
        auth.guard.prime(body.key, epoch)
        remember_key(body.key)
        return {'ok': True}

    @app.get('/api/auth/session', dependencies=[Depends(admin)])
    def session():
        return {'version': version, 'setup_required': False,
                'capabilities': {'library_v2': True, 'work_detail': True, 'work_availability': True,
                                 'history_thumbnails': history_thumbnails_available() is True}}

    @app.put('/api/auth/key')
    def rotate_key(body: AdminKeyInput, principal=Depends(admin)):
        try:
            epoch = store.rotate_admin_key(principal.admin_epoch, body.key)
        except (AuthConflictError, AuthValidationError) as exc:
            raise HTTPException(exc.status_code, str(exc)) from None
        auth.guard.prime(body.key, epoch)
        remember_key(body.key)
        try:
            (store.data_dir / 'access.key').unlink(missing_ok=True)
        except OSError:
            pass
        return {'ok': True}

    @app.post('/api/auth/scoped-tokens', status_code=201)
    def create_token(body: ScopedTokenInput, principal=Depends(admin)):
        try:
            item, raw = store.create_scoped_token(body.name, body.scope, expected_epoch=principal.admin_epoch)
        except (AuthConflictError, AuthValidationError) as exc:
            raise HTTPException(exc.status_code, '令牌参数无效或管理员密钥状态已变化') from None
        return {'item': item, 'token': raw}

    @app.get('/api/auth/scoped-tokens', dependencies=[Depends(admin)])
    def list_tokens(limit: int = Query(default=50, ge=1, le=100),
                    offset: int = Query(default=0, ge=0, le=2**63-1)):
        items, next_offset = store.list_scoped_tokens(limit, offset)
        return {'items': items, 'next_offset': next_offset}

    @app.delete('/api/auth/scoped-tokens/{token_id}', status_code=204)
    def revoke_token(token_id: str, principal=Depends(admin)):
        try:
            store.revoke_scoped_token(token_id, expected_epoch=principal.admin_epoch)
        except AuthConflictError:
            raise HTTPException(409, '管理员密钥状态已变化') from None
        return Response(status_code=204)

    @app.post('/api/auth/scoped-tokens/{token_id}/rotate', status_code=201)
    def rotate_token(token_id: str, principal=Depends(admin)):
        try:
            item, raw = store.rotate_scoped_token(token_id, expected_epoch=principal.admin_epoch)
        except (AuthConflictError, AuthNotFoundError) as exc:
            raise HTTPException(exc.status_code, str(exc)) from None
        return {'item': item, 'token': raw}
