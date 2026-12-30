"""Issue #46 — dual-instance control-plane detection (detect + surface).

Direction D of the #45 investigation at the approved level: two
server processes arming the control plane on one desktop is detected
via session slot mutexes and surfaced as health.dual_instance, never
refused. Pinned here with a faked mutex layer: single instance stays
False, a second registration flips both sides after consecutive
confirming probes, same-process re-arm does not false-positive, a
crashed peer's slot disappearing recovers to False, and detection
API failure degrades to unknown without breaking arm.
"""

import logging

from agentic_windows_mcp.desktop import control
from agentic_windows_mcp.desktop.control_presence import DualInstanceDetector


class FakeMutexWorld:
    """Shared named-mutex namespace standing in for the session.

    claim() mirrors CreateMutexW: fresh name -> handle, existing
    name -> None (ERROR_ALREADY_EXISTS). A handle keeps its name
    alive until release(); dropping every handle (crash) removes it.
    """

    def __init__(self):
        self.live: dict[str, int] = {}  # name -> open handle count
        self.fail_claim = False
        self.fail_exists = False

    def backend(self):
        return _FakeBackend(self)


class _FakeBackend:
    def __init__(self, world: FakeMutexWorld):
        self._world = world

    def claim(self, name):
        if self._world.fail_claim:
            raise OSError(5, "CreateMutexW failed")
        if name in self._world.live:
            return None
        self._world.live[name] = 1
        return name

    def exists(self, name):
        if self._world.fail_exists:
            raise OSError(5, "OpenMutexW failed")
        return name in self._world.live

    def release(self, handle):
        count = self._world.live.get(handle, 0) - 1
        if count <= 0:
            self._world.live.pop(handle, None)
        else:
            self._world.live[handle] = count


def detector(world, **kwargs):
    kwargs.setdefault("probe_interval_seconds", None)  # tests drive probes
    return DualInstanceDetector(world.backend(), **kwargs)


def confirm(det, probes=2):
    for _ in range(probes):
        det.probe_once()


def test_single_instance_stays_false():
    world = FakeMutexWorld()
    det = detector(world)
    det.arm()
    confirm(det, probes=4)
    assert det.dual_instance is False
    assert det.dual_age_seconds() is None
    det.disarm()
    assert world.live == {}


def test_second_instance_flips_both_sides_after_confirmation(caplog):
    world = FakeMutexWorld()
    first = detector(world)
    second = detector(world)
    first.arm()
    confirm(first)
    assert first.dual_instance is False

    second.arm()  # newcomer raw-probes the peer at arm time
    assert second.dual_instance is False  # not yet confirmed
    second.probe_once()
    assert second.dual_instance is True

    # The first instance learns via its own probes.
    first.probe_once()
    assert first.dual_instance is False  # one raw verdict is not enough
    caplog.clear()  # drop the newcomer's own transition warning
    with caplog.at_level(logging.WARNING):
        first.probe_once()
    assert first.dual_instance is True
    assert first.dual_age_seconds() is not None
    warnings = [r for r in caplog.records if "dual_instance" in r.getMessage()]
    assert len(warnings) == 1  # once per transition, not per probe
    confirm(first, probes=3)
    warnings = [r for r in caplog.records if "dual_instance" in r.getMessage()]
    assert len(warnings) == 1

    first.disarm()
    second.disarm()


def test_transient_overlap_does_not_flip():
    """Supervisor-restart overlap: peer slot exists for one probe,
    then the old process finishes exiting."""
    world = FakeMutexWorld()
    det = detector(world)
    det.arm()
    peer = detector(world)
    peer.arm()
    det.probe_once()  # raw True, pending 1/2
    peer.disarm()  # old process gone before confirmation
    confirm(det)
    assert det.dual_instance is False
    det.disarm()


def test_same_process_rearm_no_false_positive():
    """Recovery stop()/start() re-enters arm() in one process: the
    slot is kept, no second slot is claimed, no dual verdict."""
    world = FakeMutexWorld()
    det = detector(world)
    det.arm()
    claimed = dict(world.live)
    det.arm()
    det.arm()
    assert world.live == claimed
    confirm(det)
    assert det.dual_instance is False
    det.disarm()


def test_crashed_peer_recovers_to_false():
    world = FakeMutexWorld()
    det = detector(world)
    peer = detector(world)
    det.arm()
    peer.arm()
    confirm(det)
    assert det.dual_instance is True
    # Crash: OS closes the peer's handles, its slot object vanishes.
    world.live = {name: n for name, n in world.live.items() if name.endswith(".0")}
    det.probe_once()
    assert det.dual_instance is True  # clearing also needs confirmation
    det.probe_once()
    assert det.dual_instance is False
    assert det.dual_age_seconds() is None
    det.disarm()


def test_all_slots_taken_is_dual_without_a_slot():
    world = FakeMutexWorld()
    holders = [detector(world) for _ in range(4)]
    for holder in holders:
        holder.arm()
    fifth = detector(world)
    fifth.arm()
    fifth.probe_once()
    assert fifth.dual_instance is True
    for holder in holders:
        holder.disarm()
    confirm(fifth)
    assert fifth.dual_instance is False
    fifth.disarm()


def test_detection_failure_degrades_to_unknown():
    world = FakeMutexWorld()
    world.fail_claim = True
    det = detector(world)
    det.arm()  # must not raise into arming
    assert det.dual_instance is False
    det.disarm()

    world = FakeMutexWorld()
    det = detector(world)
    peer = detector(world)
    det.arm()
    peer.arm()
    world.fail_exists = True
    confirm(det, probes=3)  # probes fail: keep last confirmed (False)
    assert det.dual_instance is False
    world.fail_exists = False
    confirm(det)
    assert det.dual_instance is True  # recovers once the API does
    det.disarm()
    peer.disarm()


def test_coordinator_health_surfaces_dual_instance():
    world = FakeMutexWorld()
    peer = detector(world)
    peer.arm()
    owner = control.ControlCoordinator(presence_detector=detector(world))
    with owner._lock:
        owner._set_locked("ready")
    health = owner.status()["health"]
    assert health["dual_instance"] is False  # not armed yet
    assert health["dual_instance_age_seconds"] is None

    owner._presence.arm()
    confirm(owner._presence)
    health = owner.status()["health"]
    assert health["dual_instance"] is True
    assert health["dual_instance_age_seconds"] is not None
    owner._presence.disarm()
    peer.disarm()
