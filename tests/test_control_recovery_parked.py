"""Issue #45 — health_recovery parked permanently when the recovery
handler's own teardown failed.

On 30/12/2026 the handler's stop() raised "Physical input monitor did
not stop cleanly" after setting _stop and retiring the recovery
driver; start() never ran. Every recovery trigger excludes the
stopped state, escalation arithmetic sat behind the trigger/cooldown
gates, and the failure counter froze at 1/2 — no retry, no
escalation, until a human restarted the process.

The fix pinned here: (A) a handler run that leaves the coordinator
stopped triggers an immediate re-arm attempt and, failing that,
records a parked state instead of silence; (B) handler teardown
failure counts toward escalation and escalation is evaluated outside
the trigger/cooldown gates, including while parked; (C) a recovery
driver is re-established so parked evaluation keeps ticking while
idle, with no status() polls and no new lease attempts.
"""

import time

from agentic_windows_mcp.desktop import control


def ready_controller() -> control.ControlCoordinator:
    owner = control.ControlCoordinator()
    with owner._lock:
        owner._set_locked("ready")
    return owner


def _wedged(owner):
    # Stale monitor heartbeat: the wedged verdict with no call in flight.
    owner._thread_beat = time.monotonic() - 60.0


def _arm(owner, handler):
    owner.health_recovery = True
    owner.set_recovery_handler(handler)
    escalations = []
    owner.set_escalation_handler(escalations.append)
    return escalations


def _tick(owner):
    # Bypass the 120 s recovery cooldown between simulated ticks.
    owner._last_recovery_at = 0.0
    return owner.recovery_tick()


def _teardown_failing_handler(owner, calls):
    """The 30/12 shape: stop() publishes the stop, then raises before
    start() can run."""

    def handler():
        calls.append(1)
        owner._stopping = True
        owner._stop.set()
        raise RuntimeError("Physical input monitor did not stop cleanly")

    return handler


def _unrearmable(owner):
    def start():
        raise RuntimeError("Previous physical input monitor has not stopped")

    owner.start = start


def _reap_driver(owner):
    if owner._recovery_driver_stop is not None:
        owner._recovery_driver_stop.set()
    driver = owner._recovery_driver
    if driver is not None:
        driver.join(timeout=2.0)


class TestParkedRecovery:
    def test_teardown_failure_parks_then_retries_and_escalates(self):
        owner = ready_controller()
        calls = []
        escalations = _arm(owner, _teardown_failing_handler(owner, calls))
        _unrearmable(owner)
        _wedged(owner)
        try:
            assert _tick(owner) is True
            # Parked, counted, not yet escalated — and a driver was
            # re-established to keep evaluating while idle (C).
            assert owner._recovery_parked is True
            assert owner._stop.is_set()
            assert len(owner._failed_recovery_at) == 1
            assert escalations == []
            assert owner._recovery_driver is not None
            assert owner._recovery_driver.is_alive()
            # Reap the driver so the manual tick below is the only
            # evaluator (the driver would otherwise race it).
            _reap_driver(owner)
            # No status() poll, no lease attempt: the next tick alone
            # re-attempts recovery from the parked state (A/B), the
            # second teardown failure reaches the threshold, and
            # escalation fires in the same evaluation instead of
            # waiting for a trigger the stopped state excludes.
            assert _tick(owner) is True
            assert calls == [1, 1]
            assert len(owner._failed_recovery_at) == 2
            assert escalations == ["repeated_recovery_failures"]
            actions = [e["action"] for e in owner._recovery_events]
            assert actions[-1] == "process_restart_escalation"
        finally:
            _reap_driver(owner)

    def test_rearm_success_clears_the_park(self):
        owner = ready_controller()
        calls = []
        escalations = _arm(owner, _teardown_failing_handler(owner, calls))

        def start():
            # The monitor thread exited after the join timeout, so the
            # re-arm start() succeeds like the real one would.
            owner._stop.clear()
            owner._stopping = False
            owner._recovery_parked = False

        owner.start = start
        _wedged(owner)
        assert _tick(owner) is True
        assert owner._recovery_parked is False
        assert not owner._stop.is_set()
        # The handler failure still counts (Class C signature), but a
        # channel that just recovered is not escalated.
        assert len(owner._failed_recovery_at) == 1
        assert escalations == []

    def test_handler_success_leaving_stopped_counts_as_failure(self):
        owner = ready_controller()

        def handler():
            owner._stopping = True
            owner._stop.set()
            return "stopped only"

        escalations = _arm(owner, handler)
        _unrearmable(owner)
        _wedged(owner)
        try:
            assert _tick(owner) is True
            # "Succeeded" yet left the channel stopped and
            # un-rearmable: parked, and counted — otherwise parked
            # retries could loop forever below the threshold.
            assert owner._recovery_parked is True
            assert len(owner._failed_recovery_at) == 1
            assert escalations == []
        finally:
            _reap_driver(owner)

    def test_parked_escalation_evaluated_inside_cooldown(self):
        owner = ready_controller()
        calls = []
        escalations = _arm(owner, _teardown_failing_handler(owner, calls))
        _unrearmable(owner)
        # Already parked with the failure record at threshold and the
        # cooldown still running: escalation arithmetic must not wait
        # out the cooldown (B).
        owner._stop.set()
        owner._recovery_parked = True
        now = time.monotonic()
        owner._failed_recovery_at = [now - 10.0, now - 5.0]
        owner._last_recovery_at = now
        assert owner.recovery_tick() is True
        assert calls == []  # Escalated instead of another attempt.
        assert escalations == ["repeated_recovery_failures"]

    def test_deferred_escalation_fires_while_parked(self):
        owner = ready_controller()
        calls = []
        escalations = _arm(owner, _teardown_failing_handler(owner, calls))
        owner._stop.set()
        owner._recovery_parked = True
        owner._escalation_pending_reason = "repeated_recovery_failures"
        owner._active_calls = 0
        assert owner.recovery_tick() is True
        assert escalations == ["repeated_recovery_failures"]
        assert calls == []

    def test_intentional_stop_gates_parked_evaluation(self):
        owner = ready_controller()
        calls = []
        escalations = _arm(owner, _teardown_failing_handler(owner, calls))
        _unrearmable(owner)
        _wedged(owner)
        try:
            assert _tick(owner) is True
            assert owner._recovery_parked is True
            # Lifespan shutdown: stop() re-arms the shutdown gate, and
            # parked evaluation must not resurrect the coordinator.
            owner._stopping = True
            assert _tick(owner) is False
            assert calls == [1]
            assert escalations == []
        finally:
            _reap_driver(owner)
