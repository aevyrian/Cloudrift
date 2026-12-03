import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from app.main import make_app
from app.store import Store


class BackendPhase1Tests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.app = make_app(root / 'data', root / 'media', token='test-key_V9!7')
        self.store = self.app.state.store
        self.client = TestClient(self.app, headers={'Authorization': 'Bearer test-key_V9!7'})
        self.addCleanup(self.client.close)

    def test_download_priority_and_pause_sources(self):
        future = self.store.create_task('future', 'author')
        manual = self.store.create_task('manual', 'detail')
        limited = self.store.create_task('limited', 'detail')
        waiting = self.store.create_task('waiting', 'detail')
        with self.store.connect() as db:
            db.execute("UPDATE tasks SET retry_at=200 WHERE id=?", (future['id'],))
        self.store.pause_task(manual['id'])
        self.store.update_task(limited['id'], status='rate_limited')
        self.store.update_task(waiting['id'], status='awaiting_confirmation')
        with patch('app.store.time.time', return_value=199):
            self.assertFalse(self.store.comment_media_busy())
            self.assertIsNone(self.store.claim_task())
        with patch('app.store.time.time', return_value=200):
            self.assertTrue(self.store.comment_media_busy())
        self.store.pause_queue()
        self.store.resume_task(future['id'])
        self.assertTrue(self.store.setting('queue_paused'))
        self.assertEqual(self.store.task(future['id'])['display_bucket'], 'paused')
        self.assertIsNone(self.store.claim_task())
        self.store.resume_queue()
        self.assertEqual(self.store.task(manual['id'])['status'], 'paused')
        self.assertEqual(self.store.task(limited['id'])['status'], 'rate_limited')

    def test_boot_releases_only_abandoned_configuration_pause(self):
        config = self.store.create_task('config', 'detail')
        manual = self.store.create_task('manual', 'detail')
        self.store.claim_task()
        self.store.pause_task(config['id'], source='configuration')
        self.store.pause_task(manual['id'])
        self.store.pause_queue()
        self.store.recover(automatic=True, configuration_abandoned=True)
        self.assertEqual(self.store.task(config['id'])['pause_source'], 'global')
        self.assertEqual(self.store.task(manual['id'])['pause_source'], 'manual')
        self.assertEqual(self.store.resume_queue(), [config['id']])

    def test_old_pause_sql_cannot_turn_manual_intent_into_global_resume(self):
        task = self.store.create_task('legacy', 'detail')
        self.store.pause_queue()
        with self.store.connect() as db:
            db.execute("UPDATE tasks SET status='paused',message='已暂停，已保存内容保留' WHERE id=?", (task['id'],))
        self.assertEqual(self.store.resume_queue(), [])
        self.assertEqual(self.store.task(task['id'])['pause_source'], 'manual')

    def test_task_versions_message_and_legacy_preview_writes(self):
        task = self.store.create_task('future', 'author', preview=[{'nickname': '原名'}])
        self.store.update_task(task['id'], message='原失败原因')
        with self.store.connect() as db:
            db.execute("UPDATE tasks SET retry_at=200,deferred_size=1100 WHERE id=?", (task['id'],))
        self.store.set_setting('queue_resume_at', 300)
        with patch('app.store.time.time', return_value=199):
            old = self.client.get('/api/tasks?summary=true').json()[0]
            self.assertEqual(old['message'], '队列休息中，预计 08:05:00 按顺序继续')
            self.assertEqual(old['preview_nicknames'], ['原名'])
            response = self.client.get('/api/tasks/v2?limit=1').json()
            self.assertEqual(response['bucket_counts']['scheduled'], 1)
            self.assertEqual(response['items'][0]['task_reason'], 'retry_scheduled')
            self.assertEqual(response['items'][0]['message'], '原失败原因')
            self.assertEqual(response['items'][0]['queue_resume_at'], 300)
            path = '/api/tasks/v2?limit=1&since_version=' + response['version']
            self.assertTrue(self.client.get(path).json()['not_modified'])
        with patch('app.store.time.time', return_value=200):
            self.assertFalse(self.client.get(path).json()['not_modified'])
        with self.store.connect() as db:
            db.execute("UPDATE tasks SET preview=? WHERE id=?", (json.dumps([{'nickname': '旧程序'}]), task['id']))
        self.assertEqual(self.client.get('/api/tasks?summary=true').json()[0]['preview_nicknames'], ['旧程序'])
        self.assertEqual(Store(self.store.root).tasks(summary=True)[0]['preview_nicknames'], ['旧程序'])

    def test_empty_claim_under_existing_write_lock(self):
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            original = self.store.connect

            def connect():
                from contextlib import contextmanager

                @contextmanager
                def short_wait():
                    with original() as other:
                        other.execute('PRAGMA busy_timeout=5')
                        yield other
                return short_wait()

            with patch.object(self.store, 'connect', connect):
                self.assertIsNone(self.store.claim_task())
                self.assertIsNone(self.store.comment_claim())
                batch = self.app.state.service.comment_batches
                batch.ready = True
                batch.step()

    def test_server_filter_and_per_item_result(self):
        chosen = self.store.create_task('author', 'author')
        other = self.store.create_task('detail', 'detail')
        result = self.client.post('/api/tasks/batch', json={'action': 'pause', 'filter': {'status': 'queued', 'kind': 'author'}})
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.json()['applied'], [chosen['id']])
        result = self.client.post('/api/tasks/batch', json={'action': 'resume', 'ids': [chosen['id'], other['id']]})
        self.assertEqual(result.json()['applied'], [chosen['id']])
        self.assertEqual(result.json()['skipped'][0]['id'], other['id'])
        self.assertEqual(self.client.post('/api/tasks/batch', json={'action': 'delete', 'filter': {'status': 'queued'}}).status_code, 422)

    def test_comment_status_does_not_read_pages_or_expire_sessions(self):
        work_id = '7000000000000000007'
        with self.store.connect() as db:
            db.execute("INSERT INTO works VALUES (?,?,?,?,?,?,?,?)", (work_id, '', '', '', '', '', '[]', '{}'))
        service = self.app.state.service
        with (patch.object(service.browser_comments, 'expire', side_effect=AssertionError),
              patch.object(self.store, 'comment_page', side_effect=AssertionError)):
            response = self.client.get('/api/works/' + work_id + '/comments/status')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['status']['total'], 0)
        self.assertNotIn('items', response.json())

    def test_comment_page_uses_one_attachment_select(self):
        work_id = '7000000000000000007'
        with self.store.connect() as db:
            db.executemany("INSERT INTO comments VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                           [(work_id, str(i), '', '', '', '', '', 0, 0, 0, '', '') for i in range(51)])
            db.executemany("INSERT INTO comment_assets(id,work_id,comment_id,kind,source_url,status) VALUES (?,?,?,?,?,?)",
                           [(str(i), work_id, str(i), 'image', 'private', 'saved') for i in range(51)])
            sql = []
            db.set_trace_callback(sql.append)
            items = self.store._comment_items(db, work_id, '', 0, 51)
        self.assertEqual(len(items), 51)
        self.assertEqual(self.store.comment_state(work_id)['total'], 51)
        self.assertEqual(items[0]['attachments'], [{'id': '0', 'kind': 'image', 'status': 'saved', 'error': ''}])
        self.assertEqual(sum('FROM comment_assets' in s for s in sql), 1)


if __name__ == '__main__':
    unittest.main()
