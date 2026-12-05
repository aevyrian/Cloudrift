"""Shared task queries, read-only batch snapshots, and versioned task writes."""

import hashlib
import hmac
import json
import time
from contextlib import contextmanager
from dataclasses import dataclass


TASK_BATCH_LIMIT = 1000
DOWNLOAD_STATUS_GROUPS = {
    'ongoing': "t.status IN ('queued','parsing','downloading','paused','rate_limited','awaiting_confirmation')",
    'completed': "t.status IN ('completed','no_update')",
    'failed': "t.status IN ('failed','interrupted')",
}
TERMINAL = "status IN ('completed','no_update','failed','interrupted','cancelled')"
GLOBAL_ELIGIBILITY = {
    'pause': "status IN ('queued','parsing','downloading')",
    'resume': "status='paused' AND pause_origin='global'",
}
TASK_ELIGIBILITY = {
    'pause': "status IN ('queued','parsing','downloading','paused')",
    'resume': "status IN ('paused','rate_limited') AND pause_origin!='configuration'",
    'retry': "status IN ('failed','interrupted','cancelled')",
    'cancel': "status NOT IN ('completed','no_update','cancelled')",
    'delete': TERMINAL,
}


@dataclass(frozen=True)
class TaskFilter:
    status: str | None = None
    bucket: str | None = None
    kind: str | None = None
    author_id: str | None = None
    q: str | None = None
    status_group: str | None = None

    def __post_init__(self):
        object.__setattr__(self, 'q', (self.q or '').strip() or None)

    def where(self, *, now, paused, include_bucket=True):
        from .store import TASK_BUCKETS

        clauses = []
        params = {'now': now, 'paused': paused}
        for name in ('status', 'kind', 'author_id'):
            value = getattr(self, name)
            if value is not None:
                clauses.append(f't.{name}=:{name}')
                params[name] = value
        if include_bucket and self.bucket is not None:
            if self.bucket not in TASK_BUCKETS:
                raise ValueError('任务分组无效')
            clauses.append(f'({TASK_BUCKETS[self.bucket]})')
        if self.status_group is not None:
            if self.status_group not in DOWNLOAD_STATUS_GROUPS:
                raise ValueError('下载状态分组无效')
            clauses.append(DOWNLOAD_STATUS_GROUPS[self.status_group])
        if self.q:
            params['q'] = self.q
            clauses.append("""(
                instr(lower(t.id), lower(:q))>0 OR instr(lower(t.link), lower(:q))>0
                OR instr(lower(t.author_id), lower(:q))>0
                OR EXISTS (
                    SELECT 1 FROM json_each(t.preview) item
                    WHERE CASE WHEN item.type='object' THEN
                        instr(lower(json_extract(item.value,'$.nickname')), lower(:q))>0
                        OR instr(lower(json_extract(item.value,'$.desc')), lower(:q))>0
                    END
                )
            )""")
        return ' AND '.join(clauses) or '1', params


def describe_task_display_state(task, *, queue_resume_at=None):
    """Return display-only fields without changing a row's status or allowed actions."""
    return _display_state(dict(task), now=time.time(), queue_resume_at=queue_resume_at)


def _display_state(task, *, now, queue_resume_at=None):
    status = task['status']
    source = task.get('pause_source') or task.get('pause_origin')
    queue_resume_at = task.get('queue_resume_at', 0) if queue_resume_at is None else queue_resume_at
    rate_limit = task.get('queue_rate_limit_until', queue_resume_at if status == 'rate_limited' else 0)
    if status == 'paused' or (status == 'queued' and source == 'global'):
        state, label = {
            'disk_low': ('disk_low_paused', '低盘暂停'),
            'manual': ('manual_paused', '人工暂停'),
            'global': ('global_paused', '全局暂停'),
            'configuration': ('configuration_paused', '配置更新暂停'),
        }.get(source, ('paused', '已暂停'))
    elif status == 'queued':
        if task.get('retry_at', 0) > now:
            state, label = ('large_deferred', '大任务次日延期') if task.get('deferred_size') else (
                'retry_scheduled', '等待补跑')
        elif rate_limit and rate_limit > now:
            state, label = 'rate_limit_cooldown', '风控冷却中'
        elif queue_resume_at and queue_resume_at > now:
            state, label = 'queue_cooldown', '队列冷却中'
        elif task.get('deferred_size'):
            state, label = 'large_queued', '大任务排队中'
        else:
            state, label = 'queued', '排队中'
    elif status == 'rate_limited':
        state, label = ('rate_limit_cooldown', '风控冷却中') if rate_limit and rate_limit > now else (
            'rate_limit_paused', '风控暂停')
    else:
        state, label = {
            'parsing': ('parsing', '解析中'),
            'downloading': ('downloading', '下载中'),
            'awaiting_confirmation': ('awaiting_confirmation', '待确认'),
            'completed': ('completed', '已完成'),
            'no_update': ('no_update', '无新增下载'),
            'failed': ('failed', '失败'),
            'interrupted': ('interrupted', '已中断'),
            'cancelled': ('cancelled', '已取消'),
        }.get(status, ('unknown', '未知状态'))
    return {'display_state': state, 'display_label': label}


