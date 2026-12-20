"""Issue #43 item 5: agent input tagging, foreign injection counts as
the user, and hook/monitor death fails safe instead of silently
losing suppression + the takeover chord."""

from __future__ import annotations

import ctypes
import threading
import time

import pytest

from agentic_windows_mcp.desktop import control, control_hooks, control_worker
from agentic_windows_mcp.desktop.control_ledger import InputUnavailable
from agentic_windows_mcp.desktop.input_tag import AGENT_INPUT_TAG
from agentic_windows_mcp.uia import core as uia_core


def _owner(monkeypatch, *, suppress=True):
    owner = control.ControlCoordinator()
    monkeypatch.setattr(
        control_hooks._user32, "CallNextHookEx", lambda *args: 0, raising=False
    )
    owner._suppress = suppress
    owner._deadline = time.monotonic() + 60.0
    return owner


def _mouse_event(flags, extra):
    data = control._MouseHookData()
    data.pt.x, data.pt.y = 10, 20
    data.flags = flags
    data.dwExtraInfo = extra
    return data


def _key_event(vk, flags, extra):
    data = control._KeyHookData()
    data.vkCode = vk
    data.flags = flags
    data.dwExtraInfo = extra
    return data


def test_agent_tagged_injection_bypasses_hooks(monkeypatch):
    owner = _owner(monkeypatch)
    mouse = _mouse_event(0x1, AGENT_INPUT_TAG)  # LLMHF_INJECTED + our tag
    assert owner._physical_mouse(0, 0x200, ctypes.addressof(mouse)) == 0
    key = _key_event(0x41, 0x10, AGENT_INPUT_TAG)  # LLKHF_INJECTED + our tag
    assert owner._physical_key(0, 0x100, ctypes.addressof(key)) == 0
    assert owner._events.empty()
    assert owner._last_physical_event == 0.0
    assert owner._pressed == set()


def test_foreign_injected_mouse_counts_as_user(monkeypatch):
    owner = _owner(monkeypatch)
    mouse = _mouse_event(0x1, 0)  # injected, no tag: another program
    # Suppressed during the lease exactly like physical input.
    assert owner._physical_mouse(0, 0x200, ctypes.addressof(mouse)) == 1
    assert owner._last_physical_event > 0
    assert owner._events.get_nowait()[0] == "point"


def test_foreign_injected_key_counts_as_user(monkeypatch):
    owner = _owner(monkeypatch)
    key = _key_event(0x41, 0x10, 12345)  # injected, foreign tag
    assert owner._physical_key(0, 0x100, ctypes.addressof(key)) == 1
    assert 0x41 in owner._pressed
    assert owner._events.get_nowait() == ("key",)


def test_physical_input_unchanged(monkeypatch):
    owner = _owner(monkeypatch)
    key = _key_event(0x41, 0, 0)
    assert owner._physical_key(0, 0x100, ctypes.addressof(key)) == 1
    assert 0x41 in owner._pressed


def test_agent_input_paths_carry_the_tag(monkeypatch):
    mouse_calls, key_calls = [], []
    monkeypatch.setattr(
        uia_core, "mouse_event", lambda *args: mouse_calls.append(args)
    )
    monkeypatch.setattr(
        uia_core, "keybd_event", lambda *args: key_calls.append(args)
    )
    monkeypatch.setattr(uia_core, "GetVirtualScreenRect", lambda: (0, 0, 1920, 1080))
    monkeypatch.setattr(uia_core.time, "sleep", lambda *_: None)

    uia_core.AbsoluteMouseEvent(0x0002, 100, 100)
    uia_core.WheelUp(1, interval=0, waitTime=0)
    uia_core.SendKey(0x41, waitTime=0)
    uia_core.SendKeys("a", waitTime=0)

    assert mouse_calls and all(call[-1] == AGENT_INPUT_TAG for call in mouse_calls)
    assert key_calls and all(call[-1] == AGENT_INPUT_TAG for call in key_calls)
    assert uia_core.MouseInput(0, 0).union.mi.dwExtraInfo == AGENT_INPUT_TAG
    assert uia_core.KeyboardInput(0x41, 0).union.ki.dwExtraInfo == AGENT_INPUT_TAG


def _dead_thread():
    thread = threading.Thread(target=lambda: None)
    thread.start()
    thread.join()
    return thread


def test_monitor_death_stops_lease_and_records_fault(monkeypatch):
    owner = control.ControlCoordinator()
    with owner._lock:
        owner._set_locked("ready")
    token = owner.begin_call("Click")
    owner._suppress = True
    owner._thread = _dead_thread()
    owner._thread_beat = time.monotonic()
    captured = {}
    mark_unavailable = owner._mark_unavailable

    def capture_and_stop():
        mark_unavailable()
        # status() would re-enter _mark_unavailable while emergency;
        # snapshot directly to observe the latch-time health.
        with owner._lock:
            captured.update(owner._snapshot_locked(time.monotonic()))
        owner._stop.set()

    monkeypatch.setattr(owner, "_mark_unavailable", capture_and_stop)
    control_worker.run_control_worker(owner, lambda: True)
    assert owner._emergency
    assert not owner._suppress
    health = captured["health"]
    assert health["last_fault"]["site"] == "hook.monitor_dead"
    assert health["hooks"]["state"] == "dead"
    assert health["wedged"] is True
    assert captured["state"] == "unavailable"
    with pytest.raises(InputUnavailable):
        owner.input_ledger.press("key:x", lambda: None, lambda: None, lambda: False)
    with pytest.raises(control.ControlBlocked):
        owner.checkpoint(token)


def test_begin_call_refuses_when_monitor_dead():
    owner = control.ControlCoordinator()
    with owner._lock:
        owner._set_locked("ready")
    owner._thread = _dead_thread()
    with pytest.raises(control.ControlBlocked):
        owner.begin_call("Click")
    assert owner.status()["health"]["last_fault"]["site"] == "hook.monitor_dead"


def test_hooks_health_state_ok_and_stopped():
    owner = control.ControlCoordinator()
    assert owner.status()["health"]["hooks"]["state"] == "stopped"
    owner._thread = threading.current_thread()
    owner._mouse_hook, owner._key_hook = 11, 12
    hooks = owner.status()["health"]["hooks"]
    assert hooks == {
        "state": "ok",
        "monitor_alive": True,
        "mouse_hook": True,
        "key_hook": True,
    }
    owner._key_hook = None
    assert owner.status()["health"]["hooks"]["state"] == "missing"
