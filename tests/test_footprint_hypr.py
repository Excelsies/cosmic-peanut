"""tools.footprint_hypr: a visible run uses the workspace the monitor already shows, only if empty."""

import json
from typing import Any

import pytest

from tools import footprint_hypr as h

OURS = 99


def ours(pid: int) -> bool:
    return pid == OURS


class FakeHypr:
    """Just enough of hyprctl (the compositor is a boundary we do not control)."""

    def __init__(self) -> None:
        self.mon: dict[str, dict[str, Any]] = {
            "HDMI-A-1": {"id": 0, "w": 2560, "h": 1440, "scale": 1, "ws": "1", "ws_id": 1},
            "DP-1": {"id": 1, "w": 3840, "h": 2160, "scale": 1.5, "ws": "4", "ws_id": 4},
        }
        self.special = ""
        self.transform = 0
        self.clients: list[dict[str, Any]] = [
            {
                "address": "0xaa",
                "pid": 10,
                "class": "term",
                "workspace": {"name": "1"},
                "monitor": 0,
            }
        ]
        self.active = "0xaa"
        self.log: list[str] = []

    def add(self, pid: int, workspace: str, address: str = "0xbb", cls: str = "kitty") -> None:
        self.clients.append(
            {"address": address, "pid": pid, "class": cls, "workspace": {"name": workspace},
             "monitor": 1}
        )  # fmt: skip

    def __call__(self, *args: str) -> str:
        if args[:2] == ("monitors", "-j"):
            return json.dumps(
                [
                    {
                        "id": m["id"], "name": n, "width": m["w"], "height": m["h"],
                        "refreshRate": 60.0, "scale": m["scale"], "transform": self.transform,
                        "activeWorkspace": {"id": m["ws_id"], "name": m["ws"]},
                        "specialWorkspace": {"name": self.special},
                    }
                    for n, m in self.mon.items()
                ]
            )  # fmt: skip
        if args[:2] == ("clients", "-j"):
            return json.dumps(self.clients)
        if args[:2] == ("activewindow", "-j"):
            return json.dumps({"address": self.active})
        if args[0] == "dispatch":
            self.log.append(args[1])
            return "ok"
        raise AssertionError(args)


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> FakeHypr:
    f = FakeHypr()
    monkeypatch.setattr(h, "_hyprctl", f)
    return f


def test_the_spot_is_the_workspace_the_monitor_already_shows_and_nothing_is_switched(
    fake: FakeHypr,
):
    spot = h.visible_spot("DP-1")
    assert (spot.monitor, spot.workspace, spot.target) == ("DP-1", "4", "4")
    assert spot.size == (1280, 720)
    assert fake.log == []  # no dispatch at all: nothing to restore


def test_a_named_workspace_is_targeted_by_name(fake: FakeHypr):
    fake.mon["DP-1"].update(ws="music", ws_id=-1337)
    assert h.visible_spot("DP-1").target == "name:music"


def test_a_named_workspace_without_an_id_is_targeted_by_name(
    fake: FakeHypr, monkeypatch: pytest.MonkeyPatch
):
    """Hyprland 0.57 gives only numbered workspaces an `id`
    (tests/fixtures/hyprland-0.57.2-hidden-special.json has the shape)."""

    def hyprctl(*args: str) -> str:
        out = fake(*args)
        if args[:2] != ("monitors", "-j"):
            return out
        mons = json.loads(out)
        for m in mons:
            if m["name"] == "DP-1":
                m["activeWorkspace"] = {"address": "0x55", "type": "named", "name": "music"}
        return json.dumps(mons)

    monkeypatch.setattr(h, "_hyprctl", hyprctl)
    spot = h.visible_spot("DP-1")
    assert (spot.workspace, spot.target) == ("music", "name:music")
    assert h.spot_problem(spot, ours) is None


def test_a_workspace_name_that_would_break_out_of_the_lua_string_is_refused(fake: FakeHypr):
    fake.mon["DP-1"].update(ws='a"}', ws_id=-1337)
    with pytest.raises(RuntimeError, match="workspace name"):
        h.visible_spot("DP-1")


def test_the_spot_needs_a_monitor_that_exists(fake: FakeHypr):
    with pytest.raises(ValueError, match="no monitor 'DP-9'"):
        h.visible_spot("DP-9")


def test_a_workspace_with_a_window_is_refused_naming_monitor_and_workspace(fake: FakeHypr):
    fake.add(77, "4")
    with pytest.raises(RuntimeError, match=r"DP-1.*workspace '4'.*not empty.*kitty"):
        h.visible_spot("DP-1")


