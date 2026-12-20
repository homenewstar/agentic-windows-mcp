"""Screenshot frame identity + change tracking (issue #6).

Every capture gets a content hash of its encoded frame and a wall-clock
timestamp, so a caller can tell whether two screenshots actually show the
same frame instead of trusting that a capture is fresh. The tracker keeps
the most recent hash across calls, which is what ``wait_for_change``
compares against: identical bytes in, identical hash out — any visual
change changes the hash.
"""

from __future__ import annotations

import hashlib
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable


def frame_hash(png_bytes: bytes) -> str:
    """Stable content hash of one encoded frame."""
    return hashlib.sha256(png_bytes).hexdigest()


class FrameTracker:
    """Remembers the last captured frame's hash and when it was taken."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._last_hash: str | None = None
        self._last_captured_at: float | None = None

    def note(self, png_bytes: bytes, captured_at: float | None = None) -> tuple[str, bool]:
        """Record a capture; return ``(hash, changed_since_previous)``."""
        digest = frame_hash(png_bytes)
        with self._lock:
            changed = self._last_hash is not None and digest != self._last_hash
            self._last_hash = digest
            self._last_captured_at = captured_at if captured_at is not None else time.time()
            return digest, changed

    def matches_last(self, png_bytes: bytes) -> bool:
        """True when this frame is byte-identical to the previous capture."""
        digest = frame_hash(png_bytes)
        with self._lock:
            return self._last_hash is not None and digest == self._last_hash

    @property
    def last_hash(self) -> str | None:
        with self._lock:
            return self._last_hash


FRAMES = FrameTracker()


@dataclass(frozen=True)
class ReactionWaitResult:
    """Outcome of :func:`wait_for_reaction`.

    ``changed`` means the sampled signature differed from the baseline at
    some poll; ``stable`` means the final signature held for the requested
    stability window.  A wait can end stable without a change (the target
    was already focused/selected) or at the timeout without stability
    (the UI kept changing) — callers proceed either way, exactly as they
    did after the fixed settle sleep this replaces.
    """

    changed: bool
    stable: bool
    elapsed_seconds: float
    polls: int


def wait_for_reaction(
    baseline: Any,
    sample: Callable[[], Any],
    *,
    timeout_seconds: float = 0.5,
    poll_interval_seconds: float = 0.05,
    min_wait_seconds: float = 0.1,
    stable_for_seconds: float = 0.1,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> ReactionWaitResult:
    """Wait until a sampled UI signature reacts and settles, with a ceiling.

    This is the non-pixel reaction wait for input chains (issue #43 item
    2).  Pixel diffing was rejected for this job: the control indicator
    overlay is itself a screen change, and the only sanctioned way to
    capture without it is the acknowledged hide in
    ``control_overlay.suspend_for_capture`` — polling that hide/show cycle
    inside an input chain would flicker the indicator, contend with real
    captures, and risk the capture invariant for a settle wait.  Callers
    therefore sample a signature that contains no overlay state at all
    (foreground window, focused element identity, cursor), so the overlay
    appearing or disappearing can neither satisfy nor reset this wait.

    Semantics: poll ``sample`` until the signature has been unchanged for
    ``stable_for_seconds`` and at least ``min_wait_seconds`` has elapsed —
    whether it changed from ``baseline`` (the app reacted) or never did
    (it was already in the target state, i.e. quiescent) — or until
    ``timeout_seconds`` elapses.  The ceiling equals the fixed settle
    sleep being replaced, so the worst case is no slower than before;
    the common case returns as soon as the reaction settles.
    """
    if timeout_seconds < 0:
        raise ValueError("timeout_seconds must be non-negative")
    if poll_interval_seconds <= 0:
        raise ValueError("poll_interval_seconds must be positive")
    start = clock()
    deadline = start + timeout_seconds
    last = baseline
    stable_since = start
    changed = False
    polls = 0
    while True:
        signature = sample()
        polls += 1
        now = clock()
        if signature != last:
            if signature != baseline:
                changed = True
            last = signature
            stable_since = now
        elapsed = now - start
        stable = now - stable_since >= stable_for_seconds
        if elapsed >= min_wait_seconds and stable:
            return ReactionWaitResult(changed, True, elapsed, polls)
        if now >= deadline:
            return ReactionWaitResult(changed, stable, elapsed, polls)
        sleep(min(poll_interval_seconds, deadline - now))
