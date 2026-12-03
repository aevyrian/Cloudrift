import asyncio
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import patch

from app.diagnostics import build_diagnostics_snapshot
from app.redaction import REDACTED, SecretRegistry
from app.runtime_supervisor import RuntimeSupervisor


class DiagnosticsTests(unittest.IsolatedAsyncioTestCase):
    async def test_real_sqlite_reports_only_allowlisted_counts_and_does_not_checkpoint(self):
        with tempfile.TemporaryDirectory() as directory:
            db_path = Path(directory) / "private-library.sqlite3"
            db = sqlite3.connect(db_path)
            try:
                db.execute("PRAGMA journal_mode=WAL")
                db.executescript("""
                    CREATE TABLE tasks (status TEXT);
                    INSERT INTO tasks VALUES ('queued'),('queued'),('rate_limited'),('SECRET');
                    CREATE TABLE works (id TEXT);
                    INSERT INTO works VALUES ('https://should-not-appear/works/secret');
                    CREATE TABLE settings (key TEXT,value TEXT);
                    INSERT INTO settings VALUES ('queue_paused','true'),('token','hidden');
                    CREATE TABLE admin_credentials (token TEXT);
                    INSERT INTO admin_credentials VALUES ('private-admin');
                """)
                wal_path = db_path.with_name(db_path.name + "-wal")
                before_wal = wal_path.read_bytes()
                before_db = db_path.read_bytes()
                snapshot = await build_diagnostics_snapshot(
                    version="1.4.13", started_at=2, clock=lambda: 11,
                    supervisor=RuntimeSupervisor(), db_path=db_path,
                    wal_checkpoint={"busy": 0, "log_frames": 14, "checkpointed_frames": 6},
                )
                self.assertEqual(snapshot["version"], "1.4.13")
                self.assertEqual(snapshot["uptime_s"], 9)
                self.assertTrue(snapshot["generated_at"].endswith("+00:00"))
                self.assertEqual(snapshot["storage"]["row_counts"]["tasks"], 4)
                self.assertEqual(snapshot["storage"]["row_counts"]["works"], 1)
                self.assertNotIn("settings", snapshot["storage"]["row_counts"])
                self.assertNotIn("admin_credentials", snapshot["storage"]["row_counts"])
                self.assertEqual(snapshot["storage"]["sqlite_bytes"], len(before_db))
                self.assertEqual(snapshot["storage"]["wal_bytes"], len(before_wal))
                self.assertEqual(snapshot["storage"]["wal_checkpoint"],
                                 {"busy": 0, "log_frames": 14, "checkpointed_frames": 6})
                self.assertEqual(snapshot["queue"]["status_counts"]["queued"], 2)
                self.assertEqual(snapshot["queue"]["status_counts"]["rate_limited"], 1)
                self.assertNotIn("SECRET", snapshot["queue"]["status_counts"])
                self.assertEqual(snapshot["queue"]["pause_reason"], "global")
                self.assertFalse(snapshot["queue"]["rate_limit_429"])
                self.assertEqual(wal_path.read_bytes(), before_wal)
                self.assertEqual(db_path.read_bytes(), before_db)
            finally:
                db.close()

    async def test_every_input_section_enforces_field_and_value_allowlists(self):
        admin = "hiddenAdmin"
        cookie = "=".join(("ttwid", "private-cookie"))
        sender = "senderOpaqueToken"
        proxy = "socks5://" + ":".join(("alice", "proxy-password")) + "@server.example:555"
        path = r"C:\NAS\private-project"
        url = "https://example.com/private"
        payloads = [admin, cookie, sender, proxy, path, url]
        supervisor = RuntimeSupervisor(sleep=lambda _: asyncio.Future())

        async def crash(_):
            raise RuntimeError(" | ".join(payloads))

        supervisor.register("download_queue", crash)
        supervisor.register(sender, crash, critical=False)
        supervisor.start()
        self.addAsyncCleanup(supervisor.stop)
        await asyncio.sleep(0)

        class Disk:
            def snapshot(self):
                return {"mounts": {
                    "data": {"available_mib": 100, "total_mib": 256, "state": "low", "path": path},
                    "media": {"available_mib": 20, "total_mib": 512, "state": proxy, "mountpoint": url},
                    path: {"available_mib": 999, "total_mib": 9000, "state": "ok"},
                }, "error": admin}

        snapshot = await build_diagnostics_snapshot(
            version=admin, started_at=0, supervisor=supervisor, disk_guard=Disk(),
            db_path=path, queue={
                "status_counts": {"queued": 7, "failed": sender, url: 123},
                "pause_reason": cookie, "rate_limit_429": True, "rate_limit_429_remaining_s": 10.5,
                "error": proxy,
            },
            wal_checkpoint={"busy": 1, "log_frames": url, "checkpointed_frames": 1, "path": path},
            capabilities={"vaapi": True, "legacy_index": url, sender: True},
            degraded_components={"sidecar_index": "degraded", "vaapi": proxy, path: "degraded"},
        )
        self.assertEqual(set(snapshot), {"version", "uptime_s", "generated_at", "loops", "queue",
                                        "disk", "storage", "capabilities", "degraded_components"})
        text = json.dumps(snapshot).lower()
        for payload in payloads + ["private-cookie", "proxy-password", "example.com", "private-project"]:
            self.assertNotIn(payload.lower(), text)
        self.assertEqual(set(snapshot["loops"]), {"download_queue", "custom_loop_1"})
        self.assertEqual(snapshot["loops"]["download_queue"]["error_code"], "loop_exception")
        self.assertEqual(snapshot["queue"]["pause_reason"], "unavailable")
        self.assertEqual(snapshot["queue"]["status_counts"]["queued"], 7)
        self.assertNotIn("failed", snapshot["queue"]["status_counts"])
        self.assertEqual(snapshot["queue"]["rate_limit_429_remaining_s"], 10.5)
        self.assertEqual(snapshot["disk"], {
            "data": {"available_mib": 100, "total_mib": 256, "state": "low"},
            "media": {"available_mib": 20, "total_mib": 512, "state": "unavailable"},
        })
        self.assertEqual(snapshot["storage"]["wal_checkpoint"], "unavailable")
        self.assertEqual(snapshot["capabilities"], {"vaapi": True})
        self.assertEqual(snapshot["degraded_components"],
                         {"sidecar_index": "degraded", "custom_loop_1": "degraded"})

    async def test_disk_and_cached_maintenance_details_match_actual_snapshot_shapes(self):
        class Disk:
            def snapshot(self):
                return {"disk_low": True, "last_triggered_at": 17000,
                        "data": {"free_mib": 400, "total_mib": 10240, "low_mib": 512, "resume_mib": 1024},
                        "media": {"free_mib": 2600, "total_mib": 20480, "low_mib": 2048, "resume_mib": 3072}}

        class Wal:
            checkpoint_called = False

            def checkpoint(self):
                self.checkpoint_called = True
                return self.snapshot()

            def snapshot(self):
                return {"log_pages": 23, "checkpointed_pages": 17, "busy": False,
                        "last_run_at": 17001, "raw_error": "hidden"}

        wal = Wal()
        options = dict(version="1.2.3", started_at=0, supervisor=RuntimeSupervisor(), disk_guard=Disk())
        snapshot = await build_diagnostics_snapshot(**options, wal_checkpoint=wal)
        self.assertEqual(snapshot["queue"]["pause_reason"], "disk_low")
        self.assertEqual(snapshot["disk"]["data"]["state"], "low")
        self.assertEqual(snapshot["disk"]["media"]["state"], "recovering")
        self.assertEqual(snapshot["storage"]["wal_checkpoint"],
                         {"busy": 0, "log_frames": 23, "checkpointed_frames": 17})
        rejected = await build_diagnostics_snapshot(**options, wal_checkpoint=wal.checkpoint)
        self.assertFalse(wal.checkpoint_called)
        self.assertEqual(rejected["storage"]["wal_checkpoint"], "unavailable")
    async def test_redaction_registry_is_applied_after_whitelist(self):
        registry = SecretRegistry()
        registry.replace(secrets=["1.2.3"])
        snapshot = await build_diagnostics_snapshot(
            version="1.2.3", started_at=0, supervisor=RuntimeSupervisor(), registry=registry,
        )
        self.assertEqual(snapshot["version"], REDACTED)
        self.assertEqual(snapshot["storage"]["wal_checkpoint"], "unavailable")

    async def test_storage_timeout_returns_without_waiting_for_sqlite_worker(self):
        release = threading.Event()
        finished = threading.Event()

        def slow(*_args):
            try:
                release.wait(2)
                raise RuntimeError("Cookie=opaque")
            finally:
                finished.set()

        with patch("app.diagnostics._read_storage", side_effect=slow):
            try:
                snapshot = await asyncio.wait_for(build_diagnostics_snapshot(
                    version="1.2.3", started_at=0, supervisor=RuntimeSupervisor(),
                    db_path="unused.sqlite3", storage_timeout_s=.02,
                ), timeout=.8)
                self.assertEqual(snapshot["storage"]["status"], "unavailable")
                self.assertEqual(snapshot["storage"]["row_counts"], "unavailable")
                self.assertEqual(snapshot["queue"]["status_counts"], "unavailable")
                self.assertFalse(finished.is_set())
            finally:
                release.set()

