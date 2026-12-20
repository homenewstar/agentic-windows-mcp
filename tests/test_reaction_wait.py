"""Issue #43 item 2 — wait-for-reaction instead of fixed settle sleeps.

The wait samples a non-pixel signature (foreground window + focused
element identity + optional cursor).  Pixel diffing was rejected because
the control indicator overlay is itself a screen change and capturing
without it requires the acknowledged hide (#41); these tests pin that the
overlay can neither satisfy the wait nor be touched by it.
"""

from unittest.mock import Mock

import pytest

from agentic_windows_mcp.desktop import service
from agentic_windows_mcp.desktop.frame_tracking import wait_for_reaction
from agentic_windows_mcp.desktop.service import Desktop


class FakeClock:
    def __init__(self):
        self.now = 0.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def _wait(baseline, samples, clock):
    iterator = iter(samples)
    return wait_for_reaction(
        baseline,
        lambda: next(iterator),
        timeout_seconds=0.5,
        poll_interval_seconds=0.05,
        min_wait_seconds=0.1,
        stable_for_seconds=0.1,
        clock=clock,
        sleep=clock.sleep,
    )


def test_fast_reaction_returns_early():
    clock = FakeClock()
    result = _wait("before", ["after", "after", "after"], clock)
    assert result.changed is True
    assert result.stable is True
    assert result.elapsed_seconds == pytest.approx(0.1)
    assert result.elapsed_seconds < 0.5


def test_quiescent_signature_returns_without_change():
    # Already focused/selected: nothing changes, but the signature is
    # stable, so the chain proceeds after the minimum settle instead of
    # burning the whole ceiling.
    clock = FakeClock()
    result = _wait("same", ["same", "same", "same"], clock)
    assert result.changed is False
    assert result.stable is True
    assert result.elapsed_seconds == pytest.approx(0.1)


def test_continuous_change_hits_the_ceiling():
    clock = FakeClock()
    samples = [f"state-{i}" for i in range(50)]
    result = _wait("before", samples, clock)
    assert result.changed is True
    assert result.stable is False
    assert result.elapsed_seconds == pytest.approx(0.5)


def test_overlay_only_change_does_not_satisfy_the_wait():
    # The sampled signature contains no overlay state, so toggling the
    # indicator between polls is invisible to the wait: it ends quiescent
    # (changed=False), never "reacted".
    clock = FakeClock()
    overlay = {"visible": True}

    def sample():
        overlay["visible"] = not overlay["visible"]
        return (1234, ((1, 2), "field", 50004), None)

    result = wait_for_reaction(
        (1234, ((1, 2), "field", 50004), None),
        sample,
        timeout_seconds=0.5,
        poll_interval_seconds=0.05,
        min_wait_seconds=0.1,
        stable_for_seconds=0.1,
        clock=clock,
        sleep=clock.sleep,
    )
    assert result.changed is False
    assert result.elapsed_seconds == pytest.approx(0.1)


def test_reaction_signature_excludes_overlay_and_capture(monkeypatch):
    focused = Mock()
    focused.GetRuntimeId.return_value = [7, 8]
    focused.AutomationId = "search"
    focused.ControlType = 50004
    monkeypatch.setattr(service.win32gui, "GetForegroundWindow", lambda: 4242)
    monkeypatch.setattr(service.uia, "GetFocusedControl", lambda: focused)
    monkeypatch.setattr(service.uia, "GetCursorPos", lambda: (10, 20))
    # Sampling must never enter the capture path / acknowledged hide.
    monkeypatch.setattr(
        service.control_overlay,
        "suspend_for_capture",
        lambda: pytest.fail("reaction signature must not touch capture"),
    )
    desktop = Desktop.__new__(Desktop)
    assert desktop._reaction_signature() == (4242, ((7, 8), "search", 50004), None)
    assert desktop._reaction_signature(include_cursor=True) == (
        4242,
        ((7, 8), "search", 50004),
        (10, 20),
    )


def _desktop() -> Desktop:
    desktop = Desktop.__new__(Desktop)
    desktop.desktop_state = None
    return desktop


def test_multi_select_waits_between_clicks_not_after_last(monkeypatch):
    owner = Mock()
    monkeypatch.setattr(service, "get_controller", lambda: owner)
    monkeypatch.setattr(Desktop, "_check_uipi_point", lambda self, x, y, action: None)
    signatures = iter([("a",), ("b",), ("c",)])
    monkeypatch.setattr(
        Desktop,
        "_reaction_signature",
        lambda self, include_cursor=False: next(signatures),
    )
    events: list[tuple] = []
    monkeypatch.setattr(
        service.uia, "Click", lambda x, y, **kw: events.append(("click", x, y))
    )
    monkeypatch.setattr(
        Desktop,
        "_wait_for_input_reaction",
        lambda self, baseline, include_cursor=False: events.append(("wait", baseline)),
    )
    _desktop().multi_select(press_ctrl=False, locs=[(1, 2), (3, 4), (5, 6)])
    assert events == [
        ("click", 1, 2),
        ("wait", ("a",)),
        ("click", 3, 4),
        ("wait", ("b",)),
        ("click", 5, 6),
    ]


def test_type_clear_baselines_before_click_and_waits_before_ctrl_a(monkeypatch):
    owner = Mock()
    monkeypatch.setattr(service, "get_controller", lambda: owner)
    monkeypatch.setattr(service.uia, "GetVirtualScreenRect", lambda: (0, 0, 1920, 1080))
    monkeypatch.setattr(Desktop, "_check_uipi_point", lambda self, x, y, action: None)
    monkeypatch.setattr(Desktop, "_focused_is_password", lambda self: False)
    events: list[tuple] = []
    monkeypatch.setattr(
        Desktop,
        "_reaction_signature",
        lambda self, include_cursor=False: events.append(("baseline",)) or ("sig",),
    )
    monkeypatch.setattr(
        service.uia, "Click", lambda x, y, **kw: events.append(("click", x, y))
    )
    monkeypatch.setattr(
        Desktop,
        "_wait_for_input_reaction",
        lambda self, baseline, include_cursor=False: events.append(("wait", baseline)),
    )
    monkeypatch.setattr(
        service.uia, "SendKeys", lambda text, **kw: events.append(("keys", text))
    )
    _desktop().type(loc=(100, 100), text="hi", clear=True)
    assert events[:4] == [
        ("baseline",),
        ("click", 100, 100),
        ("wait", ("sig",)),
        ("keys", "{Ctrl}a"),
    ]


def test_drag_waits_for_quiescence_before_press(monkeypatch):
    owner = Mock()
    monkeypatch.setattr(service, "get_controller", lambda: owner)
    monkeypatch.setattr(Desktop, "_check_uipi_point", lambda self, x, y, action: None)
    events: list[tuple] = []
    monkeypatch.setattr(
        Desktop,
        "_reaction_signature",
        lambda self, include_cursor=False: events.append(
            ("baseline", include_cursor)
        )
        or ("sig",),
    )
    monkeypatch.setattr(
        Desktop,
        "_wait_for_input_reaction",
        lambda self, baseline, include_cursor=False: events.append(
            ("wait", baseline, include_cursor)
        ),
    )
    owner.input_ledger.press.side_effect = lambda *a, **kw: events.append(("press",))
    monkeypatch.setattr(service, "sleep", lambda seconds: None)
    monkeypatch.setattr(service.uia, "AbsoluteMouseMove", lambda x, y: None)
    _desktop().drag([50, 60], from_loc=[10, 20], duration="0.01")
    assert events[:3] == [
        ("baseline", True),
        ("wait", ("sig",), True),
        ("press",),
    ]
