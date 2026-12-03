"""Administrator diagnostics from allowlisted local counters, never raw records."""
from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
import re
import sqlite3
import time
from typing import Protocol

from .redaction import SecretRegistry, redact_text
from .runtime_supervisor import RuntimeSupervisor


_UNAVAILABLE = "unavailable"
_TABLES = ("tasks", "works", "authors", "comments", "comment_jobs", "comment_assets",
           "comment_batches", "comment_batch_items", "favorites", "browse_history")
_TASK_STATES = ("queued", "parsing", "downloading", "awaiting_confirmation", "paused",
                "rate_limited", "completed", "failed", "cancelled", "interrupted")
_PAUSE_REASONS = ("global", "manual", "configuration", "disk_low", "recovery", "shutdown")
_LOOPS = ("download_queue", "author_scheduler", "comment_batches", "library_index")
_LOOP_STATES = ("starting", "running", "backing_off", "circuit_open", "stopped")
_LOOP_ERRORS = ("loop_exception", "loop_returned", "loop_cancelled", "heartbeat_timeout", "retry_timeout",
                "supervisor_failure")
_COMPONENTS = ("vaapi", "qsv", "legacy_index", "sidecar_index", "library_index")
_DEGRADED = ("unavailable", "degraded", "disabled", "unsupported")
_DISK_STATES = ("ok", "low", "critical", "paused", "recovering", "unavailable")
_VERSION = re.compile(r"[0-9]{1,6}\.[0-9]{1,6}\.[0-9]{1,6}(?:-(?:a|b|alpha|beta|rc|dev)(?:[.-]?[0-9]{1,6})?)?")


class _SnapshotSource(Protocol):
    def snapshot(self) -> Mapping[str, object]: ...


def _mapping(value) -> Mapping:
    return value if isinstance(value, Mapping) else {}


def _choice(value, allowed, default=_UNAVAILABLE):
    return value if type(value) is str and value in allowed else default


def _quantity(value, default=None):
    return value if type(value) in (int, float) and 0 <= value <= 2**63 - 1 else default


def _count(value, default=None):
    return _quantity(value, default) if type(value) is int else default


def _read_storage(db_path: str | Path, deadline: float) -> tuple[dict, dict | str, bool]:
    path = Path(db_path).absolute()

    def remaining() -> float:
        seconds = deadline - time.monotonic()
        if seconds <= 0:
            raise TimeoutError
        return seconds

    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=remaining())) as db:
        db.set_progress_handler(lambda: time.monotonic() >= deadline, 1000)
        db.execute("BEGIN")
        names = ",".join("?" for _ in (*_TABLES, "settings"))
        tables = {row[0] for row in db.execute(
            f"SELECT name FROM sqlite_schema WHERE type='table' AND name IN ({names})",
            (*_TABLES, "settings"),
        )}
        counts = {name: db.execute(f'SELECT COUNT(*) FROM "{name}"').fetchone()[0]
                  if name in tables else _UNAVAILABLE for name in _TABLES}
        statuses: dict | str = _UNAVAILABLE
        if "tasks" in tables:
            names = ",".join("?" for _ in _TASK_STATES)
            statuses = dict.fromkeys(_TASK_STATES, 0)
            statuses.update(db.execute(
                f"SELECT status, COUNT(*) FROM tasks WHERE status IN ({names}) GROUP BY status",
                _TASK_STATES,
            ))
        paused = ("settings" in tables and db.execute(
            "SELECT 1 FROM settings WHERE key='queue_paused' AND value='true'"
        ).fetchone() is not None)

    remaining()
    sqlite_bytes = path.stat().st_size
    try:
        wal_bytes = path.with_name(path.name + "-wal").stat().st_size
    except FileNotFoundError:
        wal_bytes = 0
    return {"status": "ok", "row_counts": counts, "sqlite_bytes": sqlite_bytes,
            "wal_bytes": wal_bytes}, statuses, paused


async def _bounded(action, timeout_s, *args):
    try:
        return await asyncio.wait_for(asyncio.to_thread(action, *args), timeout_s)
    except Exception:
        return None


def _loops_snapshot(supervisor: RuntimeSupervisor) -> tuple[dict, dict]:
    runtime = supervisor.liveness_snapshot()
    aliases, loops = {}, {}
    other = 0
    for name, values in _mapping(runtime.get("loops")).items():
        if name in _LOOPS:
            label = name
        else:
            other += 1
            label = f"custom_loop_{other}"
        aliases[name] = label
        values = _mapping(values)
        loops[label] = {
            "state": _choice(values.get("state"), _LOOP_STATES),
            "heartbeat_age_s": _quantity(values.get("heartbeat_age_s")),
            "restarts": _count(values.get("restarts"), 0),
            "error_code": _choice(values.get("error_code"), _LOOP_ERRORS, None),
        }
    degraded = {aliases[name]: "degraded" for name in _mapping(runtime.get("degraded_components"))
                if name in aliases}
    return loops, degraded


