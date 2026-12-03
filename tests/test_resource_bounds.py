import io
import logging
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from app.comment_accounts import AccountError
from app.comment_browser import BrowserCommentService, BrowserError
from app.store import Store
from tests.test_comment_fixtures import setup_comment_accounts

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'vendor/TikTokDownloader'))
from src.record import LoggerManager
from src.tools.console import ColorfulConsole


class ResourceBoundsTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def test_binding_limit_and_read_and_invalid_write_prune_expired_entries(self):
        store = Store(self.root)
        setup_comment_accounts(store)
        accounts = store.comment_accounts
        with patch('app.comment_accounts.time.time', return_value=time.time() + 601) as now:
            initial = [accounts.bind_start('secondary')['nonce'] for _ in range(128)]
            with self.assertRaises(AccountError) as full:
                accounts.bind_start('secondary')
            self.assertEqual(full.exception.status_code, 429)
            self.assertEqual(accounts.bind_view(initial[0])['status'], 'waiting')
            now.return_value += 600
            with self.assertRaises(AccountError) as old:
                accounts.bind_view(initial[0])
            self.assertEqual(old.exception.status_code, 404)
            self.assertEqual(len(accounts.bindings), 0)
            nonce = accounts.bind_start('secondary')['nonce']
            now.return_value += 600
            with self.assertRaises(AccountError):
                accounts.bind(nonce, 'invalid')
            self.assertFalse(accounts.bindings)

    def test_browser_start_and_direct_batch_registration_share_capacity(self):
        store = Store(self.root)
        setup_comment_accounts(store)
        service = BrowserCommentService(store)
        active_ids = [str(7000000000000000000 + i) for i in range(64)]
        manual, batch = '7111111111111111111', '7222222222222222222'
        with patch('app.comment_browser.time.time', return_value=100) as now:
            active = [service.start(work, 'save', 'secondary')['token'] for work in active_ids]
            with self.assertRaises(BrowserError) as full:
                service.start(manual, 'save', 'secondary')
            self.assertEqual(full.exception.status_code, 429)
            self.assertIsNone(store.comment_job(manual))
            job = store.comment_queue(batch, 'save', browser=True, account_role='secondary')
            service.sessions[job['token']] = {'work_id': batch, 'expires_at': 1300, 'batch_id': 'batch'}
            self.assertNotIn(job['token'], service.sessions)
            self.assertEqual(store.comment_job(batch)['operation'], 'interrupted')
            self.assertEqual(list(service.sessions), active)
            self.assertEqual(store.comment_job(active_ids[0])['operation'], 'browser')
            now.return_value = 1300
            direct = store.comment_queue(batch, 'continue', browser=True, account_role='secondary')
            service.sessions[direct['token']] = {'work_id': batch, 'expires_at': 2500, 'batch_id': 'batch'}
            self.assertEqual(list(service.sessions), [direct['token']])

    def test_rebuilt_logger_reuses_one_fixed_redacted_rotating_sink(self):
        console = ColorfulConsole(file=io.StringIO())
        sanitizer = lambda text: text.replace('fake canary', '[hidden]')
        a = LoggerManager(self.root, console, log_sanitizer=sanitizer)
        b = LoggerManager(self.root, console, log_sanitizer=sanitizer)
        self.addCleanup(a.close)
        self.addCleanup(b.close)
        a.run()
        a.run()
        b.run()
        self.assertEqual(len(a.log.handlers), 1)
        self.assertEqual(len(b.log.handlers), 1)
        handler = a.log.handlers[0]
        self.assertIs(handler, b.log.handlers[0])
        self.assertIsInstance(handler, logging.handlers.RotatingFileHandler)
        self.assertEqual((handler.maxBytes, handler.backupCount), (10 * 1024 * 1024, 5))
        a.info('once fake canary', output=False)
        self.assertEqual(Path(handler.baseFilename).read_text(encoding='utf-8-sig').count('once [hidden]'), 1)
        a.close()
        b.log.warning('still %s', 'fake canary')
        handler.maxBytes = 220
        for i in range(40):
            b.info(f'{i:02} fake canary ' + 'x' * 140, output=False)
        b.close()
        self.assertIsNone(handler.stream)
        self.assertEqual(a.log.handlers, [])
        self.assertEqual(b.log.handlers, [])
        files = sorted((self.root / 'Log').glob('*.log*'))
        self.assertEqual(len(files), 6)
        self.assertTrue(all('fake canary' not in path.read_text(encoding='utf-8-sig') for path in files))
        self.assertEqual(len(list((self.root / 'Log').glob('*.log'))), 1)
