"""Download queue execution, verified ingestion and subscription scheduling."""
import asyncio
import hashlib
import json
import logging
import re
import secrets
import sqlite3
import time
from collections import Counter
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import NamedTuple

from fastapi import HTTPException

from .blocking import finish_work, run_blocking
from .comment_batch import CommentBatchService
from .comment_browser import BrowserCommentService
from .comments import CommentService
from .core import AuthorParseIssue, DownloadBlocked, download_directory, normalize_input, verify_gallery_pages
from .disk_guard import DiskLowError
from .legacy import (VIDEO, AuditFiles, audit_io, identical_legacy_copies, legacy_mount_identity,
                     recorded_downloads)
from .library_authors import parse_author_key
from .net_guard import EgressGateway
from .redaction import safe_exception
from .store import ACTIVE_TASKS, BEIJING, author_batch, author_target_id, gallery_page_count, refresh_author_work

LARGE_DOWNLOAD_LIMIT = 1000
LOCAL_AUDIT_BATCH = 192
_transfer_observer = ContextVar('transfer_observer', default=None)


class TransferGateway(EgressGateway):
    """Observe completed requests and transferred bytes without changing egress policy."""

    async def request(self, *args, **kwargs):
        response = await super().request(*args, **kwargs)
        if observer := _transfer_observer.get():
            await observer(response.status_code)
        return response

    @asynccontextmanager
    async def stream(self, *args, **kwargs):
        async with super().stream(*args, **kwargs) as response:
            observer = _transfer_observer.get()
            if observer is None:
                yield response
                return
            await observer(response.status_code)

            async def observed_body():
                async for chunk in response.aiter_content():
                    await observer(response.status_code)
                    yield chunk

            yield replace(response, _body=observed_body())


def safe_error(exc, store):
    if isinstance(exc, (ValueError, RuntimeError)):
        return safe_exception(exc, registry=store.secret_registry)
    return f"操作失败（{type(exc).__name__}），请检查 Cookie、网络和服务日志后重试"


def _author_parse_issue_keys(issues):
    keyed, seen = [], set()
    for issue in issues:
        if isinstance(issue, AuthorParseIssue) and issue.work_id is not None:
            message = issue.message
            key = 'id:' + hashlib.sha256(f'{issue.work_id}\0{message}'.encode()).hexdigest()
            if key in seen:
                continue
            seen.add(key)
        else:
            message = issue.message if isinstance(issue, AuthorParseIssue) else issue
            # Keep anonymous counts and the legacy preview hash separate from identified works.
            key = hashlib.sha256(message.encode()).hexdigest()
        keyed.append((message, key))
    return keyed


def subscription_target(url):
    try:
        _, canonical = normalize_input(url, 'author')
        target = author_target_id(canonical)
    except ValueError:
        return ''
    return target if target.lower() != 'self' and parse_author_key(f'sec_uid:{target}') else ''


class DownloadStopTimeout(RuntimeError):
    pass


class AliasCandidate(NamedTuple):
    target: str
    files: list
    identity: tuple


