import asyncio
import hashlib
import inspect
import logging
import os
import re
import secrets
import sqlite3
import tempfile
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Query
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict

from .author_count import AuthorCountCache, SEC_UID_PATTERN
from .author_routes import AuthorInput, AuthorPatch, register_author_routes
from .auth_routes import Authentication, register_auth_routes
from .blocking import run_blocking
from .comment_export import ExportFileResponse
from .comment_routes import CommentInput, register_comment_routes
from .cookie_sync import CookieAccount, CookieSync
from .core import Core
from .diagnostics import build_diagnostics_snapshot
from .disk_guard import DiskGuard
from .history_routes import BrowseEvent, BrowseHistoryInput, browse_timestamp, register_history_routes
from .history_thumbnails import DEFAULT_MAX_BYTES, HistoryThumbnailStore
from .job_service import (
    AliasCandidate, DownloadStopTimeout, JobService, LARGE_DOWNLOAD_LIMIT, LOCAL_AUDIT_BATCH,
    TransferGateway, safe_error, subscription_target,
)
from .legacy import ForegroundPlaybackGate, LegacyIndex, recorded_downloads
from .library_api import register_library_routes
from .library_index import CatalogIndex
from .local_availability import register_availability_routes
from .maintenance import LeaseRegistry, MaintenanceRunner, SafeTempCleaner
from .media_routes import MediaLookup, lookup_media_row, register_media_routes, signed_work_files
from .playback import PlaybackCache
from .redaction import SecretRegistry, install_redacting_formatter, redact_text
from .runtime_supervisor import ProcessWatchdog, RuntimeSupervisor, shutdown_ordered
from .secret_settings import PROTECTED_SETTING_KEYS, SettingsCipher, load_data_key
from .security import AuthValidationError, derive_purpose_key, load_preset_admin_token
from .security_headers import SecurityHeadersMiddleware
from .settings_routes import CookieSyncInput, SettingsInput, register_settings_routes
from .store import Store, author_target_id
from .subscription_routes import register_subscription_routes
from .subscription_cover import register_subscription_preview_route
from .task_routes import LegacyTaskBatchFilter as TaskBatchFilter, LegacyTaskBatchInput as TaskBatchInput
from .task_routes import TaskInput, register_task_routes


VERSION = "1.4.13"
SHUTDOWN_BUDGET_S = 27
DEFAULT_REQUEST_DRAIN_S = 8
BASE = Path(__file__).resolve().parent


class StopNewWorkMiddleware:
    def __init__(self, app, service):
        self.app, self.service = app, service

    async def __call__(self, scope, receive, send):
        if (scope['type'] == 'http' and self.service.stopping
                and scope['method'] not in {'GET', 'HEAD', 'OPTIONS'}):
            response = JSONResponse({'detail': '服务正在停止，请稍后重试'}, status_code=503)
            await response(scope, receive, send)
            return
        await self.app(scope, receive, send)


def storage_dependencies(factory, disk_guard, leases):
    parameters = inspect.signature(factory).parameters
    return {name: value for name, value in (('disk_guard', disk_guard), ('leases', leases)) if name in parameters}


def writable_directory(path):
    try:
        with tempfile.TemporaryFile(dir=path) as file:
            file.write(b'1')
            file.flush()
        return True
    except (OSError, ValueError):
        return False


def redact_diagnostics(value, registry):
    if isinstance(value, dict):
        return {key: redact_diagnostics(item, registry) for key, item in value.items()}
    if isinstance(value, list):
        return [redact_diagnostics(item, registry) for item in value]
    return redact_text(value, registry=registry) if isinstance(value, str) else value


class FavoriteInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    favorite: bool


