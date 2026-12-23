// @vitest-environment happy-dom
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { createPluginHost, formatError } from "./pluginHost.js";

class FakePort {
  /** @type {{ msg: unknown; transfer?: Transferable[] }[]} */
  posted = [];
  /** @type {((ev: { data: unknown }) => void) | null} */
  onmessage = null;
  closed = false;
  /** @param {unknown} msg @param {Transferable[]} [transfer] */
  postMessage(msg, transfer) {
    this.posted.push({ msg, transfer: transfer ? [...transfer] : undefined });
    if (transfer) for (const t of transfer) if (t instanceof ArrayBuffer) structuredClone(t, { transfer: [t] });
  }
  start() {}
  close() {
    this.closed = true;
  }
  /** @param {unknown} data */
  emit(data) {
    this.onmessage?.({ data });
  }
}

/** @typedef {{ iframe: HTMLIFrameElement; win: { postMessage: ReturnType<typeof vi.fn> }; port1: FakePort; port2: FakePort }} Made */

/** @param {{ visible?: () => boolean }} [opts] */
function setup({ visible = () => true } = {}) {
  document.body.innerHTML = '<div id="stage"></div>';
  const container = /** @type {HTMLElement} */ (document.getElementById("stage"));
  /** @type {Made[]} */
  const made = [];
  /** @type {FakePort[][]} */
  const channels = [];
  const events = /** @type {any[]} */ ([]);
  /** A shell control over the window's centre (happy-dom has no layout to hit-test). */
  const centre = { cover: /** @type {Element | null} */ (null) };
  // Answers only for the window's exact centre, where the host's click lands.
  document.elementFromPoint = (x, y) => {
    if (x !== window.innerWidth / 2 || y !== window.innerHeight / 2) return container;
    const taking = made.map((m) => m.iframe).reverse().find((f) => f.isConnected && f.style.pointerEvents === "auto");
    return centre.cover ?? taking ?? container;
  };
  const host = createPluginHost({
    container,
    createFrame() {
      const iframe = document.createElement("iframe");
      const win = { postMessage: vi.fn() };
      Object.defineProperty(iframe, "contentWindow", { get: () => win });
      made.push(/** @type {Made} */ ({ iframe, win }));
      return iframe;
    },
    createChannel() {
      const pair = [new FakePort(), new FakePort()];
      channels.push(pair);
      return /** @type {any} */ ({ port1: pair[0], port2: pair[1] });
    },
    onEvent: (e) => events.push(e),
    settings: { quality: "auto", maxDpr: 2, fpsCap: 0, renderScaleMax: 1, reduceFlashing: true },
    visible,
  });
  /** load iframe i and return its shell-side port */
  const load = (/** @type {number} */ i) => {
    made[i].iframe.dispatchEvent(new Event("load"));
    const port = channels[channels.length - 1][0];
    made[i].port1 = port;
    made[i].port2 = channels[channels.length - 1][1];
    return port;
  };
  /** iframes (by index) the shell asked a click for */
  const clicks = () => events.filter((e) => e.kind === "unthrottle").map((e) => e.key);
  return { host, container, made, events, load, centre, clicks };
}

const vizA = { key: "r/a", name: "A", pageUrl: "about:blank#a" };
const vizB = { key: "r/b", name: "B", pageUrl: "about:blank#b" };

beforeEach(() => vi.useFakeTimers());
afterEach(() => vi.useRealTimers());

