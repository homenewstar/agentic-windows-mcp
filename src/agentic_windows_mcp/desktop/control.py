"""Desktop ownership; hooks fail open on stale heartbeats without waiting for locks."""

from __future__ import annotations

import ctypes
import logging
import math
import queue
import threading
import time
from typing import Callable
from agentic_windows_mcp.desktop.control_context import (
    current_token,
    current_steps,
    current_request_closed,
    get_step_count,
)
from agentic_windows_mcp.desktop.control_ledger import InputLedger
from agentic_windows_mcp.desktop.control_presence import DualInstanceDetector
from agentic_windows_mcp.desktop import control_hooks
from agentic_windows_mcp.desktop.control_worker import run_control_worker
from agentic_windows_mcp.desktop.control_win32 import (
    _MouseHookData as _MouseHookData,  # Keep hook test helpers on this module.
    _KeyHookData as _KeyHookData,
    _user32,
    _key,
    _interactive_desktop,
    run_input_monitor,
)


logger = logging.getLogger(__name__)


# Grace period before a latched "unavailable" state becomes a recovery
# trigger of its own: the control worker loop's rehook recovery gets this
# long to clear the latch first, and the 120s recovery cooldown still
# bounds how often the handler itself may run.
_UNAVAILABLE_LATCH_GRACE_SECONDS = 60.0

# Issue #25 escalation: when in-process thread restarts demonstrably
# cannot clear a fault — this many failed recovery attempts, or this
# many latch-triggered attempts despite restarts succeeding — the next
# trigger escalates to a process exit (via the registered escalation
# handler) so the external supervisor rebuilds the process. Attempts
# are counted inside a sliding window; the 120s recovery cooldown
# still bounds how often any of this can happen.
_ESCALATION_WINDOW_SECONDS = 900.0
_ESCALATION_FAILURE_THRESHOLD = 2
_ESCALATION_LATCH_THRESHOLD = 3


class ControlBlocked(RuntimeError):
    def __init__(self, code: str, status: dict):
        self.code = code
        self.status = status
        super().__init__(f"{code}: {status['state']}")