def _active_rate_limit(store, db, now):
    deadline = store._settings(db, 'queue_rate_limit_until').get('queue_rate_limit_until', 0)
    return deadline if deadline > now else 0


def _describe_v2(store, row, queue, rate_limit, *, disk_low):
    task = store._describe_task(row, queue)
    if task is None:
        return None
    task.update(_display_state(task | {'queue_rate_limit_until': rate_limit}, now=queue.now))
    task['auto_resume_at'] = None
    task['disk_blocked'] = False
    # The scheduler claims only queued, due rows with an open queue and available space.
    # In particular, it does not auto-claim a rate_limited row after the cooldown.
    if task['status'] == 'queued' and not queue.paused and not task['pause_source']:
        if disk_low:
            task['disk_blocked'] = True
        else:
            deadline = max(queue.cooldown, task['retry_at'])
            if deadline > queue.now:
                task['auto_resume_at'] = deadline
    return task


def task_detail_v2(store, task_id, *, disk_low=False):
    with store.connect(read_only=True) as db:
        db.execute('BEGIN')
        queue = store._queue_state(db)
        row = db.execute('SELECT * FROM tasks WHERE id=?', (task_id,)).fetchone()
        return _describe_v2(store, row, queue, _active_rate_limit(store, db, queue.now), disk_low=disk_low)


def task_page(store, task_filter, offset, limit, since, *, disk_low=False):
    from .store import TASK_BUCKETS, TASK_FIELDS

    with store.connect(read_only=True) as db:
        db.execute('BEGIN')
        queue = store._queue_state(db)
        rate_limit = _active_rate_limit(store, db, queue.now)
        epoch, revision = db.execute('SELECT epoch,revision FROM task_poll_version WHERE id=1').fetchone()
        due = db.execute("""SELECT MAX(retry_at) FROM tasks INDEXED BY task_queued_due
                           WHERE status='queued' AND retry_at<=?""", (queue.now,)).fetchone()[0]
        poll_state = [vars(task_filter), offset, limit, due or 0, queue.paused, queue.cooldown, rate_limit, disk_low]
        version = f"{epoch}.{revision}.{hashlib.sha256(json.dumps(poll_state).encode()).hexdigest()[:32]}"
        if since == version:
            return {'version': version, 'not_modified': True}

        where, params = task_filter.where(now=queue.now, paused=queue.paused)
        count_where, _ = task_filter.where(now=queue.now, paused=queue.paused, include_bucket=False)
        counts = dict.fromkeys(TASK_BUCKETS, 0)
        case = ' '.join(f"WHEN {condition} THEN '{name}'" for name, condition in TASK_BUCKETS.items())
        for name, count in db.execute(
            f'SELECT CASE {case} END AS bucket, COUNT(*) FROM tasks t WHERE {count_where} GROUP BY bucket', params
        ):
            counts[name] = count
        total = counts[task_filter.bucket] if task_filter.bucket else sum(counts.values())
        rows = db.execute(f"""SELECT {TASK_FIELDS},s.preview
            FROM tasks t JOIN task_preview_summary s ON s.id=t.id
            WHERE {where} ORDER BY t.created_at DESC,t.rowid DESC LIMIT :limit OFFSET :offset""",
                          params | {'limit': limit, 'offset': offset})
        return {'version': version, 'not_modified': False, 'bucket_counts': counts, 'total': total,
                'items': [_describe_v2(store, row, queue, rate_limit, disk_low=disk_low) for row in rows],
                'next_offset': offset + limit if offset + limit < total else None,
                'queue_paused': queue.paused, 'queue_resume_at': queue.cooldown,
                'download_busy': bool(store._media_due(db, queue))}


@contextmanager
def _read_snapshot(conn):
    own_transaction = not conn.in_transaction
    if own_transaction:
        conn.execute('BEGIN')
    try:
        yield
    finally:
        if own_transaction:
            conn.rollback()


def task_batch_digest(action, items, *, scope, signing_key=None):
    frozen = sorted((item['id'], item['version']) for item in items)
    data = json.dumps(['cloudrift-task-preview-v1', scope, action, frozen], separators=(',', ':')).encode()
    return hmac.digest(signing_key, data, 'sha256').hex() if signing_key is not None else hashlib.sha256(data).hexdigest()