describe("pluginHost", () => {
  it("creates a sandboxed iframe with only allow-scripts", () => {
    const { host, container, made } = setup();
    host.show(vizA, { hue: 1 });
    expect(made).toHaveLength(1);
    const f = made[0].iframe;
    expect(container.contains(f)).toBe(true);
    expect(f.getAttribute("sandbox")).toBe("allow-scripts");
    expect(f.getAttribute("src")).toBe("about:blank#a");
    expect(f.hasAttribute("allow")).toBe(false);
    expect(f.tabIndex).toBe(-1);
  });

  it("on load posts tidalviz:init with the port via contentWindow.postMessage", () => {
    const { host, made, load } = setup();
    host.show(vizA, { hue: 1 });
    load(0);
    expect(made[0].win.postMessage).toHaveBeenCalledTimes(1);
    const [msg, origin, transfer] = made[0].win.postMessage.mock.calls[0];
    expect(msg).toEqual({
      type: "tidalviz:init",
      params: { hue: 1 },
      quality: "auto",
      renderScaleMax: 1,
      maxDpr: 2,
      fpsCap: 0,
      reduceFlashing: true,
      visible: true,
    });
    expect(origin).toBe("*");
    expect(transfer).toEqual([made[0].port2]);
    // A second load (plugin navigated its own frame) does not re-init.
    made[0].iframe.dispatchEvent(new Event("load"));
    expect(made[0].win.postMessage).toHaveBeenCalledTimes(1);
  });

  it("transfers frames to the active iframe without keeping them", () => {
    const { host, load } = setup();
    host.show(vizA, {});
    const port = load(0);
    const buf = new ArrayBuffer(16);
    host.frame(buf);
    expect(port.posted).toHaveLength(1);
    expect(port.posted[0].msg).toBe(buf);
    expect(port.posted[0].transfer).toEqual([buf]);
    expect(buf.byteLength).toBe(0); // detached
  });

  it("validates port messages and reports ready, perf, onsetSeen, log, contextLost", () => {
    const { host, events, load } = setup();
    host.show(vizA, {});
    const port = load(0);
    port.emit({ type: "ready" });
    port.emit({ type: "perf", fps: 60, frameMsP50: 2, frameMsP99: 5, pluginMsP50: 1, renderScale: 1, dropped: 0 });
    port.emit({ type: "onsetSeen", frameIndex: 7 });
    port.emit({ type: "log", text: "<b>hi</b>" });
    port.emit({ type: "contextLost" });
    port.emit({ type: "perf", fps: "fast" });
    port.emit(new ArrayBuffer(3));
    expect(events.map((e) => e.kind)).toEqual(["ready", "unthrottle", "perf", "onsetSeen", "log", "contextLost"]);
    expect(events[2].perf.fps).toBe(60);
    expect(events[2].throttled).toBe(false);
    expect(events[3]).toEqual({ kind: "onsetSeen", key: "r/a", frameIndex: 7 });
    expect(events[4].text).toBe("<b>hi</b>");
  });

  it("crossfades: the incoming iframe gets copies, then becomes active after ready", () => {
    const { host, made, events, load } = setup();
    host.show(vizA, {});
    const pa = load(0);
    pa.emit({ type: "ready" });
    host.show(vizB, {});
    expect(made).toHaveLength(2);
    expect(made[1].iframe.style.opacity).toBe("0");
    const pb = load(1);
    const buf = new ArrayBuffer(8);
    host.frame(buf);
    expect(pb.posted[pb.posted.length - 1].transfer).toBeUndefined();
    expect(/** @type {ArrayBuffer} */ (pb.posted[pb.posted.length - 1].msg).byteLength).toBe(8);
    expect(pa.posted[pa.posted.length - 1].msg).toBe(buf);
    pb.emit({ type: "ready" });
    expect(host.activeKey).toBe("r/b");
    expect(made[1].iframe.style.opacity).toBe("1");
    expect(made[0].iframe.style.opacity).toBe("0");
    // during the fade both render; new one is transferred, old one gets a copy
    const buf2 = new ArrayBuffer(8);
    host.frame(buf2);
    expect(pb.posted[pb.posted.length - 1].msg).toBe(buf2);
    expect(/** @type {ArrayBuffer} */ (pa.posted[pa.posted.length - 1].msg).byteLength).toBe(8);
    vi.advanceTimersByTime(1500);
    expect(pa.posted.some((p) => /** @type {any} */ (p.msg).type === "dispose")).toBe(true);
    vi.advanceTimersByTime(200);
    expect(made[0].iframe.isConnected).toBe(false);
    expect(events.filter((e) => e.kind === "ready").map((e) => e.key)).toEqual(["r/a", "r/b"]);
  });

  it("a fatal error in the settled active plugin unloads it and reports fatal", () => {
    const { host, made, events, load } = setup();
    host.show(vizA, {});
    const pa = load(0);
    pa.emit({ type: "ready" });
    pa.emit({ type: "error", message: "boom", file: "main.js", line: 3, fatal: true });
    expect(host.activeKey).toBe(null);
    expect(events[events.length - 1]).toEqual({
      kind: "fatal",
      key: "r/a",
      error: { type: "error", message: "boom", file: "main.js", line: 3, fatal: true },
      wasActive: true,
    });
    vi.advanceTimersByTime(200);
    expect(made[0].iframe.isConnected).toBe(false);
  });

  it("a fatal error in an incoming plugin keeps the current one", () => {
    const { host, made, events, load } = setup();
    host.show(vizA, {});
    load(0).emit({ type: "ready" });
    host.show(vizB, {});
    load(1).emit({ type: "error", message: "nope", fatal: true });
    expect(host.activeKey).toBe("r/a");
    expect(events[events.length - 1].kind).toBe("fatal");
    expect(events[events.length - 1].wasActive).toBe(false);
    vi.advanceTimersByTime(200);
    expect(made[1].iframe.isConnected).toBe(false);
    expect(made[0].iframe.isConnected).toBe(true);
  });

  it("non-fatal errors are reported without unloading", () => {
    const { host, events, load } = setup();
    host.show(vizA, {});
    const pa = load(0);
    pa.emit({ type: "ready" });
    pa.emit({ type: "error", message: "meh", fatal: false });
    expect(host.activeKey).toBe("r/a");
    expect(events[events.length - 1]).toMatchObject({ kind: "error", key: "r/a", reload: false });
  });

  it("an incoming plugin that never becomes ready is treated as fatal", () => {
    const { host, events, load } = setup();
    host.show(vizA, {});
    load(0).emit({ type: "ready" });
    host.show(vizB, {});
    load(1);
    vi.advanceTimersByTime(10_000);
    expect(host.activeKey).toBe("r/a");
    expect(events[events.length - 1]).toMatchObject({ kind: "fatal", key: "r/b", wasActive: false });
  });

  it("the ready timeout counts only while visible (a hidden SDK never renders)", () => {
    let visible = false;
    const { host, events, load } = setup({ visible: () => visible });
    host.show(vizA, {});
    load(0);
    vi.advanceTimersByTime(60_000);
    expect(events).toEqual([]);
    visible = true;
    host.setVisible(true);
    vi.advanceTimersByTime(9_000);
    visible = false;
    host.setVisible(false); // hidden again: paused
    vi.advanceTimersByTime(60_000);
    expect(events).toEqual([]);
    visible = true;
    host.setVisible(true);
    vi.advanceTimersByTime(10_000);
    expect(events.at(-1)).toMatchObject({ kind: "fatal", key: "r/a", wasActive: true });
  });

  it("hot reload loads hidden, swaps instantly on ready, and keeps params", () => {
    const { host, made, load } = setup();
    host.show(vizA, { hue: 1 });
    const pa = load(0);
    pa.emit({ type: "ready" });
    host.reload(vizA, { hue: 9 });
    expect(made).toHaveLength(2);
    expect(made[1].iframe.style.opacity).toBe("0");
    const pa2 = load(1);
    expect(made[1].win.postMessage.mock.calls[0][0].params).toEqual({ hue: 9 });
    pa2.emit({ type: "ready" });
    expect(made[1].iframe.style.opacity).toBe("1");
    expect(made[1].iframe.classList.contains("instant")).toBe(true);
    vi.advanceTimersByTime(200);
    expect(made[0].iframe.isConnected).toBe(false);
  });

  it("hot reload errors keep the old plugin running and report reload errors", () => {
    const { host, made, events, load } = setup();
    host.show(vizA, {});
    load(0).emit({ type: "ready" });
    host.reload(vizA, {});
    load(1).emit({ type: "error", message: "SyntaxError", file: "main.js", line: 4, fatal: true });
    expect(host.activeKey).toBe("r/a");
    expect(events[events.length - 1]).toMatchObject({ kind: "error", key: "r/a", reload: true });
    vi.advanceTimersByTime(200);
    expect(made[1].iframe.isConnected).toBe(false);
    expect(made[0].iframe.isConnected).toBe(true);
  });

  it("reload for a key that is not active is ignored", () => {
    const { host, made, load } = setup();
    host.show(vizA, {});
    load(0).emit({ type: "ready" });
    host.reload(vizB, {});
    expect(made).toHaveLength(1);
  });

  it("forwards params, settings and visibility to all live iframes", () => {
    const { host, load } = setup();
    host.show(vizA, {});
    const pa = load(0);
    host.setParams({ hue: 3 });
    host.setSettings({ reduceFlashing: false, fpsCap: 30 });
    host.setVisible(false);
    expect(pa.posted.map((p) => p.msg)).toEqual([
      { type: "params", changed: { hue: 3 } },
      { type: "settings", reduceFlashing: false, fpsCap: 30 },
      { type: "visibility", visible: false },
    ]);
  });

  it("lets clicks reach a throttled plugin iframe until it runs at display rate", () => {
    const { host, load, made } = setup();
    host.show(vizA, {});
    const pa = load(0);
    pa.emit({ type: "ready" });
    const perf = (/** @type {number} */ fps) =>
      pa.emit({ type: "perf", fps, frameMsP50: 2, frameMsP99: 5, pluginMsP50: 1, renderScale: 1, dropped: 0 });
    host.clickLanded(); // the new plugin's early click
    expect(made[0].iframe.style.pointerEvents).toBe("");
    perf(21); // WebKit's never-clicked cross-origin iframe rate on macOS
    expect(made[0].iframe.style.pointerEvents).toBe("auto");
    perf(60);
    expect(made[0].iframe.style.pointerEvents).toBe("");
    perf(31); // and on Linux (Playwright's WebKit)
    expect(made[0].iframe.style.pointerEvents).toBe("auto");
  });

  it("judges the throttle against the fps cap, not a fixed rate", () => {
    const { host, load, made, events } = setup();
    host.show(vizA, {});
    const pa = load(0);
    pa.emit({ type: "ready" });
    const perf = (/** @type {number} */ fps) =>
      pa.emit({ type: "perf", fps, frameMsP50: 2, frameMsP99: 5, pluginMsP50: 1, renderScale: 1, dropped: 0 });
    const throttled = () => events.filter((e) => e.kind === "perf").at(-1).throttled;
    perf(40); // a heavy plugin, uncapped: slow, not throttled
    expect([made[0].iframe.style.pointerEvents, throttled()]).toEqual(["", false]);
    perf(10); // too slow for the throttle: a click wouldn't help
    expect([made[0].iframe.style.pointerEvents, throttled()]).toEqual(["", false]);
    host.setSettings({ fpsCap: 30 }); // Battery
    perf(30);
    expect([made[0].iframe.style.pointerEvents, throttled()]).toEqual(["", false]);
    perf(20); // still caught under the cap
    expect([made[0].iframe.style.pointerEvents, throttled()]).toEqual(["auto", true]);
  });

  it("reports a throttle for the active iframe only", () => {
    const { host, load, events } = setup();
    host.show(vizA, {});
    load(0).emit({ type: "ready" });
    host.show(vizB, {});
    load(1).emit({ type: "perf", fps: 20, frameMsP50: 2, frameMsP99: 5, pluginMsP50: 1, renderScale: 1, dropped: 0 });
    expect(events.at(-1)).toMatchObject({ kind: "perf", key: "r/b", throttled: false });
  });

  it("forwards pointer input to the active plugin only", () => {
    const { host, load } = setup();
    host.show(vizA, {});
    const pa = load(0);
    pa.emit({ type: "ready" });
    host.pointer("down", 10, 20, 0, 0);
    host.pointer("move", 14, 19, 4, -1);
    expect(pa.posted.map((p) => p.msg)).toEqual([
      { type: "pointer", kind: "down", x: 10, y: 20, dx: 0, dy: 0 },
      { type: "pointer", kind: "move", x: 14, y: 19, dx: 4, dy: -1 },
    ]);
  });

  it("measures shell time per frame", () => {
    const { host, load } = setup();
    host.show(vizA, {});
    load(0);
    for (let i = 0; i < 10; i++) host.frame(new ArrayBuffer(8));
    const s = host.shellStats();
    expect(s.count).toBe(10);
    expect(s.p50).toBeGreaterThanOrEqual(0);
    expect(s.max).toBeGreaterThanOrEqual(s.p50);
  });
});

