"""tools.footprint_hypr: visible placement is opt-in, uses a workspace of our own, and restores."""

import json
import re
from typing import Any

import pytest

from tools import footprint_hypr as h


class FakeHypr:
    """Just enough of hyprctl: monitors, clients, activewindow and set_workspace dispatches."""

    def __init__(self) -> None:
        self.mon: dict[str, str] = {"HDMI-A-1": "1", "DP-1": "4"}
        self.focused = "HDMI-A-1"
        self.clients: list[dict[str, Any]] = [
            {"address": "0xaa", "pid": 10, "workspace": {"name": "1"}, "monitor": 0, "title": "f"}
        ]
        self.active = "0xaa"
        self.log: list[str] = []

    def __call__(self, *args: str) -> str:
        if args[:2] == ("monitors", "-j"):
            return json.dumps(
                [
                    {
                        "id": i, "name": n, "width": 100, "height": 100, "refreshRate": 60.0,
                        "scale": 1, "focused": n == self.focused, "activeWorkspace": {"name": w},
                    }
                    for i, (n, w) in enumerate(self.mon.items())
                ]
            )  # fmt: skip
        if args[:2] == ("clients", "-j"):
            return json.dumps(self.clients)
        if args[:2] == ("activewindow", "-j"):
            return json.dumps({"address": self.active})
        if args[0] == "dispatch":
            self.log.append(args[1])
            m = re.search(
                r'get_monitor\("([^"]+)"\):set_workspace\(\{workspace="([^"]+)"\}', args[1]
            )
            if m:
                self.mon[m[1]] = m[2].removeprefix("name:")
            return "ok"
        raise AssertionError(args)


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> FakeHypr:
    f = FakeHypr()
    monkeypatch.setattr(h, "_hyprctl", f)
    monkeypatch.setattr(h.time, "sleep", lambda s: None)
    return f


def test_the_workspace_is_a_named_one_of_our_own_not_a_number():
    assert h.OWN_WORKSPACE.startswith("name:")
    assert not h.OWN_WORKSPACE.removeprefix("name:").isdigit()


def test_visible_session_needs_a_monitor_that_exists(fake: FakeHypr):
    with pytest.raises(ValueError, match="no monitor 'DP-9'"):
        h.Visible("DP-9").__enter__()


def test_visible_session_refuses_when_our_workspace_already_holds_a_window(fake: FakeHypr):
    fake.clients.append(
        {"address": "0xbb", "pid": 77, "workspace": {"name": "tidalviz-perf"}, "monitor": 1}
    )
    with pytest.raises(RuntimeError, match="already holds"):
        h.Visible("DP-1").__enter__()
    assert fake.mon["DP-1"] == "4"  # nothing was switched


def test_visible_session_shows_our_workspace_and_puts_the_previous_one_back(fake: FakeHypr):
    with h.Visible("DP-1"):
        assert fake.mon["DP-1"] == "tidalviz-perf"
        assert fake.mon["HDMI-A-1"] == "1"
    assert fake.mon["DP-1"] == "4"


def test_visible_session_restores_on_an_exception_too(fake: FakeHypr):
    with pytest.raises(RuntimeError, match="boom"), h.Visible("DP-1"):
        raise RuntimeError("boom")
    assert fake.mon["DP-1"] == "4"


def test_visible_session_leaves_the_monitor_alone_if_the_owner_moved_it_meanwhile(fake: FakeHypr):
    with h.Visible("DP-1"):
        fake.mon["DP-1"] = "7"  # the owner switched workspace
    assert fake.mon["DP-1"] == "7"


def test_visible_session_reports_when_focus_moved_to_our_window(fake: FakeHypr):
    s = h.Visible("DP-1")
    with s:
        fake.clients.append(
            {"address": "0xcc", "pid": 99, "workspace": {"name": "tidalviz-perf"}, "monitor": 1}
        )
        fake.active = "0xcc"
        assert s.focus_problem({99}) is not None
        fake.active = "0xaa"
        assert s.focus_problem({99}) is None


def test_placement_of_a_hidden_window_is_checked_by_its_own_workspace_and_focus(fake: FakeHypr):
    fake.clients.append(
        {"address": "0xdd", "pid": 55, "workspace": {"name": "special:cpperf"}, "monitor": 0}
    )
    assert h.placement_problem(55, h.HIDDEN_WORKSPACE) is None
    fake.active = "0xdd"
    assert "focus" in (h.placement_problem(55, h.HIDDEN_WORKSPACE) or "")
    fake.active = "0xaa"
    fake.clients[-1]["workspace"] = {"name": "3"}
    assert "workspace" in (h.placement_problem(55, h.HIDDEN_WORKSPACE) or "")


def test_the_owners_state_changing_is_not_our_problem(fake: FakeHypr):
    fake.clients.append(
        {"address": "0xdd", "pid": 55, "workspace": {"name": "special:cpperf"}, "monitor": 0}
    )
    fake.mon["HDMI-A-1"] = "gaming"  # the owner left the game
    fake.active = "0xaa"
    assert h.placement_problem(55, h.HIDDEN_WORKSPACE) is None


def test_exec_rules_target_the_given_workspace_silently(fake: FakeHypr):
    h.exec_on_workspace("true", h.OWN_WORKSPACE)
    assert 'workspace="name:tidalviz-perf silent"' in fake.log[-1]


def test_exit_after_an_interrupt_between_the_switch_and_the_end_of_enter_still_restores(
    fake: FakeHypr, monkeypatch: pytest.MonkeyPatch
):
    def boom(_s: float) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(h.time, "sleep", boom)
    v = h.Visible("DP-1")
    with pytest.raises(KeyboardInterrupt):
        v.__enter__()
    assert fake.mon["DP-1"] == "tidalviz-perf"
    v.__exit__()
    assert fake.mon["DP-1"] == "4"


def test_exit_with_the_monitor_unplugged_reports_instead_of_raising(
    fake: FakeHypr, capsys: pytest.CaptureFixture[str]
):
    with pytest.raises(RuntimeError, match="boom"), h.Visible("DP-1"):
        del fake.mon["DP-1"]  # unplugged while we were running
        raise RuntimeError("boom")  # the original error must not be masked
    assert "DP-1" in capsys.readouterr().err