def _batch_preview(conn, action, *, scope, task_filter=None, items=None, limit=TASK_BATCH_LIMIT, signing_key=None):
    if type(limit) is not int or not 1 <= limit <= TASK_BATCH_LIMIT:
        raise ValueError(f'批量预览最多支持 {TASK_BATCH_LIMIT} 项')
    table = 'tasks t'
    with _read_snapshot(conn):
        if scope == 'global':
            if action not in GLOBAL_ELIGIBILITY:
                raise ValueError('全局队列只支持暂停或恢复')
            where, params, eligible = GLOBAL_ELIGIBILITY[action], {}, '1'
        else:
            if action not in TASK_ELIGIBILITY:
                raise ValueError('批量操作无效')
            eligible = TASK_ELIGIBILITY[action]
            if scope == 'selected':
                table += " JOIN json_each(:selected) s ON json_extract(s.value,'$.id')=t.id"
                where, params = '1', {'selected': json.dumps(items)}
                eligible = f"({eligible}) AND t.row_version=json_extract(s.value,'$.version')"
            else:
                if action == 'delete':
                    raise ValueError('删除任务只能通过明确编号和行版本提交')
                paused = False
                if task_filter.bucket is not None:
                    row = conn.execute("SELECT value FROM settings WHERE key='queue_paused'").fetchone()
                    paused = bool(row and json.loads(row[0]))
                where, params = task_filter.where(now=time.time(), paused=paused)

        total, count = conn.execute(
            f'SELECT COUNT(*), COUNT(*) FILTER(WHERE {eligible}) FROM {table} WHERE ({where})', params
        ).fetchone()
        frozen = [
            {'id': task_id, 'version': version, 'status': status}
            for task_id, version, status in conn.execute(f"""SELECT t.id,t.row_version,t.status
                FROM {table} WHERE ({where}) AND ({eligible})
                ORDER BY t.created_at DESC,t.rowid DESC LIMIT :limit""", params | {'limit': limit})
        ]
    return {'total_matched': total, 'eligible_count': count, 'truncated': total > limit, 'items': frozen,
            'preview_digest': task_batch_digest(action, frozen, scope=scope, signing_key=signing_key)}


def preview_task_batch(conn, task_filter, action, *, limit=TASK_BATCH_LIMIT, signing_key=None):
    """Read a consistent filter snapshot; never perform an update or a conditional delete."""
    return _batch_preview(conn, action, scope='filter', task_filter=task_filter, limit=limit, signing_key=signing_key)


def preview_selected_tasks(conn, items, action, *, limit=TASK_BATCH_LIMIT, signing_key=None):
    return _batch_preview(conn, action, scope='selected', items=items, limit=limit, signing_key=signing_key)


def preview_global_tasks(conn, action, *, limit=TASK_BATCH_LIMIT, signing_key=None):
    return _batch_preview(conn, action, scope='global', limit=limit, signing_key=signing_key)


def legacy_batch_ids(store, task_filter):
    with store.connect(read_only=True) as db:
        db.execute('BEGIN')
        queue = store._queue_state(db)
        where, params = task_filter.where(now=queue.now, paused=queue.paused)
        ids = [row[0] for row in db.execute(
            f'SELECT t.id FROM tasks t WHERE {where} ORDER BY t.rowid LIMIT :limit',
            params | {'limit': TASK_BATCH_LIMIT + 1},
        )]
    if len(ids) > TASK_BATCH_LIMIT:
        raise ValueError(f'筛选命中超过 {TASK_BATCH_LIMIT} 项，请缩小范围或提交明确编号')
    return ids


def versioned_task_write(operation, task_id, version, /, **kwargs):
    from .store import TaskVersionMismatch

    # The legacy Store checks selection within BEGIN IMMEDIATE, not in a separate read.
    try:
        return operation(task_id, selection={'row_version': version}, **kwargs)
    except ValueError as exc:
        if str(exc) == '任务已变化，不再符合本次筛选':
            raise TaskVersionMismatch() from None
        raise


def write_frozen_queue(store, action, items):
    """Change the global switch only when its whole write set still matches the snapshot."""
    from .store import stamp

    where = GLOBAL_ELIGIBILITY[action]
    expected = {item['id']: item['version'] for item in items}
    paused = action == 'pause'
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        current = dict(db.execute(f'SELECT id,row_version FROM tasks WHERE ({where}) LIMIT ?',
                                  (TASK_BATCH_LIMIT + 1,)).fetchall())
        if current != expected:
            skipped = [{'id': task_id, 'reason': 'version_mismatch'}
                       for task_id, version in expected.items() if current.get(task_id) != version]
            return [], skipped, False
        db.execute("""INSERT INTO settings VALUES ('queue_paused',?)
                      ON CONFLICT(key) DO UPDATE SET value=excluded.value""", (json.dumps(paused),))
        db.execute(f"""UPDATE tasks SET status=?,pause_origin=?,updated_at=?
                       WHERE ({where}) AND id IN (SELECT value FROM json_each(?))""",
                   ('paused' if paused else 'queued', 'global' if paused else '', stamp(), json.dumps(list(expected))))
    return list(expected), [], True
