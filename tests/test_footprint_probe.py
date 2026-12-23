"""tools/footprint_probe.js in real WebKitGTK, injected as the launcher does: draw stamps per frame.

The view is in a `Gtk.OffscreenWindow`, which renders and runs animation frames but never appears
on screen.
"""

import json
import time
from pathlib import Path
from typing import Any

import pytest

from tests.test_footprint_app import call_off_the_main_loop, webkit_gi

webkit_gi()

PROBE = Path(__file__).resolve().parent.parent / "tools" / "footprint_probe.js"
# The plugin draws twice in every second animation frame: half the rate of the probe's own loop.
PLUGIN = """<canvas></canvas><script>
const c = document.querySelector('canvas').getContext('2d');
let n = 0;
(function frame() {
  if (n++ % 2 === 0) { c.fillRect(0, 0, 1, 1); c.fillRect(1, 1, 1, 1); }
  requestAnimationFrame(frame);
})();
</script>"""


@pytest.fixture
def view() -> Any:
    from gi.repository import Gtk, WebKit2

    if not Gtk.init_check()[0]:
        pytest.skip("no display")
    web = WebKit2.WebView()
    web.get_settings().set_hardware_acceleration_policy(WebKit2.HardwareAccelerationPolicy.NEVER)
    web.get_user_content_manager().add_script(
        WebKit2.UserScript.new(
            PROBE.read_text(),
            WebKit2.UserContentInjectedFrames.ALL_FRAMES,
            WebKit2.UserScriptInjectionTime.START,
        )
    )
    window = Gtk.OffscreenWindow()
    window.add(web)
    web.set_size_request(320, 200)
    window.show_all()
    yield web
    window.destroy()


def test_the_dump_holds_one_stamp_for_each_frame_the_plugin_drew(view: Any):
    from gi.repository import GLib

    from tools import footprint_app as fa

    srcdoc = PLUGIN.replace("&", "&amp;").replace('"', "&quot;")
    view.load_html(f'<iframe srcdoc="{srcdoc}"></iframe>', "http://probe.test/")
    end = time.monotonic() + 3
    while time.monotonic() < end:
        GLib.MainContext.default().iteration(False)
    dump = json.loads(
        call_off_the_main_loop(lambda: fa.run_js(view, "JSON.stringify(window.__fp.dump())"))
    )
    frame = next(iter(dump["frames"].values()))
    draws, raf = frame.get("draws", []), frame["raf"]
    assert len(draws) >= 10
    assert draws == sorted(set(draws))  # one stamp a frame although it draws twice
    ticks = sum(draws[0] - 1 <= t <= draws[-1] + 1 for t in raf)
    assert len(draws) == pytest.approx(ticks / 2, abs=2)  # only the frames it drew in