describe("pluginHost: the early click on a new plugin", () => {
  const perf = (/** @type {FakePort} */ port, /** @type {number} */ fps) =>
    port.emit({ type: "perf", fps, frameMsP50: 2, frameMsP99: 5, pluginMsP50: 1, renderScale: 1, dropped: 0 });

  it("asks for a click as soon as the first plugin is ready, and lets it through", () => {
    const { host, load, made, clicks } = setup();
    host.show(vizA, {});
    const pa = load(0);
    expect(clicks()).toEqual([]);
    pa.emit({ type: "ready" });
    expect(clicks()).toEqual(["r/a"]);
    expect(made[0].iframe.style.pointerEvents).toBe("auto");
  });

  it("asks on a switch for the new iframe only, which takes the pointer from the old one", () => {
    const { host, load, made, clicks } = setup();
    host.show(vizA, {});
    const pa = load(0);
    pa.emit({ type: "ready" });
    perf(pa, 30); // held, so it is taking clicks
    host.show(vizB, {});
    const pb = load(1);
    expect(clicks()).toEqual(["r/a"]); // nothing while B loads
    pb.emit({ type: "ready" });
    expect(clicks()).toEqual(["r/a", "r/b"]);
    expect(made[1].iframe.style.pointerEvents).toBe("auto");
    expect(made[0].iframe.style.pointerEvents).toBe("");
  });

  it("asks again for a hot-reloaded iframe", () => {
    const { host, load, clicks } = setup();
    host.show(vizA, {});
    load(0).emit({ type: "ready" });
    host.reload(vizA, {});
    load(1).emit({ type: "ready" });
    expect(clicks()).toEqual(["r/a", "r/a"]);
  });

  it("asks once per iframe, however often the plugin says ready", () => {
    const { host, load, clicks } = setup();
    host.show(vizA, {});
    const pa = load(0);
    for (let i = 0; i < 5; i++) pa.emit({ type: "ready" });
    vi.advanceTimersByTime(5000);
    pa.emit({ type: "ready" });
    expect(clicks()).toEqual(["r/a"]);
  });

  it.each([
    ["Battery's 30 fps cap", 30, false],
    ["a 30 Hz monitor", 29.97, false],
    ["a 50 Hz monitor", 50, true],
    ["a 280 Hz monitor (no cap)", 0, true],
  ])("with %s (fpsCap %s) asks: %s", (_name, fpsCap, asks) => {
    const { host, load, made, clicks } = setup();
    host.setSettings({ fpsCap });
    host.show(vizA, {});
    load(0).emit({ type: "ready" });
    expect(clicks()).toEqual(asks ? ["r/a"] : []);
    expect(made[0].iframe.style.pointerEvents).toBe(asks ? "auto" : "");
  });

  it("asks for nothing while hidden", () => {
    let visible = true;
    const { host, load, made, clicks } = setup({ visible: () => visible });
    host.show(vizA, {});
    const pa = load(0);
    visible = false;
    pa.emit({ type: "ready" }); // already on its way when the window was hidden
    expect(clicks()).toEqual([]);
    expect(made[0].iframe.style.pointerEvents).toBe("");
  });

  it("asks for nothing when a slot that is not active says ready", () => {
    const { host, load, clicks } = setup();
    host.show(vizA, {});
    const pa = load(0); // A never got ready
    host.show(vizB, {});
    load(1).emit({ type: "ready" }); // B takes over, A fades out
    vi.advanceTimersByTime(500); // B's window is over: a click would fall through to A
    pa.emit({ type: "ready" });
    expect(clicks()).toEqual(["r/b"]);
  });

  it("asks for nothing while a shell control covers the centre, and the perf path catches up", () => {
    const { host, load, made, clicks, centre, events } = setup();
    centre.cover = document.createElement("section"); // the library panel
    host.show(vizA, {});
    const pa = load(0);
    pa.emit({ type: "ready" });
    expect(clicks()).toEqual([]);
    expect(made[0].iframe.style.pointerEvents).toBe("");
    perf(pa, 30);
    // still held, but the host must not click the panel
    expect(events.at(-1)).toMatchObject({ kind: "perf", throttled: true, clickable: false });
    centre.cover = null; // closed
    perf(pa, 30);
    expect(events.at(-1)).toMatchObject({ kind: "perf", throttled: true, clickable: true });
    perf(pa, 60); // running: nothing to click
    expect(events.at(-1)).toMatchObject({ kind: "perf", throttled: false, clickable: false });
  });

  it("takes the pointer back 500 ms later if nothing says the click landed", () => {
    const { host, load, made } = setup();
    host.show(vizA, {});
    load(0).emit({ type: "ready" });
    vi.advanceTimersByTime(499);
    expect(made[0].iframe.style.pointerEvents).toBe("auto");
    vi.advanceTimersByTime(1);
    expect(made[0].iframe.style.pointerEvents).toBe("");
  });

  it("says when the click window has ended, so the shell can take the focus back", () => {
    const { host, load, events } = setup();
    host.show(vizA, {});
    load(0).emit({ type: "ready" });
    vi.advanceTimersByTime(499);
    expect(events.filter((e) => e.kind === "clickEnded")).toEqual([]);
    vi.advanceTimersByTime(1);
    expect(events.filter((e) => e.kind === "clickEnded")).toEqual([{ kind: "clickEnded", key: "r/a" }]);
  });

  it("takes the pointer back as soon as the click has landed", () => {
    const { host, load, made } = setup();
    host.show(vizA, {});
    load(0).emit({ type: "ready" });
    host.clickLanded();
    expect(made[0].iframe.style.pointerEvents).toBe("");
  });

  it("a perf report's judgement is not undone by the early click's time limit", () => {
    const { host, load, made } = setup();
    host.show(vizA, {});
    const pa = load(0);
    pa.emit({ type: "ready" });
    vi.advanceTimersByTime(100);
    perf(pa, 30);
    vi.advanceTimersByTime(1000);
    expect(made[0].iframe.style.pointerEvents).toBe("auto");
  });

  it("asks for a waiting plugin's click when it is shown, not when it is ready", () => {
    const { host, load, made, clicks } = setup();
    host.show(vizA, {});
    load(0).emit({ type: "ready" });
    host.show(vizB, {});
    load(1).emit({ type: "ready" });
    vi.advanceTimersByTime(200);
    host.show({ ...vizA, key: "r/c" }, {});
    load(2).emit({ type: "ready" });
    expect(clicks()).toEqual(["r/a", "r/b"]);
    expect(made[2].iframe.style.pointerEvents).toBe("");
    vi.advanceTimersByTime(1300);
    expect(clicks()).toEqual(["r/a", "r/b", "r/c"]);
    expect(made.map((m) => m.iframe.style.pointerEvents)).toEqual(["", "", "auto"]);
  });

  it("when the early click is lost, the first perf report asks as before", () => {
    const { host, load, made, events } = setup();
    host.show(vizA, {});
    const pa = load(0);
    pa.emit({ type: "ready" });
    vi.advanceTimersByTime(1000);
    perf(pa, 30);
    expect(events.at(-1)).toMatchObject({ kind: "perf", throttled: true });
    expect(made[0].iframe.style.pointerEvents).toBe("auto");
  });
});

