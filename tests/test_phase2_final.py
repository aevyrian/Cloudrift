import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient

from app.blocking import finish_work
from app.main import make_app
from app.store import Store
from test_backend import FakeCore, WORK_ID


class Phase2FinalRegressionTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.data = self.root / 'data'
        self.media = self.root / 'media'
        self.legacy = self.root / 'legacy'
        self.legacy.mkdir()
        self.core = FakeCore(self.media)
        self.app = make_app(self.data, self.media, token='test-token_V9!7', core=self.core, legacy_dir=self.legacy)
        self.store = self.app.state.store
        self.client = TestClient(self.app, headers={'Authorization': 'Bearer test-token_V9!7'})
        self.addCleanup(self.client.close)

    def delete(self, task, version, *, batch=False):
        if batch:
            return self.client.post('/api/tasks/batch', json={
                'action': 'delete', 'ids': [task['id']], 'expected_versions': {task['id']: version},
            })
        return self.client.delete(f"/api/tasks/{task['id']}", params={'expected_version': version})

    def test_versioned_delete_of_non_terminal_tasks_checks_before_stopping(self):
        for batch in (False, True):
            for status in ('queued', 'downloading', 'paused'):
                with self.subTest(batch=batch, status=status):
                    task = self.store.create_task(f'{batch}-{status}', 'detail')
                    task_id = task['id']
                    self.store.update_task(task_id, status=status, message='已在页面显示')
                    selected = self.store.task(task_id)['row_version']
                    self.store.update_task(task_id, message='页面选择后发生变化')
                    current = self.store.task(task_id)
                    service = self.app.state.service
                    with patch.object(service, 'stop_active', new_callable=AsyncMock, return_value=True) as stop:
                        stale = self.delete(task, selected, batch=batch)
                        self.assertEqual(stale.status_code, 200 if batch else 409, stale.text)
                        self.assertEqual(stale.json()['skipped'], [{'id': task_id, 'reason': 'version_mismatch'}])
                        self.assertEqual(self.store.task(task_id), current)
                        stop.assert_not_awaited()

                        async def observe_cancel(stopped_id):
                            self.assertEqual(stopped_id, task_id)
                            cancelled = self.store.task(task_id)
                            self.assertEqual(cancelled['status'], 'cancelled')
                            self.assertGreater(cancelled['row_version'], current['row_version'])
                            return status == 'downloading'

                        stop.side_effect = observe_cancel
                        accepted = self.delete(task, current['row_version'], batch=batch)
                        self.assertEqual(accepted.status_code, 200, accepted.text)
                        self.assertIsNone(self.store.task(task_id))
                        if batch:
                            self.assertEqual(accepted.json()['applied'], [task_id])
                            self.assertEqual(accepted.json()['stopped'], [task_id] if status == 'downloading' else [])
                        stop.assert_awaited_once_with(task_id)

    def test_versioned_delete_rechecks_cancelled_version_after_stop(self):
        for batch in (False, True):
            with self.subTest(batch=batch):
                task = self.store.create_task(f'stop-race-{batch}', 'detail')
                task_id = task['id']

                async def retry_before_stop_returns(stopped_id):
                    self.assertEqual(self.store.task(stopped_id)['status'], 'cancelled')
                    self.store.requeue_task(stopped_id)
                    self.store.update_task(stopped_id, status='failed')
                    return True

                with patch.object(self.app.state.service, 'stop_active', side_effect=retry_before_stop_returns):
                    response = self.delete(task, task['row_version'], batch=batch)
                self.assertEqual(response.status_code, 200 if batch else 409, response.text)
                self.assertEqual(response.json()['skipped'], [{'id': task_id, 'reason': 'version_mismatch'}])
                self.assertEqual(self.store.task(task_id)['status'], 'failed')

    def test_existing_collection_records_repair_without_rescan_and_keep_published_author(self):
        filename = '2026-11-29 10.00.00-视频-真实作者-样片.mp4'
        for folder, work_id in [('UID123_收藏者_喜欢作品', 'legacy-liked'),
                                ('收藏作品', 'legacy-favorite'),
                                ('UID123_收藏者_发布作品', 'legacy-posted')]:
            path = self.legacy / folder / filename
            path.parent.mkdir()
            path.write_bytes(b'old media')
            self.store.save_work({'id': work_id, 'nickname': '真实作者' if '发布' not in folder else '收藏者',
                                  'uid': '123', 'type': '视频', '_legacy_scan': 'original'},
                                 [str(path.relative_to(self.legacy))])
        self.store.set_setting('legacy_scan', {'status': 'completed'})

        for restart in range(3):
            if restart == 1:
                self.store.set_setting('legacy_collection_authors_corrected', True)
                with self.store.connect() as db:
                    db.execute("UPDATE works SET author_id='456',metadata=json_set(metadata,'$.uid','456') WHERE id='legacy-liked'")
            app = make_app(self.data, self.media, core=self.core, legacy_dir=self.legacy)
            with patch.object(app.state.legacy, 'start', side_effect=AssertionError('不能扫描旧库')), \
                    TestClient(app, headers={'Authorization': 'Bearer test-token_V9!7'}) as client:
                for work_id in ('legacy-liked', 'legacy-favorite'):
                    response = client.get(f'/api/works/{work_id}')
                    self.assertEqual(response.status_code, 200, response.text)
                    self.assertFalse(response.json()['author_id'])
                    self.assertIsNone(response.json()['author_key'])
                    item = self.store.work(work_id)
                    self.assertEqual((self.legacy / item['files'][0]).read_bytes(), b'old media')
                with self.store.connect() as db:
                    saved = {row[0]: json.loads(row[1]) for row in db.execute('SELECT id, metadata FROM works')}
                self.assertTrue(all(not saved[key].get('uid') for key in ('legacy-liked', 'legacy-favorite')))
                self.assertEqual(saved['legacy-posted']['uid'], '123')
                self.assertEqual(client.get('/api/works/legacy-posted').json()['author_key'], 'uid:123')
                by_name = client.get('/api/library/v2', params={'author': '真实作者'}).json()
                self.assertEqual({row['id'] for row in by_name['items']}, {'legacy-liked', 'legacy-favorite'})

        with self.store.connect() as db:
            db.execute("""CREATE TRIGGER no_clean_work_write BEFORE UPDATE ON works
                        BEGIN SELECT RAISE(ABORT, 'clean rows must not be written'); END""")
        self.store.correct_legacy_collection_authors()

    def test_subscription_identity_requires_local_evidence_or_verified_profile(self):
        for uid in ('notARealUid', 'fromWork', 'fromProfile', 'differentAccount'):
            self.store.save_author(uid, f'https://www.douyin.com/user/{uid}', name='同名作者')
        self.store.pause_queue()
        self.store.create_task('https://www.douyin.com/user/historyOnly', 'author', preview=[{'nickname': '手填昵称'}])
        self.store.save_work({'id': WORK_ID, 'nickname': '同名作者', 'sec_uid': 'fromWork', 'uid': '123'}, ['known.mp4'])

        before = self.client.get('/api/authors/history').json()
        by_id = {author['id']: author for author in before}
        self.assertNotIn('author_key', by_id['notARealUid'])
        self.assertNotIn('sec_uid', by_id['notARealUid'])
        self.assertEqual(by_id['notARealUid']['name'], '同名作者')
        self.assertNotIn('author_key', next(author for author in before if not author['registered']))
        self.assertEqual(by_id['fromWork']['author_key'], 'sec_uid:fromWork')
        self.assertEqual(by_id['fromWork']['sec_uid'], 'fromWork')

        profiles = AsyncMock(side_effect=[
            {'sec_uid': 'fromProfile', 'nickname': '已确认', 'count': 0},
            {'sec_uid': 'anotherUid', 'nickname': '不匹配', 'count': 3},
        ])
        with patch.object(self.core, 'author_profile', profiles, create=True):
            self.assertEqual(self.client.get('/api/author-count', params={'sec_uid': 'fromProfile'}).status_code, 200)
            self.assertEqual(self.client.get('/api/author-count', params={'sec_uid': 'differentAccount'}).status_code, 200)
        restarted = make_app(self.data, self.media, core=self.core)
        with TestClient(restarted, headers={'Authorization': 'Bearer test-token_V9!7'}) as client:
            rows = {author['id']: author for author in client.get('/api/authors').json()}
            self.assertEqual(rows['fromProfile']['author_key'], 'sec_uid:fromProfile')
            self.assertNotIn('sec_uid', rows['differentAccount'])
            detail = client.get('/api/authors/fromWork')
            self.assertEqual(detail.status_code, 200, detail.text)
            self.assertEqual(detail.json()['author_key'], 'sec_uid:fromWork')
            self.assertNotIn('author_key', client.get('/api/authors/notARealUid').json())


