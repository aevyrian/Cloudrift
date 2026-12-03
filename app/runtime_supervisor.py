"""In-process loop supervision and bounded lifecycle helpers."""
from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
import math
import os
import re
import threading
import time


Probe = Callable[[], Awaitable[Mapping[str, object]]]
LoopFactory = Callable[["LoopHandle"], Awaitable[None]]
ShutdownAction = Callable[[], Awaitable[None]]
_REQUIRED = ("db_rw", "data_writable", "media_writable", "recovery_done", "core_ready")
_OPTIONAL = ("legacy_index", "vaapi", "qsv", "sidecar_index", "library_index")
_WAIT_REASONS = ("paused", "rate_limit_429")


@dataclass
class _Loop:
    factory: LoopFactory
    critical: bool
    heartbeat_timeout_s: float
    state: str = "stopped"
    handle: LoopHandle | None = None
    attempt_at: float | None = None
    heartbeat_at: float | None = None
    progress_at: float | None = None
    wait_reason: str | None = None
    wait_until: float | None = None
    retry_at: float | None = None
    restarts: int = 0
    error_code: str | None = None
    streak: int = 0
    failures: deque[float] = field(default_factory=lambda: deque(maxlen=5))
    circuit: bool = False
    stopping: bool = False


class LoopHandle:
    """Report actual loop activity, not heartbeats from a separate timer."""

    def __init__(self, supervisor: RuntimeSupervisor, loop: _Loop):
        self._supervisor = supervisor
        self._loop = loop

    def heartbeat(self, *, progress: bool = False, wait_reason: str | None = None,
                  wait_for_s: float | None = None) -> None:
        """A plain heartbeat also ends a declared wait. A 429 wait requires a deadline."""
        if (wait_reason is not None and wait_reason not in _WAIT_REASONS
                or wait_for_s is not None and (
                    wait_reason is None or not math.isfinite(wait_for_s) or wait_for_s < 0)
                or wait_reason == "rate_limit_429" and wait_for_s is None):
            raise ValueError("Invalid loop wait")
        owner, loop = self._supervisor, self._loop
        now = owner._clock()
        with owner._lock:
            if loop.handle is not self or loop.stopping:
                return
            loop.heartbeat_at = now
            if progress:
                loop.progress_at = now
            loop.wait_reason = wait_reason
            loop.wait_until = None if wait_for_s is None else now + wait_for_s
            if progress or wait_reason is not None or now - loop.attempt_at >= loop.heartbeat_timeout_s:
                loop.streak = 0
                loop.failures.clear()
                loop.circuit = False
            loop.state = "circuit_open" if loop.circuit else "running"