class JobService:
    def __init__(self, store, core, media_root, legacy_root=None, *, is_foreground_busy=None,
                 disk_guard=None, leases=None):
        self.store, self.core = store, core
        self.media_root = Path(media_root).resolve()
        self.legacy_root = Path(legacy_root).absolute() if legacy_root else None
        self.is_foreground_busy = is_foreground_busy or (lambda: False)
        self.media_root.mkdir(parents=True, exist_ok=True)
        self.lock = asyncio.Lock()
        self.database_lock = asyncio.Lock()
        self.configuration_lock = asyncio.Lock()
        self.configuration_pending = False
        self.configuration_cleanup = None
        self.running = False
        self.stopping = False
        self.recovery_done = False
        self.queue_handle = None
        self.worker = None
        self.queue_error = ""
        self.schedule_error = ""
        self.comment_batch_error = ""
        self.retry_delay = 2
        self.pending_queue_cooldown = 0
        self.rate_limit_until = self.store.setting('queue_rate_limit_until', 0)
        self.pending_disk_pause = None
        self.active_task_id = None
        self.active_download = None
        self.disk_guard = disk_guard
        self.comments = CommentService(store, core, disk_guard=disk_guard, leases=leases)
        self.browser_comments = BrowserCommentService(store)
        self.comment_batches = CommentBatchService(store, self.comments, self.browser_comments)

    async def database(self, function, *args, **kwargs):
        async with self.database_lock:
            return await run_blocking(function, *args, **kwargs)

    def check_disk(self):
        if self.disk_guard is not None:
            self.disk_guard.check_space('media')
            self.disk_guard.check_space('data')

    def _resume_with_disk_check(self, action, *args, **kwargs):
        try:
            self.check_disk()
        except DiskLowError:
            raise HTTPException(409, '磁盘空间不足，请释放空间后再继续') from None
        return action(*args, **kwargs)

    def _flush_disk_pause(self):
        if self.pending_disk_pause is not None:
            self.store.pause_task(self.pending_disk_pause, source='disk_low')
            self.pending_disk_pause = None

    async def refresh_disk(self):
        def refresh():
            self._flush_disk_pause()
            if self.disk_guard is None or not self.disk_guard.can_resume():
                return False
            self.store.resume_disk_paused()
            return True

        return await self.database(refresh)

    def download_root(self, *, timeout=15):
        values = self.store.settings('download_dir', read_only=True, timeout=timeout)
        return download_directory(values.get('download_dir', ''), self.media_root)

    def transfer_referenced(self, path, *, download_root=None, protected=None):
        if path.parent.name != '.cloudrift-transfer':
            return False
        if not path.name.endswith(('.part', '.part.resume')):
            return True
        base = download_root if download_root is not None else self.download_root()
        owned = self.store.active_transfer_paths(base) if protected is None else protected
        match = re.match(r'\.?([0-9]{19})(?:[._-]|$)', path.name)
        return (path.parent in owned or path in owned or match is None
                or base / '作品' / match[1] in owned)

    def queue_heartbeat(self, **kwargs):
        if self.queue_handle is not None:
            self.queue_handle.heartbeat(**kwargs)

    async def recover_downloads(self, *, startup=False, task_id=None):
        async with self.database_lock:
            deadline = self.pending_queue_cooldown
            await run_blocking(self.store.recover, automatic=True, configuration_abandoned=startup,
                               task_id=task_id, cooldown_until=deadline)
            if self.pending_queue_cooldown == deadline:
                self.pending_queue_cooldown = 0

    async def initialize(self):
        try:
            await self.core.start((await self.database(self.store.setting, "cookie", "")), (await self.database(self.store.setting, "download_dir", "")))
        except Exception as exc:
            self.core.ready = False
            self.core.error = await run_blocking(safe_error, exc, self.store)

    async def remember_author_identity(self, sec_uid):
        try:
            await run_blocking(self.store.confirm_author_identity, sec_uid)
        except (OSError, sqlite3.Error):
            # Identity enrichment must not fail an otherwise successful download or count.
            pass

    def retry(self, task_id, existing_task_id=None):
        return self.store.requeue_task(task_id, existing_task_id)

    async def stop_active(self, task_id):
        active = self.active_download if self.active_task_id == task_id else None
        if active and not active.done():
            if not active.cancelling():
                active.cancel()
            try:
                await asyncio.wait_for(asyncio.shield(active), 20)
            except asyncio.CancelledError:
                if asyncio.current_task().cancelling():
                    raise
            except TimeoutError:
                raise DownloadStopTimeout('下载器尚未停止，请稍后重试') from None
            return True
        return False

    async def pause(self, task_id, *, selection=None):
        task = await self.database(self.store.pause_task, task_id, selection=selection)
        await self.stop_active(task_id)
        return task

    async def pause_all(self):
        changed = (await self.database(self.store.pause_queue))
        await self.stop_active(self.active_task_id)
        return changed

    async def _finish_configuration_pause(self, task_id, active):
        try:
            if active is not None:
                await asyncio.gather(active, return_exceptions=True)
            while True:
                try:
                    await self.database(self.store.resume_task, task_id, source='configuration')
                    return
                except (sqlite3.Error, OSError):
                    await asyncio.sleep(self.retry_delay)
        finally:
            self.configuration_pending = False

    @asynccontextmanager
    async def configuration(self):
        async with self.configuration_lock:
            if self.configuration_pending:
                raise RuntimeError('下载器尚未停止，请稍后重试')
            self.configuration_pending = True
            active_id = active = paused = None

            async def pause_and_stop():
                nonlocal active_id, active, paused
                async with self.database_lock:
                    active_id, active = self.active_task_id, self.active_download
                    if active_id:
                        paused = await run_blocking(self.store.pause_task, active_id, source='configuration')
                if paused:
                    await self.stop_active(active_id)

            try:
                await finish_work(pause_and_stop())
                async with self.lock:
                    yield
            finally:
                if paused:
                    # If stop timed out, the cleanup owns the pause until the original worker exits.
                    cleanup = self.configuration_cleanup = asyncio.create_task(self._finish_configuration_pause(active_id, active))
                    if not active or active.done():
                        await finish_work(cleanup)
                else:
                    self.configuration_pending = False

    async def cancel(self, task_id, *, strict=False, selection=None):
        task = await self.database(self.store.cancel_task, task_id, strict=strict, selection=selection)
        if task['status'] == 'cancelled':
            await self.stop_active(task_id)
        return task

    async def delete_terminal(self, task_id, *, expected_version=None):
        async with self.database_lock:
            if self.active_task_id == task_id and self.active_download and not self.active_download.done():
                if expected_version is not None:
                    # Report the version conflict even when the newer worker is still shutting down.
                    task = await run_blocking(self.store.task, task_id)
                    if task and task['row_version'] != expected_version:
                        raise TaskVersionMismatch()
                raise ValueError('下载器尚未停止，请稍后重试')
            if expected_version is None:
                await run_blocking(self.store.delete_task, task_id)
            else:
                await run_blocking(self.store.delete_task, task_id, expected_version=expected_version)

    def confirm(self, task_id):
        return self.store.confirm_task(task_id)

    @staticmethod
    def _matches_video(work_id, identity):
        if len(identity) != 1:
            return False
        path = identity[0][0]
        return (path.stem == work_id and path.suffix.lower() in VIDEO
                and (path.parent.parent.name != '作品' or path.parent.name == work_id))

    def verify_download(self, item, files, *, author=False):
        # Deliberately independent of the download planning cache.
        identity = AuditFiles().identity(self.media_root, files)
        if not identity or (author and item.get('type') == '视频' and not self._matches_video(str(item['id']), identity)):
            raise RuntimeError("文件未完整保存，任务不会标记完成，可重试")
        verify_gallery_pages(item, files)

    @staticmethod
    def _audit_key(item):
        try:
            created = datetime.fromisoformat(str(item.get('create_time', ''))).isoformat(timespec='seconds')
        except ValueError:
            created = ''
        return str(item['id']), str(item.get('uid') or ''), created, item.get('type', '')

    def saved(self, item, key, snapshot, mount_ok, files, author=False):
        """Classify a single work using only the batch snapshot and lock-free file probes."""
        revision, direct, aliases, candidates, owners = snapshot
        legacy_ready = mount_ok and revision[0] == 'completed'
        work_id, uid, created, kind = key
        try:
            found, target = direct.get(work_id), work_id
            if found is None and work_id in aliases:
                target, aliased, identity_key = aliases[work_id]
                if aliased is not None and len(owners[target]) == 1:
                    found = aliased
                    if target.startswith('legacy-'):
                        if not self.store.legacy_date_known(json.loads(found)):
                            raise RuntimeError('此旧作品存在无法识别时间的文件，无法可靠核对，请核对后重试')
                        if author and (not uid or not created or identity_key != (uid, created, kind)):
                            return False
            expected = gallery_page_count(item)
            unknown_pages = author and kind in {'图集', '实况'} and not expected
            legacy = target.startswith('legacy-')
            root = (self.legacy_root if mount_ok else None) if legacy else self.media_root
            names = json.loads(found) if found is not None else ()
            if identity := files.identity(root, names):
                result = not unknown_pages and len(names) >= expected
                if author and kind == '视频' and not legacy:
                    result = self._matches_video(work_id, identity)
                if expected and not legacy:
                    try:
                        verify_gallery_pages(item, names)
                    except RuntimeError:
                        result = False
            elif not self.legacy_root:
                result = False
            elif not legacy_ready:
                raise RuntimeError('旧库未就绪或扫描尚未完成，已停止以免重复下载，完成后可重试')
            elif not uid:
                raise RuntimeError('作品缺少博主编号，无法核对旧库，已停止以免重复下载')
            elif not created:
                raise RuntimeError('作品发布时间无法识别，无法核对旧库，已停止以免重复下载')
            else:
                matches = candidates.get((uid, created, kind), ())
                if matches:
                    old = matches[0]
                    identity = (files.identity(self.legacy_root, old['files'])
                                if not unknown_pages and len(old['files']) >= expected else None)
                    if identity and (len(matches) == 1 or len(identical_legacy_copies(
                            self.legacy_root, matches, self.is_foreground_busy)) == 1):
                        result = AliasCandidate(old['id'], old['files'], identity)
                    else:
                        result = False
                else:
                    result = None  # Only unresolved works need the old download record or unidentified-file check.
        except RuntimeError as exc:
            result = exc
        return result

    def _probe_audit_slice(self, entries, snapshot, mount_ok, files, author):
        return [self.saved(item, key, snapshot, mount_ok, files, author) for item, key in entries]

    def _changed_alias_files(self, candidates, mount):
        try:
            if legacy_mount_identity(self.legacy_root) != mount:
                return set(candidates)
        except (OSError, ValueError):
            return set(candidates)
        files, changed = AuditFiles(), set()
        for i, candidate in candidates.items():
            try:
                if files.identity(self.legacy_root, candidate.files) == candidate.identity:
                    continue
            except RuntimeError:
                pass
            changed.add(i)
        return changed

    async def _apply_audit(self, keys, configured, snapshot, decisions, mount):
        candidates = {i: candidate for i, candidate in enumerate(decisions) if isinstance(candidate, AliasCandidate)}
        if candidates:
            # Keep candidates in memory until the final filesystem check succeeds.
            changed = await audit_io(self._changed_alias_files, candidates, mount)
            for i, candidate in candidates.items():
                decisions[i] = False if i in changed else candidate.target
        return await self.database(self.store.commit_audit, keys, configured, snapshot, decisions)

    async def audit_saved(self, items, *, author=False):
        """Check files off the database lock and serialize only snapshot/revalidation and ordered alias writes."""
        entries = [(item, self._audit_key(item)) for item in items]
        files = AuditFiles()
        configured = self.legacy_root is not None
        unidentified = {}
        trusted_mount = None
        results = []
        start = 0
        while start < len(entries):
            # Real parsed lists are unique; keep the old sequential semantics for duplicate caller IDs.
            seen = set()
            end = start
            while end < min(start + LOCAL_AUDIT_BATCH, len(entries)) and entries[end][1][0] not in seen:
                seen.add(entries[end][1][0])
                end += 1
            batch = entries[start:end]
            keys = [key for _, key in batch]
            for attempt in range(3):
                if attempt:
                    files = AuditFiles()
                    unidentified.clear()
                snapshot = await self.database(self.store.audit_snapshot, keys, configured)
                revision = snapshot[0]
                mount = None
                if configured:
                    try:
                        mount = await audit_io(legacy_mount_identity, self.legacy_root)
                        if trusted_mount is None:
                            trusted_mount = mount
                    except (OSError, ValueError):
                        pass
                mount_ok = mount is not None and mount == trusted_mount

                async def probe(slice_):
                    return await audit_io(self._probe_audit_slice, slice_, snapshot, mount_ok, files, author)

                decisions = []
                offset = 0
                while offset < len(batch):
                    if self.is_foreground_busy():
                        decisions.extend(await probe(batch[offset:offset + 8]))
                        offset += 8
                        await asyncio.sleep(0.025)
                    else:
                        first = batch[offset:offset + 16]
                        second = batch[offset + 16:offset + 32]
                        if second:
                            for lane in await asyncio.gather(probe(first), probe(second)):
                                decisions.extend(lane)
                        else:
                            decisions.extend(await probe(first))
                        offset += 32
                unresolved = [i for i, result in enumerate(decisions) if result is None]
                if unresolved:
                    try:
                        recorded = await audit_io(recorded_downloads, self.legacy_root, [keys[i][0] for i in unresolved])
                    except RuntimeError as exc:
                        for i in unresolved:
                            decisions[i] = exc
                    else:
                        cached = unidentified.setdefault(revision, {})
                        missing = {keys[i][1] for i in unresolved if keys[i][0] not in recorded} - cached.keys()
                        if missing:
                            unknown = await self.database(self.store.audit_unidentified, missing, revision)
                            if unknown is None:
                                continue
                            cached.update((uid, uid in unknown) for uid in missing)
                        for i in unresolved:
                            if keys[i][0] in recorded:
                                # A download record without a verifiable file only permits a fresh download by ID.
                                decisions[i] = False
                            elif cached[keys[i][1]]:
                                decisions[i] = RuntimeError('此博主存在无法识别时间的旧文件，已停止以免重复下载，请先核对旧文件')
                            else:
                                decisions[i] = False
                if mount_ok:
                    try:
                        if await audit_io(legacy_mount_identity, self.legacy_root) != mount:
                            continue
                    except (OSError, ValueError):
                        continue
                apply = self._apply_audit(keys, configured, snapshot, decisions, mount)
                applied = await finish_work(apply) if any(isinstance(d, AliasCandidate) for d in decisions) else await apply
                if applied is not None:
                    results.extend(applied)
                    break
            else:
                results.extend(RuntimeError('本地记录在核对中发生变化，已停止以免重复下载，请稍后重试') for _ in batch)
            start = end
        return results

    def finish(self, task, is_update, **values):
        pause = (120 if is_update else 300) + secrets.randbelow(181) if task['kind'] == 'author' else 0
        if values['status'] == 'failed':
            return self.store.schedule_task_retry(task['id'], values['message'], values.get('completed'), pause_seconds=pause,
                                                  expected_author_batch=values.get('expected_author_batch'))
        elif values['status'] == 'cancelled':
            # The user action owns the terminal row and its delete version.
            if pause:
                self.store.extend_queue_cooldown(time.time() + pause)
        else:
            return self.store.update_task(task['id'], pause_seconds=pause, expected_statuses=ACTIVE_TASKS, **values)

    async def _persist_queue_cooldown(self):
        # The caller holds database_lock to serialize this write with task claims.
        deadline = self.pending_queue_cooldown
        if not deadline:
            return
        try:
            await run_blocking(self.store.extend_queue_cooldown, deadline, rate_limited=True)
        except sqlite3.OperationalError as exc:
            code = getattr(exc, 'sqlite_errorcode', None)
            if code is not None:
                if (code & 0xff) not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                    raise
            elif str(exc).lower() not in ('database is locked', 'database is busy', 'database table is locked'):
                raise
            # Keep the fence and retry the write on the next queue pass.
        else:
            if self.pending_queue_cooldown == deadline:
                self.pending_queue_cooldown = 0

    def _claim_with_disk_check(self):
        try:
            self.check_disk()
        except DiskLowError:
            return None
        return self.store.claim_task()

    async def process_one(self):
        async with self.database_lock:
            if self.stopping or self.configuration_pending or self.active_task_id is not None:
                return False
            await self._persist_queue_cooldown()
            if self.pending_queue_cooldown:
                return False
            task = await run_blocking(self._claim_with_disk_check)
            if not task:
                return False
            self.active_task_id = task['id']
            self.active_download = asyncio.create_task(self.process_task(task))
        try:
            return await self.active_download
        except asyncio.CancelledError:
            if asyncio.current_task().cancelling():
                raise
            return True
        finally:
            self.active_task_id = self.active_download = None

    async def process_task(self, task):
        async with self.lock:
            current = await self.database(self.store.task, task['id'], include_author_merge=True)
            if not current or current['status'] in {'cancelled', 'paused'}:
                return True
            is_author = task['kind'] == 'author'
            author_batch_state = ((current['preview'], current['author_merge_pending'], current['author_merge_evidence'])
                                  if is_author else None)
            is_update = is_author and (await self.database(self.store.author_downloaded, task['link']))
            cooldown_recorded = False
            total = None
            previous = completed = saved_count = 0

            def saved_summary():
                return f"已完整保存 {completed} 个作品，跳过本库已有 {saved_count} 个"

            def failure_message(reason):
                if is_author and total is not None:
                    return f"{saved_summary()}；{total - previous - completed} 个未完成：{reason}"
                return reason

            def remember_cooldown():
                nonlocal cooldown_recorded
                if cooldown_recorded:
                    return False
                self.pending_queue_cooldown = max(self.pending_queue_cooldown, time.time() + 300)
                self.rate_limit_until = max(self.rate_limit_until, self.pending_queue_cooldown)
                cooldown_recorded = True
                return True

            async def persist_cooldown():
                async with self.database_lock:
                    await self._persist_queue_cooldown()

            async def record_progress(status):
                if status == 429:
                    if blocked := getattr(self.core, 'media_blocked', None):
                        blocked.set()
                    if remember_cooldown():
                        await finish_work(persist_cooldown())
                elif 200 <= status < 300:
                    self.queue_heartbeat(progress=True)

            observer = _transfer_observer.set(record_progress)
            try:
                if not self.core.ready:
                    await self.initialize()
                if not self.core.ready:
                    raise RuntimeError(self.core.error or "下载核心未就绪，请检查设置")
                # 每次重试重新解析，避免使用已过期的媒体地址。
                self.core.request_delay = await self.database(self.store.setting, "request_delay_seconds", 6)
                link = task['link']
                short_author = is_author and not author_target_id(link)
                if short_author:
                    link = await self.core.egress_gateway.resolve_share_url(link)
                target = subscription_target(link) if is_author else ''
                if short_author and not target:
                    raise RuntimeError('短链接未指向可核对的博主主页')
                items = await self.core.parse(link, task["kind"])
                self.queue_heartbeat(progress=True)
                parse_failures = list(getattr(self.core, 'parse_issues', ())) if is_author else []
                failures = parse_failures
                omitted = set()
                if is_author:
                    if target and any(item.get('sec_uid') == target for item in items):
                        await self.remember_author_identity(target)
                    # Ordinary retries keep their original batch. A merged successor also keeps its fresh results.
                    fixed = bool(author_batch(current['preview']))
                    fresh = author_batch(items, target, strict=short_author)
                    issues = _author_parse_issue_keys(parse_failures)
                    sample = hashlib.sha256(json.dumps([target, sorted(fresh)]).encode()).hexdigest() if issues else None
                    while current and current['status'] in ACTIVE_TASKS:
                        previous_preview = current['preview']
                        merged = current['author_merge_pending']
                        prior_evidence = current['author_merge_evidence']
                        author_batch_state = previous_preview, merged, prior_evidence
                        confirmed = issues
                        if fixed and not merged:
                            # Reconfirm only the prior merge's sample and recorded issue keys/counts.
                            remaining = Counter()
                            if prior_evidence and prior_evidence.get('sample') == sample:
                                remaining.update(prior_evidence.get('issues', {}))
                            confirmed = []
                            for message, key in issues:
                                if remaining[key] > 0:
                                    confirmed.append((message, key))
                                    remaining[key] -= 1
                        failures = [message for message, _ in confirmed]
                        evidence = ({'sample': sample, 'issues': dict(Counter(key for _, key in confirmed))}
                                    if confirmed and (merged or prior_evidence) else None)
                        prior = author_batch(previous_preview, target, strict=short_author)
                        if not prior and (fixed or (short_author and author_batch(previous_preview))):
                            raise RuntimeError('原批次没有可核对的同博主作品')
                        omitted.clear()
                        batch = items
                        if prior or short_author:
                            batch = []
                            for work_id in (prior if fixed and not merged else prior | fresh):
                                newest = fresh.get(work_id)
                                chosen = refresh_author_work(prior[work_id], newest) if work_id in prior else newest
                                if chosen is not newest:
                                    omitted.add(work_id)
                                batch.append(chosen)
                        empty = not batch and not failures
                        preview = previous_preview if empty else batch
                        if await self.database(self.store.update_task, task["id"], expected_statuses=ACTIVE_TASKS,
                                               expected_author_batch=author_batch_state, preview=preview,
                                               author_merge_evidence=evidence):
                            # Address refresh can mutate a work dict after the preview is committed.
                            author_batch_state = [item.copy() for item in preview], False, evidence
                            items = batch
                            break
                        current = await self.database(self.store.task, task['id'], include_author_merge=True)
                    else:
                        return True
                    if empty:
                        raise RuntimeError("未取得博主作品，请检查抖音登录状态（Cookie）、主页权限和网络")
                else:
                    await self.database(self.store.update_task, task["id"], expected_statuses=ACTIVE_TASKS, preview=items)
                pending = []
                for item, saved in zip(items, await self.audit_saved(items, author=is_author)):
                    if isinstance(saved, RuntimeError):
                        failures.append(f"{item['id']}：{await run_blocking(safe_error, saved, self.store)}")
                    elif saved:
                        saved_count += 1
                        is_update = True
                    else:
                        pending.append(item)
                remaining_count = len(pending)
                # Restart re-parses and audits saved works. Keep prior progress visible until new work completes.
                previous = min(current['completed'], saved_count)
                await self.database(self.store.update_task, task["id"], expected_statuses=ACTIVE_TASKS,
                                    total=previous + remaining_count, completed=previous)
                large = is_author and remaining_count > LARGE_DOWNLOAD_LIMIT
                if large and await self.database(self.store.defer_large_task, task["id"], len(pending)):
                    return True
                if pending and not large and not task["accept_quality"] and (await self.database(self.store.setting, "quality_policy", "upstream")) == "confirm":
                    await self.database(self.store.update_task, task["id"], status="awaiting_confirmation", expected_statuses=ACTIVE_TASKS, message="已解析。原项目已优选画质，但未自动判定水印；请确认采用当前版本")
                    return True
                total = previous + remaining_count + len(failures)
                await self.database(self.store.update_task, task["id"], expected_statuses=ACTIVE_TASKS, total=total)
                if pending:
                    limit = await self.database(self.store.setting, "download_concurrency", 4)
                    if is_author and len(pending) > 300:
                        limit = min(limit, 2)
                    self.core.download_slots = asyncio.Semaphore(limit)
                    self.core.media_blocked = asyncio.Event()
                    await self.database(self.store.update_task, task["id"], status="downloading", expected_statuses=ACTIVE_TASKS,
                                        message=f"正在下载 {len(pending)} 个作品，最多同时传输 {limit} 个文件")
                    remaining = iter(pending)

                    async def download_next():
                        nonlocal completed
                        for item in remaining:
                            try:
                                if self.core.media_blocked.is_set():
                                    raise DownloadBlocked("媒体服务器触发限流（HTTP 429）")
                                transfer = {**item, "downloads": []} if str(item['id']) in omitted else item
                                files = await self.core.download(transfer)
                                await run_blocking(self.verify_download, transfer, files, author=is_author)
                                if transfer is not item and item.get('downloads'):
                                    await run_blocking(verify_gallery_pages, item, files)
                            except DownloadBlocked:
                                self.core.media_blocked.set()
                                if remember_cooldown():
                                    await finish_work(persist_cooldown())
                                raise
                            except DiskLowError:
                                raise
                            except RuntimeError as exc:
                                failures.append(f"{item['id']}：{await run_blocking(safe_error, exc, self.store)}")
                                continue
                            options = {'subscription_task_id': task['id']} if task.get('author_id') else {}
                            if options and short_author:
                                options['resolved_short_author'] = target
                            await self.database(self.store.save_work, transfer, files, **options)
                            completed += 1
                            await self.database(self.store.update_task, task["id"], expected_statuses=ACTIVE_TASKS,
                                                completed=previous + completed)
                            self.queue_heartbeat(progress=True)

                    workers = [asyncio.create_task(download_next()) for _ in range(min(limit, len(pending)))]

                    async def drain_workers():
                        for worker in workers:
                            if not worker.done():
                                worker.cancel()
                        await asyncio.gather(*workers, return_exceptions=True)
                        # The media layer may signal 429 before its exception crosses the worker boundary.
                        if self.core.media_blocked.is_set() and remember_cooldown():
                            await persist_cooldown()

                    try:
                        await asyncio.gather(*workers)
                    finally:
                        await finish_work(drain_workers())
                status = "failed" if failures else "no_update" if is_author and not completed else "completed"
                summary = (f"本次无新增下载，已核验本库已有 {saved_count} 个作品"
                           if status == "no_update" else saved_summary())
                if failures:
                    summary += f"；{len(failures)} 个未完成：" + '；'.join(failures[:3])
                finished = await self.database(self.finish, task, is_update, status=status, expected_author_batch=author_batch_state,
                                               completed=previous + completed, message=summary[:1500])
                if finished and task["author_id"] and (await self.database(self.store.author, task["author_id"])):
                    name = items[0].get("nickname", "") if items else ""
                    values = {"last_checked": time.time(), "last_error": summary[:500] if failures else "",
                              "last_result": "" if failures else summary[:500]}
                    if name:
                        values["name"] = name
                    await self.database(self.store.patch_author, task["author_id"], **values)
            except asyncio.CancelledError:
                current = await self.database(self.store.task, task['id'])
                if current and current['status'] == 'cancelled':
                    await self.database(self.finish, task, is_update, status='cancelled')
                elif current and current['status'] in ACTIVE_TASKS:
                    await self.recover_downloads(task_id=task['id'])
                raise
            except DiskLowError:
                self.pending_disk_pause = task['id']
                await self.database(self._flush_disk_pause)
            except DownloadBlocked as exc:
                if not cooldown_recorded:
                    remember_cooldown()
                    await finish_work(persist_cooldown())
                message = failure_message(await run_blocking(safe_error, exc, self.store))
                if task['retry_at']:
                    finished = await self.database(self.store.schedule_task_retry, task['id'], message,
                                                   expected_author_batch=author_batch_state)
                else:
                    message += "。任务已暂停，已保存内容保留。处理验证或等待后，可单独继续此任务。"
                    finished = await self.database(self.store.update_task, task["id"], status="rate_limited",
                                                   expected_statuses=ACTIVE_TASKS, expected_author_batch=author_batch_state,
                                                   message=message)
                if finished and task["author_id"] and (await self.database(self.store.author, task["author_id"])):
                    await self.database(self.store.patch_author, task["author_id"], last_checked=time.time(),
                                        last_error=message, last_result="")
            except sqlite3.Error as exc:
                if self.disk_guard is None or not self.disk_guard.record_write_space_error('data', exc):
                    raise
                self.pending_disk_pause = task['id']
                await self.database(self._flush_disk_pause)
            except Exception as exc:
                message = failure_message(await run_blocking(safe_error, exc, self.store))
                finished = await self.database(self.finish, task, is_update, status="failed", message=message,
                                               expected_author_batch=author_batch_state)
                if finished and task["author_id"] and (await self.database(self.store.author, task["author_id"])):
                    await self.database(self.store.patch_author, task["author_id"], last_checked=time.time(),
                                        last_error=message, last_result="")
            finally:
                _transfer_observer.reset(observer)
        return True

    def schedule(self):
        now = time.time()
        if (8 <= datetime.fromtimestamp(now, BEIJING).hour < 18
                and not self.stopping and not self.configuration_pending and not self.pending_queue_cooldown):
            self.store.enqueue_due_author(now)

    async def run(self):
        self.running = True
        try:
            async with self.lock:
                await self.initialize()
            async with asyncio.TaskGroup() as group:
                group.create_task(self.run_queue())
                group.create_task(self.run_schedule())
                group.create_task(self.run_comment_batches())
        finally:
            self.running = False
            self.comment_batches.ready = False
            if self.configuration_cleanup:
                self.configuration_cleanup.cancel()
                await asyncio.gather(self.configuration_cleanup, return_exceptions=True)

    async def run_queue(self):
        needs_recovery = True
        while self.running and not self.stopping:
            self.queue_heartbeat()
            try:
                if needs_recovery:
                    await self.database(self._flush_disk_pause)
                    await self.recover_downloads(startup=not self.recovery_done)
                    if not self.recovery_done:
                        await self.database(self.comment_batches.recover)
                        self.recovery_done = True
                    needs_recovery = False
                await self.database(self.browser_comments.expire)
                processed = await self.process_one()
                disk_low = self.disk_guard is not None and (await run_blocking(self.disk_guard.snapshot))['disk_low']
                if (not processed and not self.stopping and not disk_low and not self.configuration_pending
                        and not self.pending_queue_cooldown):
                    async with self.lock:
                        processed = await self.comments.step(heartbeat=self.queue_heartbeat)
                self.queue_error = ""
                values = await self.database(self.store.settings, 'queue_paused', 'queue_resume_at', 'queue_rate_limit_until')
                remaining = max(values.get('queue_resume_at', 0), self.pending_queue_cooldown) - time.time()
                self.rate_limit_until = max(values.get('queue_rate_limit_until', 0), self.pending_queue_cooldown)
                limited = self.rate_limit_until - time.time()
                if limited > 0:
                    self.queue_heartbeat(wait_reason='rate_limit_429', wait_for_s=limited)
                elif disk_low or values.get('queue_paused'):
                    self.queue_heartbeat(wait_reason='paused')
                else:
                    self.queue_heartbeat(progress=processed)
                delay = self.retry_delay if self.pending_queue_cooldown else min(30, max(0.5, remaining))
                await asyncio.sleep(0 if processed else delay)
            except (sqlite3.Error, OSError) as exc:
                self.queue_error = f"数据读写暂时失败（{type(exc).__name__}），请检查磁盘空间和数据库占用；队列将重试"
                needs_recovery = True
                await asyncio.sleep(self.retry_delay)

    async def run_comment_batches(self, handle=None):
        while self.running and not self.stopping:
            if handle:
                handle.heartbeat()
            try:
                if self.comment_batches.ready:
                    await self.database(self.comment_batches.step)
                self.comment_batch_error = ""
            except (sqlite3.Error, OSError) as exc:
                self.comment_batch_error = f"评论补全进度暂时无法读写（{type(exc).__name__}），稍后自动重试"
            await asyncio.sleep(self.retry_delay if self.comment_batch_error else 1)

    async def run_schedule(self, handle=None):
        while self.running and not self.stopping:
            if handle:
                handle.heartbeat()
            try:
                if self.recovery_done:
                    await self.database(self.schedule)
                self.schedule_error = ""
            except (sqlite3.Error, OSError) as exc:
                self.schedule_error = f"追更登记暂时失败（{type(exc).__name__}），稍后自动重试"
            await asyncio.sleep(self.retry_delay if self.schedule_error else 0.5)
