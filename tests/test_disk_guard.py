import errno
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from app.disk_guard import DiskGuard, DiskLowError


MIB = 1024 ** 2


class DiskGuardTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.data = self.root / 'private-data'
        self.media = self.root / 'private-media'
        self.data.mkdir()
        self.media.mkdir()
        self.free = {self.data: 4000, self.media: 4000}
        env = patch.dict(os.environ, {f'APP_DISK_{label}_{level}_MIB': str(value)
                                     for label, low, resume in [('DATA', 512, 1024), ('MEDIA', 2048, 3072)]
                                     for level, value in [('LOW', low), ('RESUME', resume)]})
        env.start()
        self.addCleanup(env.stop)

    def probe(self, path):
        free = self.free[path]
        if isinstance(free, Exception):
            raise free
        return SimpleNamespace(total=10000 * MIB, free=free * MIB)

    def guard(self):
        return DiskGuard(self.data, self.media, usage_probe=self.probe)

    def test_cold_start_and_recovery_require_both_resume_levels(self):
        self.free[self.media] = 2800
        guard = self.guard()
        self.assertTrue(guard.snapshot()['disk_low'])
        with self.assertRaises(DiskLowError) as raised:
            guard.check_space('data')
        self.assertEqual((raised.exception.mount_label, raised.exception.required_mib), ('media', 3072))
        self.free[self.media] = 3072
        self.free[self.data] = 1023
        self.assertFalse(guard.can_resume())
        self.free[self.data] = 1024
        self.assertTrue(guard.can_resume())
        self.free[self.media] = 2048
        guard.check_space('media')
        self.free[self.media] = 2047
        with self.assertRaises(DiskLowError):
            guard.check_space('media')
        self.free[self.media] = 2800
        self.assertFalse(guard.can_resume())

    def test_probe_failure_exposes_no_paths_or_raw_error(self):
        guard = self.guard()
        self.free[self.data] = OSError(f'cannot read {self.data}')
        with self.assertRaises(DiskLowError) as raised:
            guard.check_space('media')
        error = raised.exception
        self.assertEqual((error.mount_label, error.reason_code, error.free_mib), ('data', 'probe_failed', None))
        snapshot = guard.snapshot()
        self.assertTrue(snapshot['disk_low'])
        self.assertIsNone(snapshot['data']['free_mib'])
        self.assertIsNotNone(snapshot['last_triggered_at'])
        self.assertNotIn('private-', repr(snapshot) + str(error))

    def test_same_volume_reservations_share_headroom_and_release_after_exception(self):
        guard = self.guard()
        with self.assertRaisesRegex(RuntimeError, 'body failure'):
            with guard.reserve('media', 1400 * MIB):
                with self.assertRaises(DiskLowError):
                    with guard.reserve('data', 553 * MIB):
                        self.fail('data borrowed already-reserved space from media')
                raise RuntimeError('body failure')
        self.assertTrue(guard.can_resume())
        with guard.reserve('data', 1000 * MIB):
            guard.check_space('media', 900 * MIB)

    def test_enospc_chain_and_windows_codes(self):
        guard = self.guard()
        for attribute, value in [('errno', errno.ENOSPC), ('errno', getattr(errno, 'EDQUOT', errno.ENOSPC)),
                                 ('winerror', 112), ('winerror', 39)]:
            error = OSError('private')
            setattr(error, attribute, value)
            wrapped = RuntimeError('wrapped')
            wrapped.__cause__ = error
            self.assertTrue(guard.is_enospc(wrapped))
            guard.record_write_space_error('data', wrapped)
            self.assertTrue(guard.snapshot()['disk_low'])
            self.assertTrue(guard.can_resume())
        self.assertFalse(guard.is_enospc(OSError(errno.EACCES, 'private')))
        guard.record_write_space_error('media', OSError(errno.EACCES, 'private'))
        self.assertFalse(guard.snapshot()['disk_low'])

    def test_rejects_invalid_watermarks(self):
        with patch.dict(os.environ, {'APP_DISK_DATA_RESUME_MIB': '511'}):
            with self.assertRaises(ValueError):
                self.guard()
