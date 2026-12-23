"""Hyprland window visibility (Linux): the decision as a pure function over `j/clients` and
`j/monitors` replies: hand-written in Hyprland 0.56's schema (only the fields that matter), and
in 0.57's, where a workspace has an `address` and only numbered ones have an `id` (a capture in
tests/fixtures/; the other shapes follow 0.57.2's src/ipc/s1/Commands.cpp)."""

import json
from pathlib import Path
from typing import Any

import pytest

from tidalviz.hyprland import unreadable_reply, window_scale, window_visible

PID = 4242
CAPTURE = json.loads(
    (Path(__file__).parent / "fixtures" / "hyprland-0.57.2-hidden-special.json").read_text()
)


def client(workspace: int, *, pid: int = PID, **extra: Any) -> dict[str, Any]:
    name = str(workspace) if workspace > 0 else f"special:ws{-workspace}"
    return {
        "address": f"0x{workspace + 1000:x}",
        "mapped": True,
        "hidden": False,
        "visible": True,  # true even on a workspace no monitor shows: not used
        "workspace": {"id": workspace, "name": name},
        "floating": False,
        "monitor": 0,
        "pid": pid,
        "pinned": False,
        "fullscreen": 0,
        **extra,
    }


def monitor(mid: int, active: int, special: int = 0) -> dict[str, Any]:
    return {
        "id": mid,
        "name": f"OUT-{mid}",
        "activeWorkspace": {"id": active, "name": str(active)},
        "specialWorkspace": {"id": special, "name": f"special:ws{-special}" if special else ""},
        "focused": mid == 0,
        "disabled": False,
    }


MONITORS = [monitor(0, active=1), monitor(1, active=4)]


def test_a_window_on_a_workspace_no_monitor_shows_is_hidden():
    assert window_visible([client(21)], MONITORS, PID) is False


def test_a_window_on_any_monitors_active_workspace_is_visible():
    assert window_visible([client(1)], MONITORS, PID) is True
    assert window_visible([client(4)], MONITORS, PID) is True  # the unfocused monitor


def test_a_window_on_a_shown_special_workspace_is_visible_and_on_a_closed_one_hidden():
    shown = [monitor(0, active=1, special=-98), monitor(1, active=4)]
    assert window_visible([client(-98)], shown, PID) is True
    assert window_visible([client(-98)], MONITORS, PID) is False  # e.g. a "minimized" scratchpad


def test_a_pinned_window_is_visible_wherever_its_workspace_field_points():
    assert window_visible([client(21, pinned=True)], MONITORS, PID) is True


def test_an_unmapped_window_is_hidden_but_an_inactive_group_tab_counts_as_visible():
    assert window_visible([client(1, mapped=False)], MONITORS, PID) is False
    # Tab switches only show up in the high-rate activewindow event, which the watcher skips,
    # so a "hidden" tab could become the shown one unnoticed: treat it as visible.
    assert window_visible([client(1, hidden=True)], MONITORS, PID) is True


def test_fullscreen_does_not_matter_only_the_workspace_does():
    assert window_visible([client(21, fullscreen=2)], MONITORS, PID) is False
    assert window_visible([client(1, fullscreen=2)], MONITORS, PID) is True


def test_any_visible_window_of_ours_counts_and_other_processes_are_ignored():
    assert window_visible([client(21), client(1)], MONITORS, PID) is True
    assert window_visible([client(21), client(1, pid=PID + 1)], MONITORS, PID) is False


def test_a_screencast_counts_as_visible():
    assert window_visible([client(21)], MONITORS, PID, screencast=True) is True


def test_fails_open_when_our_window_is_missing_or_the_replies_are_unexpected():
    assert window_visible([client(1, pid=PID + 1)], MONITORS, PID) is True  # not mapped yet
    assert window_visible({"error": "x"}, MONITORS, PID) is True
    assert window_visible([client(21)], "unknown request", PID) is True
    assert window_visible([client(21)], [], PID) is True  # no monitor list: can't tell
    assert window_visible([{**client(21), "workspace": None}], MONITORS, PID) is True
    assert window_visible(["junk", client(21)], [7, *MONITORS], PID) is False


def ws57(address: str = "") -> dict[str, Any]:
    """A workspace as 0.57 spells it; "" is "no special workspace open"."""
    if not address:
        return {"address": "", "type": "", "name": ""}
    special = address.startswith("special:")
    ws: dict[str, Any] = {"address": address}
    if address.isdigit():
        ws["id"] = int(address)
    return {**ws, "type": "special" if special else "normal", "name": address}


