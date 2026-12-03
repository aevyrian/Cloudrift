import asyncio
import sqlite3
import tempfile
import unittest
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from threading import Event, Lock
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient

from app.core import DownloadBlocked
from app.main import make_app
from app.store import BEIJING, Store
from test_backend import FakeCore, WORK_ID


AUTH = {'Authorization': 'Bearer test-key_V9!7'}
AUTHOR_URL = 'https://www.douyin.com/user/audit_example'


class Phase1AuditTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.app = make_app(root / 'data', root / 'media', token='test-key_V9!7')
        self.store = self.app.state.store
        self.client = TestClient(self.app, headers=AUTH, raise_server_exceptions=False)
        self.addCleanup(self.client.close)

    def test_rollback_manual_and_unknown_pauses_survive_reupgrade(self):
        config = self.store.create_task('config', 'detail')
        global_task = self.store.create_task('global', 'detail')
        unknown = self.store.create_task('unknown', 'detail')
        orphan = self.store.create_task('untagged', 'detail')
        for task in (config, orphan):
            self.store.update_task(task['id'], status='parsing')
            self.store.pause_task(task['id'], source='configuration')
        self.store.pause_queue()
        with self.store.connect() as db:
            # The original 1.4.13 pause_task SQL does not write pause_origin.
            db.executemany("UPDATE tasks SET status='paused',message='已暂停，已保存内容保留',updated_at=? WHERE id=?",
                           [('old-app', task['id']) for task in (config, global_task)])
            db.execute("UPDATE tasks SET pause_origin='unrecognized' WHERE id=?", (unknown['id'],))
            # A pre-fix database may already contain ambiguous configuration origins.
            db.execute('DROP TRIGGER IF EXISTS task_pause_rollback_write')
        upgraded = Store(self.store.root)
        upgraded.recover(automatic=True, configuration_abandoned=True)
        self.assertEqual(upgraded.resume_queue(), [])
        for task, origin in ((config, 'manual'), (global_task, 'manual'), (unknown, 'legacy'), (orphan, 'legacy')):
            state = upgraded.task(task['id'])
            self.assertEqual((state['status'], state['pause_source']), ('paused', origin))
            self.assertIn('resume', state['allowed_actions'])

    def test_legacy_messages_show_cooldown_but_v2_keeps_stored_reason(self):
        task = self.store.create_task('retry', 'detail')
        self.store.update_task(task['id'], message='原失败原因')
        self.store.set_setting('queue_resume_at', 300)
        expected = '队列休息中，预计 08:05:00 按顺序继续'
        with patch('app.store.time.time', return_value=199):
            for endpoint in ('/api/tasks', '/api/tasks?summary=true'):
                self.assertEqual(self.client.get(endpoint).json()[0]['message'], expected)
            legacy = self.client.get(f"/api/tasks/{task['id']}").json()
            self.assertEqual(legacy['message'], expected)
            self.assertEqual(legacy['queue_resume_at'], 300)
            for item in (self.client.get('/api/tasks/v2').json()['items'][0],
                         self.client.get(f"/api/tasks/v2/{task['id']}").json()):
                self.assertEqual(item['message'], '原失败原因')
                self.assertEqual((item['queue_resume_at'], item['task_reason'], item['display_bucket']),
                                 (300, 'queue_cooldown', 'queued'))
        with patch('app.store.time.time', return_value=300):
            self.assertEqual(self.client.get(f"/api/tasks/{task['id']}").json()['message'], '原失败原因')

    def test_batch_reports_commits_skips_and_runtime_errors(self):
        first, locked, timed_out, invalid, last = [self.store.create_task(str(i), 'detail') for i in range(5)]
        self.store.update_task(invalid['id'], status='completed')
        pause = self.store.pause_task

        def pause_with_failure(task_id, **kwargs):
            if task_id == locked['id']:
                raise sqlite3.OperationalError('database is locked')
            return pause(task_id, **kwargs)

        async def stop(task_id):
            if task_id == timed_out['id']:
                raise RuntimeError('下载器尚未停止，请稍后重试')

        ids = [task['id'] for task in (first, locked, timed_out, invalid, last)]
        with patch.object(self.store, 'pause_task', side_effect=pause_with_failure), \
                patch.object(self.app.state.service, 'stop_active', side_effect=stop):
            response = self.client.post('/api/tasks/batch', json={'action': 'pause', 'ids': ids})
        self.assertEqual(response.status_code, 200, response.text)
        result = response.json()
        self.assertEqual(result['changed'], result['applied'])
        self.assertEqual(result['applied'], [first['id'], timed_out['id'], last['id']])
        self.assertEqual([row['id'] for row in result['skipped']], [invalid['id']])
        self.assertEqual([row['id'] for row in result['failed']], [locked['id'], timed_out['id']])
        self.assertEqual(result['failed'][1]['stage'], 'stop')
        self.assertEqual([self.store.task(task_id)['status'] for task_id in ids],
                         ['paused', 'queued', 'paused', 'completed', 'paused'])

    def test_delete_rechecks_status_after_concurrent_retry(self):
        original_delete = self.store.delete_task
        for batched in (False, True):
            with self.subTest(batched=batched):
                task = self.store.create_task(str(batched), 'detail')

                def delete_after_retry(task_id):
                    self.store.requeue_task(task_id)
                    return original_delete(task_id)

                with patch.object(self.store, 'delete_task', side_effect=delete_after_retry):
                    if batched:
                        result = self.client.post('/api/tasks/batch', json={'action': 'delete', 'ids': [task['id']]}).json()
                        self.assertEqual(result['applied'], [])
                        self.assertEqual(result['skipped'][0]['id'], task['id'])
                    else:
                        result = self.client.delete(f"/api/tasks/{task['id']}")
                        self.assertEqual(result.status_code, 422)
                self.assertEqual(self.store.task(task['id'])['status'], 'queued')

    def test_terminal_only_delete_preserves_a_task_retried_after_selection(self):
        for batched in (False, True):
            with self.subTest(batched=batched):
                task = self.store.create_task(f'retried-{batched}', 'detail')
                self.store.update_task(task['id'], status='failed')
                self.assertEqual(self.store.task(task['id'])['status'], 'failed')
                self.store.requeue_task(task['id'])

                other = self.store.create_task(f'terminal-{batched}', 'detail')
                self.store.update_task(other['id'], status='failed')
                if batched:
                    result = self.client.post('/api/tasks/batch', json={
                        'action': 'delete', 'ids': [task['id'], other['id']], 'terminal_only': True})
                    self.assertEqual(result.status_code, 200, result.text)
                    self.assertEqual(result.json()['changed'], [other['id']])
                    self.assertEqual([item['id'] for item in result.json()['skipped']], [task['id']])
                else:
                    for item, status in ((task, 422), (other, 200)):
                        result = self.client.delete(f"/api/tasks/{item['id']}?terminal_only=true")
                        self.assertEqual(result.status_code, status, result.text)
                self.assertEqual(self.store.task(task['id'])['status'], 'queued')
                self.assertIsNone(self.store.task(other['id']))

    def test_terminal_delete_rejects_same_second_retry_results_with_stale_versions(self):
        def version(task):
            return self.client.get(f"/api/tasks/v2/{task['id']}").json().get('row_version', 0)

        with patch('app.store.stamp', return_value='2026-11-29T10:00:00+08:00'):
            for batched, new_status in ((False, 'completed'), (True, 'failed')):
                with self.subTest(batched=batched, new_status=new_status):
                    task = self.store.create_task(f'versioned-{batched}', 'detail')
                    task_id = task['id']
                    self.store.update_task(task_id, status='failed', message='失败')
                    old_version = version(task)
                    self.store.requeue_task(task_id)
                    # The new result can even have the same status, message and timestamp.
                    self.store.update_task(task_id, status=new_status, message='失败')
                    if batched:
                        other = self.store.create_task('current-version', 'detail')
                        self.store.update_task(other['id'], status='completed')
                        response = self.client.post('/api/tasks/batch', json={
                            'action': 'delete', 'ids': [task_id, other['id']], 'terminal_only': True,
                            'expected_versions': {task_id: old_version, other['id']: version(other)},
                        })
                        self.assertEqual(response.status_code, 200, response.text)
                        self.assertEqual(response.json()['applied'], [other['id']])
                        self.assertEqual(response.json()['failed'], [])
                        self.assertIsNone(self.store.task(other['id']))
                    else:
                        response = self.client.delete(f'/api/tasks/{task_id}', params={
                            'terminal_only': 'true', 'expected_version': old_version,
                        })
                        self.assertEqual(response.status_code, 409, response.text)
                    self.assertEqual(response.json()['skipped'], [{'id': task_id, 'reason': 'version_mismatch'}])
                    self.assertEqual(self.store.task(task_id)['status'], new_status)
                    if not batched:
                        # A worker can still be unwinding after committing the newer terminal result.
                        with patch.object(self.app.state.service, 'active_task_id', task_id), \
                                patch.object(self.app.state.service, 'active_download', Future()):
                            response = self.client.delete(f'/api/tasks/{task_id}', params={'expected_version': old_version})
                        self.assertEqual(response.status_code, 409, response.text)
                        self.assertEqual(response.json()['skipped'], [{'id': task_id, 'reason': 'version_mismatch'}])
                    current = version(task)
                    self.assertGreater(current, old_version)
                    self.assertEqual(self.client.get('/api/tasks?summary=true').json()[0]['row_version'], current)
                    self.assertEqual(self.client.get('/api/tasks/v2').json()['items'][0]['row_version'], current)
                    self.assertEqual(self.client.delete(f'/api/tasks/{task_id}', params={
                        'expected_version': current,
                    }).json(), {'deleted': task_id})

    def test_batch_delete_rejects_incomplete_versions_without_mutation(self):
        for case in ('null', 'empty', 'partial'):
            with self.subTest(case=case):
                ids = [self.store.create_task(f'partial-cas-{i}', 'detail')['id'] for i in range(2)]
                for task_id in ids:
                    self.store.update_task(task_id, status='completed')
                versions = None if case == 'null' else ({ids[0]: self.store.task(ids[0])['row_version']} if case == 'partial' else {})
                result = self.client.post('/api/tasks/batch', json={
                    'action': 'delete', 'ids': ids, 'expected_versions': versions,
                })
                self.assertEqual(result.status_code, 422, result.text)
                self.assertTrue(all(self.store.task(task_id) for task_id in ids))
                result = self.client.post('/api/tasks/batch', json={'action': 'delete', 'ids': ids, 'terminal_only': True})
                self.assertEqual(result.json()['changed'], ids, '旧调用不传版本仍可删除')

    def test_due_subscription_skips_paused_share_url_without_advancing(self):
        now = datetime(2026, 11, 29, 10, tzinfo=BEIJING).timestamp()
        self.store.save_author('share', AUTHOR_URL, enabled=True)
        self.store.patch_author('share', next_check=now - 20)
        task = self.store.create_task('https://www.iesdouyin.com/share/user/audit_example/?from=sender', 'author')
        self.store.pause_task(task['id'])

        self.store.enqueue_due_author(now)

        self.assertEqual(self.store.author('share')['next_check'], now - 20)
        self.assertEqual([(row['id'], row['status']) for row in self.store.tasks()], [(task['id'], 'paused')])

    def test_due_subscription_skips_open_task_without_advancing(self):
        now = datetime(2026, 11, 29, 10, tzinfo=BEIJING).timestamp()
        for author, next_check in (('busy', now - 20), ('available', now - 10)):
            self.store.save_author(author, AUTHOR_URL + author, enabled=True)
            self.store.patch_author(author, next_check=next_check)
        task = self.store.create_task(AUTHOR_URL + 'busy/?from=sender', 'author')
        self.store.pause_task(task['id'])
        with patch('app.main.time.time', return_value=now):
            self.app.state.service.schedule()
        self.assertEqual(self.store.author('busy')['next_check'], now - 20)
        self.assertGreater(self.store.author('available')['next_check'], now)
        self.assertEqual([(row['author_id'], row['status']) for row in self.store.tasks()
                          if row['id'] != task['id']], [('available', 'queued')])

    def test_concurrent_startup_serializes_pause_origin_check_and_alter(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        connect = sqlite3.connect
        with connect(root / 'library.sqlite3') as db:
            db.executescript("""PRAGMA journal_mode=WAL;
                CREATE TABLE tasks (
                    id TEXT PRIMARY KEY, kind TEXT NOT NULL, link TEXT NOT NULL, status TEXT NOT NULL,
                    message TEXT NOT NULL DEFAULT '',completed INTEGER NOT NULL DEFAULT 0,total INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,updated_at TEXT NOT NULL,accept_quality INTEGER NOT NULL DEFAULT 0,
                    large_approved INTEGER NOT NULL DEFAULT 0,deferred_size INTEGER NOT NULL DEFAULT 0,
                    retry_at INTEGER NOT NULL DEFAULT 0,preview TEXT NOT NULL DEFAULT '[]',author_id TEXT);""")
        db.close()
        first_alter, second_attempt = Event(), Event()
        lock = Lock()
        checks = []

        class TracedConnection(sqlite3.Connection):
            def execute(self, sql, *args):
                if sql == 'PRAGMA table_info(tasks)':
                    checks.append(self.in_transaction)
                if sql.startswith('ALTER TABLE tasks ADD COLUMN pause_origin'):
                    with lock:
                        first = not first_alter.is_set()
                        first_alter.set()
                    if first:
                        if not second_attempt.wait(3):
                            raise AssertionError('second startup did not reach the migration')
                        return super().execute(sql, *args)
                    result = super().execute(sql, *args)
                    self.commit()
                    second_attempt.set()
                    return result
                if sql == 'BEGIN IMMEDIATE' and first_alter.is_set():
                    second_attempt.set()
                return super().execute(sql, *args)

        with patch('app.store.sqlite3.connect', side_effect=lambda *a, **kw: connect(*a, **kw, factory=TracedConnection)):
            with ThreadPoolExecutor(max_workers=2) as pool:
                first = pool.submit(Store, root)
                self.assertTrue(first_alter.wait(3))
                second = pool.submit(Store, root)
                first.result(timeout=5)
                second.result(timeout=5)
        self.assertEqual(checks, [True, True])


class Phase1ConcurrencyTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.core = FakeCore(root / 'media')
        self.app = make_app(root / 'data', root / 'media', token='test-key_V9!7', core=self.core)
        self.store = self.app.state.store
        self.service = self.app.state.service

    def config_update(self, body=None):
        async def update():
            async with self.service.configuration():
                if body:
                    body.set()
        return asyncio.create_task(update())

    async def test_cancel_during_configuration_pause_still_stops_download(self):
        task = self.store.create_task(WORK_ID, 'detail')
        self.store.claim_task()
        entered, release = Event(), Event()
        started = asyncio.Event()
        pause = self.store.pause_task

        async def download():
            started.set()
            await asyncio.Event().wait()

        def slow_pause(task_id, **kwargs):
            result = pause(task_id, **kwargs)
            entered.set()
            if not release.wait(3):
                raise AssertionError('test did not release the database write')
            return result

        active = asyncio.create_task(download())
        self.service.active_task_id, self.service.active_download = task['id'], active
        await started.wait()
        try:
            with patch.object(self.store, 'pause_task', side_effect=slow_pause):
                update = self.config_update()
                self.assertTrue(await asyncio.to_thread(entered.wait, 2))
                update.cancel()
                await asyncio.sleep(0)
                update.cancel()
                release.set()
                with self.assertRaises(asyncio.CancelledError):
                    await asyncio.wait_for(update, 2)
            self.assertTrue(active.cancelled())
            self.assertEqual(self.store.task(task['id'])['status'], 'queued')
            self.assertFalse(self.service.configuration_pending)
        finally:
            release.set()
            active.cancel()
            await asyncio.gather(active, return_exceptions=True)

    async def test_configuration_stop_timeout_recovers_after_download_exits(self):
        task = self.store.create_task(WORK_ID, 'detail')
        self.store.claim_task()
        started, stopping, release, body = [asyncio.Event() for _ in range(4)]

        async def download():
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                stopping.set()
                await release.wait()
                raise

        active = asyncio.create_task(download())
        self.service.active_task_id, self.service.active_download = task['id'], active
        await started.wait()
        wait_for = asyncio.wait_for

        async def shorter_wait(awaitable, timeout):
            return await wait_for(awaitable, .01 if timeout == 20 else timeout)

        try:
            with patch('app.main.asyncio.wait_for', side_effect=shorter_wait):
                with self.assertRaisesRegex(RuntimeError, '下载器尚未停止'):
                    await wait_for(self.config_update(body), 2)
            self.assertTrue(stopping.is_set())
            self.assertFalse(body.is_set())
            self.assertTrue(self.service.configuration_pending)
            self.assertEqual(self.store.task(task['id'])['pause_source'], 'configuration')
            next_task = self.store.create_task(WORK_ID + '-next', 'detail')
            self.assertFalse(await self.service.process_one())
            self.assertEqual(self.store.task(next_task['id'])['status'], 'queued')
        finally:
            release.set()
            await asyncio.gather(active, return_exceptions=True)
        async with asyncio.timeout(2):
            while self.service.configuration_pending:
                await asyncio.sleep(.005)
        self.assertEqual(self.store.task(task['id'])['status'], 'queued')

    async def test_media_429_persists_max_cooldown_despite_concurrent_pause(self):
        cases = ((True, 0, 1300), (False, 1100, 1300), (True, 1600, 1600))
        for index, (manual, previous, expected) in enumerate(cases):
            with self.subTest(manual=manual, previous=previous):
                self.store.set_setting('queue_resume_at', 0)
                task = self.store.create_task(str(int(WORK_ID) + index), 'detail')
                downloading, trigger, raised = [asyncio.Event() for _ in range(3)]

                async def download(_item):
                    downloading.set()
                    await trigger.wait()
                    raised.set()
                    raise DownloadBlocked('HTTP 429')

                self.core.download = download
                with patch('app.main.time.time', return_value=1000):
                    worker = asyncio.create_task(self.service.process_one())
                    await asyncio.wait_for(downloading.wait(), 2)
                    async with self.service.database_lock:
                        self.store.set_setting('queue_resume_at', previous)
                        trigger.set()
                        await raised.wait()
                        if manual:
                            self.store.pause_task(task['id'])
                        else:
                            self.store.pause_queue()
                        stop = asyncio.create_task(self.service.stop_active(task['id']))
                        await asyncio.sleep(0)
                    await asyncio.wait_for(asyncio.gather(worker, stop), 2)
                self.assertEqual(self.store.setting('queue_resume_at', 0), expected)
                self.assertEqual(self.store.task(task['id'])['pause_source'], 'manual' if manual else 'global')
                self.store.cancel_task(task['id'])
                self.store.resume_queue()

    async def test_media_429_keeps_claim_fence_until_locked_cooldown_persists(self):
        blocked = self.store.create_task(WORK_ID, 'detail')
        waiting = self.store.create_task(str(int(WORK_ID) + 1), 'detail')
        extend = self.store.extend_queue_cooldown
        deadlines = []

        async def download(_item):
            raise DownloadBlocked('HTTP 429')

        def extend_after_two_lock_errors(deadline, **kwargs):
            deadlines.append(deadline)
            if len(deadlines) <= 2:
                raise sqlite3.OperationalError(('database is locked', 'database is busy')[len(deadlines) - 1])
            return extend(deadline, **kwargs)

        with patch.object(self.core, 'download', side_effect=download), \
                patch.object(self.store, 'extend_queue_cooldown', side_effect=extend_after_two_lock_errors), \
                patch('app.main.time.time', return_value=1000) as clock:
            self.assertTrue(await self.service.process_one())
            self.assertEqual(self.store.task(blocked['id'])['status'], 'rate_limited')
            clock.return_value = 1001
            self.assertFalse(await self.service.process_one())
            self.assertEqual(self.store.setting('queue_resume_at', 0), 0)
            self.assertEqual(self.store.task(waiting['id'])['status'], 'queued')
            self.assertFalse(await self.service.process_one())
            self.assertEqual(self.store.task(waiting['id'])['status'], 'queued')
            self.assertEqual(self.store.setting('queue_resume_at', 0), 1300)
            self.assertEqual(deadlines, [1300, 1300, 1300])

    async def test_batch_cancel_reports_timeout_separately_from_committed_state(self):
        active_task = self.store.create_task(WORK_ID, 'detail')
        self.store.claim_task()
        queued_task = self.store.create_task(str(int(WORK_ID) + 1), 'detail')
        started, release = asyncio.Event(), asyncio.Event()

        async def download():
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                await release.wait()
                raise

        active = asyncio.create_task(download())
        self.service.active_task_id, self.service.active_download = active_task['id'], active
        await started.wait()
        wait_for = asyncio.wait_for

        async def shorten_stop_timeout(awaitable, timeout):
            return await wait_for(awaitable, .01 if timeout == 20 else timeout)

        try:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url='http://test', headers=AUTH) as client:
                ids = [active_task['id'], queued_task['id']]
                with patch('app.main.asyncio.wait_for', side_effect=shorten_stop_timeout):
                    response = await client.post('/api/tasks/batch', json={'action': 'cancel', 'ids': ids})
                self.assertEqual(response.status_code, 200, response.text)
                result = response.json()
                self.assertEqual(result['applied'], ids)
                self.assertEqual([self.store.task(task_id)['status'] for task_id in ids], ['cancelled', 'cancelled'])
                self.assertFalse(active.done())
                self.assertEqual(result.get('stopped'), [])
                self.assertEqual([(item['id'], item['stage'], item['committed'], item.get('stop_status'))
                                  for item in result['failed']], [(ids[0], 'stop', 'cancel', 'timeout')])
        finally:
            release.set()
            await asyncio.gather(active, return_exceptions=True)

    async def test_page_name_wins_and_duplicate_anonymous_backfills_coalesce(self):
        started, release = asyncio.Event(), asyncio.Event()
        fill = self.store.fill_author_name

        async def profile(sec_uid):
            self.assertEqual(sec_uid, 'audit_example')
            started.set()
            await release.wait()
            return {'count': 1, 'nickname': '匿名昵称'}

        self.core.author_profile = profile
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url='http://test', headers=AUTH) as client:
            with patch.object(self.store, 'fill_author_name', wraps=fill) as writes:
                try:
                    first = (await client.post('/api/tasks', json={'link': AUTHOR_URL})).json()
                    await asyncio.wait_for(started.wait(), 2)
                    second = (await client.post('/api/tasks', json={'link': AUTHOR_URL})).json()
                    variant = (await client.post('/api/tasks', json={'link': AUTHOR_URL + '?from=sender'})).json()
                    shared = (await client.post('/api/tasks', json={
                        'link': 'https://www.iesdouyin.com/share/user/audit_example/?from=share'})).json()
                    author = (await client.post('/api/authors', json={'url': AUTHOR_URL})).json()
                    named = (await client.post('/api/tasks', json={'link': AUTHOR_URL, 'name': '页面名'})).json()
                    self.assertEqual((first['id'], second['id']), (named['id'], named['id']))
                    self.assertEqual([item['nickname'] for item in named['preview']], ['页面名'])
                finally:
                    release.set()
                async with asyncio.timeout(2):
                    while self.store.author(author['id'])['name'] != '匿名昵称':
                        await asyncio.sleep(.005)
                self.assertEqual(writes.call_count, 1)
                self.assertEqual(self.store.task(first['id'])['preview'], [{'nickname': '页面名'}])
                self.assertEqual(self.store.task(variant['id'])['preview'], [{'nickname': '匿名昵称'}])
                self.assertEqual(self.store.task(shared['id'])['preview'], [{'nickname': '匿名昵称'}])