class ControlCoordinator:
    def __init__(
        self,
        mouse_takeover_units: int = 500,
        mouse_takeover_pixels: int = 500,
        *,
        presence_detector: DualInstanceDetector | None = None,
    ):
        self.mouse_takeover_units = mouse_takeover_units
        self.mouse_takeover_pixels = mouse_takeover_pixels  # Legacy config; no pixel fallback.
        # Set once by the server lifespan before any tools or hooks start.
        self.enabled = True
        self.idle_timeout_seconds = 10.0
        self.policy = "relaxed"
        self._lock = threading.Lock()
        self._state = "unavailable"
        self._generation = 0
        self._active_calls = 0
        self._lease_until = 0.0
        self._last_user = 0.0
        self._last_physical_event = 0.0  # Written before hook events enter the queue.
        self._last_move = 0.0
        self._motion_since = 0.0
        self._raw_distance = 0.0
        self._raw_device: int | None = None
        self._listeners: list[Callable[[dict], None]] = []
        self.input_ledger = InputLedger()
        self._health_probe: Callable[[], bool] | None = None
        self._health_detail: Callable[[], str | None] | None = None
        self._indicator_status: Callable[[], dict | None] | None = None
        self._begin_notification = threading.local()
        self._visual_armed = False
        self._visual_paused = False
        self._dialog_yield = False
        self._visual_event_stamp = 0.0
        self._events: queue.Queue[tuple] = queue.Queue(maxsize=4096)
        self._stop = threading.Event()
        self._release_requested = threading.Event()
        self._ready = threading.Event()
        self._thread: threading.Thread | None = None
        self._watchdog: threading.Thread | None = None
        self._startup_error: Exception | None = None
        self._thread_beat = 0.0
        # Channel health (issue #8): per-call timing + opt-in recovery.
        self._call_started_at = 0.0
        self._call_name: str | None = None
        self._last_call_name: str | None = None
        self._last_call_seconds: float | None = None
        self.health_recovery = False
        self._recovery_handler: Callable[[], str] | None = None
        self._recovery_events: list[dict] = []
        # Issue #25: the most recent fail-open fault — which call site
        # fired and the exception behind it, when the caller has one —
        # surfaced as health["last_fault"] so a latched channel names its
        # cause instead of presenting an anonymous emergency. Written
        # lock-free by _fail_open (hook callbacks reach it); last writer
        # wins, and it is never cleared by recovery: it is a record of
        # the last fault, not a current-state flag.
        self._last_fault: dict | None = None
        self._last_recovery_at = 0.0
        self._recovery_lock = threading.Lock()
        # Issue #25 escalation bookkeeping: monotonic timestamps of
        # failed recovery attempts and of latch-triggered attempts
        # inside the escalation window, plus the exit hook the server
        # registers (None = record and log only, never exit).
        self._failed_recovery_at: list[float] = []
        self._latch_recovery_at: list[float] = []
        self._escalation_handler: Callable[[str], None] | None = None
        # Issue #41: the recovery driver — a thread that evaluates
        # _maybe_recover on a cadence while the coordinator runs, so
        # the ladder no longer depends on someone polling ControlStatus
        # (see recovery_tick). Spawned by start() only when recovery is
        # armed; the stop event is captured per generation so a driver
        # whose own recovery handler restarts the coordinator exits on
        # its captured event while start() installs the next one.
        self._recovery_driver: threading.Thread | None = None
        self._recovery_driver_stop: threading.Event | None = None
        # Reason of an earned escalation deferred until calls drain.
        self._escalation_pending_reason: str | None = None
        # Issue #45: set when a recovery handler run leaves the
        # coordinator stopped (its own stop() raised before start()
        # could run). While set, recovery_tick/_maybe_recover keep
        # evaluating retry/escalation despite _stop — without it every
        # trigger excludes the stopped state and the channel parks
        # permanently. Cleared by a successful start(). _stopping
        # distinguishes an intentional stop() (lifespan shutdown) from
        # the recovery-internal stop() that parked us: stop() sets it,
        # start() clears it, and _maybe_recover clears it again when
        # it records the park, so a later intentional stop() re-arms
        # the shutdown gate.
        self._recovery_parked = False
        self._stopping = False
        # Issue #46: dual-instance control-plane detection, detect +
        # surface only. Armed by start() once the monitor is up;
        # presence is process-lifetime, so stop() deliberately does
        # not disarm it — a recovery stop()/start() pair must neither
        # release the slot (a peer could claim it mid-restart) nor
        # re-claim it (which could read as a second instance).
        self._presence = presence_detector or DualInstanceDetector()
        # When the coordinator entered "unavailable" (monotonic), or None
        # while it is in any other state. A latched unavailable that the
        # worker loop's rehook recovery could not clear becomes a recovery
        # trigger of its own after a grace period (see _maybe_recover).
        self._unavailable_since: float | None = None
        self._suppress = False  # Atomic snapshot read by the hook callbacks.
        self._deadline = 0.0
        self._emergency = False
        self._fast_takeover = False
        self._fast_pending = False
        self._rotating = False
        self._pressed: set[int] = set()
        self._mouse_down: set[int] = set()
        self._delivered_keys: set[int] = set()
        self._delivered_mouse: set[int] = set()
        self._quarantine: set[int] = set()
        self._mouse_hook = None
        self._key_hook = None
        self._mouse_callback = None
        self._key_callback = None
        self._window_callback = None
        self._rotate = False
        self._fault_token = object()
        self._rehook_completed = None

    def subscribe(self, callback: Callable[[dict], None]) -> None:
        with self._lock:
            self._listeners.append(callback)

    def set_health_probe(
        self,
        probe: Callable[[], bool],
        detail: Callable[[], str | None] | None = None,
        indicator: Callable[[], dict | None] | None = None,
    ) -> None:
        """Require the visual indicator to stay alive during AI control.

        ``detail`` (issue #26) optionally explains a False probe result
        in words — including any exception the probed component stored —
        so a fail-open on the probe can record the reason, not just the
        site.

        ``indicator`` (issue #40) optionally reports the component's own
        sub-state (``{"state", "detail"}``) for the health block. It is
        informational only: a "degraded" component still passes the
        probe, and the sub-state must never feed the latch/escalation
        accounting — only the probe's boolean does that.
        """
        self._health_probe = probe
        self._health_detail = detail
        self._indicator_status = indicator

    def _probe_detail(self) -> str | None:
        """The health probe's own explanation, when it provides one."""
        if self._health_detail is None:
            return None
        try:
            return self._health_detail()
        except Exception:
            return None

    def _indicator_state(self) -> dict | None:
        """The indicator sub-state for the health block (issue #40)."""
        if self._indicator_status is None:
            return None
        try:
            return self._indicator_status()
        except Exception:
            return None

    def visible_ack_required(self) -> bool:
        """Only a new MCP lease must wait for its visual acknowledgement."""
        return bool(getattr(self._begin_notification, "active", False))

    def arm_visible(self, generation: int) -> None:
        """Suppress physical input only after the AI indicator is visible."""
        with self._lock:
            if self._state != "ai" or self._generation != generation or self._visual_paused:
                return
            # AGENT-PRIORITY PATCH (2026-10-25): physical input must not stop
            # the indicator from arming — no event-stamp or held-key/button veto.
            if (
                self._stop.is_set()
                or self._fast_takeover
                or self._fast_pending
                or self._emergency
            ):
                return
            self.input_ledger.enable()
            self._visual_armed = True
            self._deadline = time.monotonic() + 1.0
            # A dialog yield in progress wins: the indicator may arm, but
            # suppression must stay off until the consent dialog closes.
            self._suppress = not self._dialog_yield
            if self._stop.is_set():
                self._suppress = False
                self._visual_armed = False
                self.input_ledger.block_new()

    def pause_for_capture(self) -> int | None:
        """Release physical input before an AI indicator is hidden for capture."""
        with self._lock:
            if self._state != "ai" or not self._visual_armed:
                return None
            self._suppress = False
            self._visual_armed = False
            self._visual_paused = True
            self._visual_event_stamp = self._last_physical_event
            self.input_ledger.block_new()
            return self._generation

    def resume_after_capture(self, generation: int | None, *, restored: bool) -> None:
        """Re-arm only after the indicator is restored and no user event occurred."""
        if generation is None:
            return
        if not restored or (self._health_probe is not None and not self._health_probe()):
            detail = (
                "indicator was not restored after capture"
                if not restored
                else self._probe_detail()
                or "health probe reported unhealthy"
            )
            self._fail_open(site="resume_after_capture.health", detail=detail)
            return
        with self._lock:
            if generation == self._generation:
                self._visual_paused = False
        self.arm_visible(generation)

    def set_dialog_yield(self, active: bool) -> None:
        """Release input suppression while a system consent dialog is up.

        Driven by the browser consent-dialog monitor: Chrome's
        remote-debugging consent dialog can only be answered by the user,
        so while it is on screen physical input must flow even during an
        AI lease. This is NOT a state change -- the in-flight call keeps
        its lease; only the swallowing of physical events pauses, and it
        is restored (via the normal visible-arm path) once the dialog
        closes. Approving the dialog remains the user's own click.
        """
        generation: int | None = None
        with self._lock:
            if active:
                # No _visual_armed requirement: the dialog can appear
                # before the indicator finished arming, and the yield
                # flag must already be set so arm_visible stays off.
                if self._state != "ai" or self._dialog_yield:
                    return
                self._dialog_yield = True
                self._suppress = False
                self.input_ledger.block_new()
                return
            if not self._dialog_yield:
                return
            self._dialog_yield = False
            generation = self._generation
        self.arm_visible(generation)

    def _monitor_dead(self) -> bool:
        """The input-monitor thread is definitively gone (#43 item 5).

        Distinct from a stale heartbeat (load can starve a live
        thread, #35): a dead thread means the hooks, suppression and
        the takeover chord are gone with it, so no grace applies.
        A never-started coordinator (no thread) and a stopping one
        are not faults.
        """
        thread = self._thread
        return bool(
            self.enabled
            and thread is not None
            and not thread.is_alive()
            and not self._stop.is_set()
        )

    def _hooks_state(self) -> dict:
        if self._stop.is_set() or self._thread is None:
            state = "stopped"
        elif self._monitor_dead():
            state = "dead"
        elif not self._mouse_hook or not self._key_hook:
            state = "missing"
        else:
            state = "ok"
        return {
            "state": state,
            "monitor_alive": bool(self._thread and self._thread.is_alive()),
            "mouse_hook": bool(self._mouse_hook),
            "key_hook": bool(self._key_hook),
        }

    def _health_locked(self, now: float) -> dict:
        """Channel health for ControlStatus (issue #8).

        ``wedged`` is a conservative verdict: the monitor watchdog thread
        died, its heartbeat went stale, or one call has been in flight far
        beyond any tool's own timeout. ControlStatus itself never goes
        through the gate, so it can report this even while wedged.
        """
        call_age = (
            now - self._call_started_at
            if self._active_calls and self._call_started_at
            else 0.0
        )
        beat_age = now - self._thread_beat if self._thread_beat else None
        watchdog_alive = bool(self._watchdog and self._watchdog.is_alive())
        wedged = bool(
            self.enabled
            and not self._stop.is_set()
            and (
                (self._watchdog is not None and not watchdog_alive)
                or self._monitor_dead()
                or (beat_age is not None and beat_age > 30.0)
                or call_age > 120.0
            )
        )
        return {
            "active_calls": self._active_calls,
            "current_call": self._call_name if self._active_calls else None,
            "call_age_seconds": round(call_age, 2),
            "last_call": self._last_call_name,
            "last_call_seconds": (
                round(self._last_call_seconds, 3)
                if self._last_call_seconds is not None
                else None
            ),
            "watchdog_alive": watchdog_alive,
            "monitor_beat_age_seconds": (
                round(beat_age, 1) if beat_age is not None else None
            ),
            "wedged": wedged,
            "recovery_enabled": bool(self.health_recovery and self._recovery_handler),
            "escalation_armed": bool(
                self.health_recovery and self._escalation_handler
            ),
            "escalation_pending": bool(self._escalation_pending_reason),
            # Issue #45: the last recovery handler run left the
            # coordinator stopped; retry/escalation evaluation is
            # being driven from the parked state (see _maybe_recover).
            "recovery_parked": bool(self._recovery_parked),
            # Issue #46: another server process has also armed the
            # control plane on this desktop (slot-mutex presence,
            # confirmed on consecutive probes). Detect + surface
            # only — no refusal, no gate change. Age is seconds
            # since confirmation, None while single.
            "dual_instance": self._presence.dual_instance,
            "dual_instance_age_seconds": (
                round(age, 1)
                if (age := self._presence.dual_age_seconds()) is not None
                else None
            ),
            "recovery_events": list(self._recovery_events[-5:]),
            # Latch diagnostics: why a non-wedged "unavailable" is being
            # held — an emergency fault latch, and any AI input holds the
            # ledger could not release (their names only, never content).
            "emergency": bool(self._emergency),
            "pending_holds": list(self.input_ledger.pending_cached()),
            # Issue #25: the last recorded fail-open fault
            # ({site, error, at_monotonic}), or None if no fail-open has
            # fired in this process. Pairs with "emergency": emergency
            # says the channel is latched, last_fault says why.
            "last_fault": dict(self._last_fault) if self._last_fault else None,
            # Issue #40: the indicator's own sub-state. "degraded"
            # (border + banner visible, cursor ring unplaced) is
            # surfaced for diagnosis but never feeds "wedged" or the
            # recovery ladder — the health probe stays True for it, so
            # a cosmetic sub-part cannot latch the channel again.
            "indicator": self._indicator_state(),
            # Issue #43 item 5: hook/monitor liveness as its own
            # sub-state. "dead" is fatal for the current lease (the
            # fail-safe latches unavailable); recovery is the existing
            # scoped coordinator restart when health_recovery is on,
            # never a blind in-place rehook loop on a dead pump.
            "hooks": self._hooks_state(),
        }

    def set_recovery_handler(self, handler: Callable[[], str] | None) -> None:
        """Register the scoped recovery action used when the channel wedges.

        Only consulted when ``health_recovery`` is enabled in config; the
        handler runs at most once per cooldown and every attempt is logged
        and surfaced in the status health block.
        """
        self._recovery_handler = handler

    def set_escalation_handler(self, handler: Callable[[str], None] | None) -> None:
        """Register the process-exit action for unrecoverable faults (#25).

        Consulted only when ``health_recovery`` is enabled and the
        in-process recovery record proves thread restarts cannot clear
        the fault (repeated failed attempts, or the latch re-tripping
        despite successful restarts). The coordinator records the
        escalation in recovery_events and logs it *before* invoking the
        handler, and never invokes it while a call is active. With no
        handler registered the escalation is still recorded and logged —
        exiting is a deployment wiring decision (see __main__).
        """
        self._escalation_handler = handler

    def _escalation_reason(self) -> str | None:
        """Why the recovery record proves thread restarts cannot clear
        the fault (#25), or None while another in-process attempt is
        still worth making. Prunes the sliding window as a side effect.
        """
        cutoff = time.monotonic() - _ESCALATION_WINDOW_SECONDS
        self._failed_recovery_at = [
            t for t in self._failed_recovery_at if t >= cutoff
        ]
        self._latch_recovery_at = [
            t for t in self._latch_recovery_at if t >= cutoff
        ]
        if len(self._failed_recovery_at) >= _ESCALATION_FAILURE_THRESHOLD:
            return "repeated_recovery_failures"
        if len(self._latch_recovery_at) >= _ESCALATION_LATCH_THRESHOLD:
            return "latch_retrips"
        return None

    def _escalate(self, reason: str, *, trigger: str) -> bool:
        """Issue #25: hand the fault to the process supervisor.

        The escalation is appended to recovery_events and logged BEFORE
        the handler runs, so the ControlStatus response that triggered
        it (status() re-snapshots when this returns True) already names
        it. Callers must guarantee no call is active — _maybe_recover
        defers via _escalation_pending_reason instead of calling this.
        With no handler registered the escalation is still recorded and
        logged; the exit itself is deployment wiring (see __main__).
        """
        self._escalation_pending_reason = None
        event = {
            "action": "process_restart_escalation",
            "outcome": (
                "escalating to process restart: in-process recovery "
                f"cannot clear the fault ({reason})"
            ),
            "trigger": trigger,
            "reason": reason,
            "at_monotonic": round(time.monotonic(), 1),
        }
        with self._lock:
            self._recovery_events.append(event)
        logger.critical("Control channel recovery escalation: %s", event)
        from agentic_windows_mcp.infrastructure.trace import record_event

        record_event("recovery_escalation", reason=reason, trigger=trigger)
        handler = self._escalation_handler
        if handler is None:
            logger.critical(
                "Escalation handler not registered; process exit skipped"
            )
            return True
        try:
            handler(reason)
        except Exception:
            logger.exception("Escalation handler failed")
        return True

    def recovery_tick(self) -> bool:
        """One recovery/escalation evaluation with no status poll (#41).

        status() calls _maybe_recover for observers; until #41 that
        was the ONLY driver, so the ladder advanced only while someone
        polled ControlStatus. On 15/11/2026 the record held 3 latch
        recoveries inside the 900 s window and escalation was
        arithmetically due, yet no qualifying evaluation ran for the
        remaining life of the process — a wedged channel generates few
        polls precisely when it needs the ladder most. The recovery
        driver thread calls this on a cadence; tests drive it directly.
        Returns True when an attempt or escalation was recorded.
        """
        if not self.enabled:
            return False
        # Issue #45: a parked coordinator (handler teardown failed,
        # _stop left set) must keep evaluating retry/escalation while
        # idle — that evaluation is the only path out. An intentional
        # stop() sets _stopping and still parks the tick for good.
        if self._stop.is_set() and not (self._recovery_parked and not self._stopping):
            return False
        if self._emergency:
            self._mark_unavailable()
        with self._lock:
            result = self._snapshot_locked(time.monotonic())
        return self._maybe_recover(result)

    def _recovery_loop(self, stop_event: threading.Event) -> None:
        """Recovery driver cadence (issue #41): tick once a second
        while this start() generation runs. The handler the tick may
        invoke restarts the coordinator (stop()+start()), which sets
        this generation's stop event — the loop then exits and the new
        start()'s driver takes over. Issue #45: the loop exits ONLY on
        its captured stop event, never on _stop itself — a driver
        re-established after a failed handler teardown must keep
        ticking while the coordinator sits parked in the stopped
        state, and stop() always sets the captured event, so
        intentional shutdown still reaps the driver."""
        while not stop_event.wait(1.0):
            try:
                self.recovery_tick()
            except Exception:
                logger.exception("Control recovery driver tick failed")

    def _maybe_recover(self, result: dict) -> bool:
        health = result.get("health") or {}
        if not (self.health_recovery and self._recovery_handler):
            return False
        # Issue #25: an escalation earned earlier but deferred because a
        # call was active fires as soon as the calls drain. The recovery
        # record already proved thread restarts cannot clear the fault;
        # a momentarily healthy poll does not disprove that record, so
        # this check precedes the trigger and cooldown gates.
        pending_reason = self._escalation_pending_reason
        if pending_reason is not None and not self._active_calls:
            # Issue #45: no _stop exclusion here — an escalation earned
            # before a handler teardown parked the coordinator must
            # still fire once calls drain; the record already proved
            # in-process recovery cannot clear the fault.
            return self._escalate(pending_reason, trigger="deferred")
        # Two triggers share the same scoped handler (a restart of the
        # input monitor/watchdog threads via stop()+start()):
        #  - "wedged": the conservative health verdict (dead watchdog,
        #    stale heartbeat, or a call in flight far too long).
        #  - "unavailable_latch": the coordinator has sat in "unavailable"
        #    past the grace period without the worker loop's rehook
        #    recovery clearing it. The latch alone never reads as wedged
        #    (watchdog alive, heartbeat fresh, no call in flight), so
        #    without this trigger a transient fault that latches the
        #    state — e.g. a failed hold release after an otherwise
        #    successful call — would lock the channel until the whole
        #    server process is restarted by hand.
        latched = (
            result.get("state") == "unavailable"
            and self._unavailable_since is not None
            and time.monotonic() - self._unavailable_since
            >= _UNAVAILABLE_LATCH_GRACE_SECONDS
            and not self._stop.is_set()
        )
        # Issue #45: the parked state is a trigger of its own. A
        # handler run that raised inside stop() leaves _stop set,
        # which excludes both triggers above and (before this fix)
        # every future evaluation — the channel parked permanently
        # with the failure counter stuck below the escalation
        # threshold. While parked, ticks keep re-attempting recovery
        # on the same cooldown and evaluate escalation outside the
        # trigger/cooldown gates below.
        parked = self._recovery_parked and self._stop.is_set() and not self._stopping
        if not (health.get("wedged") or latched or parked):
            return False
        if parked:
            # Escalation arithmetic is evaluated even inside the
            # cooldown: the record may already prove in-process
            # recovery cannot clear the fault (e.g. the failure that
            # parked us was the second in the window), and waiting
            # out a cooldown to say so only extends the outage.
            reason = self._escalation_reason()
            if reason is not None:
                if self._active_calls:
                    self._escalation_pending_reason = reason
                    return True
                if not self._recovery_lock.acquire(blocking=False):
                    return False
                try:
                    return self._escalate(reason, trigger="parked_recovery")
                finally:
                    self._recovery_lock.release()
        if time.monotonic() - self._last_recovery_at < 120.0:
            return False
        if not self._recovery_lock.acquire(blocking=False):
            return False
        trigger = (
            "wedged"
            if health.get("wedged")
            else "unavailable_latch"
            if latched
            else "parked_recovery"
        )
        try:
            self._last_recovery_at = time.monotonic()
            # Issue #25: once the record proves thread restarts cannot
            # clear the fault, escalate instead of spending another
            # attempt — or defer while a call is active (never exit
            # mid-call); the deferred escalation fires from the pending
            # check above once the calls drain.
            reason = self._escalation_reason()
            if reason is not None:
                if self._active_calls:
                    self._escalation_pending_reason = reason
                    return True
                return self._escalate(reason, trigger=trigger)
            failed = False
            try:
                outcome = self._recovery_handler()
                event = {
                    "action": "wedged_channel_recovery",
                    "outcome": str(outcome),
                    "trigger": trigger,
                }
            except Exception as e:  # Recovery must never take status down.
                failed = True
                event = {
                    "action": "wedged_channel_recovery",
                    "outcome": f"error: {type(e).__name__}: {e}",
                    "trigger": trigger,
                }
            if failed:
                self._failed_recovery_at.append(self._last_recovery_at)
            if trigger == "unavailable_latch":
                self._latch_recovery_at.append(self._last_recovery_at)
            event["at_monotonic"] = round(self._last_recovery_at, 1)
            with self._lock:
                self._recovery_events.append(event)
            # Issue #45 (A): a handler run must never leave the
            # coordinator silently parked. If it ended stopped —
            # stop() raised before start() could run, or the handler
            # stopped without restarting — try to re-arm immediately:
            # the monitor thread that outlived the join timeout may
            # have exited since, in which case start() succeeds and
            # the channel is back. If re-arming fails, record the
            # park so ticks keep evaluating (B) and make sure a
            # recovery driver survives to drive them (C).
            if self._stop.is_set() and not self._rearm_after_handler():
                self._recovery_parked = True
                # This stop was recovery-internal, not a shutdown:
                # clear the shutdown gate stop() set, so parked
                # evaluation proceeds. A later intentional stop()
                # sets it again.
                self._stopping = False
                if not failed:
                    # The handler "succeeded" yet left the channel
                    # stopped and un-rearmable: that is a failed
                    # recovery for escalation purposes, or parked
                    # retries could loop forever below threshold.
                    self._failed_recovery_at.append(self._last_recovery_at)
                self._ensure_recovery_driver()
                # Issue #45 (B): handler teardown failure is the
                # Class C native-wedge signature — evaluate
                # escalation now, outside the trigger/cooldown
                # gates, instead of waiting for a future trigger
                # the parked state would have excluded anyway.
                reason = self._escalation_reason()
                if reason is not None:
                    if self._active_calls:
                        self._escalation_pending_reason = reason
                    else:
                        return self._escalate(reason, trigger=trigger)
            logger.warning("Control channel recovery attempt: %s", event)
            from agentic_windows_mcp.infrastructure.trace import record_event

            record_event(
                "recovery_attempt",
                action=event.get("action"),
                outcome=event.get("outcome"),
                trigger=trigger,
            )
        finally:
            self._recovery_lock.release()
        return True

    def _ensure_recovery_driver(self) -> None:
        """Issue #45 (C): keep a recovery driver alive while parked.

        stop() retires the current generation's driver; when the
        handler then fails, nothing ticks recovery_tick() and the
        ladder freezes. Re-establish the driver so parked retry /
        escalation evaluation continues while idle. No-op when
        recovery is unarmed or a driver is already running (the
        surviving-driver case after a successful re-arm).
        """
        if not (self.health_recovery and self._recovery_handler):
            return
        driver = self._recovery_driver
        if (
            driver is not None
            and driver.is_alive()
            and self._recovery_driver_stop is not None
            and not self._recovery_driver_stop.is_set()
        ):
            return
        # A live driver whose stop event is already set is a retiring
        # generation (stop() ran inside the handler): it exits on its
        # captured event, so spawn its replacement now rather than
        # leaving the new generation driverless.
        driver_stop = threading.Event()
        self._recovery_driver_stop = driver_stop
        self._recovery_driver = threading.Thread(
            target=self._recovery_loop,
            args=(driver_stop,),
            name="agentic-windows-mcp-recovery",
            daemon=True,
        )
        self._recovery_driver.start()

    def _rearm_after_handler(self) -> bool:
        """Issue #45 (A): try to restart a coordinator a recovery
        handler left stopped. Returns True when the coordinator is
        running again (park cleared by start()). A monitor thread
        that genuinely outlived its join timeout makes start()
        raise; that is the parked case the caller records — never
        propagate it into the recovery bookkeeping.
        """
        try:
            self.start()
        except Exception:
            logger.warning(
                "Recovery handler left the coordinator stopped and "
                "re-arming failed; parked recovery evaluation continues",
                exc_info=True,
            )
            return False
        return not self._stop.is_set()

    def _snapshot_locked(self, now: float) -> dict:
        state = (
            "disabled"
            if not self.enabled
            else "unavailable"
            if self._emergency or self._stop.is_set() or self._state == "unavailable"
            else "user"
            if self._fast_takeover
            else "takeover_pending"
            if self._fast_pending and self._state == "ai"
            else self._state
        )
        last_input = max(self._last_user, self._last_physical_event)
        wait = max(0.0, last_input + self.idle_timeout_seconds - now) if state == "user" else 0.0
        return {
            "state": state,
            "generation": self._generation,
            "wait_seconds": wait,
            "enabled": self.enabled,
            "policy": self.policy,
            "idle_timeout_seconds": self.idle_timeout_seconds,
            "health": self._health_locked(now),
        }

    def status(self) -> dict:
        if not self.enabled:
            # A read must not tick ownership or release holds between MCP calls.
            return self._snapshot_locked(time.monotonic())
        if self._emergency:
            self._mark_unavailable()
        now = time.monotonic()
        with self._lock:
            changed = self._set_locked("unavailable") if self._emergency else self._tick_locked(now)
            result = self._snapshot_locked(now)
        if changed:
            self._notify(result)
        if self._maybe_recover(result):
            # Surface the attempt (and the post-recovery state) in the
            # same response instead of making the caller poll again.
            with self._lock:
                result = self._snapshot_locked(time.monotonic())
        return result

    def _notify(self, result: dict) -> None:
        if result["state"] != "ai":
            # Serialize hold cleanup against a new lease, before any listener
            # can wait on a visual effect or an MCP transport.
            with self._lock:
                if result["generation"] != self._generation:
                    return
                try:
                    self.input_ledger.release_all()
                except Exception as exc:
                    self._fail_open(site="notify.release_all", error=exc)
                    self._set_locked("unavailable")
                    result = self._snapshot_locked(time.monotonic())
        for listener in tuple(self._listeners):
            try:
                listener(result)
            except Exception:
                pass  # A disconnected MCP session must not hold desktop control.

    def _set_locked(self, state: str) -> bool:
        if state == self._state:
            return False
        self._state = state
        if state == "unavailable":
            self._unavailable_since = time.monotonic()
        else:
            self._unavailable_since = None
        if state != "ai":
            self.input_ledger.block_new()
        self._generation += 1
        self._visual_armed = state == "ai" and self._health_probe is None
        self._visual_paused = False
        self._dialog_yield = False
        self._visual_event_stamp = self._last_physical_event
        self._raw_distance = 0.0
        self._raw_device = None
        if state == "ai":
            self._motion_since = time.monotonic()
        if state != "takeover_pending":
            self._fast_pending = False
        self._suppress = self._visual_armed and not self._emergency
        if self._stop.is_set():
            self._suppress = False
            self.input_ledger.block_new()
        self._deadline = time.monotonic() + 1.0 if self._suppress else 0.0
        return True

    def _tick_locked(self, now: float) -> bool:
        # Zero means no input has been observed, even with a timeout longer than uptime.
        stamp = self._last_physical_event
        recent = stamp > 0 and now - stamp < self.idle_timeout_seconds
        if self._state == "ready" and recent:
            self._last_user = self._last_physical_event
            # AGENT-PRIORITY PATCH (2026-10-25): recent physical input never
            # moves the coordinator to "user"; agent calls stay unblocked.
            return self._set_locked("ready")
        if (
            self._state == "user"
            and not self._pressed
            and not self._mouse_down
            and now - max(self._last_user, self._last_physical_event) >= self.idle_timeout_seconds
        ):
            return self._set_locked("ready")
        if self._state == "ai" and not self._active_calls and now >= self._lease_until:
            if recent:
                self._last_user = self._last_physical_event
            # AGENT-PRIORITY PATCH (2026-10-25): lease expiry goes to "ready"
            # even when the user was just active.
            return self._set_locked("ready")
        return False

    def begin_call(self, name: str) -> int:
        if self._monitor_dead() and not self._emergency:
            self._fail_open(
                site="hook.monitor_dead",
                detail="input monitor thread dead; hooks, suppression and takeover chord are gone",
            )
        if self._emergency:
            self._mark_unavailable()
        now = time.monotonic()
        with self._lock:
            changed = self._set_locked("unavailable") if self._emergency else self._tick_locked(now)
            # AGENT-PRIORITY PATCH (2026-10-25): no PHYSICAL_INPUT_HELD veto —
            # a key/button the user happens to hold never blocks an agent call.
            if (
                self._stop.is_set()
                or self._emergency
                or self._fast_takeover
                or self._fast_pending
                or self._rotating
                or self._visual_paused
                or self._state not in ("ready", "ai")
            ):
                status = self._snapshot_locked(now)
                code = {"user": "USER_CONTROL", "takeover_pending": "TAKEOVER_PENDING"}.get(
                    status["state"], "CONTROL_UNAVAILABLE"
                )
                raise ControlBlocked(code, status)
            try:
                self.input_ledger.enable()  # Any failed release keeps the lease closed.
            except RuntimeError as exc:
                self._fail_open(site="begin_call.ledger_enable", error=exc)
                self._set_locked("unavailable")
                raise ControlBlocked("CONTROL_UNAVAILABLE", self._snapshot_locked(now)) from None
            # stop() may run while enable() waits for the input ledger lock.
            if self._stop.is_set():
                self.input_ledger.block_new()
                raise ControlBlocked("CONTROL_UNAVAILABLE", self._snapshot_locked(now))
            changed = self._set_locked("ai") or changed
            self._active_calls += 1
            if self._active_calls == 1:
                self._call_started_at = now
                self._call_name = name
            token = self._generation
            result = self._snapshot_locked(now)
        if changed:
            self._begin_notification.active = True
            try:
                self._notify(result)
            finally:
                self._begin_notification.active = False
        return token

    def checkpoint(self, token: int) -> None:
        with self._lock:
            if self._monitor_dead() and not self._emergency:
                # Fail-safe (#43 item 5): stop the lease at the next
                # input step instead of acting without lockout/takeover.
                self._fail_open(
                    site="hook.monitor_dead",
                    detail="input monitor thread dead; hooks, suppression and takeover chord are gone",
                )
            request_closed = current_request_closed.get()
            if (
                (request_closed is not None and request_closed.is_set())
                or self._stop.is_set()
                or self._state != "ai"
                or self._generation != token
                or self._fast_takeover
                or self._fast_pending
                or self._rotating
                or self._emergency
                or not self._suppress
            ):
                status = self._snapshot_locked(time.monotonic())
                status["executed_steps"] = get_step_count()
                raise ControlBlocked("CONTROL_PREEMPTED", status)

    def checkpoint_current(self) -> None:
        """Validate each desktop input step inside a guarded MCP call."""
        token = current_token.get()
        if token is not None:
            self.checkpoint(token)

    def record_step_current(self) -> None:
        counter = current_steps.get()
        if current_token.get() is not None and counter is not None:
            counter.value += 1

    def physical_key_down(self, vk: int) -> bool:
        # A swallowed physical down did not reach the app, so the AI must
        # release its own injected down when its tool is preempted. Hook
        # callbacks mutate this set concurrently: use atomic membership checks
        # rather than iterating it while resolving left/right modifiers.
        normalized = _key(vk)
        aliases = {
            0x10: (0x10, 0xA0, 0xA1),
            0x11: (0x11, 0xA2, 0xA3),
            0x12: (0x12, 0xA4, 0xA5),
        }
        return any(key in self._delivered_keys for key in aliases.get(normalized, (vk,)))

    def physical_mouse_down(self, button: str) -> bool:
        return {"left": 1, "right": 2, "middle": 3}[button] in self._delivered_mouse

    def end_call(self, token: int) -> None:
        with self._lock:
            self._active_calls = max(0, self._active_calls - 1)
            if not self._active_calls and self._call_started_at:
                self._last_call_seconds = time.monotonic() - self._call_started_at
                self._last_call_name = self._call_name
                self._call_started_at = 0.0
                self._call_name = None
            if self._state in ("ai", "takeover_pending") and not self._active_calls:
                self._lease_until = time.monotonic() + 15.0

    def start(self) -> None:
        if not self.enabled:
            self.input_ledger.enable()
            return  # No physical input monitor, watchdog, or ownership notifications.
        if self._thread and self._thread.is_alive():
            if self._stop.is_set():
                raise RuntimeError("Previous physical input monitor has not stopped")
            return
        self._stop.clear()
        self._fault_token = object()
        self._rehook_completed = None
        self._release_requested.clear()
        self._ready.clear()
        self._startup_error = None
        if not _interactive_desktop():
            raise RuntimeError("No active interactive desktop for physical input control")
        self.input_ledger.release_all()
        self.input_ledger.enable()
        self._emergency = False
        # Issue #45: a successful start() ends any parked recovery
        # state and any shutdown in progress.
        self._recovery_parked = False
        self._stopping = False
        self._fast_takeover = False
        self._fast_pending = False
        self._rotating = False
        self._thread = threading.Thread(target=self._run, name="agentic-windows-mcp-input", daemon=True)
        self._thread.start()
        if not self._ready.wait(3.0) or self._startup_error:
            self.stop()
            raise RuntimeError("Physical input monitor could not start") from self._startup_error
        self._watchdog = threading.Thread(
            target=self._watch, name="agentic-windows-mcp-input-watch", daemon=True
        )
        self._watchdog.start()
        # Issue #41: while recovery is armed, a driver thread advances
        # the recovery/escalation ladder on its own cadence — the
        # ladder must not depend on ControlStatus polls (see
        # recovery_tick). Armed-ness is read here, at start() time,
        # matching how the lifespan registers the handlers first.
        self._ensure_recovery_driver()
        # Issue #46: claim dual-instance presence now that the
        # monitor is up. Idempotent across generation restarts and
        # never raises — detection failure must not break arming.
        self._presence.arm()
        with self._lock:
            now = time.monotonic()
            # A new server must not impose a cooldown without physical input.
            elapsed = now - self._last_physical_event
            recent_input = self._last_physical_event > 0 and elapsed < self.idle_timeout_seconds
            if recent_input:
                self._last_user = self._last_physical_event
            # AGENT-PRIORITY PATCH (2026-10-25): startup never enters "user".
            self._set_locked("ready")
            result = self._snapshot_locked(now)
        self._notify(result)

    def stop(self) -> None:
        if not self.enabled:
            self.input_ledger.block_new()
            self.input_ledger.release_all()
            return
        # Issue #45: mark the shutdown gate before publishing the
        # stop. A recovery-internal stop() is un-marked by
        # _maybe_recover if the handler parks; a lifespan stop()
        # keeps the gate set so parked evaluation cannot resurrect
        # the coordinator during shutdown.
        self._stopping = True
        self._stop.set()  # Publish shutdown before revoking input permissions.
        self._suppress = False
        self._deadline = 0.0
        self.input_ledger.block_new()
        self._release_requested.set()  # Wake the watchdog before joining it.
        # Issue #41: retire this generation's recovery driver. The
        # join is skipped when stop() runs ON the driver itself (the
        # recovery handler restarts the coordinator from there); that
        # driver sees its captured stop event set and exits by itself.
        driver = self._recovery_driver
        if self._recovery_driver_stop is not None:
            self._recovery_driver_stop.set()
        if driver is not None and driver is not threading.current_thread():
            driver.join(timeout=1.0)
        if self._thread:
            self._thread.join(timeout=2.0)
        if self._watchdog:
            self._watchdog.join(timeout=1.0)
        with self._lock:
            changed = self._set_locked("unavailable")
            result = self._snapshot_locked(time.monotonic())
        try:
            self.input_ledger.release_all()
        finally:
            if changed:
                self._notify(result)
        if (self._thread and self._thread.is_alive()) or (
            self._watchdog and self._watchdog.is_alive()
        ):
            raise RuntimeError("Physical input monitor did not stop cleanly")
        self._events = queue.Queue(maxsize=4096)
        self._pressed.clear()
        self._mouse_down.clear()
        self._delivered_keys.clear()
        self._delivered_mouse.clear()
        self._quarantine.clear()
        self._thread = self._watchdog = None
        # Clear the driver refs only if they still name the generation
        # this stop() retired — a handler-driven stop()+start() pair
        # installs the next generation's driver from start(), after
        # this stop() has fully returned.
        if self._recovery_driver is driver:
            self._recovery_driver = None
            self._recovery_driver_stop = None

    def _fail_open(
        self,
        site: str = "unknown",
        error: BaseException | None = None,
        detail: str | None = None,
    ) -> None:
        # Issue #25: record the fault before latching — which call site
        # fired and the exception summary when the caller has one — so
        # the latch is diagnosable from ControlStatus (health.last_fault)
        # instead of only ever presenting as an anonymous emergency.
        # Issue #26: condition faults have no exception to pass (a stale
        # heartbeat, an expired deadline, a dead thread); those callers
        # pass ``detail`` with the measured condition instead, so no
        # fail-open path records a bare site with error null and no
        # reason. Plain attribute writes only, ahead of the existing
        # body: hook callbacks reach this via _queue and must never wait
        # on a lock.
        self._last_fault = {
            "site": site,
            "error": f"{type(error).__name__}: {error}" if error is not None else None,
            "detail": detail,
            "at_monotonic": round(time.monotonic(), 1),
        }
        logger.error(
            "Control channel fail-open (site=%s): %s",
            site,
            self._last_fault["error"]
            or self._last_fault["detail"]
            or "no exception supplied",
        )
        self._fault_token = object()  # Invalidate any older successful hook installation.
        self._suppress = False
        self._deadline = 0.0
        self.input_ledger.block_new()  # Atomic flag; hooks must never wait for AI injection.
        self._emergency = True
        self._rotate = True
        # Hook callbacks must not wait on SendInput or the ledger lock. Wake
        # the existing watchdog to clear AI holds immediately off-hook.
        self._release_requested.set()

    def _mark_unavailable(self) -> None:
        # Clear injected holds before any visual or MCP listener can delay us.
        self.input_ledger.block_new()
        try:
            self.input_ledger.release_all()
        except Exception:
            pass  # Keep failed holds for the next watchdog/recovery attempt.
        if not self._lock.acquire(blocking=False):
            return
        try:
            changed = self._set_locked("unavailable")
            result = self._snapshot_locked(time.monotonic())
        finally:
            self._lock.release()
        if changed:
            self._notify(result)

    def _recover_after_rehook(
        self, fault=None, *, healthy: bool | None = None, sampled_at: float | None = None
    ) -> None:
        """Reopen the lease only after hooks, display and held inputs are safe."""
        if healthy is not None and sampled_at is None:
            return  # A caller-supplied health result must include its observation time.
        fault = self._fault_token if fault is None else fault

        def current():
            if fault is not self._fault_token or self._stop.is_set():
                return False
            return sampled_at is None or time.monotonic() - sampled_at < 0.25

        if not self._emergency or not current():
            return
        try:
            self.input_ledger.release_all()
            if self.input_ledger.pending():
                return
            # Production supplies its freshly throttled health result. Direct
            # callers must obtain their own proof, never reuse a cached result.
            if healthy is None:
                healthy = (
                    self._health_probe is None or self._health_probe()
                ) and _interactive_desktop()
                sampled_at = time.monotonic()
            if not healthy:
                return
            with self._lock:
                if not current():
                    return
                self.input_ledger.enable()
                if not current():
                    self.input_ledger.block_new()
                    return
                self._emergency = False
                self._fast_takeover = False
                self._fast_pending = False
                self._last_user = time.monotonic()
                # AGENT-PRIORITY PATCH (2026-10-25): recovery returns to "ready".
                changed = self._set_locked("ready")
                if not current():
                    self._emergency = True
                    self._set_locked("unavailable")
                    self.input_ledger.block_new()
                    return
                result = self._snapshot_locked(self._last_user)
        except Exception:
            return  # A failed release or health check keeps control unavailable.
        if changed:
            self._notify(result)

    def _queue(self, event: tuple) -> None:
        try:
            self._events.put_nowait(event)
            self._release_requested.set()  # Wake coordination without blocking the hook pump.
        except queue.Full as exc:
            self._fail_open(site="queue.full", error=exc)

    def _physical_mouse(self, code, wparam, lparam):
        return control_hooks.physical_mouse(self, code, wparam, lparam)

    def _physical_key(self, code, wparam, lparam):
        return control_hooks.physical_key(self, code, wparam, lparam)

    def _raw_input(self, lparam) -> None:
        control_hooks.raw_input(self, lparam)

    def _handle(self, event: tuple) -> None:
        now = time.monotonic()
        with self._lock:
            if self._emergency:
                changed = self._set_locked("unavailable")
            else:
                changed = self._tick_locked(now)
                kind = event[0]
                # AGENT-PRIORITY PATCH v2 (2026-10-25): ordinary physical
                # input (keys, clicks, mouse travel) never preempts an AI
                # lease and never parks the coordinator in "user". The ONLY
                # user takeover is the Ctrl+Alt+Shift+Space chord, which
                # arrives here as a "hotkey" event and is honored below.
                if (
                    kind in ("key", "point", "raw")
                    and self._state == "ai"
                    and not self._visual_armed
                ):
                    # Physical input was delivered while the indicator was not armed.
                    self._last_user = now
                # The tick above may expire the AI lease before this queued
                # takeover is consumed. Always acknowledge its fast-path flag.
                if kind == "hotkey":
                    self._last_user = now
                    # AGENT-PRIORITY PATCH v2: sole takeover path — the chord
                    # hands control back to the user (state "user" until the
                    # usual idle timeout returns it to "ready").
                    changed = self._set_locked("user") or changed
                    self._fast_takeover = False
                elif kind in ("key", "point", "raw") and self._state in ("ready", "user"):
                    # Bookkeeping only: "ready" stays ready (agent unblocked),
                    # "user" stays user (a chord takeover lasts until the
                    # idle tick in _tick_locked returns it to "ready").
                    self._last_user = now
                elif kind == "raw" and self._state == "ai":
                    device, dx, dy = event[1:4]
                    stamp = event[4] if len(event) > 4 else now
                    if (dx or dy) and stamp >= self._motion_since:
                        if device != self._raw_device or stamp - self._last_move >= 0.5:
                            self._raw_distance = 0.0
                        self._raw_device = device
                        self._last_move = stamp
                        # Sum path length, not signed displacement. Keep motion
                        # in native device units; hook coordinates include AI
                        # cursor movement and must not contribute a second time.
                        self._raw_distance += math.hypot(dx, dy)
                        # AGENT-PRIORITY PATCH (2026-10-25): mouse travel no
                        # longer accumulates into a takeover, however far.
            result = self._snapshot_locked(now)
        if changed:
            self._notify(result)

    def _install_hooks(self, instance) -> None:
        mouse = _user32.SetWindowsHookExW(14, self._mouse_callback, instance, 0)
        key = _user32.SetWindowsHookExW(13, self._key_callback, instance, 0)
        if not mouse or not key:
            if mouse:
                _user32.UnhookWindowsHookEx(mouse)
            if key:
                _user32.UnhookWindowsHookEx(key)
            raise ctypes.WinError(ctypes.get_last_error())
        old_mouse, old_key = self._mouse_hook, self._key_hook
        self._mouse_hook, self._key_hook = mouse, key
        for old in (old_mouse, old_key):
            if old:
                _user32.UnhookWindowsHookEx(old)

    def _run(self) -> None:
        # Keep the Win32 message pump alongside its raw-input structures.
        run_input_monitor(self)

    def _watch(self) -> None:
        run_control_worker(self, _interactive_desktop)


_controller = ControlCoordinator()


def get_controller() -> ControlCoordinator:
    return _controller