def _queue_snapshot(queue, default_counts: dict | str, default_paused: bool, disk_low: bool) -> dict:
    queue = _mapping(queue)
    counts = default_counts
    if isinstance(queue.get("status_counts"), Mapping):
        counts = {name: count for name in _TASK_STATES
                  if (count := _count(queue["status_counts"].get(name))) is not None}
    why = queue.get("pause_reason")
    if why is None:
        reason = "disk_low" if disk_low else "global" if default_paused else None
    else:
        reason = _choice(why, _PAUSE_REASONS)
    seconds = _quantity(queue.get("rate_limit_429_remaining_s"), 0)
    rate_limited = queue.get("rate_limit_429") is True or seconds > 0
    return {"status_counts": counts, "pause_reason": reason, "rate_limit_429": rate_limited,
            "rate_limit_429_remaining_s": seconds}


def _disk_snapshot(raw) -> dict | str:
    if not isinstance(raw, Mapping):
        return _UNAVAILABLE
    mounts = _mapping(raw.get("mounts", raw))
    result = {}
    for name in ("data", "media", "legacy"):
        mount = mounts.get(name)
        if not isinstance(mount, Mapping):
            continue
        available = _quantity(mount.get("available_mib", mount.get("free_mib")))
        total = _quantity(mount.get("total_mib"))
        level = mount.get("state")
        if level is None and available is not None and total is not None:
            low = _quantity(mount.get("low_mib"))
            resume = _quantity(mount.get("resume_mib"))
            if low is not None:
                level = ("low" if available < low else "recovering"
                         if raw.get("disk_low") is True and resume is not None and available < resume
                         else "ok")
        result[name] = {"available_mib": available, "total_mib": total,
                        "state": _choice(level, _DISK_STATES)}
    return result or _UNAVAILABLE


def _wal_snapshot(raw) -> dict | str:
    stats = _mapping(raw)
    busy = stats.get("busy")
    log = _count(stats.get("log_frames", stats.get("log_pages")))
    done = _count(stats.get("checkpointed_frames", stats.get("checkpointed_pages")))
    if type(busy) not in (int, bool) or busy not in (0, 1) or log is None or done is None:
        return _UNAVAILABLE
    return {"busy": int(busy), "log_frames": log, "checkpointed_frames": done}


def _redact_snapshot(value, registry):
    if isinstance(value, dict):
        return {key: _redact_snapshot(item, registry) for key, item in value.items()}
    return redact_text(value, registry=registry) if isinstance(value, str) else value


async def build_diagnostics_snapshot(
    *, version: str, started_at: float, supervisor: RuntimeSupervisor,
    queue: Mapping[str, object] | None = None, disk_guard: _SnapshotSource | None = None,
    db_path: str | Path | None = None, wal_checkpoint: Mapping[str, object] | _SnapshotSource | None = None,
    capabilities: Mapping[str, object] | None = None, degraded_components: Mapping[str, object] | None = None,
    registry: SecretRegistry | None = None, storage_timeout_s: float = 0.5,
    clock: Callable[[], float] = time.monotonic,
) -> dict:
    """Use monotonic start time and cached WAL stats from a mapping or WalMaintainer.

    Optional queue fields override DB counts and supplement the persisted manual pause.
    Set 429 telemetry explicitly: the store's regular pacing cooldown also uses queue_resume_at.
    """
    loops, degraded = _loops_snapshot(supervisor)

    async def read_database():
        if db_path is not None:
            return await _bounded(_read_storage, storage_timeout_s, db_path,
                                  time.monotonic() + storage_timeout_s)

    async def read_disk():
        if disk_guard is not None:
            return await _bounded(lambda: disk_guard.snapshot(), storage_timeout_s)

    async def read_wal():
        if wal_checkpoint is None or isinstance(wal_checkpoint, Mapping):
            return wal_checkpoint
        return await _bounded(lambda: wal_checkpoint.snapshot(), storage_timeout_s)

    storage_result, disk_raw, wal_raw = await asyncio.gather(read_database(), read_disk(), read_wal())
    if storage_result is None:
        storage = dict.fromkeys(("status", "row_counts", "sqlite_bytes", "wal_bytes"), _UNAVAILABLE)
        default_counts, default_paused = _UNAVAILABLE, False
    else:
        storage, default_counts, default_paused = storage_result
    storage["wal_checkpoint"] = _wal_snapshot(wal_raw)

    caps = {}
    for component in _COMPONENTS:
        value = _mapping(capabilities).get(component)
        if type(value) is bool:
            caps[component] = value
        elif (status := _choice(value, ("ready", "available", *_DEGRADED), None)) is not None:
            caps[component] = status
        reason = _mapping(degraded_components).get(component)
        if reason is False:
            degraded[component] = _UNAVAILABLE
        elif (status := _choice(reason, _DEGRADED, None)) is not None:
            degraded[component] = status

    snapshot = {
        "version": version if type(version) is str and _VERSION.fullmatch(version) else _UNAVAILABLE,
        "uptime_s": _quantity(max(0, clock() - started_at), 0),
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "loops": loops,
        "queue": _queue_snapshot(queue, default_counts, default_paused, _mapping(disk_raw).get("disk_low") is True),
        "disk": _disk_snapshot(disk_raw),
        "storage": storage,
        "capabilities": caps,
        "degraded_components": degraded,
    }
    return _redact_snapshot(snapshot, registry)

