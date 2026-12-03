import base64
import json
import sqlite3
import tempfile
import unittest
import warnings
from contextlib import closing
from pathlib import Path

from app.secret_settings import (
    DataKeyConfigError, SECRET_ENCRYPTION_SENTINEL, SecretDecryptionError,
    SettingsCipher, load_data_key, migrate_settings_table,
)
from tools.rotate_data_key import rotate_data_key
from app.store import Store


KEY = bytes(range(32)).hex()
NEW_KEY = bytes(range(1, 33)).hex()


class SettingsEncryptionTests(unittest.TestCase):
    def setUp(self):
        self.cipher = SettingsCipher(load_data_key(KEY, None))
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.execute("CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)")

    def test_key_loading_strict_and_repr_safe(self):
        raw = bytes(range(32))
        with tempfile.TemporaryDirectory() as directory:
            file = Path(directory) / "key"
            file.write_bytes(KEY.encode() + b"\r\n")
            config = load_data_key(None, str(file))
            file.write_bytes(KEY.encode() + b"\n")
            self.assertEqual(load_data_key(None, str(file)), config)
            self.assertEqual(config, load_data_key(base64.b64encode(raw).decode(), None))
            self.assertEqual(config, load_data_key(base64.urlsafe_b64encode(raw).decode().rstrip("="), None))
            self.assertNotIn(KEY, repr(config))
            for bad in (KEY + " ", "", "bad", KEY + "\n"):
                with self.assertRaises(DataKeyConfigError):
                    load_data_key(bad, None)
            with self.assertRaises(DataKeyConfigError):
                load_data_key(KEY, str(file))
            file.write_bytes(KEY.encode() + b"\n\n")
            with self.assertRaises(DataKeyConfigError):
                load_data_key(None, str(file))

    def test_envelope_authentication_and_plaintext_compatibility(self):
        raw = '"synthetic cookie"'
        stored = self.cipher.encrypt_value("cookie", raw)
        self.assertTrue(self.cipher.is_encrypted_envelope(stored))
        self.assertNotIn(raw, stored)
        self.assertNotEqual(stored, self.cipher.encrypt_value("cookie", raw))
        self.assertEqual(self.cipher.decrypt_value("cookie", stored), raw)
        self.assertEqual(self.cipher.decrypt_value("cookie", raw), raw)
        obj = json.loads(stored)
        obj["v"] = 999
        for cipher, field, value in (
            (self.cipher, "proxy", stored), (self.cipher, "cookie", json.dumps(obj)),
            (self.cipher, "cookie", stored[:-1]),
            (SettingsCipher(load_data_key(NEW_KEY, None)), "cookie", stored),
        ):
            with self.assertRaises(SecretDecryptionError):
                cipher.decrypt_value(field, value)

    def test_migration_and_sentinel_with_no_credentials(self):
        self.db.executemany("INSERT INTO settings VALUES (?, ?)", [("cookie", '""'), ("access_token", '"fixture"')])
        self.db.commit()
        migrate_settings_table(self.db, self.cipher)
        rows = dict(self.db.execute("SELECT key, value FROM settings"))
        self.assertEqual(rows["access_token"], '"fixture"')
        self.assertEqual(self.cipher.decrypt_value("cookie", rows["cookie"]), '""')
        self.db.execute("DELETE FROM settings WHERE key='cookie'")
        self.db.commit()
        with self.assertRaises(DataKeyConfigError):
            migrate_settings_table(self.db, None)
        with self.assertRaises(SecretDecryptionError):
            migrate_settings_table(self.db, SettingsCipher(load_data_key(NEW_KEY, None)))
        self.cipher.verify_sentinel(rows[SECRET_ENCRYPTION_SENTINEL])

    def test_nested_migration_does_not_commit_caller(self):
        self.db.execute("INSERT INTO settings VALUES ('cookie', 'fixture')")
        migrate_settings_table(self.db, self.cipher)
        self.assertTrue(self.db.in_transaction)
        self.db.rollback()
        self.assertEqual(list(self.db.execute("SELECT * FROM settings")), [])

    def test_store_migration_scrubs_database_and_live_wal(self):
        current = "synthetic-current-canary-7322b3771f154040"
        historical = "synthetic-historical-canary-085f5a3619734a49"
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "library.sqlite3"
            wal = path.with_name(path.name + "-wal")
            with closing(sqlite3.connect(path)) as keeper:
                keeper.execute("PRAGMA journal_mode=WAL")
                keeper.execute("PRAGMA secure_delete=OFF")
                keeper.execute("CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
                keeper.execute("INSERT INTO settings VALUES ('cookie', ?)", (json.dumps(historical * 200),))
                keeper.commit()
                keeper.execute("UPDATE settings SET value=? WHERE key='cookie'", (json.dumps(current),))
                keeper.commit()
                keeper.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                self.assertIn(historical.encode(), path.read_bytes())
                self.assertIn(current.encode(), path.read_bytes())
                keeper.execute("INSERT INTO settings VALUES ('proxy', ?)", (json.dumps(current + "-wal"),))
                keeper.commit()
                self.assertIn(current.encode(), wal.read_bytes())

                store = Store(tmp, cipher=self.cipher)
                self.assertEqual(store.setting("cookie"), current)
                self.assertEqual(store.setting("proxy"), current + "-wal")
                for disk in (path, wal):
                    raw = disk.read_bytes()
                    self.assertNotIn(current.encode(), raw)
                    self.assertNotIn(historical.encode(), raw)
                self.assertEqual(wal.stat().st_size, 0)

    def test_compat_mode_keeps_legacy_value(self):
        self.db.execute("INSERT INTO settings VALUES ('cookie', 'fixture')")
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            migrate_settings_table(self.db, None)
        self.assertEqual(self.db.execute("SELECT value FROM settings").fetchone()[0], "fixture")

    def test_rotation_rolls_back_and_reseals(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "settings.sqlite3"
            connection = sqlite3.connect(path)
            self.addCleanup(connection.close)
            connection.execute("CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            connection.executemany("INSERT INTO settings VALUES (?, ?)", [("cookie", "fixture"), ("proxy", "")])
            connection.commit()
            migrate_settings_table(connection, self.cipher)
            corrupt = dict(connection.execute("SELECT * FROM settings"))["cookie"][:-1]
            connection.execute("UPDATE settings SET value=? WHERE key='proxy'", (corrupt,))
            connection.commit()
            before = dict(connection.execute("SELECT * FROM settings"))
            new = SettingsCipher(load_data_key(NEW_KEY, None))
            with self.assertRaises(SecretDecryptionError):
                rotate_data_key(path, self.cipher, new)
            self.assertEqual(before, dict(connection.execute("SELECT * FROM settings")))
            connection.execute("DELETE FROM settings WHERE key='proxy'")
            connection.commit()
            rotate_data_key(path, self.cipher, new)
            after = dict(connection.execute("SELECT * FROM settings"))
            self.assertEqual(new.decrypt_value("cookie", after["cookie"]), "fixture")
            new.verify_sentinel(after[SECRET_ENCRYPTION_SENTINEL])
            with self.assertRaises(SecretDecryptionError):
                self.cipher.verify_sentinel(after[SECRET_ENCRYPTION_SENTINEL])
            connection.close()