describe("pluginHost: the crossfade", () => {
  const vizC = { key: "r/c", name: "C", pageUrl: "about:blank#c" };
  /** Show `viz` as iframe `i` and let it become ready. */
  const shown = (/** @type {ReturnType<typeof setup>} */ s, /** @type {typeof vizA} */ viz, /** @type {number} */ i) => {
    s.host.show(viz, {});
    s.load(i).emit({ type: "ready" });
  };
  /** The crossfade roles of each iframe, which shell.css styles. */
  const roles = (/** @type {ReturnType<typeof setup>} */ s) =>
    s.made.map((m) => ["entering", "leaving"].filter((c) => m.iframe.classList.contains(c)).join(" "));

  it("marks the two frames from the moment both opacities change until the fade ends", () => {
    const s = setup();
    shown(s, vizA, 0);
    expect(roles(s)).toEqual([""]); // a first visualizer has nothing to fade from
    s.host.show(vizB, {});
    const port = s.load(1);
    expect(roles(s)).toEqual(["", ""]); // still loading
    port.emit({ type: "ready" });
    expect(roles(s)).toEqual(["leaving", "entering"]);
    vi.advanceTimersByTime(1499);
    expect(roles(s)).toEqual(["leaving", "entering"]);
    vi.advanceTimersByTime(1);
    expect(s.made[1].iframe.className).toBe("viz-frame");
  });

  const hidden = (/** @type {ReturnType<typeof setup>} */ s) => s.made.map((m) => m.iframe.style.visibility === "hidden");
  const got = (/** @type {FakePort} */ port) =>
    port.posted.map((p) => (p.msg instanceof ArrayBuffer ? "frame" : /** @type {any} */ (p.msg).type === "visibility" ? `visible:${/** @type {any} */ (p.msg).visible}` : /** @type {any} */ (p.msg).type));
  const opacities = (/** @type {ReturnType<typeof setup>} */ s) => s.made.map((m) => m.iframe.style.opacity);
  const vizD = { key: "r/d", name: "D", pageUrl: "about:blank#d" };
  /** A on its way out, B fading in, and C ready and waiting for that fade to end. */
  const waiting = (/** @type {Parameters<typeof setup>[0]} */ opts = {}) => {
    const s = setup(opts);
    shown(s, vizA, 0);
    shown(s, vizB, 1);
    vi.advanceTimersByTime(200);
    shown(s, vizC, 2);
    return s;
  };

  it("holds a plugin that is ready mid-fade until the fade ends", () => {
    const s = waiting();
    expect(opacities(s)).toEqual(["0", "1", "0"]);
    expect(roles(s)).toEqual(["leaving", "entering", ""]);
    expect([s.host.activeKey, s.host.pendingKey]).toEqual(["r/b", "r/c"]);
    vi.advanceTimersByTime(1299);
    expect(opacities(s)).toEqual(["0", "1", "0"]);
    vi.advanceTimersByTime(1);
    expect(hidden(s)).toEqual([true, false, false]);
    expect(opacities(s).slice(1)).toEqual(["0", "1"]);
    expect(roles(s).slice(1)).toEqual(["leaving", "entering"]);
    expect([s.host.activeKey, s.host.pendingKey]).toEqual(["r/c", null]);
    vi.advanceTimersByTime(1500);
    expect(hidden(s)).toEqual([true, true, false]);
  });

  it("with reduced motion the fade is over at once, so the next one does not wait", () => {
    const query = vi.spyOn(window, "matchMedia").mockImplementation(
      (q) => /** @type {any} */ ({ matches: q === "(prefers-reduced-motion: reduce)" }),
    );
    const s = setup();
    shown(s, vizA, 0);
    shown(s, vizB, 1);
    vi.advanceTimersByTime(50);
    expect(s.made[0].iframe.style.visibility).toBe("hidden");
    shown(s, vizC, 2);
    expect(s.host.activeKey).toBe("r/c");
    query.mockRestore();
  });

  it("stops a waiting plugin drawing, and starts it again as it is shown", () => {
    const s = waiting();
    const c = s.made[2].port1;
    expect(got(c)).toEqual(["visible:false"]);
    s.host.frame(new ArrayBuffer(8));
    s.host.setVisible(true);
    expect(got(c)).toEqual(["visible:false"]);
    s.host.setParams({ hue: 1 }); // it must not come up with old settings
    s.host.setSettings({ fpsCap: 30 });
    vi.advanceTimersByTime(1300);
    expect(got(c)).toEqual(["visible:false", "params", "settings", "visible:true"]);
    s.host.frame(new ArrayBuffer(8));
    expect(got(c).at(-1)).toBe("frame");
  });

  it("shows only the last of a burst, with three frames at most", () => {
    const s = waiting();
    shown(s, vizD, 3);
    expect(hidden(s)).toEqual([false, false, true, false]);
    vi.advanceTimersByTime(100);
    expect(s.container.children).toHaveLength(3);
    vi.advanceTimersByTime(1200);
    expect(s.host.activeKey).toBe("r/d");
  });

  it("shows a plugin still loading when the fade ends as soon as it is ready", () => {
    const s = setup();
    shown(s, vizA, 0);
    shown(s, vizB, 1);
    s.host.show(vizC, {});
    const c = s.load(2);
    vi.advanceTimersByTime(1500);
    expect(s.host.activeKey).toBe("r/b");
    c.emit({ type: "ready" });
    expect(s.host.activeKey).toBe("r/c");
    expect(got(c)).toEqual([]);
  });

  it("never times a waiting plugin out", () => {
    let visible = true;
    const s = waiting({ visible: () => visible });
    visible = false;
    s.host.setVisible(false);
    visible = true;
    s.host.setVisible(true);
    vi.advanceTimersByTime(20_000);
    expect(s.events.filter((e) => e.kind === "fatal")).toEqual([]);
    expect(s.host.activeKey).toBe("r/c");
  });

  it("shows the waiting plugin though the window is hidden, still not drawing until it returns", () => {
    let visible = true;
    const s = waiting({ visible: () => visible });
    visible = false;
    s.host.setVisible(false);
    vi.advanceTimersByTime(1300);
    expect(s.host.activeKey).toBe("r/c");
    expect(got(s.made[2].port1)).toEqual(["visible:false"]);
    expect(s.clicks()).toEqual(["r/a", "r/b"]);
    visible = true;
    s.host.setVisible(true);
    expect(got(s.made[2].port1).at(-1)).toBe("visible:true");
  });

  it("judges a throttle from the first report of the shown plugin, not from the waiting one", () => {
    const s = waiting();
    const report = { type: "perf", fps: 30, frameMsP50: 2, frameMsP99: 5, pluginMsP50: 1, renderScale: 1, dropped: 0 };
    s.made[2].port1.emit(report);
    expect(s.events.at(-1)).toMatchObject({ kind: "perf", key: "r/c", throttled: false });
    vi.advanceTimersByTime(2300);
    s.made[2].port1.emit(report);
    expect(s.events.at(-1)).toMatchObject({ kind: "perf", key: "r/c", throttled: true });
    expect(s.made[2].iframe.style.pointerEvents).toBe("auto");
  });

  const fatal = { type: "error", message: "boom", fatal: true };
  const fatals = (/** @type {ReturnType<typeof setup>} */ s) => s.events.filter((e) => e.kind === "fatal").map((e) => [e.key, e.wasActive]);

  it("a fatal error in the waiting plugin drops it and nothing else", () => {
    const s = waiting();
    s.made[2].port1.emit(fatal);
    expect(fatals(s)).toEqual([["r/c", false]]);
    expect(hidden(s)).toEqual([false, false, true]);
    vi.advanceTimersByTime(1300);
    expect(hidden(s)).toEqual([true, false, true]);
    expect([s.host.activeKey, s.host.pendingKey]).toEqual(["r/b", null]);
  });

  it("a fatal error in the plugin fading in shows the waiting one at once", () => {
    const s = waiting();
    s.made[1].port1.emit(fatal);
    // something takes over, so the shell has nothing to fall back to
    expect(fatals(s)).toEqual([["r/b", false]]);
    expect(hidden(s)).toEqual([true, true, false]);
    const c = s.made[2].iframe;
    expect([s.host.activeKey, s.host.pendingKey, c.style.opacity, c.classList.contains("instant")]).toEqual(["r/c", null, "1", true]);
    expect(got(s.made[2].port1).at(-1)).toBe("visible:true");
    expect(s.clicks().at(-1)).toBe("r/c");
    shown(s, vizD, 3); // no fade is left running to wait for
    expect(s.host.activeKey).toBe("r/d");
  });

  it("a fatal error in the active plugin hands over to one still loading", () => {
    const s = setup();
    shown(s, vizA, 0);
    s.host.show(vizB, {});
    const b = s.load(1);
    s.made[0].port1.emit(fatal);
    expect(fatals(s)).toEqual([["r/a", false]]);
    expect([s.host.activeKey, s.host.pendingKey]).toEqual(["r/b", null]);
    b.emit({ type: "ready" });
    expect(s.clicks().at(-1)).toBe("r/b");
    b.emit(fatal);
    expect(fatals(s).at(-1)).toEqual(["r/b", true]);
  });

  it("a fatal error in the plugin fading out leaves the fade to run its course", () => {
    const s = waiting();
    s.made[0].port1.emit(fatal);
    expect(hidden(s)).toEqual([true, false, false]);
    expect(s.host.activeKey).toBe("r/b");
    vi.advanceTimersByTime(1300);
    expect(s.host.activeKey).toBe("r/c");
  });

  it("a hot reload of the waiting plugin loads the new code in its place", () => {
    const s = waiting();
    s.host.reload(vizC, {});
    expect(hidden(s)).toEqual([false, false, true, false]);
    s.load(3).emit({ type: "ready" });
    vi.advanceTimersByTime(1300);
    expect(s.host.activeKey).toBe("r/c");
    expect(hidden(s)).toEqual([true, false, true, false]);
  });

  it("a hot reload of a plugin about to be replaced leaves the waiting one alone", () => {
    const s = waiting();
    s.host.reload(vizB, {});
    expect(s.made).toHaveLength(3);
    expect(s.host.pendingKey).toBe("r/c");
  });

  it("unloading drops the waiting plugin and it is not shown later", () => {
    const s = waiting();
    s.host.dispose();
    expect(hidden(s)).toEqual([true, true, true]);
    vi.advanceTimersByTime(3000);
    expect([s.host.activeKey, s.host.pendingKey]).toEqual([null, null]);
    expect(s.container.children).toHaveLength(0);
  });

  it("a hot reload in mid-fade ends the fade, leaving nothing under the reloaded frame", () => {
    const s = setup();
    shown(s, vizA, 0);
    shown(s, vizB, 1);
    s.host.reload(vizB, {});
    s.load(2).emit({ type: "ready" });
    expect(s.made[0].iframe.style.visibility).toBe("hidden");
    expect(roles(s)[2]).toBe("");
    vi.advanceTimersByTime(1500);
    expect(s.made[0].iframe.isConnected).toBe(false);
  });

  it("a fatal error in the new plugin mid-fade takes the old frame with it", () => {
    const s = setup();
    shown(s, vizA, 0);
    s.host.show(vizB, {});
    const port = s.load(1);
    port.emit({ type: "ready" });
    vi.advanceTimersByTime(700);
    port.emit({ type: "error", message: "boom", fatal: true });
    // held at full strength in opaque mode, it would snap back and sit under whatever comes next
    expect(s.made[0].iframe.style.visibility).toBe("hidden");
    vi.advanceTimersByTime(100);
    expect(s.container.children).toHaveLength(0);
    shown(s, vizC, 2); // the shell's fallback
    expect(s.made[2].iframe.style.opacity).toBe("1");
    expect(s.made[2].iframe.className).toBe("viz-frame");
    vi.advanceTimersByTime(1500);
    expect(s.made[2].iframe.isConnected).toBe(true);
  });

  it("a hot-reloaded frame gets its transition back when it is faded out", () => {
    const s = setup();
    shown(s, vizA, 0);
    s.host.reload(vizA, {});
    s.load(1).emit({ type: "ready" }); // swapped without a transition
    expect(s.made[1].iframe.classList.contains("instant")).toBe(true);
    shown(s, vizB, 2);
    expect(s.made[1].iframe.classList.contains("instant")).toBe(false);
    expect(s.made[2].iframe.classList.contains("instant")).toBe(false);
  });
});

describe("formatError", () => {
  it("formats file:line: message", () => {
    expect(formatError({ message: "m", file: "a.js", line: 2 })).toBe("a.js:2: m");
    expect(formatError({ message: "m", file: "a.js" })).toBe("a.js: m");
    expect(formatError({ message: "m" })).toBe("m");
  });
});
