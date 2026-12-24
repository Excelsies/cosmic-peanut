import json
from pathlib import Path

from tidalviz.settings import DEFAULTS, Settings


def test_defaults_when_file_missing(tmp_path: Path):
    s = Settings(tmp_path / "settings.json")
    assert s.data == DEFAULTS
    assert s.data["reduceFlashing"] is True and s.data["quality"] == "auto"


def test_update_persists_and_reports_changes(tmp_path: Path):
    path = tmp_path / "settings.json"
    s = Settings(path)
    changed = s.update({"quality": "battery", "autoCycleSeconds": 30, "reduceFlashing": True})
    assert changed == {"quality": "battery", "autoCycleSeconds": 30}
    assert Settings(path).data["quality"] == "battery"


def test_update_drops_unknown_keys_and_bad_values(tmp_path: Path):
    s = Settings(tmp_path / "settings.json")
    changed = s.update(
        {"quality": "ultra", "autoCycleSeconds": -5, "hudVisible": "yes", "evil": 1, "active": 3}
    )
    assert changed == {}
    assert "evil" not in s.data


def test_params_per_visualizer(tmp_path: Path):
    path = tmp_path / "settings.json"
    s = Settings(path)
    s.set_params("builtin/bars", {"color": "#ff0000", "mirror": True})
    assert Settings(path).params_for("builtin/bars") == {"color": "#ff0000", "mirror": True}
    assert s.params_for("builtin/orbit") == {}


def test_corrupt_file_falls_back_to_defaults_and_keeps_a_backup(tmp_path: Path):
    path = tmp_path / "settings.json"
    path.write_text("{not json")
    s = Settings(path)
    assert s.data == DEFAULTS
    assert any(p.name.startswith("settings.json.corrupt") for p in tmp_path.iterdir())


def test_loaded_values_are_validated_too(tmp_path: Path):
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({"quality": "nope", "reduceFlashing": False}))
    s = Settings(path)
    assert s.data["quality"] == "auto" and s.data["reduceFlashing"] is False


def test_transparent_and_borderless_default_on(tmp_path: Path):
    s = Settings(tmp_path / "settings.json")
    assert s.data["transparent"] is True and s.data["borderless"] is True
    assert s.update({"transparent": False, "borderless": "no"}) == {"transparent": False}


def test_float_on_top_defaults_on(tmp_path: Path):
    s = Settings(tmp_path / "settings.json")
    assert s.data["onTop"] is True
    assert s.update({"onTop": False}) == {"onTop": False}


def test_background_opacity_defaults_to_see_through_and_allows_0_to_1(tmp_path: Path):
    s = Settings(tmp_path / "settings.json")
    assert s.data["backgroundOpacity"] == 0
    assert s.update({"backgroundOpacity": 0.55}) == {"backgroundOpacity": 0.55}
    assert Settings(tmp_path / "settings.json").data["backgroundOpacity"] == 0.55
    assert s.update({"backgroundOpacity": 1}) == {"backgroundOpacity": 1}
    assert s.update({"backgroundOpacity": 0}) == {"backgroundOpacity": 0}


def test_visual_opacity_defaults_to_opaque_and_keeps_a_0_1_floor(tmp_path: Path):
    s = Settings(tmp_path / "settings.json")
    assert s.data["visualOpacity"] == 1.0
    assert s.update({"visualOpacity": 0.1}) == {"visualOpacity": 0.1}
    assert s.update({"visualOpacity": 0}) == {}
    assert s.update({"visualOpacity": 0.09}) == {}


def test_opacities_reject_out_of_range_non_finite_and_non_numbers(tmp_path: Path):
    s = Settings(tmp_path / "settings.json")
    for key in ("backgroundOpacity", "visualOpacity"):
        for bad in (
            -0.1,
            1.01,
            2,
            float("nan"),
            float("inf"),
            10**400,
            -(10**400),
            True,
            False,
            "0.5",
            None,
        ):
            assert s.update({key: bad}) == {}, (key, bad)
    assert (s.data["backgroundOpacity"], s.data["visualOpacity"]) == (0, 1.0)


def test_hand_edited_out_of_range_opacities_load_as_the_defaults(tmp_path: Path):
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({"backgroundOpacity": 3, "visualOpacity": 0.0}))
    s = Settings(path)
    assert (s.data["backgroundOpacity"], s.data["visualOpacity"]) == (0, 1.0)


def test_hand_edited_huge_int_opacities_load_as_the_defaults(tmp_path: Path):
    path = tmp_path / "settings.json"
    path.write_text(
        '{"backgroundOpacity": 1' + "0" * 400 + ', "visualOpacity": 1' + "0" * 400 + "}"
    )
    s = Settings(path)
    assert (s.data["backgroundOpacity"], s.data["visualOpacity"]) == (0, 1.0)


# --- off-thread writes (the host opts in; a plain Settings keeps saving synchronously) ----------


import logging  # noqa: E402
import threading  # noqa: E402
from typing import Any  # noqa: E402

from tidalviz.plugins.store import atomic_write_json  # noqa: E402


class GatedWriter:
    """A write function at the file boundary: blocks on an Event, records thread and payload."""

    def __init__(self, *, fail_first: bool = False) -> None:
        self.release = threading.Event()
        self.started = threading.Event()
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.fail_first = fail_first

    def __call__(self, path: Path, obj: Any) -> None:
        self.started.set()
        self.release.wait(5)
        self.calls.append((threading.current_thread().name, obj))
        if self.fail_first and len(self.calls) == 1:
            raise OSError("disk full")
        atomic_write_json(path, obj)


