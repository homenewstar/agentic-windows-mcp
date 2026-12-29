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


# --- Issue #44: the primitive layer's default 0.5s trailing settle -------
#
# #43 item 2 rewired the settles inside service.py, but Click/Shortcut (and
# Type's focus click, Scroll's wheel notches) still paid OPERATION_WAIT_TIME
# inside uia/core.py on every call: live ledger handler times clustered at
# 0.53-0.58s (W-019). These tests pin waitTime=0 plus a reaction wait on
# every agent input chain, with the 0.5s ceiling preserved as the bound.


def _input_rig(monkeypatch):
    """Desktop + owner with recorded input events and a stubbed wait."""
    owner = Mock()
    monkeypatch.setattr(service, "get_controller", lambda: owner)
    monkeypatch.setattr(service.uia, "GetVirtualScreenRect", lambda: (0, 0, 1920, 1080))
    monkeypatch.setattr(Desktop, "_check_uipi_point", lambda self, x, y, action: None)
    monkeypatch.setattr(Desktop, "_check_uipi_foreground", lambda self, action: None)
    events: list[tuple] = []
    monkeypatch.setattr(
        Desktop,
        "_reaction_signature",
        lambda self, include_cursor=False: events.append(("baseline",)) or ("sig",),
    )
    monkeypatch.setattr(
        Desktop,
        "_wait_for_input_reaction",
        lambda self, baseline, include_cursor=False: events.append(("wait", baseline)),
    )
    return _desktop(), owner, events


@pytest.mark.parametrize(
    ("button", "primitive"),
    [("left", "Click"), ("right", "RightClick"), ("middle", "MiddleClick")],
)
def test_click_passes_wait_time_zero_and_waits_for_reaction(
    monkeypatch, button, primitive
):
    desktop, _owner, events = _input_rig(monkeypatch)
    monkeypatch.setattr(
        service.uia,
        primitive,
        lambda x, y, **kw: events.append(("input", primitive, x, y, kw)),
    )
    desktop.click(loc=[100, 100], button=button, clicks=1)
    assert events == [
        ("baseline",),
        ("input", primitive, 100, 100, {"waitTime": 0}),
        ("wait", ("sig",)),
    ]


def test_double_click_keeps_spacing_and_final_click_has_no_fixed_settle(monkeypatch):
    desktop, _owner, events = _input_rig(monkeypatch)
    monkeypatch.setattr(service.uia, "GetDoubleClickTime", lambda: 500)
    monkeypatch.setattr(
        service.uia,
        "Click",
        lambda x, y, **kw: events.append(("click", kw.get("waitTime"))),
    )
    desktop.click(loc=[100, 100], button="left", clicks=2)
    # Inter-click spacing stays half the double-click time; the final click
    # no longer carries the fixed 0.5s trailing settle — one reaction wait
    # after the chain replaces it.
    assert events == [
        ("baseline",),
        ("click", 0.25),
        ("click", 0),
        ("wait", ("sig",)),
    ]


def test_hover_only_click_does_not_wait(monkeypatch):
    desktop, _owner, events = _input_rig(monkeypatch)
    monkeypatch.setattr(
        service.uia, "SetCursorPos", lambda x, y: events.append(("move", x, y))
    )
    desktop.click(loc=[100, 100], clicks=0)
    assert events == [("move", 100, 100)]


def test_shortcut_passes_wait_time_zero_and_waits_for_reaction(monkeypatch):
    desktop, _owner, events = _input_rig(monkeypatch)
    monkeypatch.setattr(
        service.uia,
        "SendKeys",
        lambda text, **kw: events.append(("keys", text, kw)),
    )
    desktop.shortcut("ctrl+c")
    assert events == [
        ("baseline",),
        ("keys", "{ctrl}c", {"interval": 0.01, "waitTime": 0}),
        ("wait", ("sig",)),
    ]


