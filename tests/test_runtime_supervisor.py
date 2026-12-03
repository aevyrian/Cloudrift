import asyncio
import threading
import unittest

from app.runtime_supervisor import ProcessWatchdog, RuntimeSupervisor, shutdown_ordered


READY = dict(db_rw=True, data_writable=True, media_writable=True,
             recovery_done=True, core_ready=True)


class Clock:
    now = 0.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class RuntimeSupervisorTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.clock = Clock()
        self.supervisor = RuntimeSupervisor(clock=self.clock, heartbeat_timeout_s=10)
        self.addAsyncCleanup(self.supervisor.stop)

    def loop_state(self, name="download_queue"):
        return self.supervisor.liveness_snapshot()["loops"][name]

    async def test_stale_loop_is_unhealthy_but_actual_progress_renews_liveness(self):
        handles = asyncio.Queue()

        async def loop(handle):
            handles.put_nowait(handle)
            await asyncio.Future()

        self.supervisor.register("download_queue", loop)
        self.assertFalse(self.supervisor.liveness_snapshot()["ok"])
        self.supervisor.start()
        handle = await handles.get()
        handle.heartbeat()
        self.clock.advance(8)
        handle.heartbeat(progress=True)
        self.clock.advance(8)
        self.assertTrue(self.supervisor.liveness_snapshot()["ok"])
        self.assertEqual(self.loop_state()["progress_age_s"], 8)
        self.clock.advance(3)
        self.assertFalse(self.supervisor.liveness_snapshot()["ok"])
        self.assertEqual(self.loop_state()["error_code"], "heartbeat_timeout")

    async def test_declared_pause_and_429_are_not_stalls(self):
        handles = asyncio.Queue()

        async def loop(handle):
            handles.put_nowait(handle)
            await asyncio.Future()

        self.supervisor.register("download_queue", loop)
        self.supervisor.start()
        handle = await handles.get()
        handle.heartbeat(wait_reason="paused")
        self.clock.advance(40)
        self.assertTrue(self.supervisor.liveness_snapshot()["ok"])
        handle.heartbeat(wait_reason="rate_limit_429", wait_for_s=60)
        self.clock.advance(60)
        self.assertTrue(self.supervisor.liveness_snapshot()["ok"])
        self.clock.advance(11)
        self.assertFalse(self.supervisor.liveness_snapshot()["ok"])

    async def test_retry_backs_off_opens_at_five_and_closes_on_progress(self):
        delays = asyncio.Queue()
        gates = asyncio.Queue()
        outcomes = iter([False] * 5 + [True])

        async def sleep(delay):
            gate = asyncio.Event()
            delays.put_nowait(delay)
            gates.put_nowait(gate)
            await gate.wait()
            self.clock.advance(delay)

        async def loop(handle):
            if not next(outcomes):
                raise RuntimeError("Cookie=never-remains")
            handle.heartbeat(progress=True)
            await asyncio.Future()

        supervisor = RuntimeSupervisor(clock=self.clock, sleep=sleep)
        self.addAsyncCleanup(supervisor.stop)
        supervisor.register("download_queue", loop)
        supervisor.start()
        for i, expected_delay in enumerate([1, 2, 4, 8, 60]):
            self.assertEqual(await delays.get(), expected_delay)
            status = supervisor.liveness_snapshot()
            self.assertEqual(status["loops"]["download_queue"]["restarts"], i)
            self.assertEqual(status["loops"]["download_queue"]["error_code"], "loop_exception")
            self.assertEqual(status["loops"]["download_queue"]["state"],
                             "backing_off" if i < 4 else "circuit_open")
            self.assertEqual(status["ok"], i < 4)
            self.assertNotIn("Cookie", repr(status))
            (await gates.get()).set()

        await asyncio.sleep(0)
        status = supervisor.liveness_snapshot()
        self.assertTrue(status["ok"])
        self.assertEqual(status["loops"]["download_queue"]["restarts"], 5)
        self.assertEqual(status["loops"]["download_queue"]["state"], "running")

    async def test_idle_trial_recovers_after_sustained_heartbeats(self):
        delays = asyncio.Queue()
        gates = asyncio.Queue()
        handles = asyncio.Queue()
        attempts = 0

        async def sleep(delay):
            gate = asyncio.Event()
            delays.put_nowait(delay)
            gates.put_nowait(gate)
            await gate.wait()
            self.clock.advance(delay)

        async def loop(handle):
            nonlocal attempts
            attempts += 1
            handle.heartbeat()
            if attempts <= 5:
                raise RuntimeError
            handles.put_nowait(handle)
            await asyncio.Future()

        supervisor = RuntimeSupervisor(clock=self.clock, sleep=sleep, heartbeat_timeout_s=10)
        self.addAsyncCleanup(supervisor.stop)
        supervisor.register("download_queue", loop)
        supervisor.start()
        for delay in (1, 2, 4, 8, 60):
            self.assertEqual(await delays.get(), delay)
            (await gates.get()).set()

        handle = await handles.get()
        self.assertFalse(supervisor.liveness_snapshot()["ok"])
        self.clock.advance(10)
        handle.heartbeat()
        self.assertTrue(supervisor.liveness_snapshot()["ok"])

    async def test_unexpected_child_cancellation_restarts_but_stop_does_not(self):
        attempts = 0
        recovered = asyncio.Event()

        async def loop(handle):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise asyncio.CancelledError
            handle.heartbeat(progress=True)
            recovered.set()
            await asyncio.Future()

        async def sleep(_):
            return None

        supervisor = RuntimeSupervisor(clock=self.clock, sleep=sleep)
        self.addAsyncCleanup(supervisor.stop)
        supervisor.register("download_queue", loop)
        supervisor.start()
        await asyncio.wait_for(recovered.wait(), .2)
        await supervisor.stop()
        state = supervisor.liveness_snapshot()["loops"]["download_queue"]
        self.assertEqual(attempts, 2)
        self.assertEqual(state["error_code"], "loop_cancelled")
        self.assertEqual(state["state"], "stopped")

    async def test_immediate_replacement_cannot_be_marked_stopped_by_old_task_callback(self):
        async def fail_sleep(_):
            raise RuntimeError("private event")

        # Eager tasks can finish before start() adds its done callback.
        supervisor = RuntimeSupervisor(clock=self.clock, sleep=fail_sleep)
        self.addAsyncCleanup(supervisor.stop)
        event_loop = asyncio.get_running_loop()
        event_loop.set_task_factory(asyncio.eager_task_factory)
        entered = asyncio.Event()
        attempts = 0

        async def factory(handle):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise RuntimeError
            entered.set()
            await asyncio.Future()

        try:
            supervisor.register("download_queue", factory)
            supervisor.start()
            supervisor.start()
        finally:
            event_loop.set_task_factory(None)
        await entered.wait()
        await asyncio.sleep(0)
        state = supervisor.liveness_snapshot()["loops"]["download_queue"]
        self.assertEqual(state["state"], "starting")
        self.assertEqual(state["error_code"], "supervisor_failure")
    async def test_failures_outside_rolling_window_do_not_open_circuit(self):
        states = []
        delays = []
        supervisor = None

        async def sleep(delay):
            states.append(supervisor.liveness_snapshot()["loops"]["library_index"]["state"])
            delays.append(delay)
            self.clock.advance(601)

        async def loop(handle):
            if len(states) >= 8:
                done.set()
                await asyncio.Future()
            raise OSError("private path")

        done = asyncio.Event()
        supervisor = RuntimeSupervisor(clock=self.clock, sleep=sleep)
        self.addAsyncCleanup(supervisor.stop)
        supervisor.register("library_index", loop)
        supervisor.start()
        await done.wait()
        self.assertEqual(states, ["backing_off"] * 8)
        self.assertEqual(delays, [1, 2, 4, 8, 16, 32, 60, 60])

    async def test_noncritical_exit_is_degraded_not_dead(self):
        sleeping = asyncio.Event()

        async def sleep(_):
            sleeping.set()
            await asyncio.Future()

        async def returns(_):
            return

        supervisor = RuntimeSupervisor(sleep=sleep)
        self.addAsyncCleanup(supervisor.stop)
        supervisor.register("library_index", returns)
        supervisor.start()
        await sleeping.wait()
        snapshot = supervisor.liveness_snapshot()
        self.assertTrue(snapshot["ok"])
        self.assertEqual(snapshot["loops"]["library_index"]["error_code"], "loop_returned")
        self.assertEqual(snapshot["degraded_components"], {"library_index": "degraded"})

    async def test_start_is_reentrant_even_with_an_eager_task_factory(self):
        attempts = 0
        entered = asyncio.Event()

        async def factory(_):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                self.supervisor.start()
            entered.set()
            await asyncio.Future()

        self.supervisor.register("download_queue", factory)
        event_loop = asyncio.get_running_loop()
        prior = event_loop.get_task_factory()
        event_loop.set_task_factory(asyncio.eager_task_factory)
        try:
            self.supervisor.start()
        finally:
            event_loop.set_task_factory(prior)
        await entered.wait()
        self.assertEqual(attempts, 1)
    async def test_no_replacement_while_cancellation_cleanup_is_still_running(self):
        handles = asyncio.Queue()
        cleaning = asyncio.Event()
        release = asyncio.Event()

        async def loop(handle):
            handles.put_nowait(handle)
            try:
                await asyncio.Future()
            finally:
                cleaning.set()
                await release.wait()

        self.addCleanup(release.set)
        self.supervisor.register("custom_worker", loop)
        self.supervisor.start()
        old_handle = await handles.get()
        stop = asyncio.create_task(self.supervisor.stop())
        try:
            await cleaning.wait()
            self.supervisor.start()
            await asyncio.sleep(0)
            self.assertTrue(handles.empty())
        finally:
            release.set()
            await stop

        self.supervisor.start()
        new_handle = await handles.get()
        self.clock.advance(11)
        old_handle.heartbeat(progress=True)
        self.assertFalse(self.supervisor.liveness_snapshot()["ok"])
        new_handle.heartbeat(progress=True)
        self.assertTrue(self.supervisor.liveness_snapshot()["ok"])

    async def test_readiness_single_flight_shields_waiters_and_caches_result(self):
        calls = 0
        entered, release = asyncio.Event(), asyncio.Event()

        async def probe():
            nonlocal calls
            calls += 1
            entered.set()
            await release.wait()
            return {**READY, "degraded_components": {"legacy_index": False, "vaapi": "degraded"}}

        first = asyncio.create_task(self.supervisor.readiness_snapshot(probe))
        await entered.wait()
        second = asyncio.create_task(self.supervisor.readiness_snapshot(probe))
        first.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await first
        release.set()
        result = await second
        self.assertTrue(result["ok"])
        self.assertEqual(result["degraded_components"], {"legacy_index": "unavailable", "vaapi": "degraded"})
        result["db_rw"] = False
        self.assertTrue((await self.supervisor.readiness_snapshot(probe))["db_rw"])
        self.assertEqual(calls, 1)
        self.clock.advance(2)
        await self.supervisor.readiness_snapshot(probe)
        self.assertEqual(calls, 2)

    async def test_readiness_timeout_while_probe_is_still_running_does_not_overlap(self):
        calls = 0
        release, returned = asyncio.Event(), asyncio.Event()

        async def probe():
            nonlocal calls
            calls += 1
            await release.wait()
            returned.set()
            return READY

        try:
            result = await self.supervisor.readiness_snapshot(probe, ttl_s=0, timeout_s=.02)
            self.assertFalse(result["ok"])
            self.assertEqual(result["error_code"], "probe_timeout")
            self.assertFalse(result["db_rw"])
            await self.supervisor.readiness_snapshot(probe, ttl_s=0, timeout_s=.02)
            self.assertEqual(calls, 1)
        finally:
            release.set()
        await returned.wait()
        self.assertTrue((await self.supervisor.readiness_snapshot(probe, ttl_s=0))["ok"])
        self.assertEqual(calls, 2)

    async def test_readiness_requires_all_mandatory_checks(self):
        async def probe():
            return {**READY, "data_writable": 1, "degraded_components": {"sidecar_index": False}}

        result = await self.supervisor.readiness_snapshot(probe)
        self.assertFalse(result["ok"])
        self.assertFalse(result["data_writable"])
        self.assertEqual(result["degraded_components"], {"sidecar_index": "unavailable"})

    async def test_shutdown_advances_when_stage_ignores_cancellation(self):
        actions = []
        cancelled, release = asyncio.Event(), asyncio.Event()

        async def slow():
            actions.append("slow")
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                cancelled.set()
                await release.wait()

        async def later():
            actions.append("later")

        try:
            result = await shutdown_ordered([("slow", slow), ("later", later)], total_budget_s=.06)
            self.assertEqual(result, {"slow": "timeout", "later": "ok"})
            self.assertEqual(actions, ["slow", "later"])
            self.assertTrue(cancelled.is_set())
        finally:
            release.set()


