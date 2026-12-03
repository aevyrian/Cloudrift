from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile
from unittest import TestCase


KEY = 'PrivateSample_93!Q3'
NEXT = 'DifferentKey_47!B'


class BootstrapTests(TestCase):
    def setUp(self):
        from app.security_store import SecurityStore

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = self.root / 'library.sqlite3'
        self.store = SecurityStore(self.db, self.root)

    def legacy(self, **values):
        db = sqlite3.connect(self.db)
        try:
            with db:
                db.execute('CREATE TABLE settings(key TEXT PRIMARY KEY, value TEXT NOT NULL)')
                db.executemany('INSERT INTO settings VALUES (?, ?)',
                               [(key, json.dumps(value)) for key, value in values.items()])
        finally:
            db.close()

    def test_weak_legacy_key_migrates_without_lockout_and_plaintext_rows_are_removed(self):
        self.legacy(access_token='old-key1', admin_key_set=True, other='keep')
        self.assertFalse(self.store.bootstrap(NEXT).setup_required)
        self.assertEqual(self.store.verify_admin('old-key1'), 1)
        self.assertIsNone(self.store.verify_admin(NEXT))
        db = sqlite3.connect(self.db)
        try:
            self.assertEqual(db.execute('SELECT key,value FROM settings').fetchall(), [('other', '"keep"')])
            version, salt, verifier = db.execute(
                'SELECT kdf_version,salt,verifier FROM admin_credentials').fetchone()
            self.assertEqual((version, len(salt), len(verifier)), (1, 16, 32))
            self.assertNotIn(b'old-key1', self.db.read_bytes())
        finally:
            db.close()

    def test_missing_legacy_credentials_fail_closed(self):
        from app.security import AuthStateCorruptedError

        self.legacy(admin_key_set=True)
        with self.assertRaises(AuthStateCorruptedError):
            self.store.bootstrap(KEY)
        self.assertFalse((self.root / '.bootstrap_code').exists())

    def test_setup_never_creates_or_uses_code_and_only_one_claim_wins(self):
        from app.security import AuthValidationError
        from app.security_store import AuthConflictError

        state = self.store.bootstrap()
        self.assertTrue(state.setup_required)
        obsolete_code = self.root / '.bootstrap_code'
        self.assertFalse(obsolete_code.exists())
        obsolete_code.write_bytes(b'obsolete fixture')
        self.assertEqual(self.store.bootstrap(), state)
        with self.assertRaises(AuthValidationError):
            self.store.complete_setup('bad key')
        self.assertTrue(self.store.is_setup_required())

        def complete(_):
            try:
                return self.store.complete_setup(KEY)
            except AuthConflictError:
                return 409

        with ThreadPoolExecutor(2) as workers:
            self.assertEqual(sorted(workers.map(complete, range(2))), [1, 409])
        self.assertEqual(obsolete_code.read_bytes(), b'obsolete fixture')
        self.assertEqual(self.store.verify_admin(KEY), 1)

    def test_admin_rotation_uses_cas_and_initialized_seed_cannot_be_replaced(self):
        from app.security import AuthStateCorruptedError
        from app.security_store import AuthConflictError

        self.assertEqual(self.store.bootstrap(KEY).admin_epoch, 1)
        self.assertEqual(self.store.rotate_admin_key(1, NEXT), 2)
        self.assertEqual(self.store.bootstrap(KEY).admin_epoch, 2)
        with self.assertRaises(AuthConflictError):
            self.store.rotate_admin_key(1, KEY)
        self.assertIsNone(self.store.verify_admin(KEY))
        self.assertEqual(self.store.verify_admin(NEXT), 2)
        (self.root / '.auth_seed').unlink()
        with self.assertRaises(AuthStateCorruptedError):
            self.store.bootstrap()

    def test_scoped_token_rotation_is_single_winner_and_revocation_is_final(self):
        from app.security_store import AuthConflictError, AuthNotFoundError

        self.store.bootstrap(KEY)
        row, token = self.store.create_scoped_token('Sender A')
        token_id = row['id']
        self.assertNotIn('secret_hash', row)
        self.assertNotIn(token.split('.')[1], repr(row))
        self.assertEqual(self.store.authenticate_scoped_token(token, now=100)['last_used_at'], 100)
        self.assertEqual(self.store.authenticate_scoped_token(token, now=159)['last_used_at'], 100)
        self.assertEqual(self.store.authenticate_scoped_token(token, now=160)['last_used_at'], 160)

        def rotate(_):
            try:
                return self.store.rotate_scoped_token(token_id)
            except AuthConflictError:
                return None

        with ThreadPoolExecutor(2) as workers:
            winners = [item for item in workers.map(rotate, range(2)) if item is not None]
        self.assertEqual(len(winners), 1)
        new_row, new_token = winners[0]
        self.assertIsNone(self.store.authenticate_scoped_token(token, now=221))
        self.assertIsNotNone(self.store.authenticate_scoped_token(new_token))
        items, offset = self.store.list_scoped_tokens(limit=1)
        self.assertEqual((len(items), offset), (1, 1))
        self.assertNotIn('secret_hash', items[0])
        self.assertTrue(self.store.revoke_scoped_token(new_row['id']))
        self.assertFalse(self.store.revoke_scoped_token(new_row['id']))
        self.assertIsNone(self.store.authenticate_scoped_token(new_token))
        with self.assertRaises(AuthNotFoundError):
            self.store.rotate_scoped_token('unknown')
        for name in ('', 'x' * 65, 'bad\nname', 'bad\u202ename'):
            with self.subTest(name=name), self.assertRaises(ValueError):
                self.store.create_scoped_token(name)