class ActiveDeleteTests(unittest.IsolatedAsyncioTestCase):
    async def test_real_worker_shutdown_does_not_invalidate_delete_or_overwrite_retry(self):
        for batch in (False, True):
            for retry in (False, True):
                with self.subTest(batch=batch, retry=retry), tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    core = FakeCore(root / 'media')
                    app = make_app(root / 'data', root / 'media', token='test-token_V9!7', core=core)
                    service, store = app.state.service, app.state.store
                    started, stopping, release = (asyncio.Event() for _ in range(3))

                    async def stop_cleanup():
                        stopping.set()
                        await release.wait()

                    async def download(_):
                        started.set()
                        try:
                            await asyncio.Event().wait()
                        finally:
                            await finish_work(stop_cleanup())

                    core.download = download
                    task_id = store.create_task('https://www.douyin.com/user/testing', 'author')['id']
                    worker = asyncio.create_task(service.process_one())
                    async with AsyncClient(transport=ASGITransport(app=app), base_url='http://test',
                                           headers={'Authorization': 'Bearer test-token_V9!7'}) as client:
                        await asyncio.wait_for(started.wait(), 3)
                        version = store.task(task_id)['row_version']
                        path = f'/api/tasks/{task_id}'
                        request = (client.post('/api/tasks/batch', json={
                            'action': 'delete', 'ids': [task_id], 'expected_versions': {task_id: version},
                        }) if batch else client.delete(path, params={'expected_version': version}))
                        deletion = asyncio.create_task(request)
                        try:
                            await asyncio.wait_for(stopping.wait(), 3)
                            cancelled = store.task(task_id)
                            self.assertEqual(cancelled['status'], 'cancelled')
                            self.assertEqual(cancelled['row_version'], version + 1)
                            if retry:
                                queued = await client.post(path + '/retry')
                                self.assertEqual(queued.status_code, 200, queued.text)
                                queued_version = store.task(task_id)['row_version']
                        finally:
                            release.set()
                            result, _ = await asyncio.wait_for(asyncio.gather(deletion, worker), 3)
                        self.assertEqual(result.status_code, 200 if batch or not retry else 409, result.text)
                        if retry:
                            self.assertEqual(result.json()['skipped'], [{'id': task_id, 'reason': 'version_mismatch'}])
                            queued = store.task(task_id)
                            self.assertEqual((queued['status'], queued['row_version']), ('queued', queued_version))
                        else:
                            self.assertIsNone(store.task(task_id), result.text)
                            self.assertGreater(store.setting('queue_resume_at', 0), 0)
                            if batch:
                                self.assertEqual(result.json()['applied'], [task_id])
                                self.assertEqual(result.json()['stopped'], [task_id])


if __name__ == '__main__':
    unittest.main()