class RuntimeSupervisor:
    def __init__(self, *, clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
                 heartbeat_timeout_s: float = 60.0, failure_window_s: float = 600.0,
                 circuit_retry_s: float = 60.0):
        if not all(math.isfinite(value) and value > 0 for value in
                   (heartbeat_timeout_s, failure_window_s, circuit_retry_s)):
            raise ValueError("Invalid supervision duration")
        self._clock, self._sleep = clock, sleep
        self._heartbeat_timeout_s = heartbeat_timeout_s
        self._failure_window_s, self._circuit_retry_s = failure_window_s, circuit_retry_s
        self._lock = threading.Lock()
        self._loops: dict[str, _Loop] = {}
        self._tasks: dict[str, asyncio.Task] = {}
        self._launching: set[str] = set()
        self._probe_task: asyncio.Task | None = None
        self._readiness_flight: asyncio.Task | None = None
        self._readiness_until = 0.0
        self._readiness_cache: dict | None = None

    def register(self, name: str, factory: LoopFactory, *, critical: bool | None = None,
                 heartbeat_timeout_s: float | None = None) -> None:
        """Register an async loop factory; library_index is noncritical by default."""
        if not re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_.-]{0,63}", name):
            raise ValueError("Invalid loop name")
        timeout = self._heartbeat_timeout_s if heartbeat_timeout_s is None else heartbeat_timeout_s
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("Invalid heartbeat timeout")
        with self._lock:
            if name in self._loops:
                raise ValueError("Loop already registered")
            self._loops[name] = _Loop(factory, critical if critical is not None else name != "library_index", timeout)

    def start(self) -> None:
        """Start registered loops on the owning event loop; safe to call again."""
        event_loop = asyncio.get_running_loop()
        with self._lock:
            registered = tuple(self._loops.items())
        for name, loop in registered:
            task = self._tasks.get(name)
            if name in self._launching or task is not None and not task.done():
                continue
            now = self._clock()
            with self._lock:
                loop.stopping = False
                loop.attempt_at = now
                loop.state = "starting"
            self._launching.add(name)
            try:
                task = event_loop.create_task(self._run(loop), name=f"runtime:{name}")
                self._tasks[name] = task
                task.add_done_callback(lambda task, name=name, loop=loop: self._task_done(name, loop, task))
            finally:
                self._launching.remove(name)

    async def stop(self, *names: str) -> None:
        """Cancel named loops (all by default) and wait for their real cleanup."""
        tasks = []
        for name in names or tuple(self._tasks):
            task = self._tasks.get(name)
            if task is None or task.done():
                continue
            with self._lock:
                loop = self._loops[name]
                already_stopping, loop.stopping = loop.stopping, True
            if not already_stopping:
                task.cancel()
            tasks.append(task)
        if tasks:
            await asyncio.wait(tasks)

    def _task_done(self, name: str, loop: _Loop, task: asyncio.Task) -> None:
        _consume_task_result(task)
        if self._tasks.get(name) is task:
            self._mark_stopped(loop)

    def _mark_stopped(self, loop: _Loop) -> None:
        with self._lock:
            loop.handle = None
            loop.wait_reason = None
            loop.state = "stopped"

    async def _run(self, loop: _Loop) -> None:
        retrying = False
        try:
            while not loop.stopping:
                now = self._clock()
                handle = LoopHandle(self, loop)
                with self._lock:
                    loop.attempt_at = now
                    loop.handle = handle
                    loop.wait_reason = loop.wait_until = loop.retry_at = None
                    if retrying:
                        loop.restarts += 1
                    loop.state = "circuit_open" if loop.circuit else "starting"
                try:
                    await loop.factory(handle)
                except asyncio.CancelledError:
                    if loop.stopping or asyncio.current_task().cancelling():
                        raise
                    error = "loop_cancelled"
                except Exception:
                    error = "loop_exception"
                else:
                    error = "loop_returned"
                if loop.stopping:
                    break
                now = self._clock()
                with self._lock:
                    loop.handle = None
                    loop.wait_reason = loop.wait_until = None
                    loop.error_code = error
                    loop.streak = min(7, loop.streak + 1)
                    while loop.failures and now - loop.failures[0] > self._failure_window_s:
                        loop.failures.popleft()
                    loop.failures.append(now)
                    loop.circuit = loop.circuit or len(loop.failures) >= 5
                    delay = min(60, 2 ** (loop.streak - 1))
                    if loop.circuit:
                        delay = max(delay, self._circuit_retry_s)
                    loop.retry_at = now + delay
                    loop.state = "circuit_open" if loop.circuit else "backing_off"
                retrying = True
                await self._sleep(delay)
        except Exception:
            with self._lock:
                loop.error_code = "supervisor_failure"
        finally:
            self._mark_stopped(loop)

    def liveness_snapshot(self) -> dict:
        """Thread-safe, pure in-memory health. A scheduled retry is not a dead loop."""
        now = self._clock()
        loops, degraded = {}, {}
        ok = True
        with self._lock:
            for name, loop in self._loops.items():
                active = loop.state in ("starting", "running")
                wait = loop.wait_reason
                if wait is not None and loop.wait_until is not None and now > loop.wait_until:
                    wait = None
                anchors = [stamp for stamp in (loop.attempt_at, loop.heartbeat_at, loop.progress_at,
                                              loop.wait_until) if stamp is not None]
                stale = active and wait is None and now - max(anchors, default=now) > loop.heartbeat_timeout_s
                overdue = (loop.state == "backing_off"
                           and now > loop.retry_at + loop.heartbeat_timeout_s)
                healthy = not (stale or overdue or loop.state in ("stopped", "circuit_open"))
                loops[name] = {
                    "state": loop.state, "healthy": healthy, "critical": loop.critical,
                    "heartbeat_age_s": None if loop.heartbeat_at is None else max(0, now - loop.heartbeat_at),
                    "progress_age_s": None if loop.progress_at is None else max(0, now - loop.progress_at),
                    "restarts": loop.restarts, "wait_reason": wait,
                    "error_code": ("heartbeat_timeout" if stale else "retry_timeout" if overdue
                                   else loop.error_code),
                }
                if loop.critical and not healthy:
                    ok = False
                if not loop.critical and (not healthy or loop.state == "backing_off"):
                    degraded[name] = "degraded"
        return {"ok": ok, "loops": loops, "degraded_components": degraded}

    async def readiness_snapshot(self, probe: Probe, *, ttl_s: float = 2.0,
                                 timeout_s: float = 1.0) -> dict:
        """One shared probe per supervisor. Async probes should offload blocking I/O."""
        if not math.isfinite(ttl_s) or ttl_s < 0 or not math.isfinite(timeout_s) or timeout_s <= 0:
            raise ValueError("Invalid readiness duration")
        if self._readiness_cache is not None and self._clock() < self._readiness_until:
            result = self._readiness_cache
        else:
            flight = self._readiness_flight
            if flight is None or flight.done():
                flight = self._readiness_flight = asyncio.create_task(self._check_ready(probe, ttl_s, timeout_s))
            result = await asyncio.shield(flight)
        degraded = {**result["degraded_components"], **self.liveness_snapshot()["degraded_components"]}
        return {**result, "degraded_components": degraded}

    async def _check_ready(self, probe: Probe, ttl_s: float, timeout_s: float) -> dict:
        data, error_code = {}, None
        task = self._probe_task
        if task is not None and not task.done():
            error_code = "probe_timeout"
        else:
            async def invoke():
                return await probe()

            task = self._probe_task = asyncio.create_task(invoke())
            task.add_done_callback(_consume_task_result)
            # Do not cancel on deadline: a probe can be waiting on non-cancellable disk I/O.
            done, _ = await asyncio.wait({task}, timeout=timeout_s)
            if not done:
                error_code = "probe_timeout"
            elif task.cancelled():
                error_code = "probe_failed"
            else:
                try:
                    data = task.result()
                    if not isinstance(data, Mapping):
                        raise TypeError
                except Exception:
                    data, error_code = {}, "probe_failed"
        required = {name: data.get(name) is True for name in _REQUIRED}
        degraded = {}
        optional = data.get("degraded_components")
        if isinstance(optional, Mapping):
            for name in _OPTIONAL:
                value = optional.get(name)
                if value is False:
                    degraded[name] = "unavailable"
                elif type(value) is str and value in ("unavailable", "degraded"):
                    degraded[name] = value
        result = {"ok": all(required.values()), **required, "degraded_components": degraded,
                  "error_code": error_code}
        self._readiness_cache, self._readiness_until = result, self._clock() + ttl_s
        return result


