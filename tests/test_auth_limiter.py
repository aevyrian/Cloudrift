from concurrent.futures import ThreadPoolExecutor
from threading import Event
from unittest import TestCase


class AuthLimiterTests(TestCase):
    def test_forwarded_chain_requires_trusted_peer_and_valid_chain(self):
        from app.auth_limiter import resolve_client_key

        cidrs = ('10.0.0.0/8',)
        self.assertEqual(resolve_client_key('192.0.2.2', '198.51.100.4', cidrs), '192.0.2.2')
        self.assertEqual(resolve_client_key('::ffff:10.0.0.2',
                                            '192.0.2.9, 198.51.100.4, 10.1.0.2', cidrs), '198.51.100.4')
        for chain in ('192.0.2.9, bad', ', 192.0.2.9', 'x' * 5000, 'fe80::1%eth0'):
            self.assertEqual(resolve_client_key('10.0.0.2', chain, cidrs), '10.0.0.2')
        self.assertEqual(resolve_client_key('2001:db8::f00', None), '2001:db8::/64')

    def test_setup_and_backoff_recover_with_monotonic_clock(self):
        from app.auth_limiter import AuthRateLimiter

        now = [10.0]
        limiter = AuthRateLimiter(clock=lambda: now[0])
        for _ in range(5):
            self.assertTrue(limiter.check('source', 'setup').allowed)
            limiter.record_failure('source', 'setup')
        denied = limiter.check('source', 'setup')
        self.assertFalse(denied.allowed)
        self.assertGreaterEqual(denied.retry_after, 2)
        self.assertLessEqual(denied.retry_after, 60)
        self.assertTrue(limiter.check('other', 'setup').allowed)
        now[0] += denied.retry_after
        self.assertTrue(limiter.check('source', 'setup').allowed)

    def test_category_and_cross_category_limits_count_successes_too(self):
        from app.auth_limiter import AuthRateLimiter

        limiter = AuthRateLimiter(clock=lambda: 0.0)
        for category, count in (('admin', 120), ('setup', 120), ('sender', 60)):
            for i in range(count):
                client = str(i)
                self.assertTrue(limiter.check(client, category).allowed)
                limiter.record_success(client, category)
            if count == 120:
                self.assertFalse(limiter.check('new', category).allowed)
        self.assertFalse(limiter.check('another', 'new-category').allowed)

    def test_full_source_table_shares_overflow_and_reclaims_idle_sources(self):
        from app.auth_limiter import AuthRateLimiter

        now = [0.0]
        limiter = AuthRateLimiter(clock=lambda: now[0], max_clients=1)
        self.assertTrue(limiter.check('fixed', 'setup').allowed)
        for _ in range(5):
            self.assertTrue(limiter.check('overflow1', 'setup').allowed)
        self.assertFalse(limiter.check('overflow2', 'setup').allowed)
        now[0] = 601.0
        self.assertTrue(limiter.check('overflow2', 'setup').allowed)
        self.assertEqual(len(limiter._sources), 1)

    def test_guard_hot_key_survives_cold_saturation_and_rotation_invalidates_it(self):
        from app.auth_limiter import AdminAuthGuard, AuthRateLimiter

        in_kdf = Event()
        release_kdf = Event()

        class Store:
            epoch = 1

            def current_admin_epoch(self):
                return self.epoch

            def verify_admin(self, key):
                if key == 'wrong':
                    in_kdf.set()
                    if not release_kdf.wait(3):
                        raise RuntimeError('test did not release slot')
                if key == 'good' and self.epoch == 1:
                    return 1
                return None

        store = Store()
        limiter = AuthRateLimiter(clock=lambda: 0.0)
        guard = AdminAuthGuard(store, bytes(32), limiter=limiter)
        self.assertEqual(guard.verify('good').admin_epoch, 1)
        with ThreadPoolExecutor(1) as worker:
            pending = worker.submit(guard.verify, 'wrong')
            try:
                self.assertTrue(in_kdf.wait(2))
                self.assertEqual(guard.verify('good').admin_epoch, 1)
                for _ in range(20):
                    self.assertGreaterEqual(guard.verify('other', client_key='busy-client').retry_after, 2)
                store.epoch = 2
                self.assertIsNone(guard.verify('good').admin_epoch)
            finally:
                release_kdf.set()
            self.assertIsNone(pending.result().admin_epoch)
        self.assertEqual(guard.verify('other', client_key='busy-client').retry_after, 0)
        self.assertIsNone(guard.verify('good').admin_epoch)
