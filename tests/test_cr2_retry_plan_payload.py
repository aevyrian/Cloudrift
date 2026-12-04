"""Synthetic scheduler-to-API evidence for CR-2 workbench message tests."""
import asyncio
import json
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi.testclient import TestClient

from app.main import make_app
from app.store import BEIJING
from tests.test_backend import FakeCore


def capture():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        marker = 'synthetic-cr2-plan-marker'
        reason = '合成解析失败（应保留释义） Cookie: ' + 'sessionid=' + marker

        class BrokenCore(FakeCore):
            async def parse(self, *_args, **_kwargs):
                raise RuntimeError(reason)

        key = 'CloudriftTest!2'
        core = BrokenCore(root / 'media')
        app = make_app(root / 'data', root / 'media', token=key, core=core)
        service = app.state.service
        store = app.state.store
        disk = service.disk_guard
        capacity = 1 << 40
        space = SimpleNamespace(free=capacity, total=capacity)
        try:
            # Only disk usage and the parser are synthetic. The worker, store and API are real.
            with patch.object(disk, '_usage_probe', return_value=space), closing(
                TestClient(app, headers={'Authorization': f'Bearer {key}'})
            ) as client:
                def request(method, path, **kwargs):
                    response = client.request(method, path, **kwargs)
                    assert response.status_code == 200, response.text
                    return response.json()

                queued = request('POST', '/api/tasks', json={'kind': 'detail', 'link': '7000000000000000042'})
                task_id = queued['id']
                detail_path = f'/api/tasks/v2/{task_id}'
                task_path = f'/api/tasks/{task_id}'
                day = datetime.now(BEIJING).date()
                assert asyncio.run(service.process_one())
                persisted = store.task(task_id)
                deadline = persisted['retry_at']
                original = persisted['message']
                assert datetime.fromtimestamp(deadline, BEIJING).date() == day + timedelta(days=1)
                assert original.startswith('计划 ') and ' 自动补跑一次。原错误：' in original
                assert '合成解析失败（应保留释义）' in original and '[REDACTED]' in original and marker not in original
                assert not core.download_calls

                def snapshot(label, *, status, source, auto, disk_blocked=False, message=original):
                    page = request('GET', '/api/tasks/v2')
                    detail = request('GET', detail_path)
                    record, = page['items']
                    for row in (record, detail):
                        assert row['id'] == task_id and row['message'] == message, (label, row)
                        assert (row['status'], row['pause_source']) == (status, source), (label, row)
                        assert row['retry_at'] == deadline and row['auto_resume_at'] == auto, (label, row)
                        assert row['disk_blocked'] is disk_blocked, (label, row)
                    stored = store.task(task_id)
                    assert (stored['message'], stored['retry_at']) == (message, deadline), (label, stored)
                    return {'list': page, 'detail': detail}

                states = {}
                states['failed_then_scheduled'] = snapshot('scheduled', status='queued', source=None, auto=deadline)
                request('POST', task_path + '/pause')
                states['manual'] = snapshot('manual', status='paused', source='manual', auto=None)
                request('POST', task_path + '/resume')
                states['manual_resumed'] = snapshot('resumed', status='queued', source=None, auto=deadline)
                request('POST', '/api/queue/pause')
                states['global'] = snapshot('global', status='paused', source='global', auto=None)
                request('POST', '/api/queue/resume')
                snapshot('global resumed', status='queued', source=None, auto=deadline)

                space.free = 0
                assert not asyncio.run(service.process_one())
                states['disk_blocked'] = snapshot('disk blocked', status='queued', source=None, auto=None, disk_blocked=True)
                # Also model an in-flight row that still carries the plan when the worker records a disk pause.
                store.update_task(task_id, status='downloading')
                service.pending_disk_pause = task_id
                service._flush_disk_pause()
                states['disk_paused'] = snapshot('disk paused', status='paused', source='disk_low', auto=None)
                space.free = capacity
                assert asyncio.run(service.refresh_disk())
                states['disk_resumed'] = snapshot('disk resumed', status='queued', source=None, auto=deadline)
                request('POST', task_path + '/pause')
                ordinary = '普通解析错误：引用「计划 01-02 03:04 自动补跑一次。原错误：请自行核对」，不得改写这段。'
                store.update_task(task_id, message=ordinary)
                states['ordinary'] = snapshot('ordinary', status='paused', source='manual', auto=None, message=ordinary)
                return states
        finally:
            app.state.media_lookup.close()


class RetryPlanPayloadTests(unittest.TestCase):
    def test_real_retry_plan_payload_survives_worker_and_api_state_transitions(self):
        self.assertEqual(len(capture()), 8)


if __name__ == '__main__':
    print(json.dumps(capture(), ensure_ascii=False))