class SecurityPrimitiveTests(TestCase):
    def test_strong_key_and_preset_preserve_exact_bytes(self):
        from app.security import load_preset_admin_token, validate_admin_key

        for key in ('Ab!cDe', 'Aa!Aa!', 'Ab!' + 'c' * 17, KEY):
            with self.subTest(key=key):
                self.assertEqual(validate_admin_key(key), key)
        for key in ('Ab!cD', 'Ab!' + 'c' * 18, 'ab!cde', 'AB!CDE', 'Abcde1', 'Ab!c D',
                    'Ab!cDe\n', 'Ab！cDe'):
            with self.subTest(key=key), self.assertRaises(ValueError):
                validate_admin_key(key)
        with tempfile.TemporaryDirectory() as temp:
            file = Path(temp) / 'preset'
            file.write_bytes(KEY.encode() + b'\r\n')
            self.assertEqual(load_preset_admin_token(None, str(file)), KEY)
            self.assertEqual(load_preset_admin_token('', str(file)), KEY)
            with self.assertRaises(ValueError) as error:
                load_preset_admin_token(KEY, str(file))
            self.assertNotIn(KEY, str(error.exception))
            file.write_bytes(KEY.encode() + b'\r\n\n')
            with self.assertRaises(ValueError):
                load_preset_admin_token(None, str(file))
            file.write_bytes(b'x' * 4097)
            with self.assertRaises(ValueError):
                load_preset_admin_token(None, str(file))

    def test_empty_preset_file_is_invalid_not_unconfigured(self):
        from app.security import load_preset_admin_token

        self.assertIsNone(load_preset_admin_token('', ''))
        with tempfile.TemporaryDirectory() as temp:
            file = Path(temp) / 'empty-preset'
            for content in (b'', b'\n', b'\r\n'):
                file.write_bytes(content)
                with self.subTest(content=content), self.assertRaises(ValueError):
                    load_preset_admin_token(None, str(file))

    def test_private_files_are_exclusive_bounded_and_reject_bad_state(self):
        from app.security import (
            AuthStateCorruptedError, ensure_auth_seed, read_private_secret_file,
            write_private_secret_file,
        )

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            path = root / 'secret'
            write_private_secret_file(path, b'abc', exclusive=True)
            if os.name != 'nt':
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
                path.chmod(0o644)
                with self.assertRaises(AuthStateCorruptedError):
                    read_private_secret_file(path)
                path.chmod(0o600)
            with self.assertRaises(FileExistsError):
                write_private_secret_file(path, b'new', exclusive=True)
            self.assertEqual(read_private_secret_file(path), b'abc')
            with self.assertRaises(AuthStateCorruptedError):
                read_private_secret_file(path, max_bytes=2)
            write_private_secret_file(path, b'replaced')
            self.assertEqual(read_private_secret_file(path), b'replaced')
            seed = ensure_auth_seed(root)
            self.assertEqual(len(seed), 32)
            self.assertEqual(ensure_auth_seed(root), seed)
            write_private_secret_file(root / '.auth_seed', b'broken')
            with self.assertRaises(AuthStateCorruptedError):
                ensure_auth_seed(root)

    def test_private_read_rejects_broadened_acl_or_symlink(self):
        from app.security import AuthStateCorruptedError, read_private_secret_file, write_private_secret_file

        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'secret'
            write_private_secret_file(path, b'private')
            if os.name == 'nt':
                icacls = Path(os.environ['SystemRoot']) / 'System32' / 'icacls.exe'
                subprocess.run([str(icacls), str(path), '/grant', '*S-1-1-0:R'],
                               check=True, capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW)
                with self.assertRaises(AuthStateCorruptedError):
                    read_private_secret_file(path)
            else:
                link = path.with_name('redirect')
                link.symlink_to(path)
                with self.assertRaises(AuthStateCorruptedError):
                    read_private_secret_file(link)
                with self.assertRaises(AuthStateCorruptedError):
                    write_private_secret_file(link, b'changed')
                self.assertEqual(read_private_secret_file(path), b'private')

    def test_concurrent_seed_creation_publishes_one_complete_value(self):
        from app.security import ensure_auth_seed

        with tempfile.TemporaryDirectory() as temp, ThreadPoolExecutor(8) as workers:
            seeds = list(workers.map(lambda _: ensure_auth_seed(Path(temp)), range(8)))
            self.assertEqual(len(set(seeds)), 1)
            self.assertEqual(len(seeds[0]), 32)
            self.assertEqual([path.name for path in Path(temp).iterdir()], ['.auth_seed'])

    def test_kdf_version_comparison_purpose_separation_and_scoped_format(self):
        from app.security import (
            Principal, derive_purpose_key, generate_scoped_token, hash_admin_key,
            hash_scoped_secret, make_display_prefix, parse_scoped_token, verify_admin_key,
            verify_scoped_secret,
        )

        version, salt, verifier = hash_admin_key(KEY)
        self.assertTrue(verify_admin_key(KEY, version, salt, verifier))
        self.assertFalse(verify_admin_key(KEY, 2, salt, verifier))
        self.assertFalse(verify_admin_key(NEXT, version, salt, verifier))
        self.assertNotEqual(hash_admin_key(KEY)[1], salt)
        seed = bytes(32)
        keys = [derive_purpose_key(seed, 'media/v1', 1),
                derive_purpose_key(seed, 'media/v1', 2),
                derive_purpose_key(seed, 'admin-cache/v1', 1)]
        self.assertEqual(len(set(keys)), 3)
        raw = generate_scoped_token()
        token_id, secret = parse_scoped_token(raw)
        self.assertRegex(token_id, r'^[a-f0-9]{32}$')
        self.assertEqual(len(secret), 43)
        self.assertIsNone(parse_scoped_token(raw + '='))
        self.assertNotIn(secret, make_display_prefix(raw))
        digest = hash_scoped_secret(token_id, secret)
        self.assertTrue(verify_scoped_secret(token_id, secret, digest))
        self.assertFalse(verify_scoped_secret('0' * 32, secret, digest))
        self.assertTrue(Principal('admin', 1).is_admin)
        self.assertTrue(Principal('sender', 1, token_id, frozenset({'sender'})).has_scope('sender'))
        self.assertFalse(Principal('sender', 1).has_scope('admin'))
