import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from app.main import make_app
from app.store import Store
from app.security import AuthValidationError
from app.security_store import AuthConflictError
from tests.test_backend import FakeCore


class AdminKeyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def app(self, **kwargs):
        return make_app(self.root / "data", self.root / "media", core=FakeCore(self.root / "media"), **kwargs)

    @staticmethod
    def headers(key):
        return {"Authorization": f"Bearer {key}"}

    def test_first_setup_is_once_only_and_protects_existing_apis(self):
        with patch.dict(os.environ, {"APP_TOKEN": "", "APP_TOKEN_FILE": ""}), TestClient(self.app()) as client:
            self.assertEqual(client.get("/api/auth").json(), {"setup_required": True})
            self.assertEqual(client.get("/api/settings").status_code, 401)
            self.assertFalse((self.root / "data" / ".bootstrap_code").exists())
            for invalid in ("Ab!cD", "Ab!" + "c" * 18, "ab!cde", "AB!CDE", "Abcde1", "Ab!c D"):
                with self.subTest(invalid=invalid):
                    self.assertEqual(client.post("/api/auth/setup", json={"key": invalid}).status_code, 422)
            self.assertEqual(client.get("/api/auth").json(), {"setup_required": True})
            self.assertEqual(client.post("/api/auth/setup", json={"key": "Ab!cDe"}).status_code, 200)
            other = TestClient(client.app, client=("127.0.0.2", 50000))
            self.addCleanup(other.close)
            self.assertEqual(other.post("/api/auth/setup", json={"key": "Next-Key!8"}).status_code, 409)
            response = client.get("/api/settings", headers=self.headers("Ab!cDe"))
            self.assertEqual(response.status_code, 200)
            self.assertNotIn("script_token", response.json())
            self.assertNotIn("Ab!cDe", client.get("/api/auth").text)
            for asset in ("/style.css", "/app.js", "/favicon.svg"):
                self.assertEqual(client.get(asset).status_code, 200)
            self.assertIn("image/svg+xml", client.get("/favicon.svg").headers["content-type"])

    def test_existing_weak_key_migrates_without_lockout(self):
        store = Store(self.root / "data")
        with store.connect() as db:
            db.execute("INSERT INTO settings VALUES ('access_token', ?)", ('"old-generated-key"',))
            db.execute("INSERT INTO settings VALUES ('admin_key_set', 'true')")
        store.set_setting("cookie", "keep-cookie-private")
        store.save_work({"id": "1234567890123456789", "type": "图集"}, ["sample.jpg"])
        with patch.dict(os.environ, {"APP_TOKEN": "short", "APP_TOKEN_FILE": ""}), TestClient(self.app()) as client:
            self.assertEqual(client.get("/api/auth").json(), {"setup_required": False})
            first = self.headers("old-generated-key")
            self.assertEqual(client.get("/api/settings", headers=first).status_code, 200)
            self.assertEqual(client.post("/api/auth/setup", json={"key": "My-first-admin-_V9!7"}).status_code, 409)
            self.assertEqual(client.put("/api/auth/key", headers=first, json={"key": "My-first-admin-_V9!7"}).status_code, 200)
            self.assertEqual(client.get("/api/settings", headers=first).status_code, 401)
            self.assertEqual(store.setting("cookie"), "keep-cookie-private")
            self.assertIsNotNone(store.work("1234567890123456789"))
        with patch.dict(os.environ, {"APP_TOKEN": "", "APP_TOKEN_FILE": str(self.root / "unused")}):
            with TestClient(self.app()) as client:
                strong = self.headers("My-first-admin-_V9!7")
                self.assertEqual(client.get("/api/settings", headers=strong).status_code, 200)
        with patch.dict(os.environ, {"APP_TOKEN": "short", "APP_TOKEN_FILE": str(self.root / "unused")}):
            with self.assertRaises(AuthValidationError):
                self.app()

    def test_populated_legacy_database_without_admin_ignores_weak_preset(self):
        store = Store(self.root / "data")
        work_id = "1234567890123456789"
        store.save_work({"id": work_id, "type": "图集"}, ["sample.jpg"])
        with store.connect() as db:
            db.execute("DROP TABLE admin_credentials")
        with patch.dict(os.environ, {"APP_TOKEN": "short", "APP_TOKEN_FILE": ""}):
            with TestClient(self.app()) as client:
                self.assertEqual(client.get("/api/auth").json(), {"setup_required": True})
                self.assertEqual(client.get("/api/settings", headers=self.headers("short")).status_code, 401)
                key = "My-first-admin-_V9!7"
                self.assertEqual(client.post("/api/auth/setup", json={"key": key}).status_code, 200)
                self.assertEqual(client.get("/api/settings", headers=self.headers(key)).status_code, 200)
                self.assertIsNotNone(store.work(work_id))

    def test_weak_preset_is_rejected_for_empty_database_from_env_or_file(self):
        token_file = self.root / "preset"
        token_file.write_text("short", encoding="utf-8")
        for started in (False, True):
            if started:
                with patch.dict(os.environ, {"APP_TOKEN": "", "APP_TOKEN_FILE": ""}), TestClient(self.app()) as client:
                    self.assertTrue(client.get("/api/auth").json()["setup_required"])
            for env in ({"APP_TOKEN": "short", "APP_TOKEN_FILE": ""},
                        {"APP_TOKEN": "", "APP_TOKEN_FILE": str(token_file)}):
                with self.subTest(started=started, from_file=bool(env["APP_TOKEN_FILE"])), patch.dict(os.environ, env):
                    with self.assertRaises(AuthValidationError):
                        self.app()
            self.assertFalse((self.root / "data" / ".bootstrap_code").exists())

    def test_rotation_invalidates_old_key_and_survives_restart_and_env_seed(self):
        with patch.dict(os.environ, {"APP_TOKEN": "original-env-se_V9!7"}):
            with TestClient(self.app()) as client:
                self.assertFalse(client.get("/api/auth").json()["setup_required"])
                route = "/api/auth/key"
                self.assertEqual(client.put(route, json={"key": "replacement-adm_V9!7"}).status_code, 401)
                self.assertEqual(client.put(route, headers=self.headers("wrong-key"), json={"key": "replacement-adm_V9!7"}).status_code, 401)
                self.assertEqual(client.put(route, headers=self.headers("original-env-se_V9!7"), json={"key": "replacement-adm_V9!7"}).status_code, 200)
                self.assertEqual(client.get("/api/status", headers=self.headers("original-env-se_V9!7")).status_code, 401)
                self.assertEqual(client.get("/api/status", headers=self.headers("replacement-adm_V9!7")).status_code, 200)
            with TestClient(self.app()) as client:
                self.assertFalse(client.get("/api/auth").json()["setup_required"])
                self.assertEqual(client.get("/api/status", headers=self.headers("replacement-adm_V9!7")).status_code, 200)
                self.assertEqual(client.get("/api/status", headers=self.headers("original-env-se_V9!7")).status_code, 401)

    def test_only_one_initial_claim_wins_and_failed_write_keeps_old_key(self):
        store = Store(self.root / "data")
        security = store.security_store
        keys = ["first-admin-key_V9!7", "second-admin-ke_V9!7"]
        def setup(key):
            try:
                security.complete_setup(key)
            except AuthConflictError:
                return False
            return True
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(setup, keys))
        self.assertEqual(sum(results), 1)
        original = keys[results.index(True)]
        with store.connect() as db:
            db.execute("CREATE TRIGGER no_key_update BEFORE UPDATE ON admin_credentials BEGIN SELECT RAISE(ABORT, 'disk-write-test'); END")
        with self.assertRaises(Exception):
            security.rotate_admin_key(1, "replacement-adm_V9!7")
        self.assertEqual(security.verify_admin(original), 1)



if __name__ == "__main__":
    unittest.main()
