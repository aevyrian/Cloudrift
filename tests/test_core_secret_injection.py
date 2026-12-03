import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from curl_cffi.requests import Headers

from app.core import Core, scrub_legacy_core_settings_secrets
from app.cookie_sync import verify_cookie
from app.main import make_app
from app.net_guard import EgressDenied, EgressGateway, GuardedResponse


class RuntimeSecretsTests(unittest.TestCase):
    def test_legacy_scrub_respects_explicit_empty_and_never_restores_main_cookie(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            (path / "core").mkdir()
            files = [path / "core/settings.json", path / "settings.json"]
            for file in files:
                file.write_text(json.dumps({"cookie": "old", "proxy": "old", "twc_tiktok": "token", "chunk": 1024}))
            imported = scrub_legacy_core_settings_secrets(path, {"proxy": ""})
            self.assertEqual(imported, {"proxy": "", "twc_tiktok": "token"})
            for file in files:
                self.assertEqual(json.loads(file.read_text())["chunk"], 1024)
                self.assertNotIn("old", file.read_text())
                self.assertNotIn("token", file.read_text())
            self.assertCountEqual(path.rglob("*.json"), files)
            self.assertEqual(scrub_legacy_core_settings_secrets(path), {})

    def test_corrupt_json_does_not_leak_or_partially_scrub(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "core").mkdir()
            good = root / "core/settings.json"
            original = '{"proxy":"synthetic-not-for-output"}'
            good.write_text(original)
            (root / "settings.json").write_text('{"cookie":"hidden-corrupt-canary",')
            with self.assertRaisesRegex(RuntimeError, "^旧下载核心设置无法安全读取或清理$") as raised:
                scrub_legacy_core_settings_secrets(root)
            self.assertTrue(raised.exception.__suppress_context__)
            self.assertEqual(good.read_text(), original)


class EmbeddedSettingsTests(unittest.IsolatedAsyncioTestCase):
    async def test_invalid_legacy_proxy_never_leaves_a_direct_gateway_for_cookie_verification(self):
        for proxy, reason in (
            ({"http://": "socks5://8.8.4.4:1080"}, "proxy_invalid"),
            ({"https://": ""}, "proxy_invalid"),
            ({"https://": False}, "proxy_invalid"),
            ({"https://": "http://8.8.4.4:1080"}, "proxy_scheme_unsupported"),
            ("not-a-proxy", "proxy_scheme_unsupported"),
        ):
            with self.subTest(proxy=proxy), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                data = root / "data"
                data.mkdir()
                (data / "settings.json").write_text(json.dumps({"proxy": proxy}), encoding="utf-8")
                resolver = Mock(return_value=["8.8.8.8"])
                dialed = []

                @asynccontextmanager
                async def transport(hop):
                    dialed.append(hop)
                    yield GuardedResponse(200, Headers(), hop.target.url, b'{"status_code":0,"notice_count":[]}')

                core = Core(data, root / "media",
                            egress_gateway=EgressGateway(transport=transport, resolver=resolver))
                try:
                    with self.assertRaises(EgressDenied) as error:
                        await core.start()
                    self.assertEqual(error.exception.reason_code, reason)
                    self.assertFalse(core.egress_ready)
                    self.assertFalse(await verify_cookie("fixture=cookie", gateway=core.egress_gateway))
                    self.assertEqual(dialed, [])
                    resolver.assert_not_called()
                finally:
                    await core.close()

    async def test_app_persists_legacy_secrets_encrypted_before_scrub_and_reloads_them(self):
        proxy = "socks5://8.8.4.4:1080"
        values = {"proxy": proxy, "proxy_tiktok": "socks5://8.8.8.8:1080",
                  "cookie_tiktok": "sessionid=synthetic-tiktok", "twc_tiktok": "discard-me"}

        @asynccontextmanager
        async def transport(hop):
            yield GuardedResponse(200, Headers(), hop.target.url, b'{}')

        with tempfile.TemporaryDirectory() as temp, patch.dict("os.environ", {
            "APP_DATA_KEY": bytes(range(32)).hex(), "APP_DATA_KEY_FILE": "",
        }):
            root = Path(temp)
            data = root / "data"
            (data / "core").mkdir(parents=True)
            old = [data / "core/settings.json", data / "settings.json"]
            old[0].write_text(json.dumps(values), encoding="utf-8")
            old[1].write_text(json.dumps({"proxy": "ignored-old-proxy", "cookie": "ignored-cookie"}))
            apps = []
            try:
                for attempt in range(2):
                    app = make_app(data, root / "media", token="test-admin-key_V9!7")
                    apps.append(app)
                    store = app.state.store
                    core = app.state.service.core
                    core._injected_gateway = EgressGateway(transport=transport, resolver=lambda *_: ["8.8.8.8"])
                    if attempt == 0:
                        store.set_setting("twc_tiktok", "")
                        with patch.object(store.cipher, "encrypt_value", side_effect=OSError):
                            with self.assertRaises((OSError, RuntimeError)):
                                await core.start()
                        self.assertEqual(json.loads(old[0].read_text()), values)
                    await core.start()
                    self.assertEqual(core.egress_gateway._proxy.url, proxy)
                    expected = values | {"twc_tiktok": ""}
                    self.assertEqual(store.settings(*expected), expected)
                    with store.connect() as db:
                        raw = dict(db.execute("SELECT key,value FROM settings WHERE key != '_secret_encryption_sentinel'"))
                    for key in expected:
                        self.assertTrue(store.cipher.is_encrypted_envelope(raw[key]))
                    self.assertIsNone(store.setting("cookie"))
                    for file in old:
                        config = json.loads(file.read_text(encoding="utf-8-sig"))
                        self.assertTrue(all(config[key] == "" for key in (*values, "cookie")))
                    await core.close()
            finally:
                for app in apps:
                    await app.state.service.core.close()

    async def test_startup_injects_cookie_and_proxy_and_write_boundaries_keep_placeholders(self):
        cookie = "sessionid=fixture-secret-cookie; uifid=fixture-uifid"
        proxy = "socks5://fixture:credential%23part@8.8.4.4:1080"
        observed = []

        @asynccontextmanager
        async def transport(hop):
            observed.append(hop)
            yield GuardedResponse(200, Headers(), hop.target.url,
                                  b'{"status_code":0,"user":{"nickname":"fixture"}}')

        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            data = path / "data"
            data.mkdir()
            legacy = data / "settings.json"
            legacy.write_text(json.dumps({"proxy": proxy, "cookie": "must-not-return",
                                          "cookie_tiktok": "sessionid=fixture-tiktok",
                                          "twc_tiktok": "fixture-twc", "name_length": 92}))
            base_gateway = EgressGateway(transport=transport, resolver=lambda *_: ["8.8.8.8"])
            core = Core(data, path / "media", egress_gateway=base_gateway,
                        runtime_secrets_provider=lambda: {"cookie": cookie, "twc_tiktok": ""})
            try:
                await core.start()
                settings = core.app.settings
                params = core.app.parameter
                self.assertIsNotNone(await core.cookie_account(cookie))
                self.assertIsNone(base_gateway._proxy, "injected gateway must not be mutated")
                self.assertEqual({hop.proxy.url for hop in observed}, {proxy})
                self.assertEqual(observed[-1].headers["Cookie"], cookie)
                self.assertTrue(all("Cookie" not in hop.headers for hop in observed[:-1]))
                self.assertEqual(params.headers_tiktok["Cookie"], "sessionid=fixture-tiktok")
                self.assertEqual(params.twc_tiktok, "")
                self.assertEqual(json.loads(legacy.read_text(encoding="utf-8-sig"))["name_length"], 92)
                for key in settings.SECRET_KEYS:
                    self.assertEqual(params.get_settings_data()[key], "")
                    self.assertEqual(json.loads(legacy.read_text(encoding="utf-8-sig"))[key], "")
                    self.assertEqual(json.loads(settings.path.read_text(encoding="utf-8-sig"))[key], "")
                settings.update(SimpleNamespace(cookie=cookie, proxy=proxy, chunk=1024))
                repaired = settings.read()
                self.assertEqual(repaired["chunk"], 1024)
                self.assertTrue(all(repaired[key] == "" for key in settings.SECRET_KEYS))
                # Simulate the missing-field repair path on a legacy file, outside the writer itself.
                settings.path.write_text(json.dumps({"cookie": cookie, "proxy": proxy}), encoding="utf-8")
                self.assertTrue(all(settings.read()[key] == "" for key in settings.SECRET_KEYS))
                self.assertNotIn("fixture-secret-cookie", settings.path.read_text(encoding="utf-8-sig"))
                self.assertFalse(list(data.rglob("*.bak")))
                observed.clear()
                await core.start(cookie="", runtime_secrets={"proxy": ""})
                self.assertFalse(observed, "explicit clear must override legacy and provider credentials")
                self.assertIsNone(core.egress_gateway._proxy)
                self.assertFalse(core.app.parameter.headers.get("Cookie"))
            finally:
                await core.close()