def _consume_task_result(task: asyncio.Task) -> None:
    if not task.cancelled():
        task.exception()


def _exit_process(_reason: str) -> None:
    os._exit(1)


class ProcessWatchdog:
    """A daemon thread checks loop heartbeats even when asyncio cannot run."""

    def __init__(self, supervisor: RuntimeSupervisor, *, exit_hook: Callable[[str], None] = _exit_process,
                 clock: Callable[[], float] = time.monotonic, loop_timeout_s: float = 30.0,
                 unhealthy_timeout_s: float = 180.0, check_interval_s: float = 1.0):
        if not all(math.isfinite(value) and value > 0 for value in
                   (loop_timeout_s, unhealthy_timeout_s, check_interval_s)):
            raise ValueError("Invalid watchdog duration")
        self._supervisor, self._exit_hook, self._clock = supervisor, exit_hook, clock
        self._loop_timeout_s, self._unhealthy_timeout_s = loop_timeout_s, unhealthy_timeout_s
        self._check_interval_s = check_interval_s
        self._lock = threading.Lock()
        self._stopped = threading.Event()
        self._last_heartbeat = clock()
        self._unhealthy_since: float | None = None
        self._fired = False
        self._thread: threading.Thread | None = None
        self._timer: asyncio.TimerHandle | None = None

    def heartbeat(self) -> None:
        with self._lock:
            self._last_heartbeat = self._clock()

    def check_once(self) -> None:
        healthy = self._supervisor.liveness_snapshot()["ok"]
        with self._lock:
            if self._fired or self._stopped.is_set():
                return
            now = self._clock()
            if healthy:
                self._unhealthy_since = None
            elif self._unhealthy_since is None:
                self._unhealthy_since = now
            if now - self._last_heartbeat > self._loop_timeout_s:
                reason = "event_loop_timeout"
            elif self._unhealthy_since is not None and now - self._unhealthy_since >= self._unhealthy_timeout_s:
                reason = "critical_loop_unhealthy"
            else:
                return
            self._fired = True
        self._exit_hook(reason)

    def start(self) -> None:
        """Start once from the main event loop; it schedules its own heartbeat."""
        event_loop = asyncio.get_running_loop()
        if self._thread is not None or self._stopped.is_set():
            return

        def beat():
            if not self._stopped.is_set():
                self.heartbeat()
                self._timer = event_loop.call_later(min(self._check_interval_s, self._loop_timeout_s / 3), beat)

        def check():
            while not self._stopped.wait(self._check_interval_s):
                self.check_once()
                if self._fired:
                    return

        beat()
        self._thread = threading.Thread(target=check, name="cloudrift-watchdog", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        """Disarm during intentional shutdown, from the owning event loop."""
        self._stopped.set()
        if self._timer is not None:
            self._timer.cancel()


async def shutdown_ordered(stages: Sequence[tuple[str, ShutdownAction] | tuple[str, ShutdownAction, float]],
                           *, total_budget_s: float = 27.0) -> dict[str, str]:
    """Run async cleanup stages in order, without waiting on timed-out cancellation."""
    event_loop = asyncio.get_running_loop()
    deadline = event_loop.time() + total_budget_s
    results = {}

    async def invoke(action: ShutdownAction):
        await action()

    for index, (name, action, *caps) in enumerate(stages):
        remaining = max(0.0, deadline - event_loop.time())
        budget = min(remaining, max(0.0, caps[0])) if caps else remaining / (len(stages) - index)
        task = event_loop.create_task(invoke(action), name=f"shutdown:{name}")
        task.add_done_callback(_consume_task_result)
        try:
            done, _ = await asyncio.wait({task}, timeout=budget)
        except asyncio.CancelledError:
            task.cancel()
            raise
        if not done:
            task.cancel()
            results[name] = "timeout"
        else:
            results[name] = "failed" if task.cancelled() or task.exception() else "ok"
    return results

