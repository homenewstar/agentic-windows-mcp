"""Dual-instance control-plane detection (issue #46).

Direction D of the issue #45 investigation, at the approved
detect-and-surface level only: two server processes on one desktop
can both arm the control plane (low-level input hooks, overlay,
indicator), and until now nothing noticed. The real deployment runs
two instances per PC on purpose (standalone + a bundled copy), so a
second instance is never refused or degraded here — it is detected,
surfaced as ``health.dual_instance`` in ControlStatus, and logged
once per transition, so interference has evidence before any heavier
coordination is designed.

Mechanism: slot mutexes in the user session namespace
(``Local\\AgenticWindowsMCP.ControlPlane.{0..3}``). An instance that
arms the control plane claims the lowest free slot by creating its
mutex; ``ERROR_ALREADY_EXISTS`` means the slot is held by a live
instance. Presence is then probed with ``OpenMutexW`` on the other
slots, which never creates the object, so probing cannot manufacture
a peer. A crashed instance's handles are closed by the OS and its
slot object disappears with the last handle, so abandonment needs no
cleanup. Presence is process-lifetime: a recovery stop()/start()
pair inside one process neither releases nor re-claims the slot, so
generation restarts cannot false-positive, and a supervisor restart
overlap is filtered by requiring the raw verdict to agree on
consecutive probes before the surfaced state flips.

Detection failure (Win32 API error, non-Windows) degrades to
"unknown": the surfaced flag keeps its last confirmed value (False
before any confirmation) and arming/calls are never affected.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Callable, Protocol

logger = logging.getLogger(__name__)

# Session-scoped (Local\) so instances in different user sessions on
# the same machine do not see each other — they drive different
# desktops. Four slots: standalone + bundled + headroom; a fifth
# instance finds every slot taken, which is itself proof of dual.
_MUTEX_PREFIX = r"Local\AgenticWindowsMCP.ControlPlane."
_SLOT_COUNT = 4
_PROBE_INTERVAL_SECONDS = 5.0
_CONFIRM_PROBES = 2


class PresenceBackend(Protocol):
    """Thin named-mutex surface; faked in tests."""

    def claim(self, name: str) -> object | None:
        """Create the named mutex. Returns a handle when this process
        newly created it (slot claimed), None when it already existed
        (slot held by another live instance). Raises OSError on API
        failure."""
        ...

    def exists(self, name: str) -> bool:
        """True when the named mutex currently exists. Must not create
        it. Raises OSError on API failure."""
        ...

    def release(self, handle: object) -> None:
        """Close a handle returned by claim()."""
        ...


class _Win32PresenceBackend:
    """ctypes kernel32 backend; loaded lazily so this module imports
    on any platform and only touches Win32 when armed."""

    _ERROR_FILE_NOT_FOUND = 2
    _ERROR_ALREADY_EXISTS = 183
    _SYNCHRONIZE = 0x00100000

    def __init__(self) -> None:
        import ctypes
        from ctypes import wintypes

        self._ctypes = ctypes
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateMutexW.argtypes = [
            wintypes.LPVOID,
            wintypes.BOOL,
            wintypes.LPCWSTR,
        ]
        kernel32.CreateMutexW.restype = wintypes.HANDLE
        kernel32.OpenMutexW.argtypes = [
            wintypes.DWORD,
            wintypes.BOOL,
            wintypes.LPCWSTR,
        ]
        kernel32.OpenMutexW.restype = wintypes.HANDLE
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        self._kernel32 = kernel32

    def claim(self, name: str) -> object | None:
        handle = self._kernel32.CreateMutexW(None, False, name)
        error = self._ctypes.get_last_error()
        if not handle:
            raise OSError(error, f"CreateMutexW({name}) failed")
        if error == self._ERROR_ALREADY_EXISTS:
            # Another live instance created it first; do not keep a
            # handle open or the object would outlive its owner and
            # look like a permanent peer.
            self._kernel32.CloseHandle(handle)
            return None
        return handle

    def exists(self, name: str) -> bool:
        handle = self._kernel32.OpenMutexW(self._SYNCHRONIZE, False, name)
        if handle:
            self._kernel32.CloseHandle(handle)
            return True
        error = self._ctypes.get_last_error()
        if error == self._ERROR_FILE_NOT_FOUND:
            return False
        raise OSError(error, f"OpenMutexW({name}) failed")

    def release(self, handle: object) -> None:
        self._kernel32.CloseHandle(handle)


def _default_backend() -> PresenceBackend | None:
    try:
        return _Win32PresenceBackend()
    except Exception:
        # Non-Windows or kernel32 unavailable: detection is inert.
        logger.debug("Dual-instance detection unavailable", exc_info=True)
        return None


class DualInstanceDetector:
    """Claims a presence slot on arm() and tracks whether another
    instance holds one too. All public methods are safe to call from
    any thread and never raise into the caller."""

    def __init__(
        self,
        backend: PresenceBackend | None = None,
        *,
        slot_count: int = _SLOT_COUNT,
        probe_interval_seconds: float | None = _PROBE_INTERVAL_SECONDS,
        confirm_probes: int = _CONFIRM_PROBES,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        # backend=None means "build the platform backend lazily on
        # arm()"; tests inject a fake. An explicitly inert detector
        # is backend=False via the _backend_ready flag below.
        self._backend = backend
        self._backend_ready = backend is not None
        self._slot_count = slot_count
        self._probe_interval = probe_interval_seconds
        self._confirm_probes = max(1, confirm_probes)
        self._clock = clock
        self._lock = threading.Lock()
        self._armed = False
        self._slot: int | None = None
        self._handle: object | None = None
        self._dual = False
        self._dual_since: float | None = None
        self._pending_raw: bool | None = None
        self._pending_count = 0
        self._probe_error_logged = False
        self._probe_thread: threading.Thread | None = None
        self._probe_stop: threading.Event | None = None

    @property
    def dual_instance(self) -> bool:
        with self._lock:
            return self._dual

    def dual_age_seconds(self) -> float | None:
        """Seconds since dual-armed was confirmed, or None."""
        with self._lock:
            if not self._dual or self._dual_since is None:
                return None
            return max(0.0, self._clock() - self._dual_since)

    def arm(self) -> None:
        """Claim a presence slot and start probing. Idempotent: a
        same-process generation restart re-entering start() keeps the
        slot it already holds. Never raises."""
        with self._lock:
            if self._armed:
                return
            self._armed = True
        try:
            self._arm_locked_out()
        except Exception:
            # Detection must never break arming the control plane.
            # Reset so a later start() can retry; no slot is held at
            # this point (claim either succeeded and broke the loop,
            # or raised before holding anything).
            with self._lock:
                self._armed = False
            logger.warning("Dual-instance detection failed to arm", exc_info=True)

    def _arm_locked_out(self) -> None:
        if not self._backend_ready:
            self._backend = _default_backend()
            self._backend_ready = True
        if self._backend is None:
            return  # Inert on this platform; dual stays False.
        taken = 0
        for slot in range(self._slot_count):
            handle = self._backend.claim(self._slot_name(slot))
            if handle is None:
                taken += 1
                continue
            with self._lock:
                self._slot = slot
                self._handle = handle
            break
        else:
            # Every slot held by a live instance: this process is at
            # least the (slot_count+1)-th. No slot to hold, but
            # probing still tracks when peers leave.
            logger.warning(
                "All %d control-plane presence slots are held by other "
                "instances; this instance is dual-armed (issue #46)",
                self._slot_count,
            )
        # First raw verdict now (a newcomer learns immediately that a
        # peer pre-exists); confirmation still needs consecutive
        # probes, so a supervisor-restart overlap cannot flip the
        # surfaced state.
        self.probe_once()
        if self._probe_interval is not None:
            stop = threading.Event()
            thread = threading.Thread(
                target=self._probe_loop,
                args=(stop,),
                name="agentic-windows-mcp-presence",
                daemon=True,
            )
            with self._lock:
                self._probe_stop = stop
                self._probe_thread = thread
            thread.start()

    def disarm(self) -> None:
        """Release the slot and stop probing (process shutdown/tests).
        The coordinator deliberately does not call this on recovery
        stop(): presence is process-lifetime."""
        with self._lock:
            if not self._armed:
                return
            self._armed = False
            handle, self._handle = self._handle, None
            self._slot = None
            self._dual = False
            self._dual_since = None
            self._pending_raw = None
            self._pending_count = 0
            stop, self._probe_stop = self._probe_stop, None
            thread, self._probe_thread = self._probe_thread, None
        if stop is not None:
            stop.set()
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=1.0)
        if handle is not None and self._backend is not None:
            try:
                self._backend.release(handle)
            except Exception:
                logger.debug("Presence slot release failed", exc_info=True)

    def probe_once(self) -> bool:
        """One raw probe; flips the surfaced state only after
        ``confirm_probes`` consecutive agreeing raw verdicts that
        disagree with it. Returns the confirmed state. Never raises:
        an API failure is "unknown" and keeps the last confirmed
        value."""
        with self._lock:
            armed = self._armed
            backend = self._backend
            own_slot = self._slot
        if not armed or backend is None:
            return self.dual_instance
        try:
            if own_slot is None:
                # Slotless (all slots were taken at arm time): dual
                # while any slot remains held.
                raw = any(
                    backend.exists(self._slot_name(slot))
                    for slot in range(self._slot_count)
                )
            else:
                raw = any(
                    backend.exists(self._slot_name(slot))
                    for slot in range(self._slot_count)
                    if slot != own_slot
                )
        except Exception:
            with self._lock:
                if not self._probe_error_logged:
                    self._probe_error_logged = True
                    logger.warning(
                        "Dual-instance probe failed; keeping last known "
                        "state (issue #46)",
                        exc_info=True,
                    )
            return self.dual_instance
        with self._lock:
            self._probe_error_logged = False
            if raw == self._dual:
                self._pending_raw = None
                self._pending_count = 0
                return self._dual
            if self._pending_raw == raw:
                self._pending_count += 1
            else:
                self._pending_raw = raw
                self._pending_count = 1
            if self._pending_count < self._confirm_probes:
                return self._dual
            self._dual = raw
            self._pending_raw = None
            self._pending_count = 0
            self._dual_since = self._clock() if raw else None
            slot = self._slot
        if raw:
            logger.warning(
                "Another agentic-windows-mcp instance has armed the "
                "control plane on this desktop (dual_instance; this "
                "instance holds presence slot %s). Two instances "
                "driving one desktop is tolerated but not fully "
                "supported; one control owner at a time is the "
                "recommended configuration (issue #46)",
                slot,
            )
        else:
            logger.info(
                "Dual-instance control plane cleared; this instance is "
                "the only presence holder (issue #46)"
            )
        return raw

    def _probe_loop(self, stop_event: threading.Event) -> None:
        # Cadence: one probe per interval (default 5 s), each probe a
        # handful of OpenMutexW calls on this dedicated thread — the
        # call path never probes, so gated-call latency is untouched.
        while not stop_event.wait(self._probe_interval):
            try:
                self.probe_once()
            except Exception:
                logger.exception("Dual-instance probe tick failed")

    @staticmethod
    def _slot_name(slot: int) -> str:
        return f"{_MUTEX_PREFIX}{slot}"