def test_background_update_does_not_wait_for_the_write(tmp_path: Path):
    path = tmp_path / "settings.json"
    w = GatedWriter()
    s = Settings(path)
    s.enable_background_writes(w)
    changed = s.update({"quality": "battery"})
    assert changed == {"quality": "battery"} and s.data["quality"] == "battery"
    assert w.started.wait(2) and not path.exists()  # the write is in flight, not finished
    w.release.set()
    s.close()
    assert json.loads(path.read_text())["quality"] == "battery"
    assert w.calls[0][0] != threading.current_thread().name


def test_background_burst_coalesces_to_newest_state_in_order(tmp_path: Path):
    path = tmp_path / "settings.json"
    w = GatedWriter()
    s = Settings(path)
    s.enable_background_writes(w)
    s.update({"autoCycleSeconds": 1})
    assert w.started.wait(2)
    for n in range(2, 12):
        s.update({"autoCycleSeconds": n})
    w.release.set()
    s.close()
    assert len(w.calls) == 2
    assert [c[1]["autoCycleSeconds"] for c in w.calls] == [1, 11]
    assert json.loads(path.read_text())["autoCycleSeconds"] == 11


def test_background_snapshot_is_taken_at_call_time(tmp_path: Path):
    path = tmp_path / "settings.json"
    w = GatedWriter()
    s = Settings(path)
    s.enable_background_writes(w)
    s.set_params("builtin/bars", {"a": 1})
    assert w.started.wait(2)
    s.data["params"]["builtin/bars"]["a"] = 2  # mutated in place after the call
    w.release.set()
    s.close()
    assert w.calls[0][1]["params"]["builtin/bars"] == {"a": 1}


def test_close_flushes_a_change_made_just_before(tmp_path: Path):
    path = tmp_path / "settings.json"
    s = Settings(path)
    s.enable_background_writes()
    s.update({"hudVisible": True})
    s.close()
    assert json.loads(path.read_text())["hudVisible"] is True


def test_background_write_failure_is_logged_and_later_saves_still_happen(
    tmp_path: Path, caplog: Any
):
    path = tmp_path / "settings.json"
    w = GatedWriter(fail_first=True)
    w.release.set()
    s = Settings(path)
    s.enable_background_writes(w)
    with caplog.at_level(logging.WARNING, logger="tidalviz.settings"):
        s.update({"quality": "high"})
        s.close()
        s.enable_background_writes(w)
        s.update({"quality": "battery"})
        s.close()
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert str(path) in warnings[0].getMessage() and "disk full" in warnings[0].getMessage()
    assert json.loads(path.read_text())["quality"] == "battery"


def test_after_close_saves_are_synchronous_again(tmp_path: Path):
    path = tmp_path / "settings.json"
    s = Settings(path)
    s.enable_background_writes()
    s.close()
    s.update({"quality": "high"})
    assert json.loads(path.read_text())["quality"] == "high"


def test_flush_waits_for_the_pending_and_in_flight_writes_without_closing(tmp_path: Path):
    path = tmp_path / "settings.json"
    w = GatedWriter()
    s = Settings(path)
    s.enable_background_writes(w)
    s.update({"autoCycleSeconds": 1})
    assert w.started.wait(2)
    s.update({"autoCycleSeconds": 2})  # pending behind the blocked one
    assert s.flush(timeout=0.2) is False  # still blocked: bounded wait, reports it
    threading.Timer(0.1, w.release.set).start()
    assert s.flush(timeout=5) is True
    assert json.loads(path.read_text())["autoCycleSeconds"] == 2
    s.update({"autoCycleSeconds": 3})  # the writer is still on
    assert s.flush(timeout=5) is True
    assert json.loads(path.read_text())["autoCycleSeconds"] == 3
    s.close()


def test_flush_is_a_no_op_true_without_background_writes(tmp_path: Path):
    assert Settings(tmp_path / "settings.json").flush() is True


def test_save_racing_with_close_writes_synchronously(tmp_path: Path):
    path = tmp_path / "settings.json"
    s = Settings(path)
    s.enable_background_writes()
    stale = s._writer  # what a save() that read the writer just before close() holds
    assert stale is not None
    s.close()
    assert stale.submit({"x": 1}) is False  # refused, not raised
    s._writer = stale  # simulate the save() that already read the non-None writer
    s.update({"quality": "high"})
    assert json.loads(path.read_text())["quality"] == "high"


class Boom(BaseException):
    pass


def test_writer_survives_a_non_exception_failure(tmp_path: Path, caplog: Any):
    path = tmp_path / "settings.json"
    calls: list[int] = []

    def write(p: Path, obj: Any) -> None:
        calls.append(1)
        if len(calls) == 1:
            raise Boom()
        atomic_write_json(p, obj)

    s = Settings(path)
    s.enable_background_writes(write)
    with caplog.at_level(logging.WARNING, logger="tidalviz.settings_writer"):
        s.update({"quality": "high"})
        assert s.flush(5)
        s.update({"quality": "battery"})
        assert s.flush(5)
    s.close()
    assert json.loads(path.read_text())["quality"] == "battery"
    assert any("Boom" in r.getMessage() or r.exc_info for r in caplog.records)


def test_unload_hidden_seconds_defaults_to_five_minutes_for_a_file_without_it(tmp_path: Path):
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({"autoCycleSeconds": 30}))
    assert Settings(path).data["unloadHiddenSeconds"] == 300


def test_unload_hidden_seconds_is_whole_seconds_up_to_a_day(tmp_path: Path):
    path = tmp_path / "settings.json"
    s = Settings(path)
    for bad in (-1, 86_401, 60.5, 60.0, "60", True, None):
        assert s.update({"unloadHiddenSeconds": bad}) == {}, bad
    for good in (0, 1, 86_400):
        assert s.update({"unloadHiddenSeconds": good}) == {"unloadHiddenSeconds": good}
        assert Settings(path).data["unloadHiddenSeconds"] == good