def test_a_monitor_showing_a_special_workspace_is_refused(fake: FakeHypr):
    fake.special = "special:term"  # it would cover our window
    with pytest.raises(RuntimeError, match="special:term"):
        h.visible_spot("DP-1")


@pytest.mark.parametrize(
    ("spec", "transform", "expected"),
    [
        ("full", 0, (2560, 1440)),
        ("full", 1, (1440, 2560)),
        ("1920x1080", 0, (1920, 1080)),
    ],
)
def test_size_is_wxh_or_the_monitors_logical_size(
    fake: FakeHypr, spec: str, transform: int, expected: tuple[int, int]
):
    fake.transform = transform
    assert h.visible_spot("DP-1", spec).size == expected


@pytest.mark.parametrize("spec", ["", "big", "0x720", "1280", "1280x", "-1x720", "3000x720"])
def test_a_bad_size_or_one_larger_than_the_monitor_is_refused(fake: FakeHypr, spec: str):
    with pytest.raises(ValueError, match="size"):
        h.visible_spot("DP-1", spec)


def test_our_own_window_on_the_spot_is_fine(fake: FakeHypr):
    spot = h.visible_spot("DP-1")
    fake.add(OURS, "4")
    assert h.spot_problem(spot, ours) is None


def test_a_foreign_window_appearing_on_the_spot_is_a_problem(fake: FakeHypr):
    spot = h.visible_spot("DP-1")
    fake.add(OURS, "4")
    fake.add(77, "4", address="0xcc")
    assert "kitty" in (h.spot_problem(spot, ours) or "")


def test_the_monitor_changing_workspace_or_vanishing_is_a_problem(fake: FakeHypr):
    spot = h.visible_spot("DP-1")
    fake.mon["DP-1"].update(ws="7", ws_id=7)
    assert "workspace '7'" in (h.spot_problem(spot, ours) or "")
    del fake.mon["DP-1"]
    assert "gone" in (h.spot_problem(spot, ours) or "")


def test_a_special_workspace_toggled_over_the_monitor_mid_run_is_a_problem(fake: FakeHypr):
    spot = h.visible_spot("DP-1")
    fake.add(OURS, "4")
    fake.special = "special:term"
    assert "special:term" in (h.spot_problem(spot, ours) or "")


def test_any_window_of_ours_outside_the_spot_is_a_problem(fake: FakeHypr):
    spot = h.visible_spot("DP-1")
    fake.add(OURS, "4")
    fake.add(OURS, "1", address="0xee")  # a second window of ours, on the owner's workspace
    assert "workspace '1'" in (h.spot_problem(spot, ours) or "")


def test_our_window_taking_keyboard_focus_is_a_problem(fake: FakeHypr):
    spot = h.visible_spot("DP-1")
    fake.add(OURS, "4", address="0xdd")
    fake.active = "0xdd"
    assert "focus" in (h.spot_problem(spot, ours) or "")


def test_placement_of_a_hidden_window_is_checked_by_its_own_workspace_and_focus(fake: FakeHypr):
    fake.add(55, "special:cpperf", address="0xdd")
    assert h.placement_problem(55, h.HIDDEN_WORKSPACE) is None
    fake.active = "0xdd"
    assert "focus" in (h.placement_problem(55, h.HIDDEN_WORKSPACE) or "")
    fake.active = "0xaa"
    fake.clients[-1]["workspace"] = {"name": "3"}
    assert "workspace" in (h.placement_problem(55, h.HIDDEN_WORKSPACE) or "")


def test_the_owners_state_changing_is_not_a_hidden_runs_problem(fake: FakeHypr):
    fake.add(55, "special:cpperf", address="0xdd")
    fake.mon["HDMI-A-1"].update(ws="gaming", ws_id=-9)  # the owner left the game
    assert h.placement_problem(55, h.HIDDEN_WORKSPACE) is None


def test_exec_rules_are_silent_never_focus_and_never_name_a_monitor(fake: FakeHypr):
    h.exec_on_workspace("true", "4", size=(2560, 1440))
    rules = fake.log[-1]
    assert 'workspace="4 silent"' in rules
    assert "no_initial_focus=true" in rules and "no_focus=true" in rules
    assert 'size="2560 1440"' in rules
    assert "monitor=" not in rules  # a monitor= rule moved the owner's focus