def client57(address: str, **extra: Any) -> dict[str, Any]:
    return {**client(1), "workspace": ws57(address), **extra}


def monitor57(active: str, special: str = "") -> dict[str, Any]:
    return {"name": "OUT", "activeWorkspace": ws57(active), "specialWorkspace": ws57(special)}


def test_057_captured_window_on_a_never_shown_special_workspace_is_hidden():
    assert window_visible(CAPTURE["clients"], CAPTURE["monitors"], PID) is False
    assert unreadable_reply(CAPTURE["clients"], CAPTURE["monitors"], PID) is None


def test_057_special_workspace_open_and_closed():
    ours = [client57("special:magic")]
    assert window_visible(ours, [monitor57("1", "special:magic"), monitor57("4")], PID) is True
    assert window_visible(ours, [monitor57("1", "special:other"), monitor57("4")], PID) is False
    assert window_visible(ours, [monitor57("1"), monitor57("4")], PID) is False


def test_057_numbered_and_named_regular_workspaces():
    monitors = [monitor57("2"), monitor57("web")]
    for address, shown in (("2", True), ("web", True), ("3", False), ("mail", False)):
        assert window_visible([client57(address)], monitors, PID) is shown, address


def test_a_workspace_in_an_unknown_shape_reads_as_visible_and_says_so():
    unknown = {**client(1), "workspace": {"handle": "x", "name": "x"}}
    assert window_visible([unknown], MONITORS, PID) is True
    assert "workspace" in str(unreadable_reply([unknown], MONITORS, PID))
    monitors = [{"name": "OUT", "activeWorkspace": {"handle": "x"}}]
    assert window_visible([client(21)], monitors, PID) is True
    assert "monitor" in str(unreadable_reply([client(21)], monitors, PID))


def test_nothing_is_unreadable_about_normal_replies_or_windows_not_on_a_workspace():
    assert unreadable_reply([client(21)], MONITORS, PID) is None
    assert unreadable_reply([client(1, pid=PID + 1)], MONITORS, PID) is None  # not mapped yet
    assert unreadable_reply([client57("", mapped=False)], [monitor57("1")], PID) is None
    assert unreadable_reply([client(21)], [], PID) is None


# --- the monitor's true scale (GTK 3 only knows integers) -------------------------------------

SCALED = [{**monitor(0, active=1), "scale": 1.0}, {**monitor(1, active=4), "scale": 1.5}]


def test_the_scale_is_that_of_the_monitor_showing_our_window():
    assert window_scale([client(1, monitor=0)], SCALED, PID) == 1.0
    assert window_scale([client(4, monitor=1)], SCALED, PID) == 1.5
    assert window_scale([client(4, monitor=1), client(1, pid=1)], SCALED, PID) == 1.5


def test_with_windows_on_several_monitors_the_largest_scale_wins():
    """A file dialog on the other monitor must not soften the main window."""
    assert window_scale([client(1, monitor=0), client(4, monitor=1)], SCALED, PID) == 1.5


def test_a_hidden_window_has_no_scale_unless_asked_where_it_is_parked():
    parked = [client(21, monitor=1)]
    assert window_scale(parked, SCALED, PID) == 0
    assert window_scale(parked, SCALED, PID, hidden_too=True) == 1.5


@pytest.mark.parametrize(
    ("reported", "true"), [(1.33, 4 / 3), (1.67, 5 / 3), (1.25, 1.25), (1.07, 16 / 15), (2, 2)]
)
def test_the_two_decimal_reply_is_snapped_back_to_the_wayland_120th(reported: float, true: float):
    """2880 logical pixels at "1.33" would be 3830, not the panel's 3840."""
    monitors = [{**monitor(0, active=1), "scale": reported}]
    assert window_scale([client(1)], monitors, PID) == pytest.approx(true, abs=1e-12)


@pytest.mark.parametrize("scale", [None, "1.5", True, 0, -1, float("nan"), float("inf"), 1e9])
def test_an_unusable_scale_is_unknown(scale: object):
    assert window_scale([client(1)], [{**monitor(0, active=1), "scale": scale}], PID) == 0


@pytest.mark.parametrize(
    ("clients", "monitors"),
    [
        (None, SCALED),
        ([client(1)], None),
        ([], SCALED),
        ([client(1)], []),
        (["junk", client(1, monitor=7)], SCALED),  # no such monitor
        ([client(1, monitor=[0])], SCALED),
        ([client(1)], [monitor(0, active=1)]),  # no scale field
    ],
)
def test_replies_in_an_unexpected_shape_give_no_scale(clients: object, monitors: object):
    assert window_scale(clients, monitors, PID, hidden_too=True) == 0