def test_multi_select_clicks_have_no_fixed_settle_under_the_reaction_wait(monkeypatch):
    desktop, _owner, events = _input_rig(monkeypatch)
    monkeypatch.setattr(
        service.uia,
        "Click",
        lambda x, y, **kw: events.append(("click", x, y, kw.get("waitTime"))),
    )
    desktop.multi_select(press_ctrl=False, locs=[(1, 2), (3, 4)])
    # waitTime=0 on every click: the between-clicks reaction wait is the
    # only settle, and there is still none after the last click.
    assert events == [
        ("baseline",),
        ("click", 1, 2, 0),
        ("wait", ("sig",)),
        ("baseline",),
        ("click", 3, 4, 0),
    ]


def test_type_focus_click_waits_for_focus_before_typing(monkeypatch):
    desktop, _owner, events = _input_rig(monkeypatch)
    monkeypatch.setattr(Desktop, "_focused_is_password", lambda self: False)
    monkeypatch.setattr(
        service.uia,
        "Click",
        lambda x, y, **kw: events.append(("click", x, y, kw.get("waitTime"))),
    )
    monkeypatch.setattr(
        service.uia, "SendKeys", lambda text, **kw: events.append(("keys", text))
    )
    desktop.type(loc=(100, 100), text="hi")
    # Even without clear, focus must land before typing: the reaction wait
    # replaces the focus click's old fixed 0.5s trailing settle.
    assert events[:3] == [
        ("baseline",),
        ("click", 100, 100, 0),
        ("wait", ("sig",)),
    ]
    assert ("keys", "h") in events


def test_scroll_notches_have_no_fixed_settle_and_wait_once(monkeypatch):
    desktop, _owner, events = _input_rig(monkeypatch)
    monkeypatch.setattr(service.uia, "GetCursorPos", lambda: (10, 10))
    monkeypatch.setattr(
        service.uia,
        "WheelDown",
        lambda times, **kw: events.append(("wheel", times, kw.get("waitTime"))),
    )
    assert desktop.scroll(direction="down", wheel_times=3) is None
    assert events == [
        ("baseline",),
        ("wheel", 1, 0),
        ("wheel", 1, 0),
        ("wheel", 1, 0),
        ("wait", ("sig",)),
    ]


def test_scroll_invalid_direction_sends_nothing_and_does_not_wait(monkeypatch):
    desktop, _owner, events = _input_rig(monkeypatch)
    monkeypatch.setattr(
        service.uia,
        "WheelDown",
        lambda times, **kw: events.append(("wheel", times)),
    )
    monkeypatch.setattr(service.uia, "GetCursorPos", lambda: (10, 10))
    assert desktop.scroll(direction="sideways", wheel_times=3) is not None
    assert [e for e in events if e[0] in ("wheel", "wait")] == []


def test_click_reaction_wait_keeps_the_half_second_ceiling(monkeypatch):
    # The wait wired into click() is the same bounded wait as item 2:
    # quiescent returns near the 0.1s floor (pinned above), and the ceiling
    # passed down is still the 0.5s the fixed settle used to cost — never
    # more.
    owner = Mock()
    monkeypatch.setattr(service, "get_controller", lambda: owner)
    monkeypatch.setattr(service.uia, "GetVirtualScreenRect", lambda: (0, 0, 1920, 1080))
    monkeypatch.setattr(Desktop, "_check_uipi_point", lambda self, x, y, action: None)
    monkeypatch.setattr(
        Desktop, "_reaction_signature", lambda self, include_cursor=False: ("sig",)
    )
    monkeypatch.setattr(service.uia, "Click", lambda x, y, **kw: None)
    captured = {}

    def fake_wait(baseline, sample, **kw):
        captured.update(kw)
        return Mock(changed=False, stable=True, elapsed_seconds=0.1, polls=3)

    monkeypatch.setattr(service, "wait_for_reaction", fake_wait)
    _desktop().click(loc=[100, 100], clicks=1)
    assert captured["timeout_seconds"] == 0.5
