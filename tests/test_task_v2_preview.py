import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from app.auth_routes import Authentication
from app.main import DownloadStopTimeout, JobService, safe_error
from app.store import Store
from app.task_routes import register_task_routes
from app.task_store import TaskFilter, describe_task_display_state, preview_task_batch


class TaskV2PreviewTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        key = 'task-test-admin_V9!7'
        self.store = Store(root / 'data', preset_token_loader=lambda: key)
        auth = Authentication(self.store.security_store, ())
        self.service = JobService(self.store, None, root / 'media')
        app = FastAPI(exception_handlers={
            ValueError: lambda request, exc: JSONResponse({'detail': str(exc)}, status_code=422),
        })

        async def known_author(url, provided_name):
            return provided_name

        register_task_routes(
            app, store=self.store, service=self.service,
            disk_guard=SimpleNamespace(snapshot=lambda: {'disk_low': False}),
            authorize=auth.require_admin, sender_or_admin=auth.require_sender_or_admin,
            registry=self.store.secret_registry, known_author=known_author,
            schedule_author_name=lambda *args, **kwargs: None, safe_error=safe_error,
            download_stop_timeout=DownloadStopTimeout,
        )
        self.client = TestClient(app, headers={'Authorization': f'Bearer {key}'})
        self.addCleanup(self.client.close)

    def task(self, name, *, kind='author', author_id='author-a', preview=None):
        return self.store.create_task(f'https://www.douyin.com/user/{name}', kind, author_id=author_id, preview=preview)

    def preview(self, action, **selection):
        response = self.client.post('/api/tasks/v2/batch/preview', json={'action': action, **selection})
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def submit(self, action, scope, preview, *, path='/api/tasks/v2/batch', **extra):
        return self.client.post(path, json={
            'action': action, 'scope': scope, 'items': [
                {'id': item['id'], 'version': item['version']} for item in preview['items']
            ], 'preview_digest': preview['preview_digest'], **extra,
        })

    def test_search_filters_and_previews_share_scope_and_poll_version(self):
        wanted = self.task('target', preview=[{'nickname': '旧名'}, {'desc': '中文 100% needle'}])
        self.task('other-author', author_id='author-b', preview=[{'desc': '100% needle'}])
        self.task('other-kind', kind='detail', preview=[{'desc': '100% needle'}])
        self.task('plain')
        filters = {'bucket': 'queued', 'q': '100% NEEDLE', 'kind': 'author', 'author_id': 'author-a'}
        response = self.client.get('/api/tasks/v2', params=filters)
        self.assertEqual(response.status_code, 200, response.text)
        page = response.json()
        self.assertEqual([item['id'] for item in page['items']], [wanted['id']])
        self.assertEqual(page['bucket_counts']['queued'], 1)
        result = self.preview('pause', filter=filters)
        self.assertEqual((result['total_matched'], result['eligible_count']), (1, 1))
        self.assertEqual(result['items'], [{'id': wanted['id'], 'status': 'queued', 'version': wanted['row_version']}])
        unchanged = self.client.get('/api/tasks/v2', params=filters | {'since_version': page['version']})
        self.assertTrue(unchanged.json()['not_modified'])
        other = self.client.get('/api/tasks/v2', params=filters | {'q': 'plain', 'since_version': page['version']}).json()
        self.assertFalse(other['not_modified'])
        self.assertEqual(other['total'], 1)

    def test_download_groups_apply_before_pagination_and_to_frozen_previews(self):
        expected = {
            'ongoing': {'queued', 'downloading', 'paused'},
            'completed': {'completed', 'no_update'},
            'failed': {'failed', 'interrupted'},
        }
        all_status = set().union(*expected.values(), {'cancelled'})
        for status in sorted(all_status):
            task = self.task(status)
            self.store.update_task(task['id'], status=status)
        for group, statuses in expected.items():
            with self.subTest(group=group):
                filters = {'status_group': group, 'limit': 1}
                first = self.client.get('/api/tasks/v2', params=filters).json()
                self.assertEqual(first['total'], len(statuses))
                actual = {first['items'][0]['status']}
                offset = first['next_offset']
                while offset is not None:
                    page = self.client.get('/api/tasks/v2', params=filters | {'offset': offset}).json()
                    actual.add(page['items'][0]['status'])
                    offset = page['next_offset']
                self.assertEqual(actual, statuses)
                snapshot = self.preview('retry', filter={'status_group': group})
                self.assertEqual(snapshot['total_matched'], len(statuses))
                self.assertEqual({row['status'] for row in snapshot['items']}, statuses & expected['failed'])
        self.assertEqual(self.client.get('/api/tasks/v2', params={'status_group': 'invalid'}).status_code, 422)
        final = self.client.get('/api/tasks/v2', params={'status_group': 'failed', 'bucket': 'history', 'status': 'interrupted'}).json()
        self.assertEqual((final['total'], final['items'][0]['status']), (1, 'interrupted'))

    def test_rate_limited_task_remains_paused_after_cooldown_deadline(self):
        task = self.task('rate-limited')
        self.store.update_task(task['id'], status='rate_limited')
        self.store.set_setting('queue_rate_limit_until', time.time() - 60)
        self.store.extend_queue_cooldown(time.time() + 60)
        detail = self.client.get(f"/api/tasks/v2/{task['id']}").json()
        self.assertEqual((detail['status'], detail['display_state'], detail['display_label']),
                         ('rate_limited', 'rate_limit_paused', '风控暂停'))

    def test_display_labels_distinguish_network_hold_schedule_and_pause_origins(self):
        queued = self.task('ready')
        self.store.extend_queue_cooldown(time.time() + 90)
        detail = self.client.get(f"/api/tasks/v2/{queued['id']}").json()
        self.assertEqual((detail['display_state'], detail['display_label']), ('queue_cooldown', '队列冷却中'))
        self.store.extend_queue_cooldown(time.time() + 90, rate_limited=True)
        scheduled, disk, manual, limited = (self.task(name) for name in ('later', 'disk', 'manual', 'limited'))
        with self.store.connect() as db:
            db.execute('UPDATE tasks SET retry_at=?,deferred_size=2000 WHERE id=?',
                       (int(time.time()) + 86400, scheduled['id']))
        self.store.update_task(disk['id'], status='downloading')
        self.store.pause_task(disk['id'], source='disk_low')
        self.store.pause_task(manual['id'])
        self.store.update_task(limited['id'], status='rate_limited')
        listed = {item['id']: item for item in self.client.get('/api/tasks/v2').json()['items']}
        for task, raw, state, label in (
            (queued, 'queued', 'rate_limit_cooldown', '风控冷却中'),
            (limited, 'rate_limited', 'rate_limit_cooldown', '风控冷却中'),
            (scheduled, 'queued', 'large_deferred', '大任务次日延期'),
            (disk, 'paused', 'disk_low_paused', '低盘暂停'),
            (manual, 'paused', 'manual_paused', '人工暂停'),
        ):
            with self.subTest(state=state, task=task['id']):
                item = listed[task['id']]
                self.assertEqual((item['status'], item['display_state'], item['display_label']), (raw, state, label))
        for raw, label in (
            ('queued', '排队中'), ('downloading', '下载中'), ('completed', '已完成'),
            ('failed', '失败'), ('cancelled', '已取消'),
        ):
            self.assertEqual(describe_task_display_state({'status': raw})['display_label'], label)

    def test_preview_caps_at_1000_and_never_writes(self):
        with self.store.connect() as db:
            db.executemany(
                "INSERT INTO tasks(id,kind,link,status,created_at,updated_at) VALUES (?,'author',?,'queued','x','x')",
                ((f'{n:016x}', str(n)) for n in range(1002)),
            )
        with self.store.connect(read_only=True) as db:
            revision = db.execute('SELECT revision FROM task_poll_version').fetchone()[0]
            result = preview_task_batch(db, TaskFilter(status='queued'), 'pause')
            self.assertEqual(db.execute('SELECT revision FROM task_poll_version').fetchone()[0], revision)
            self.assertEqual(db.execute("SELECT count(*) FROM tasks WHERE status='queued'").fetchone()[0], 1002)
        self.assertEqual((result['total_matched'], result['eligible_count']), (1002, 1002))
        self.assertTrue(result['truncated'])
        self.assertEqual(len(result['items']), 1000)
        self.assertEqual(len(result['preview_digest']), 64)
        legacy = self.client.post('/api/tasks/batch', json={'action': 'pause', 'filter': {'status': 'queued'}})
        self.assertEqual(legacy.status_code, 422)
        self.assertEqual(len(self.store.tasks()), 1002)

    def test_frozen_submit_uses_cas_and_cannot_touch_later_matches(self):
        stale, valid = (self.task(name) for name in ('frozen-a', 'frozen-b'))
        snapshot = self.preview('pause', filter={'q': 'frozen'})
        late = self.task('frozen-c')
        pause = self.store.pause_task

        def race(task_id, **kwargs):
            if task_id == stale['id']:
                self.store.update_task(task_id, message='其他进程改了同状态任务')
            return pause(task_id, **kwargs)

        with patch.object(self.store, 'pause_task', side_effect=race):
            response = self.submit('pause', 'filter', snapshot, path='/api/tasks/batch')
        self.assertEqual(response.status_code, 200, response.text)
        result = response.json()
        self.assertEqual(result['applied'], [valid['id']])
        self.assertEqual(result['skipped'], [{'id': stale['id'], 'reason': 'version_mismatch'}])
        self.assertEqual(self.store.task(late['id'])['status'], 'queued')
        self.assertEqual(self.store.task(stale['id'])['status'], 'queued')
        self.assertEqual(self.store.task(valid['id'])['pause_source'], 'manual')

    def test_filter_digest_binds_action_and_set(self):
        original = self.task('match-only')
        extra = self.task('outside-filter')
        preview = self.preview('pause', filter={'q': 'match-only'})
        tampered = dict(preview, items=preview['items'] + [{'id': extra['id'], 'version': extra['row_version']}])
        self.assertEqual(self.submit('pause', 'filter', tampered).status_code, 422)
        self.assertEqual(self.submit('cancel', 'filter', preview).status_code, 422)
        self.assertEqual(self.submit('pause', 'filter', dict(preview, preview_digest=None)).status_code, 422)
        self.assertTrue(all(self.store.task(task['id'])['status'] == 'queued' for task in (original, extra)))

    def test_filter_cannot_delete_and_v2_cannot_execute_a_live_filter(self):
        with self.store.connect(read_only=True) as db:
            with self.assertRaises(ValueError):
                preview_task_batch(db, TaskFilter(status='completed'), 'delete')
        for path, action in (
            ('/api/tasks/v2/batch/preview', 'delete'), ('/api/tasks/v2/batch', 'delete'),
            ('/api/tasks/batch', 'delete'), ('/api/tasks/v2/batch', 'pause'),
        ):
            with self.subTest(path=path, action=action):
                response = self.client.post(path, json={'action': action, 'filter': {'status': 'completed'}})
                self.assertEqual(response.status_code, 422, response.text)

    def test_selected_preview_delete_only_terminal_and_never_media(self):
        media = self.service.media_root / 'keep.mp4'
        media.write_bytes(b'archive')
        terminal, active = (self.task(name) for name in ('finished', 'active'))
        self.store.update_task(terminal['id'], status='completed')
        terminal = self.store.task(terminal['id'])
        chosen = [{'id': task['id'], 'version': task['row_version']} for task in (terminal, active)]
        preview = self.preview('delete', items=chosen)
        self.assertEqual((preview['total_matched'], preview['eligible_count']), (2, 1))
        self.assertEqual([item['id'] for item in preview['items']], [terminal['id']])
        self.assertEqual(self.submit('delete', 'selected', preview).status_code, 422)
        response = self.submit('delete', 'selected', preview, terminal_only=True)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['applied'], [terminal['id']])
        self.assertEqual(self.store.task(active['id'])['status'], 'queued')
        self.assertEqual(media.read_bytes(), b'archive')

    def test_selected_delete_and_legacy_cancel_delete_are_separate(self):
        stale, live = (self.task(name) for name in ('stale-terminal', 'legacy-live'))
        self.store.update_task(stale['id'], status='completed')
        stale = self.store.task(stale['id'])
        self.store.update_task(stale['id'], message='终态后来更新')
        chosen = [{'id': task['id'], 'version': task['row_version']} for task in (stale, live)]
        response = self.client.post('/api/tasks/v2/batch', json={
            'action': 'delete', 'items': chosen, 'terminal_only': True,
        })
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['applied'], [])
        self.assertEqual(response.json()['skipped'][0], {'id': stale['id'], 'reason': 'version_mismatch'})
        self.assertEqual(self.store.task(live['id'])['status'], 'queued')
        removed = self.client.delete(f"/api/tasks/{live['id']}")
        self.assertEqual(removed.json(), {'deleted': live['id']})

    def test_global_resume_only_releases_global_pauses(self):
        manual, disk, global_task = (self.task(name) for name in ('manual', 'disk', 'global'))
        self.store.pause_task(manual['id'])
        self.store.update_task(disk['id'], status='downloading')
        self.store.pause_task(disk['id'], source='disk_low')
        self.client.post('/api/queue/pause')
        result = self.preview('resume', scope='global')
        self.assertEqual([item['id'] for item in result['items']], [global_task['id']])
        self.assertTrue(self.store.setting('queue_paused'))
        response = self.submit('resume', 'global', result)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['changed'], [global_task['id']])
        self.assertFalse(self.store.setting('queue_paused'))
        self.assertEqual(self.store.task(manual['id'])['pause_source'], 'manual')
        self.assertEqual(self.store.task(disk['id'])['pause_source'], 'disk_low')

    def test_global_frozen_submit_refuses_membership_change(self):
        first = self.task('first')
        self.client.post('/api/queue/pause')
        result = self.preview('resume', scope='global')
        later = self.task('later')
        response = self.submit('resume', 'global', result)
        self.assertEqual(response.status_code, 409, response.text)
        self.assertTrue(self.store.setting('queue_paused'))
        self.assertEqual(self.store.task(first['id'])['pause_source'], 'global')
        self.assertEqual(self.store.task(later['id'])['pause_source'], 'global')
        legacy = self.client.post('/api/queue/resume')
        self.assertEqual(set(legacy.json()['changed']), {first['id'], later['id']})

    def test_sender_create_and_cropped_list_only(self):
        task = self.task('admin')
        path = f"/api/tasks/{task['id']}"
        _, sender = self.store.security_store.create_scoped_token('test-sender')
        headers = {'Authorization': f'Bearer {sender}'}
        denied = (
            ('GET', '/api/tasks/v2', None), ('GET', f"/api/tasks/v2/{task['id']}", None),
            ('GET', path, None), ('DELETE', path, None),
            ('POST', '/api/tasks/v2/batch/preview', {'action': 'pause', 'scope': 'global'}),
            ('POST', '/api/tasks/v2/batch', {'action': 'pause', 'items': [{'id': task['id'], 'version': 0}]}),
            ('POST', '/api/tasks/batch', {'action': 'pause', 'ids': [task['id']]}),
            *(('POST', path + '/' + action, None) for action in ('pause', 'resume', 'retry', 'cancel', 'confirm')),
            ('POST', '/api/queue/resume', None), ('POST', '/api/queue/pause', None),
            ('POST', '/api/tasks', {'kind': 'auto', 'link': '1234567890123456789'}),
            ('POST', '/api/tasks', {'kind': 'detail', 'link': '1234567890123456789', 'accept_quality': True}),
        )
        for method, url, payload in denied:
            with self.subTest(method=method, url=url, payload=payload):
                response = self.client.request(method, url, headers=headers, json=payload)
                self.assertEqual(response.status_code, 403, response.text)
        for kind, link in (('detail', '1234567890123456789'), ('author', 'https://www.douyin.com/user/sender')):
            created = self.client.post('/api/tasks', headers=headers, json={'kind': kind, 'link': link})
            self.assertEqual(created.status_code, 200, created.text)
        allowed = {'id', 'kind', 'status', 'completed', 'total', 'created_at', 'updated_at', 'author_id', 'preview', 'link'}
        summary = self.client.get('/api/tasks?summary=true', headers=headers)
        self.assertEqual(summary.status_code, 200, summary.text)
        self.assertEqual(len(summary.json()), 3)
        self.assertTrue(all(set(item) == allowed for item in summary.json()))
