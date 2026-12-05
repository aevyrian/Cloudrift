import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from app.main import make_app
from tests.test_backend import FakeCore


class TaskReceiptTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        token = 'CloudriftTest!2'
        app = make_app(root / 'data', root / 'media', token=token, core=FakeCore(root / 'media'))
        self.addCleanup(app.state.media_lookup.close)
        self.client = TestClient(app, headers={'Authorization': f'Bearer {token}'})
        self.addCleanup(self.client.close)
        self.store = app.state.store
        self.disk = app.state.service.disk_guard
        disk = patch.object(self.disk, 'snapshot', return_value={'disk_low': False})
        self.disk_snapshot = disk.start()
        self.addCleanup(disk.stop)

    def response(self, method, path, **kwargs):
        response = self.client.request(method, path, **kwargs)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def detail(self, task):
        return self.response('GET', '/api/tasks/v2/' + task['id'])

    def task(self, number):
        return self.store.create_task(f'https://www.douyin.com/video/{7000000000000000000 + number}', 'detail')

    def test_check_reuses_normal_registration_without_claiming_subscription(self):
        url = 'https://www.douyin.com/user/cr2-test-author'
        ordinary = self.response('POST', '/api/tasks', json={'kind': 'auto', 'link': url, 'name': '合成作者'})
        author = self.response('POST', '/api/authors',
                               json={'url': url, 'name': '合成作者', 'frequency': 'three_days'})
        self.assertTrue(author['enabled'])
        start_stats = self.store.stats()
        start = self.detail(ordinary)
        checked = self.response('POST', '/api/authors/' + author['id'] + '/check')
        self.assertEqual(checked['id'], ordinary['id'])
        self.assertEqual(self.detail(checked), start)
        self.assertIsNone(checked['author_id'])
        self.assertIsNone(self.response('GET', '/api/tasks/' + checked['id'])['author_id'])
        with self.store.connect(read_only=True) as db:
            self.assertEqual([tuple(row) for row in db.execute(
                'SELECT id,author_id,subscription_origin,completed,total FROM tasks'
            )], [(ordinary['id'], None, 0, 0, 0)])
        filtered = self.response('GET', '/api/tasks/v2', params={'author_id': author['id']})
        self.assertEqual(filtered['items'], [])
        self.assertEqual(sum(filtered['bucket_counts'].values()), 0)
        self.assertEqual(self.store.stats(), start_stats)

    def test_expired_risk_control_still_needs_manual_resume_even_during_queue_cooldown(self):
        task = self.task(1)
        now = time.time()
        marker = 'cr2-secret'
        self.store.update_task(task['id'], status='rate_limited', message='风控未解除 Cookie: ' + 'sessionid=' + marker)
        self.store.set_setting('queue_rate_limit_until', now - 60)
        self.store.extend_queue_cooldown(now + 60)
        detail = self.detail(task)
        self.assertEqual((detail['display_state'], detail['display_label'], detail['pause_source']),
                         ('rate_limit_paused', '风控暂停', 'rate_limit'))
        self.assertIn('resume', detail['allowed_actions'])
        self.assertIn('风控未解除', detail['message'])
        self.assertNotIn(marker, detail['message'])
        self.assertGreater(detail['queue_resume_at'], now)
        self.assertIsNone(detail['auto_resume_at'])
        listed = self.response('GET', '/api/tasks/v2')['items'][0]
        self.assertIsNone(listed['auto_resume_at'])
        with patch('app.store.time.time', return_value=now + 61):
            self.assertIsNone(self.store.claim_task())
        self.assertEqual(self.store.task(task['id'])['status'], 'rate_limited')

    def test_auto_resume_only_for_eligible_queued_rows_and_future_gates(self):
        queued, scheduled, manual, confirm, limited, low_pause = (self.task(i) for i in range(1, 7))
        now = int(time.time())
        cool, retry = now + 120, now + 300
        self.store.extend_queue_cooldown(cool, rate_limited=True)
        self.store.pause_task(manual['id'])
        self.store.update_task(confirm['id'], status='awaiting_confirmation')
        self.store.update_task(limited['id'], status='rate_limited')
        self.store.update_task(low_pause['id'], status='downloading')
        self.store.pause_task(low_pause['id'], source='disk_low')
        with self.store.connect() as db:
            db.execute('UPDATE tasks SET retry_at=? WHERE id IN (?, ?, ?, ?, ?)',
                       (retry, scheduled['id'], manual['id'], confirm['id'], limited['id'], low_pause['id']))
        for task, deadline in ((queued, cool), (scheduled, retry), (manual, None), (confirm, None),
                               (limited, None), (low_pause, None)):
            with self.subTest(task=task['id']):
                self.assertEqual(self.detail(task)['auto_resume_at'], deadline)
        old = self.response('GET', '/api/tasks/v2')
        self.assertEqual({row['id']: row['auto_resume_at'] for row in old['items']},
                         {queued['id']: cool, scheduled['id']: retry, manual['id']: None,
                          confirm['id']: None, limited['id']: None, low_pause['id']: None})
        self.disk_snapshot.return_value = {'disk_low': True}
        self.assertIsNone(self.detail(scheduled)['auto_resume_at'])
        self.assertTrue(self.detail(scheduled)['disk_blocked'])
        self.assertEqual(self.detail(scheduled)['display_label'], '等待补跑')
        fresh = self.response('GET', '/api/tasks/v2', params={'since_version': old['version']})
        self.assertFalse(fresh['not_modified'])
        self.assertTrue(all(row['auto_resume_at'] is None for row in fresh['items']))
        self.assertEqual(fresh['bucket_counts'], old['bucket_counts'])
        self.disk_snapshot.return_value = {'disk_low': False}
        self.store.set_setting('queue_paused', True)
        self.assertIsNone(self.detail(scheduled)['auto_resume_at'])
        self.assertEqual(self.detail(scheduled)['pause_source'], 'global')
        self.store.set_setting('queue_paused', False)
        with patch('app.store.time.time', return_value=cool + 1):
            self.assertIsNone(self.detail(queued)['auto_resume_at'])
            self.assertEqual(self.store.claim_task()['id'], queued['id'])
            self.assertIsNone(self.store.claim_task())
        with patch('app.store.time.time', return_value=retry + 1):
            self.assertEqual(self.store.claim_task()['id'], scheduled['id'])

    def test_retry_returns_the_successor_without_relabeling_batch_applied_ids(self):
        original, next_task = (self.task(i) for i in (1, 2))
        self.store.update_task(original['id'], status='failed')
        with self.store.connect() as db:
            db.execute('UPDATE tasks SET link=? WHERE id=?', (original['link'], next_task['id']))
        reply = self.response('POST', '/api/tasks/' + original['id'] + '/retry')
        self.assertEqual(reply['id'], next_task['id'])
        selected = self.store.task(original['id'])
        frozen = self.response('POST', '/api/tasks/v2/batch/preview', json={
            'scope': 'selected', 'action': 'retry', 'items': [{'id': original['id'], 'version': selected['row_version']}],
        })
        reply = self.response('POST', '/api/tasks/v2/batch', json={
            'scope': 'selected', 'action': 'retry', 'preview_digest': frozen['preview_digest'],
            'items': [{'id': row['id'], 'version': row['version']} for row in frozen['items']],
        })
        self.assertEqual(reply['applied'], [original['id']])
        self.assertEqual(reply['retry_tasks'], [{'source_id': original['id'], 'task_id': next_task['id']}])
        self.assertEqual(self.store.stats()['tasks'], 2)
