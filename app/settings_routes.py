"""Settings, Cookie sync and read-only legacy index controls."""
import asyncio
import secrets
from typing import Literal

from fastapi import Depends, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from .blocking import finish_work, run_blocking
from .core import download_directory


class SettingsInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    cookie: str | None = Field(default=None, max_length=30000)
    quality_policy: str | None = None
    request_delay_seconds: float | None = Field(default=None, ge=1.5, le=33.3)
    download_concurrency: int | None = Field(default=None, strict=True, ge=1, le=4)
    interval_minutes: int | None = Field(default=None, ge=5, le=525600)
    download_dir: str | None = Field(default=None, max_length=1000)
    playback_hardware_acceleration: bool | None = Field(default=None, strict=True)


class CookieSyncInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    cookie: str | None = Field(default=None, min_length=1, max_length=30000)
    error: Literal["permission_denied", "not_logged_in", "read_failed"] | None = None


def register_settings_routes(app, *, store, core, service, cookie_account, cookie_sync,
                             disk_guard, media_dir, legacy, authorize, sender_or_admin):
    async def settings_response(probe=False):
        def read():
            values = store.settings('cookie', 'cookie_account_cache', 'quality_policy', 'request_delay_seconds',
                                    'download_concurrency', 'interval_minutes', 'download_dir', 'playback_hardware_acceleration')
            values['download_dir'] = str(download_directory(values.get('download_dir', ''), media_dir))
            return values

        values = await run_blocking(read)
        cookie = values.get('cookie') or ''
        return {"cookie_configured": bool(cookie), "cookie_effective": bool(cookie and core.ready),
                **cookie_account.current(cookie, values.get('cookie_account_cache'), schedule=probe),
                "quality_policy": values.get("quality_policy", "upstream"),
                "request_delay_seconds": values.get("request_delay_seconds", 6),
                "download_concurrency": values.get("download_concurrency", 4),
                "interval_minutes": values.get("interval_minutes", 60),
                "playback_hardware_acceleration": values.get("playback_hardware_acceleration", True),
                "download_dir": values['download_dir'], "media_root": str(media_dir),
                "disk": await run_blocking(disk_guard.snapshot)}

    @app.get("/api/settings")
    async def settings(current=Depends(authorize)):
        return JSONResponse(await settings_response(probe=True), headers={'Cache-Control': 'no-store'})

    @app.post("/api/cookie-sync")
    async def create_cookie_sync(owner=Depends(authorize)):
        try:
            result = await cookie_sync.create(owner)
        except ValueError:
            raise HTTPException(409, "已有同步请求正在处理，请稍后重试") from None
        return JSONResponse(result, headers={"Cache-Control": "no-store"})

    @app.get("/api/cookie-sync/{request_id}")
    async def get_cookie_sync(request_id: str, owner=Depends(sender_or_admin)):
        try:
            result = await cookie_sync.view(request_id, owner)
        except ValueError:
            raise HTTPException(404, "Cookie 同步请求不存在或已过期，请重新操作") from None
        return JSONResponse(result, headers={"Cache-Control": "no-store"})

    @app.post("/api/cookie-sync/{request_id}", status_code=202)
    async def submit_cookie_sync(request_id: str, body: CookieSyncInput, owner=Depends(sender_or_admin)):
        if (body.cookie is None) == (body.error is None):
            raise HTTPException(422, "请提交读取结果或固定错误状态")
        try:
            current = await cookie_sync.view(request_id, owner)
        except ValueError:
            raise HTTPException(404, "Cookie 同步请求不存在或已过期，请重新操作") from None
        if current["status"] != "waiting":
            raise HTTPException(409, "Cookie 同步请求已处理，请重新操作")
        try:
            result = await cookie_sync.submit(request_id, owner, cookie=body.cookie, error=body.error)
        except ValueError:
            raise HTTPException(409, "Cookie 同步请求已处理，请重新操作") from None
        return JSONResponse(result, status_code=202, headers={"Cache-Control": "no-store"})

    @app.put("/api/settings")
    async def save_settings(body: SettingsInput, current=Depends(authorize)):
        if body.quality_policy is not None and body.quality_policy not in {"confirm", "upstream"}:
            raise ValueError("请选择每次确认或明确接受原项目优选质量")
        async with (service.configuration() if body.cookie is not None or body.download_dir is not None else service.configuration_lock):
            def prepare():
                previous = store.settings('cookie', 'download_dir')
                if not store.principal_active(current):
                    raise HTTPException(401, '管理员密钥已更改，请重新登录')
                directory = None
                if body.download_dir is not None:
                    path = download_directory(body.download_dir, media_dir)
                    probe = path / (".write-check-" + secrets.token_hex(8))
                    try:
                        path.mkdir(parents=True, exist_ok=True)
                        probe.write_bytes(b"")
                        probe.unlink()
                    except OSError:
                        raise ValueError("下载目录不可写，请检查 NAS 挂载和目录权限") from None
                    directory = path.relative_to(media_dir).as_posix()
                return previous, directory

            previous, directory = await run_blocking(prepare)
            if directory is not None:
                body.download_dir = directory
            values = body.model_dump(exclude_none=True)
            if body.cookie is not None:
                values['cookie_account_cache'] = None
            restart = body.cookie is not None or body.download_dir is not None
            old_cookie, old_directory = previous.get('cookie', ''), previous.get('download_dir', '')
            try:
                if body.cookie is not None:
                    await run_blocking(store.remember_secrets, values)
                if restart:
                    await core.start(values.get('cookie', old_cookie), values.get('download_dir', old_directory))
                    if not core.ready:
                        raise RuntimeError('核心未就绪')
                if body.cookie is not None:
                    cookie_account.invalidate()
                if not await run_blocking(store.set_settings, values, expected_admin_epoch=current.admin_epoch):
                    raise HTTPException(401, '管理员密钥已更改，请重新登录')
            except (Exception, asyncio.CancelledError) as exc:
                restored = True
                if restart:
                    async def restore_core():
                        try:
                            retained = await run_blocking(store.settings, 'cookie', 'download_dir')
                            await core.start(retained.get('cookie', ''), retained.get('download_dir', ''))
                            if core.ready:
                                return True
                        except Exception:
                            pass
                        core.ready = False
                        core.error = '原配置已保留，但下载核心恢复失败，请检查设置后重试'
                        return False

                    restored = await finish_work(restore_core())
                if isinstance(exc, (HTTPException, asyncio.CancelledError)):
                    raise
                message = '新设置未生效，原配置已保留，请检查后重试' if restored else core.error
                raise HTTPException(503, message) from None
        return JSONResponse(await settings_response(), headers={'Cache-Control': 'no-store'})

    @app.get("/api/legacy", dependencies=[Depends(authorize)])
    def legacy_status():
        return legacy.status()

    @app.post("/api/legacy/scan", dependencies=[Depends(authorize)])
    async def scan_legacy():
        return legacy.start()

    @app.delete("/api/legacy/scan", dependencies=[Depends(authorize)])
    async def cancel_legacy_scan():
        return legacy.cancel()