def make_app(data_dir=None, media_dir=None, token=None, core=None, legacy_dir=None, *, watchdog_enabled=None,
             shutdown_budget_s=SHUTDOWN_BUDGET_S - DEFAULT_REQUEST_DRAIN_S, _environ=None):
    environ = os.environ if _environ is None else _environ
    if _environ is None:
        os.umask(0o077)
    if watchdog_enabled is None:
        configured = environ.get('APP_PROCESS_WATCHDOG')
        watchdog_enabled = (configured.strip().lower() in {'1', 'true', 'yes', 'on'} if configured is not None
                            else data_dir is None and media_dir is None and core is None and token is None)
    data_dir = Path(data_dir or environ.get("APP_DATA", "data"))
    media_dir = Path(media_dir or environ.get("APP_MEDIA", "media")).absolute()
    started_at = time.monotonic()
    env_token = token if token is not None else environ.get("APP_TOKEN")
    env_token_file = environ.get("APP_TOKEN_FILE")
    if env_token and env_token_file:
        raise AuthValidationError('不能同时配置管理员密钥和管理员密钥文件')
    key_config = load_data_key(environ.get("APP_DATA_KEY") or None, environ.get("APP_DATA_KEY_FILE") or None)
    registry = SecretRegistry()
    def remember_key(key):
        registry.update((key,))

    seed = None
    def load_seed():
        nonlocal seed
        seed = load_preset_admin_token(env_token, env_token_file)
        if seed:
            remember_key(seed)
        return seed

    store = Store(data_dir, cipher=SettingsCipher(key_config) if key_config else None,
                  preset_token_loader=load_seed, secret_registry=registry)
    media_dir.mkdir(parents=True, exist_ok=True)
    disk_guard, leases = DiskGuard(store.root, media_dir), LeaseRegistry()
    supervisor = RuntimeSupervisor()
    auth = Authentication(store.security_store, tuple(environ.get('APP_TRUSTED_PROXY_CIDRS', '').replace(',', ' ').split()))
    if seed:
        auth.guard.verify(seed, category='startup')
    if core is None:
        parameters = inspect.signature(Core).parameters
        options = storage_dependencies(Core, disk_guard, leases)
        if 'secret_registry' in parameters:
            options['secret_registry'] = registry
        if 'egress_gateway' in parameters:
            options['egress_gateway'] = TransferGateway()
        if 'runtime_secrets_provider' in parameters:
            options['runtime_secrets_provider'] = lambda: run_blocking(store.settings, *PROTECTED_SETTING_KEYS)
        if 'legacy_secrets_persister' in parameters:
            options['legacy_secrets_persister'] = store.import_legacy_core_secrets
        args = (data_dir, media_dir)
        if next(iter(parameters)) == 'source':
            args = (environ.get('APP_CORE', str(BASE.parent / 'vendor' / 'TikTokDownloader')), *args)
        core = Core(*args, **options)
    if hasattr(core, 'secret_registry'):
        try:
            core.secret_registry = registry
        except AttributeError:
            pass
    foreground_playback = ForegroundPlaybackGate()
    is_foreground_busy = foreground_playback.is_foreground_busy
    legacy = LegacyIndex(store, legacy_dir or environ.get("APP_LEGACY"), is_foreground_busy=is_foreground_busy)
    catalog_index = CatalogIndex(store.path)
    service = JobService(store, core, media_dir, legacy.root, is_foreground_busy=is_foreground_busy,
                         disk_guard=disk_guard, leases=leases)
    # Older releases wrote unregistered copies directly under playback-cache.
    playback = PlaybackCache(data_dir / 'playback-cache' / 'managed-v1',
                             hardware_enabled=lambda: store.setting('playback_hardware_acceleration', True),
                             **storage_dependencies(PlaybackCache, disk_guard, leases))
    cleaner_root = service.media_root
    maintenance = MaintenanceRunner(SafeTempCleaner(store.root, media_dir, leases=leases), store.wal)
    lookup_media = MediaLookup(store.path, lookup_media_row)
    cookie_account = CookieAccount(store, service)
    cookie_sync = CookieSync(store, service, cookie_account)
    thumbnails = HistoryThumbnailStore(store.root, disk_guard=disk_guard, leases=leases,
                                       max_bytes=environ.get('APP_HISTORY_THUMBNAILS_MAX_BYTES', DEFAULT_MAX_BYTES))
    count_cache, name_tasks = AuthorCountCache(store, core), {}

    initialized = False
    async def run_download_queue(handle):
        nonlocal initialized
        service.queue_handle = handle
        try:
            if not initialized:
                handle.heartbeat()
                async with service.lock:
                    await service.initialize()
                initialized = True
            await service.run_queue()
        finally:
            service.queue_handle = None

    legacy_started = False
    sidecar_ready = False
    async def run_library_index(handle):
        nonlocal legacy_started, sidecar_ready
        next_status = 0
        try:
            while True:
                handle.heartbeat()
                if not legacy_started:
                    if legacy.root and (legacy.state.get('status') in {'scanning', 'interrupted'}
                                        or not await run_blocking(store.has_legacy_works)):
                        legacy.start()
                    legacy_started = True
                changed = await run_blocking(catalog_index.sync_once)
                if time.monotonic() >= next_status:
                    index_status = await run_blocking(catalog_index.status)
                    sidecar_ready = bool(index_status['authors_ready'] and (
                        not index_status['fts_enabled'] or index_status['fts_ready']))
                    next_status = time.monotonic() + 2
                handle.heartbeat(progress=changed)
                await asyncio.sleep(min(0.01, catalog_index.poll_interval) if changed else catalog_index.poll_interval)
        finally:
            sidecar_ready = False

    def maintenance_tick():
        nonlocal cleaner_root
        root = service.download_root()
        if root != cleaner_root:
            maintenance.cleaner = SafeTempCleaner(store.root, media_dir, leases=leases, download_root=root)
            cleaner_root = root
        protected = None

        def referenced(path):
            nonlocal protected
            if path.parent.name == '.cloudrift-transfer':
                if protected is None:
                    protected = store.active_transfer_paths(root)
                return service.transfer_referenced(path, download_root=root, protected=protected)
            if path.parent.name == 'managed-v1':
                # Playback has an inode ownership registry. Never bypass it with name-only GC.
                return True
            if path.parent.name == 'comment-assets-staging':
                return path.suffix != '.tmp'
            return path.parent.name != 'comment-exports'

        maintenance.tick(is_referenced_fn=referenced, is_idle_fn=lambda: not service.active_task_id
                         and not service.configuration_pending and not service.pending_queue_cooldown
                         and store.is_idle_for_wal_truncate())

    async def run_disk_refresh(handle):
        while True:
            handle.heartbeat()
            if service.recovery_done and not service.stopping:
                try:
                    await service.refresh_disk()
                except Exception as exc:
                    logging.getLogger(__name__).warning('Disk pause refresh failed (%s)', type(exc).__name__)
            await asyncio.sleep(min(5, store.wal.interval_s, maintenance.cleaner.interval_s))

    async def run_maintenance(handle):
        # The disk pause writer preserves its lock through cancellation, so GC/WAL need their own loop.
        while True:
            handle.heartbeat()
            if service.recovery_done and not service.stopping:
                await run_blocking(maintenance_tick)
                handle.heartbeat(progress=True)
            await asyncio.sleep(min(5, store.wal.interval_s, maintenance.cleaner.interval_s))

    supervisor.register('download_queue', run_download_queue, heartbeat_timeout_s=120)
    supervisor.register('author_scheduler', service.run_schedule)
    supervisor.register('comment_batches', service.run_comment_batches)
    supervisor.register('library_index', run_library_index, critical=False)
    supervisor.register('maintenance', run_maintenance, critical=False)
    supervisor.register('disk_refresh', run_disk_refresh, critical=False)

    def legacy_index_ready():
        return legacy.root is not None and legacy.state.get('status') == 'completed'

    def capabilities():
        return {'legacy_index': legacy_index_ready(),
                'sidecar_index': sidecar_ready, 'vaapi': getattr(playback, 'vaapi_available', None) is True,
                'qsv': getattr(playback, 'qsv_available', None) is True}

    def storage_readiness():
        try:
            db_rw = store.probe_read_write()
        except (sqlite3.Error, OSError):
            db_rw = False
        try:
            download_writable = writable_directory(service.download_root(timeout=.15))
        except (sqlite3.Error, OSError, ValueError):
            download_writable = False
        return {'db_rw': db_rw, 'data_writable': writable_directory(store.root),
                'media_writable': download_writable}

    async def readiness():
        return {**await run_blocking(storage_readiness), 'recovery_done': service.recovery_done and not service.stopping,
                'core_ready': core.ready is True,
                'degraded_components': {name: False for name, available in capabilities().items() if not available}}

    async def supervised_worker():
        try:
            await asyncio.Future()
        finally:
            service.running = False
            service.recovery_done = False
            service.comment_batches.ready = False
            await supervisor.stop()

    @asynccontextmanager
    async def lifespan(app):
        for name in ('uvicorn', 'uvicorn.error', 'uvicorn.access', ''):
            for handler in logging.getLogger(name).handlers:
                install_redacting_formatter(handler, registry)
        await service.database(store.migrate_subscription_schedule)
        await service.database(store.correct_legacy_collection_authors)
        await run_blocking(exporter.cleanup)
        service.stopping = False
        service.running = True
        service.worker = asyncio.create_task(supervised_worker(), name='cloudrift-worker')
        supervisor.start()
        watchdog = ProcessWatchdog(supervisor) if watchdog_enabled else None
        playback_drained = background_drained = False

        async def stop_downloads():
            await supervisor.stop('download_queue')
            await service.database(service._flush_disk_pause)
            await service.recover_downloads()

        async def stop_playback():
            nonlocal playback_drained
            await playback.close()
            playback_drained = True

        async def stop_background():
            nonlocal background_drained
            legacy.cancel()
            pending = ([entry[0] for entry in name_tasks.values()] + list(count_cache.requests.values())
                       + ([service.configuration_cleanup] if service.configuration_cleanup else []))
            for task in pending:
                if not task.done():
                    task.cancel()
            await supervisor.stop('comment_batches', 'author_scheduler', 'library_index', 'maintenance', 'disk_refresh')
            closed = await asyncio.gather(legacy.close(), cookie_sync.close(), cookie_account.close(),
                                          *pending, return_exceptions=True)
            if supervisor.liveness_snapshot()['loops']['download_queue']['state'] != 'stopped':
                raise RuntimeError('Download worker is still stopping')
            await service.database(service.comment_batches.recover, activate=False)
            if any(isinstance(result, BaseException) for result in closed[:3]):
                raise RuntimeError('An auxiliary service failed to close')
            background_drained = True

        async def close_resources():
            if not playback_drained or not background_drained:
                raise RuntimeError('Background resources are still stopping')
            try:
                await core.close()
            finally:
                await run_blocking(lookup_media.close)

        try:
            if watchdog:
                watchdog.start()
            playback.start(probe_hardware=True)
            await asyncio.sleep(0)
            yield
        finally:
            service.stopping = True
            service.comment_batches.ready = False
            if watchdog:
                watchdog.stop()
            scale = shutdown_budget_s / SHUTDOWN_BUDGET_S
            report = await shutdown_ordered((
                ('downloads', stop_downloads, 12 * scale), ('playback', stop_playback, 5 * scale),
                ('background', stop_background, 6 * scale), ('resources', close_resources),
            ), total_budget_s=shutdown_budget_s)
            service.worker.cancel()
            if all(result == 'ok' for result in report.values()):
                await asyncio.gather(service.worker, return_exceptions=True)
            else:
                logging.getLogger(__name__).warning('Incomplete graceful shutdown: %s', report)

    app = FastAPI(title="Cloudrift", version=VERSION, lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.service, app.state.store, app.state.legacy = service, store, legacy
    app.state.catalog_index = catalog_index
    app.state.foreground_playback = foreground_playback
    app.state.playback = playback
    app.state.media_lookup = lookup_media
    app.state.cookie_sync = cookie_sync
    app.state.supervisor, app.state.disk_guard = supervisor, disk_guard
    app.state.maintenance = maintenance
    app.state.history_thumbnails = thumbnails

    app.add_middleware(StopNewWorkMiddleware, service=service)
    app.add_middleware(SecurityHeadersMiddleware)
    authorize = auth.require_admin
    sender_or_admin = auth.require_sender_or_admin
    register_auth_routes(app, auth, VERSION, remember_key,
                         history_thumbnails_available=lambda: thumbnails.is_available())
    register_settings_routes(app, store=store, core=core, service=service, cookie_account=cookie_account,
                             cookie_sync=cookie_sync, disk_guard=disk_guard, media_dir=media_dir,
                             legacy=legacy, authorize=authorize, sender_or_admin=sender_or_admin)

    exporter = register_comment_routes(app, store=store, auth=auth, comments=service.comments,
                                       browser_comments=service.browser_comments, comment_batches=service.comment_batches,
                                       disk_guard=disk_guard, leases=leases)
    register_library_routes(app, store, catalog_index, authorize, auth.seed)
    register_availability_routes(app, store, authorize, media_root=media_dir, legacy_root=legacy.root,
                                 legacy_index_ready=legacy_index_ready)
    register_subscription_routes(app, store, authorize, auth.seed)
    register_subscription_preview_route(app, store, authorize, media_root=media_dir)
    register_history_routes(app, store=store, auth=auth, thumbnails=thumbnails)
    gate = app.state.foreground_playback
    register_media_routes(app, playback=playback, lookup_media=lookup_media, auth=auth, store=store,
                          media_root=media_dir, legacy_root=legacy.root,
                          on_foreground_enter=gate.enter, on_foreground_exit=gate.exit,
                          serve_comment_assets=False)

    @app.exception_handler(ValueError)
    async def value_error(request, exc):
        return JSONResponse({"detail": await run_blocking(safe_error, exc, store)}, status_code=422)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request, exc):
        return JSONResponse({"detail": "输入格式或长度不正确，请检查表单中的链接、间隔和设置"}, status_code=422)

    @app.get("/health")
    async def health():
        alive = bool(service.running and service.worker and not service.worker.done())
        healthy = alive and core.ready and not service.queue_error and not service.schedule_error and not service.comment_batch_error
        return JSONResponse({"status": "ok" if healthy else "degraded", "version": VERSION,
                             "core_ready": core.ready, "worker_alive": alive, "queue_error": service.queue_error or service.schedule_error or service.comment_batch_error},
                            status_code=200 if healthy else 503)

    @app.get('/livez')
    async def livez():
        result = supervisor.liveness_snapshot()
        return JSONResponse(result, status_code=200 if result['ok'] else 503, headers={'Cache-Control': 'no-store'})

    @app.get('/readyz')
    async def readyz():
        result = await supervisor.readiness_snapshot(readiness)
        if service.stopping:
            result = {**result, 'recovery_done': False, 'ok': False}
        return JSONResponse(result, status_code=200 if result['ok'] else 503, headers={'Cache-Control': 'no-store'})

    @app.get('/api/diagnostics', dependencies=[Depends(authorize)])
    async def diagnostics():
        seconds = max(0, service.rate_limit_until - time.time())
        available = capabilities()
        snapshot = await build_diagnostics_snapshot(
            version=VERSION, started_at=started_at, supervisor=supervisor,
            queue={'rate_limit_429_remaining_s': seconds, 'pause_reason': 'shutdown' if service.stopping else None},
            disk_guard=disk_guard, db_path=store.path, wal_checkpoint=store.wal, capabilities=available,
            degraded_components={name: False for name, ready in available.items() if not ready}, registry=registry)
        # The base builder aliases additional loops in registration order.
        for group in ('loops', 'degraded_components'):
            for alias, name in (('custom_loop_1', 'maintenance'), ('custom_loop_2', 'disk_refresh')):
                if alias in snapshot[group]:
                    snapshot[group][name] = snapshot[group].pop(alias)
        return JSONResponse(redact_diagnostics(snapshot, registry),
                            headers={'Cache-Control': 'no-store',
                                     'Content-Disposition': 'attachment; filename="cloudrift-diagnostics.json"'})

    @app.get("/api/status", dependencies=[Depends(authorize)])
    def status():
        return {"version": VERSION, "core_ready": core.ready, "core_error": redact_text(core.error or "", registry=registry),
                "worker_alive": bool(service.running and service.worker and not service.worker.done()),
                "queue_error": service.queue_error or service.schedule_error or service.comment_batch_error,
                "cookie_configured": bool(store.setting("cookie", "")), "stats": store.stats(), "media_root": str(media_dir)}

    @app.get("/api/library")
    def library(q: str = "", author: str = "", offset: int = Query(default=0, ge=0), limit: int = Query(default=30, ge=1, le=100), seed: int | None = Query(default=None,ge=0,le=4294967295), ceiling: int | None = Query(default=None,ge=0), favorite: bool = False, principal=Depends(authorize)):
        result = store.library(q[:200], author[:200], offset, limit, seed, ceiling, favorite)
        for item in result["items"]:
            item["files"] = signed_work_files(auth.seed, principal.admin_epoch, item["id"], item["files"])
        return result

    @app.put("/api/favorites/{work_id}", dependencies=[Depends(authorize)])
    def favorite_work(work_id: str, body: FavoriteInput):
        if not store.work(work_id):
            raise HTTPException(404,"作品不存在")
        store.set_favorite(work_id,body.favorite)
        return {"favorite":body.favorite}

    @app.get('/api/author-count', dependencies=[Depends(sender_or_admin)])
    async def author_count(sec_uid: str = Query(pattern=SEC_UID_PATTERN)):
        try:
            entry, source = await count_cache.get(sec_uid)
        except RuntimeError:
            return JSONResponse({'detail': '数量查询繁忙，请稍后重试'}, status_code=429,
                                headers={'Cache-Control': 'no-store'})
        if entry is None:
            return JSONResponse({'detail': '匿名读取暂不可用，可打开博主页读取页面已显示的数量'},
                                status_code=503, headers={'Cache-Control': 'no-store'})
        return JSONResponse({'sec_uid': sec_uid, 'count': entry.profile['count'], 'source': source,
                             'cached': source != 'upstream', 'stale': source == 'stale_cache'},
                            headers={'Cache-Control': 'no-store'})

    async def known_author(url, provided_name=''):
        name = provided_name.strip() or await run_blocking(store.known_author_name, url)
        if not name:
            cached = count_cache.in_memory(author_target_id(url))
            if cached:
                name = cached.profile['nickname']
        return name

    def schedule_author_name(url, *, task_id=None, author_id=None):
        target = author_target_id(url)
        if not target:
            return
        entry = name_tasks.get(target)
        _, task_ids, author_ids = entry or (None, set(), set())
        if task_id:
            task_ids.add(task_id)
        if author_id:
            author_ids.add(author_id)
        if entry:
            return

        async def fill():
            try:
                cached, _ = await count_cache.get(target)
                name = cached.profile['nickname'] if cached else ''
                while name and (task_ids or author_ids):
                    tasks, authors = tuple(task_ids), tuple(author_ids)
                    task_ids.clear()
                    author_ids.clear()
                    await service.database(store.fill_author_name, name, task_ids=tasks, author_ids=authors)
            except (RuntimeError, sqlite3.Error, OSError):
                return
            finally:
                name_tasks.pop(target, None)

        name_tasks[target] = (asyncio.create_task(fill()), task_ids, author_ids)

    public_task = register_task_routes(
        app, store=store, service=service, disk_guard=disk_guard, authorize=authorize,
        sender_or_admin=sender_or_admin, registry=registry, known_author=known_author,
        schedule_author_name=schedule_author_name, safe_error=safe_error, download_stop_timeout=DownloadStopTimeout,
        preview_signing_key=lambda epoch: derive_purpose_key(auth.seed, 'task-batch-preview', epoch),
    )
    register_author_routes(app, store, authorize, sender_or_admin, database=service.database,
                           known_author=known_author, schedule_author_name=schedule_author_name,
                           public_task=public_task, count_cache=count_cache)

    @app.get("/douyin-send.user.js")
    async def userscript():
        return FileResponse(BASE.parent / "userscripts" / "douyin-send.user.js", media_type="application/javascript",headers={"Cache-Control":"no-cache"})

    static = BASE / "static"
    static.mkdir(exist_ok=True)
    app.mount("/static", StaticFiles(directory=static), name="static")
    ui = BASE.parent / "frontend" / "dist"
    ui_index = ui / "index.html"
    has_ui = ui_index.is_file()
    if has_ui:
        app.mount("/ui", StaticFiles(directory=ui, html=True), name="ui")

    @app.get("/style.css")
    async def stylesheet():
        return FileResponse(static / "style.css",headers={"Cache-Control":"no-cache"})

    @app.get("/app.js")
    async def javascript():
        return FileResponse(static / "app.js",headers={"Cache-Control":"no-cache"})

    @app.get("/favicon.svg")
    async def favicon():
        return FileResponse(static / "favicon.svg", media_type="image/svg+xml")

    @app.get("/")
    async def home():
        return FileResponse(ui_index if has_ui else static / "index.html", headers={"Referrer-Policy": "no-referrer","Cache-Control":"no-cache"})

    return app
