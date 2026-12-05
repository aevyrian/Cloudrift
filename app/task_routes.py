"""Task API registration with the existing Sender/admin boundary."""

import hmac
from datetime import datetime
from typing import Annotated, Literal

from fastapi import Depends, HTTPException, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, StrictBool, model_validator

from .blocking import run_blocking
from .core import normalize_input
from .redaction import redact_text
from .security import derive_purpose_key
from .store import BEIJING, TaskVersionMismatch
from .task_store import (
    TASK_BATCH_LIMIT, TaskFilter, legacy_batch_ids, preview_global_tasks, preview_selected_tasks,
    preview_task_batch, task_batch_digest, task_detail_v2, task_page, versioned_task_write, write_frozen_queue,
)


TaskStatus = Literal['queued', 'parsing', 'downloading', 'paused', 'rate_limited', 'awaiting_confirmation',
                     'completed', 'no_update', 'failed', 'interrupted', 'cancelled']
TaskBucket = Literal['active', 'queued', 'scheduled', 'confirmation', 'paused', 'history']
TaskStatusGroup = Literal['ongoing', 'completed', 'failed']
TaskKind = Literal['author', 'detail']
TaskAction = Literal['retry', 'cancel', 'delete', 'pause', 'resume']
BatchScope = Literal['global', 'selected', 'filter']
RowVersion = Annotated[int, Field(strict=True, ge=0, le=2**63-1)]
PreviewDigest = Annotated[str, Field(pattern=r'^[0-9a-f]{64}$', min_length=64, max_length=64)]


class TaskInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    link: str = Field(min_length=1, max_length=5000)
    name: str = Field(default='', max_length=100)
    kind: str = 'auto'
    accept_quality: bool = False


class LegacyTaskBatchFilter(BaseModel):
    model_config = ConfigDict(extra='forbid')
    status: TaskStatus
    kind: TaskKind | None = None


class LegacyTaskBatchInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    action: TaskAction
    ids: list[str] | None = Field(default=None, min_length=1, max_length=TASK_BATCH_LIMIT)
    filter: LegacyTaskBatchFilter | None = None
    terminal_only: StrictBool = False
    expected_versions: dict[str, RowVersion] | None = None

    @model_validator(mode='after')
    def validate_selection(self):
        if (self.ids is None) == (self.filter is None):
            raise ValueError('请提供明确任务编号或筛选条件，不能同时提供')
        if self.filter and self.action == 'delete':
            raise ValueError('删除任务只能通过明确编号提交')
        if self.terminal_only and self.action != 'delete':
            raise ValueError('仅删除终态只适用于删除操作')
        if 'expected_versions' in self.model_fields_set and (
            self.action != 'delete' or self.expected_versions is None or self.expected_versions.keys() != set(self.ids or ())
        ):
            raise ValueError('任务版本必须覆盖且仅覆盖本次指定删除的任务')
        return self


class TaskBatchFilter(BaseModel):
    model_config = ConfigDict(extra='forbid')
    status: TaskStatus | None = None
    bucket: TaskBucket | None = None
    status_group: TaskStatusGroup | None = None
    kind: TaskKind | None = None
    author_id: str | None = Field(default=None, min_length=1, max_length=128)
    q: str | None = Field(default=None, max_length=200)


class FrozenTaskItem(BaseModel):
    model_config = ConfigDict(extra='forbid')
    id: str = Field(pattern=r'^[0-9a-f]{16}$')
    version: RowVersion


def _unique_items(items):
    if len({item.id for item in items}) != len(items):
        raise ValueError('任务编号不能重复')


class TaskBatchPreviewInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    action: TaskAction
    scope: BatchScope | None = None
    filter: TaskBatchFilter | None = None
    items: list[FrozenTaskItem] | None = Field(default=None, min_length=1, max_length=TASK_BATCH_LIMIT)
    limit: int = Field(default=TASK_BATCH_LIMIT, strict=True, ge=1, le=TASK_BATCH_LIMIT)

    @model_validator(mode='after')
    def validate_preview(self):
        if self.scope == 'global':
            if self.items is not None or self.filter is not None or self.action not in {'pause', 'resume'}:
                raise ValueError('全局队列只支持不带筛选条件的暂停或恢复')
        elif (self.items is None) == (self.filter is None):
            raise ValueError('请提供明确任务编号和版本或筛选条件，不能同时提供')
        elif self.filter is not None:
            if self.scope == 'selected' or self.action == 'delete':
                raise ValueError('删除任务只能通过明确编号和行版本提交' if self.action == 'delete' else '筛选范围无效')
        else:
            if self.scope == 'filter':
                raise ValueError('筛选范围无效')
            _unique_items(self.items)
        return self


class FrozenTaskBatchInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    action: TaskAction
    scope: BatchScope = 'selected'
    items: list[FrozenTaskItem] = Field(max_length=TASK_BATCH_LIMIT)
    terminal_only: StrictBool = False
    preview_digest: PreviewDigest | None = None

    @model_validator(mode='after')
    def validate_frozen(self):
        _unique_items(self.items)
        if not self.items and self.scope != 'global':
            raise ValueError('请提交至少一条带行版本的任务')
        if self.scope != 'selected' and self.preview_digest is None:
            raise ValueError('请先预览，再提交冻结任务')
        if self.scope == 'global' and self.action not in {'pause', 'resume'}:
            raise ValueError('全局队列只支持暂停或恢复')
        if self.action == 'delete':
            if self.scope != 'selected' or not self.terminal_only:
                raise ValueError('删除只支持明确选中的终态任务')
        elif self.terminal_only:
            raise ValueError('仅删除终态只适用于删除操作')
        return self


def _batch_result(applied, stopped, skipped, failed):
    return {'changed': applied, 'applied': applied, 'stopped': stopped, 'skipped': skipped, 'failed': failed}


def register_task_routes(app, *, store, service, disk_guard, authorize, sender_or_admin, registry,
                         known_author, schedule_author_name, safe_error, download_stop_timeout,
                         preview_signing_key=None):
    """Install task endpoints and return the legacy public-task serializer for other routes."""
    if preview_signing_key is None:
        seed = store.security_store.auth_seed

        def preview_signing_key(epoch):
            return derive_purpose_key(seed, 'task-batch-preview', epoch)

    def public_task(task, *, compact=False, legacy_message=False, sender=False, include_preview=True):
        if not task:
            raise HTTPException(404, "任务不存在")
        task = dict(task)
        if (legacy_message and task['status'] == 'queued' and task['queue_resume_at']
                and not (task.get('author_id') and task['kind'] == 'author' and task['retry_at'])):
            resume_at = datetime.fromtimestamp(task['queue_resume_at'], BEIJING)
            task['message'] = f"队列休息中，预计 {resume_at:%H:%M:%S} 按顺序继续"
        if include_preview:
            preview = task["preview"][:1] if compact else task["preview"]
            fields = ("id", "desc", "nickname", "type", "width", "height")
            task["preview"] = [{key: item.get(key) for key in fields} for item in preview]
            if compact and task["preview"] and isinstance(task["preview"][0]["desc"], str):
                task["preview"][0]["desc"] = task["preview"][0]["desc"][:160]
        if 'message' in task:
            task['message'] = redact_text(task['message'], registry=registry)
        if sender:
            allowed = {'id', 'kind', 'status', 'completed', 'total', 'created_at', 'updated_at', 'author_id', 'preview', 'link'}
            task = {key: task[key] for key in allowed & task.keys()}
        return task

    @app.get('/api/tasks')
    def tasks(summary: bool = False, principal=Depends(sender_or_admin)):
        return [public_task(task, legacy_message=True, sender=not principal.is_admin) for task in store.tasks(summary=summary)]

    @app.get('/api/tasks/v2', dependencies=[Depends(authorize)])
    def tasks_v2(bucket: TaskBucket | None = None, status: TaskStatus | None = None, kind: TaskKind | None = None,
                 author_id: str | None = Query(default=None, min_length=1, max_length=128),
                 q: str | None = Query(default=None, max_length=200),
                 offset: int = Query(default=0, ge=0, le=2**31-1), limit: int = Query(default=50, ge=1, le=100),
                 since_version: str | None = Query(default=None, max_length=160),
                 status_group: TaskStatusGroup | None = None):
        disk = disk_guard.snapshot()
        result = task_page(store, TaskFilter(status, bucket, kind, author_id, q, status_group), offset, limit, since_version,
                           disk_low=disk['disk_low'])
        if not result['not_modified']:
            result['items'] = [public_task(task, compact=True) for task in result['items']]
            result['disk'] = disk
        return JSONResponse(result, headers={'Cache-Control': 'no-store'})

    @app.get('/api/tasks/v2/{task_id}', dependencies=[Depends(authorize)])
    def get_task_detail_v2(task_id: str):
        return public_task(task_detail_v2(store, task_id, disk_low=disk_guard.snapshot()['disk_low']))

    @app.get('/api/tasks/{task_id}', dependencies=[Depends(authorize)])
    def task_detail(task_id: str):
        return public_task(store.task(task_id), legacy_message=True)

    @app.post('/api/tasks')
    async def add_task(body: TaskInput, principal=Depends(sender_or_admin)):
        if not principal.is_admin and (body.kind not in {'author', 'detail'} or body.accept_quality):
            raise HTTPException(403, 'Sender 无权提交此下载参数')
        kind, link = normalize_input(body.link, body.kind)
        name = await known_author(link, body.name) if kind == 'author' else ''
        preview = [{'nickname': name}] if name else None
        task = await service.database(store.create_task, link, kind, body.accept_quality, preview=preview)
        if kind == 'author' and not name and not task['preview']:
            schedule_author_name(link, task_id=task['id'])
        return public_task(task, sender=not principal.is_admin)

    @app.post('/api/tasks/{task_id}/retry', dependencies=[Depends(authorize)])
    def retry(task_id: str, existing_task_id: str | None = Query(default=None, pattern=r'^[0-9a-f]{16}$')):
        return public_task(service.retry(task_id, existing_task_id))

    @app.post('/api/tasks/{task_id}/pause', dependencies=[Depends(authorize)])
    async def pause_task(task_id: str):
        return public_task(await service.pause(task_id))

    @app.post('/api/tasks/{task_id}/resume', dependencies=[Depends(authorize)])
    def resume_task(task_id: str):
        return public_task(service._resume_with_disk_check(store.resume_task, task_id))

    @app.post('/api/queue/pause', dependencies=[Depends(authorize)])
    async def pause_queue():
        return {'changed': await service.pause_all(), 'skipped': []}

    @app.post('/api/queue/resume', dependencies=[Depends(authorize)])
    def resume_queue():
        return {'changed': service._resume_with_disk_check(store.resume_queue), 'skipped': []}

    @app.post('/api/tasks/{task_id}/confirm', dependencies=[Depends(authorize)])
    def confirm(task_id: str):
        return public_task(service.confirm(task_id))

    @app.post('/api/tasks/{task_id}/cancel', dependencies=[Depends(authorize)])
    async def cancel(task_id: str):
        return public_task(await service.cancel(task_id))

    @app.delete('/api/tasks/{task_id}', dependencies=[Depends(authorize)])
    async def delete_task(task_id: str, terminal_only: bool = False,
                          expected_version: int | None = Query(default=None, ge=0, le=2**63-1)):
        try:
            if not terminal_only:
                if expected_version is None:
                    await service.cancel(task_id)
                else:
                    task = await service.database(store.cancel_task, task_id, delete_version=expected_version)
                    expected_version = task['row_version']
                    if task['status'] == 'cancelled':
                        await service.stop_active(task_id)
            await service.delete_terminal(task_id, expected_version=expected_version)
        except TaskVersionMismatch as exc:
            return JSONResponse({'detail': str(exc), 'skipped': [{'id': task_id, 'reason': 'version_mismatch'}]},
                                status_code=409)
        return {'deleted': task_id}

    @app.post('/api/tasks/v2/batch/preview')
    def preview_batch(body: TaskBatchPreviewInput, principal=Depends(authorize)):
        options = {'limit': body.limit, 'signing_key': preview_signing_key(principal.admin_epoch)}
        with store.connect(read_only=True) as db:
            if body.scope == 'global':
                result = preview_global_tasks(db, body.action, **options)
            elif body.items is not None:
                result = preview_selected_tasks(db, [item.model_dump() for item in body.items], body.action, **options)
            else:
                result = preview_task_batch(db, TaskFilter(**body.filter.model_dump()), body.action, **options)
        return JSONResponse(result, headers={'Cache-Control': 'no-store'})

    async def apply_batch(action, ids, *, selection=None, terminal_only=False, versions=None, frozen=False):
        applied, stopped, skipped, failed = [], [], [], []
        retry_tasks = []
        for task_id in dict.fromkeys(ids):
            stage = 'write'
            committed = None
            version = versions[task_id] if versions is not None else None

            def write(operation, **kwargs):
                if frozen:
                    return service.database(versioned_task_write, operation, task_id, version, **kwargs)
                return service.database(operation, task_id, selection=selection, **kwargs)

            try:
                if action == 'retry':
                    retried = await write(store.requeue_task)
                    if frozen:
                        retry_tasks.append({'source_id': task_id, 'task_id': retried['id']})
                elif action == 'resume':
                    def resume(task_id, **kwargs):
                        return service._resume_with_disk_check(store.resume_task, task_id, **kwargs)

                    await write(resume)
                else:
                    if not terminal_only:
                        if action == 'pause':
                            await write(store.pause_task)
                            committed = 'pause'
                        else:
                            options = {'strict': action == 'cancel'}
                            if not frozen:
                                options['delete_version'] = version
                            task = await write(store.cancel_task, **options)
                            if version is not None and not frozen:
                                version = task['row_version']
                            if task['status'] == 'cancelled':
                                committed = 'cancel'
                        if action != 'delete':
                            applied.append(task_id)
                        if committed:
                            stage = 'stop'
                            if await service.stop_active(task_id):
                                stopped.append(task_id)
                        if action != 'delete':
                            continue
                    stage = 'delete'
                    await service.delete_terminal(task_id, expected_version=version)
                applied.append(task_id)
            except TaskVersionMismatch:
                skipped.append({'id': task_id, 'reason': 'version_mismatch'})
            except Exception as exc:
                result = {'id': task_id, 'reason': await run_blocking(safe_error, exc, store)}
                if committed:
                    result['committed'] = committed
                if stage == 'stop':
                    result['stop_status'] = 'timeout' if isinstance(exc, download_stop_timeout) else 'failed'
                if isinstance(exc, ValueError) and stage != 'stop':
                    skipped.append(result)
                else:
                    failed.append(result | {'stage': stage})
        result = _batch_result(applied, stopped, skipped, failed)
        if action == 'retry' and frozen:
            result['retry_tasks'] = retry_tasks
        return result

    async def apply_global_batch(action, items):
        def write():
            if action == 'resume':
                return service._resume_with_disk_check(write_frozen_queue, store, action, items)
            return write_frozen_queue(store, action, items)

        applied, skipped, current = await service.database(write)
        result = _batch_result(applied, [], skipped, [])
        if not current:
            return JSONResponse(result | {'detail': '队列已变化，请重新预览', 'reason': 'queue_changed'}, status_code=409)
        active_id = service.active_task_id
        if action == 'pause' and active_id in applied:
            try:
                if await service.stop_active(active_id):
                    result['stopped'].append(active_id)
            except Exception as exc:
                result['failed'].append({
                    'id': active_id, 'reason': await run_blocking(safe_error, exc, store),
                    'stage': 'stop', 'committed': 'pause',
                    'stop_status': 'timeout' if isinstance(exc, download_stop_timeout) else 'failed',
                })
        return result

    @app.post('/api/tasks/v2/batch')
    async def task_batch_v2(body: FrozenTaskBatchInput, principal=Depends(authorize)):
        items = [item.model_dump() for item in body.items]
        if body.preview_digest is not None and not hmac.compare_digest(
            body.preview_digest, task_batch_digest(body.action, items, scope=body.scope,
                                                   signing_key=preview_signing_key(principal.admin_epoch)),
        ):
            raise HTTPException(422, '批量预览已变化或校验失败，请重新预览')
        if body.scope == 'global':
            return await apply_global_batch(body.action, items)
        versions = {item.id: item.version for item in body.items}
        return await apply_batch(body.action, versions, terminal_only=body.terminal_only, versions=versions, frozen=True)

    @app.post('/api/tasks/batch')
    async def task_batch(body: LegacyTaskBatchInput | FrozenTaskBatchInput, principal=Depends(authorize)):
        if isinstance(body, FrozenTaskBatchInput):
            return await task_batch_v2(body, principal)
        selection = body.filter.model_dump(exclude_none=True) if body.filter else None
        ids = await run_blocking(legacy_batch_ids, store, TaskFilter(**selection)) if selection else body.ids
        return await apply_batch(body.action, ids, selection=selection, terminal_only=body.terminal_only,
                                 versions=body.expected_versions)

    return public_task