class WatchdogTests(unittest.IsolatedAsyncioTestCase):
    async def test_watchdog_exits_once_for_main_loop_heartbeat_timeout(self):
        clock, exits = Clock(), []
        watchdog = ProcessWatchdog(RuntimeSupervisor(clock=clock), exit_hook=exits.append,
                                   clock=clock, loop_timeout_s=10)
        clock.advance(8)
        watchdog.heartbeat()
        clock.advance(9)
        watchdog.check_once()
        self.assertEqual(exits, [])
        clock.advance(2)
        watchdog.check_once()
        watchdog.check_once()
        self.assertEqual(exits, ["event_loop_timeout"])

    async def test_watchdog_checks_health_from_an_independent_thread(self):
        clock = Clock()
        called = threading.Event()
        exits = []
        supervisor = RuntimeSupervisor(clock=clock)

        async def loop(_):
            await asyncio.Future()

        supervisor.register("download_queue", loop)
        event_loop_thread = threading.get_ident()

        def exit_hook(reason):
            exits.append((reason, threading.get_ident()))
            called.set()

        watchdog = ProcessWatchdog(supervisor, exit_hook=exit_hook, clock=clock,
                                   unhealthy_timeout_s=3, check_interval_s=.01)
        watchdog.check_once()
        watchdog.start()
        try:
            clock.advance(4)
            self.assertTrue(await asyncio.to_thread(called.wait, 1))
            self.assertEqual(exits[0][0], "critical_loop_unhealthy")
            self.assertNotEqual(exits[0][1], event_loop_thread)
        finally:
            watchdog.stop()

