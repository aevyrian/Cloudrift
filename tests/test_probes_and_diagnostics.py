import sqlite3
import shutil
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from app.main import make_app
from app.playback import PlaybackCache
from test_sender_scopes import FakeCore, KEY


class ProbeTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.app = make_app(self.root / 'data', self.root / 'media', token=KEY, core=FakeCore())
        self.admin = {'Authorization': 'Bearer ' + KEY}

    def test_live_is_memory_only_and_health_keeps_legacy_shape(self):
        with TestClient(self.app) as client:
            health = client.get('/health')
            self.assertEqual(health.status_code, 200)
            self.assertEqual(set(health.json()), {'status', 'version', 'core_ready', 'worker_alive', 'queue_error'})
            with closing(sqlite3.connect(self.app.state.store.path)) as writer:
                writer.execute('BEGIN IMMEDIATE')
                self.assertEqual(client.get('/livez').status_code, 200)
                unready = client.get('/readyz')
                self.assertEqual(unready.status_code, 503)
                self.assertFalse(unready.json()['db_rw'])
                self.assertTrue(unready.json()['data_writable'])
        self.assertEqual(TestClient(self.app).get('/livez').status_code, 503)

    def test_readiness_degrades_optional_components_and_rejects_read_only_db(self):
        self.app.state.playback.hardware = False
        with TestClient(self.app) as client:
            deadline = time.monotonic() + 4
            while time.monotonic() < deadline:
                response = client.get('/readyz')
                if response.status_code == 200:
                    break
                time.sleep(.05)
            self.assertEqual(response.status_code, 200, response.text)
            self.assertTrue(response.json()['db_rw'])
            self.assertIn('vaapi', response.json()['degraded_components'])
            self.assertIn('legacy_index', response.json()['degraded_components'])
            store = self.app.state.store
            uri = store.path.as_uri() + '?mode=ro'
            connect = sqlite3.connect
            time.sleep(2.05)
            with patch('app.store.sqlite3.connect', side_effect=lambda path, *a, **kw:
                       connect(uri, timeout=kw.get('timeout', .15), uri=True)
                       if str(path).endswith('?mode=rw') else connect(path, *a, **kw)):
                response = client.get('/readyz')
            self.assertEqual(response.status_code, 503)
            self.assertFalse(response.json()['db_rw'])

    def test_diagnostics_is_admin_only_and_excludes_secrets(self):
        cookie = '='.join(('sessionid', 'syntheticPrivateCookieSecret; bogus=not-for-export'))
        self.app.state.store.set_setting('cookie', cookie)
        with TestClient(self.app) as client:
            self.assertEqual(client.get('/api/diagnostics').status_code, 401)
            sender = client.post('/api/auth/scoped-tokens', headers=self.admin,
                                 json={'name': 'synthetic sender', 'scope': 'sender'}).json()['token']
            self.assertEqual(client.get('/api/diagnostics', headers={'Authorization': 'Bearer ' + sender}).status_code, 403)
            response = client.get('/api/diagnostics', headers=self.admin)
            self.assertEqual(response.status_code, 200)
            self.assertIn('no-store', response.headers['cache-control'])
            self.assertIn('attachment', response.headers['content-disposition'])
            self.assertIn('maintenance', response.json()['loops'])
            for private in (cookie, 'syntheticPrivateCookieSecret', KEY, sender, str(self.root), 'synthetic sender'):
                self.assertNotIn(private, response.text)

    def test_vaapi_only_is_reported_without_vaapi_degradation(self):
        playback = self.app.state.playback
        playback.hardware = True
        playback.qsv_requested = False
        with patch.object(playback, '_probe_vaapi', new=AsyncMock(return_value=True)) as probe, TestClient(self.app) as client:
            diagnostics = client.get('/api/diagnostics', headers=self.admin).json()
            self.assertIs(diagnostics['capabilities'].get('vaapi'), True)
            self.assertIs(diagnostics['capabilities'].get('qsv'), False)
            self.assertNotIn('vaapi', diagnostics['degraded_components'])
            self.assertIn('qsv', diagnostics['degraded_components'])
            readiness = client.get('/readyz').json()['degraded_components']
            self.assertNotIn('vaapi', readiness)
            self.assertIn('qsv', readiness)
            probe.assert_awaited_once()

    def test_manual_resume_rechecks_the_data_mount_without_unpausing(self):
        store = self.app.state.store
        task = store.create_task('7000000000000000007', 'detail')
        store.pause_task(task['id'])
        guard = self.app.state.disk_guard
        url = f"/api/tasks/{task['id']}/resume"
        size = 20 * 1024 ** 3

        def usage(path):
            return shutil._ntuple_diskusage(size, 0, 0 if path == store.root else size // 2)

        with TestClient(self.app) as client:
            with patch.object(guard, '_usage_probe', new=usage):
                self.assertEqual(client.post(url, headers=self.admin).status_code, 409)
                self.assertEqual(store.task(task['id'])['pause_source'], 'manual')
            with patch.object(guard, '_usage_probe', return_value=shutil._ntuple_diskusage(size, 0, size // 2)):
                self.assertEqual(client.post(url, headers=self.admin).status_code, 200)

    def test_supervisor_restarts_failed_optional_loop(self):
        index = self.app.state.catalog_index
        original = index.sync_once
        attempts = []

        def sync():
            attempts.append(1)
            if len(attempts) == 1:
                raise RuntimeError('synthetic crash')
            return original()

        with patch.object(index, 'sync_once', side_effect=sync), TestClient(self.app) as client:
            deadline = time.monotonic() + 4
            while time.monotonic() < deadline:
                response = client.get('/livez')
                if response.status_code == 200 and response.json()['loops']['library_index']['restarts']:
                    break
                time.sleep(.03)
            self.assertEqual(response.status_code, 200)
            self.assertGreaterEqual(len(attempts), 2)


class PlaybackProbeTests(unittest.IsolatedAsyncioTestCase):
    async def test_standalone_cache_maintenance_does_not_start_diagnostics_encoder(self):
        with tempfile.TemporaryDirectory() as temporary:
            playback = PlaybackCache(Path(temporary) / 'cache')
            playback.hardware = True
            with patch.object(playback, '_probe_vaapi', new=AsyncMock(return_value=True)) as probe:
                try:
                    await playback.wait_index()
                    probe.assert_not_awaited()
                finally:
                    await playback.close()
