// @vitest-environment happy-dom
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { createApp } from "./app.js";
import { createPluginHost } from "./pluginHost.js";

/** @param {Partial<import("./validate.js").VizInfo>} o @returns {import("./validate.js").VizInfo} */
const viz = (o) => ({
  key: "builtin/bars", repo: "builtin", id: "bars", name: "Bars", description: "", author: "",
  renderer: "2d", thumbnailUrl: null, params: [], values: {}, disabled: false, dev: false,
  entryUrl: "", pageUrl: "about:blank", ...o,
});

const A = viz({
  key: "builtin/bars", name: "Bars",
  params: [{ id: "hue", type: "number", label: "Hue", min: 0, max: 360, default: 200 }],
  values: { hue: 120 },
});
const B = viz({ key: "builtin/orb", id: "orb", name: "Orb", renderer: "three" });
const C = viz({ key: "builtin/wave", id: "wave", name: "Wave" });

/** @param {Partial<Extract<import("./validate.js").HostMessage, { type: "hello" }>>} [o] */
const hello = (o = {}) => /** @type {import("./validate.js").HostMessage} */ ({
  type: "hello", version: 1, pluginOrigin: "http://127.0.0.1:2", visualizers: [A, B, C],
  repos: [{ repo: "builtin", url: null, path: null, commit: null, previous: null, dev: false, builtin: true }],
  settings: { quality: "auto", reduceFlashing: true, photosensitivityNoticeSeen: true },
  sources: [{ id: "system", name: "All audio" }, { id: "app:7", name: "Music" }],
  activeSource: "system", active: "builtin/bars", dev: true, keepLoaded: false, ...o,
});

function fakeHost() {
  /** @type {any} */
  let deps;
  const host = {
    activeKey: /** @type {string | null} */ (null),
    pendingKey: /** @type {string | null} */ (null),
    show: vi.fn((/** @type {any} */ v) => (host.activeKey = v.key)),
    reload: vi.fn(),
    frame: vi.fn(),
    setParams: vi.fn(),
    setSettings: vi.fn(),
    setVisible: vi.fn(),
    pointer: vi.fn(),
    clickLanded: vi.fn(),
    shellStats: vi.fn(() => ({ count: 94, p50: 0.05, p99: 0.1, max: 0.2 })),
    dispose: vi.fn(),
    /** @param {import("./pluginHost.js").PluginEvent} e */
    emit: (e) => deps.onEvent(e),
    get deps() {
      return deps;
    },
  };
  return {
    host,
    /** @param {any} d */
    create: (d) => {
      deps = d;
      return host;
    },
  };
}

function setup() {
  document.body.innerHTML = '<div id="app"></div>';
  const root = /** @type {HTMLElement} */ (document.getElementById("app"));
  const { host, create } = fakeHost();
  /** @type {any[]} */
  const sent = [];
  const app = createApp({ root, send: (m) => (sent.push(m), true), createPluginHost: create });
  /** @param {string} key @param {Partial<KeyboardEventInit>} [o] */
  const press = (key, o = {}) => document.dispatchEvent(new KeyboardEvent("keydown", { key, bubbles: true, ...o }));
  const last = (/** @type {string} */ type) => sent.filter((m) => m.type === type).at(-1);
  return { app, root, host, sent, press, last };
}

beforeEach(() => vi.useFakeTimers());
afterEach(() => vi.useRealTimers());

describe("app: hello and selection", () => {
  it("hello renders the library and shows the active visualizer with its stored values", () => {
    const { app, root, host, press } = setup();
    app.handle(hello());
    press("l");
    expect(root.querySelectorAll("#library .card")).toHaveLength(3);
    expect(host.show).toHaveBeenCalledWith(A, { hue: 120 });
    expect(root.querySelector(".now-name")?.textContent).toBe("Bars");
    expect(host.deps.settings).toMatchObject({ quality: "auto", maxDpr: 0, fpsCap: 0, reduceFlashing: true });
  });

  it("caps fps at a slow display's refresh rate, following the window across monitors", () => {
    const { app, host } = setup();
    app.handle(hello({ refreshHz: 30 }));
    expect(host.setSettings).toHaveBeenLastCalledWith(expect.objectContaining({ quality: "auto", fpsCap: 30 }));
    app.handle({ type: "display", refreshHz: 59.95, scale: 0 });
    expect(host.setSettings).toHaveBeenLastCalledWith({ fpsCap: 0 });
    app.handle({ type: "display", refreshHz: 30, scale: 0 });
    expect(host.setSettings).toHaveBeenLastCalledWith({ fpsCap: 30 });
    host.setSettings.mockClear();
    app.handle({ type: "display", refreshHz: 30, scale: 0 });
    expect(host.setSettings).not.toHaveBeenCalled();
  });

  it("caps the canvas at the monitor's true scale before the first plugin, and follows a move", () => {
    const { app, host } = setup();
    app.handle(hello({ scale: 1.5 }));
    expect(host.setSettings).toHaveBeenLastCalledWith(expect.objectContaining({ quality: "auto", maxDpr: 1.5 }));
    expect(host.setSettings.mock.invocationCallOrder[0]).toBeLessThan(host.show.mock.invocationCallOrder[0]);
    host.setSettings.mockClear();
    app.handle({ type: "display", refreshHz: 30, scale: 1.5 }); // the same monitor's rate arrives
    expect(host.setSettings.mock.calls).toEqual([[{ fpsCap: 30 }]]);
    app.handle({ type: "display", refreshHz: 280, scale: 1 });
    expect(host.setSettings).toHaveBeenLastCalledWith({ maxDpr: 1, fpsCap: 0 });
    host.setSettings.mockClear();
    app.handle({ type: "display", refreshHz: 280, scale: 1 });
    expect(host.setSettings).not.toHaveBeenCalled();
  });

  it("keeps High at full resolution on a scaled monitor", () => {
    const { app, host } = setup();
    app.handle(hello({ scale: 1.5, settings: { quality: "high", photosensitivityNoticeSeen: true } }));
    expect(host.setSettings).toHaveBeenLastCalledWith(expect.objectContaining({ quality: "high", maxDpr: 0 }));
    host.setSettings.mockClear();
    app.handle({ type: "display", refreshHz: 0, scale: 1.25 });
    expect(host.setSettings).not.toHaveBeenCalled();
  });

  it("with no active visualizer picks the first enabled one and persists it", () => {
    const { app, host, last } = setup();
    app.handle(hello({ active: null, visualizers: [{ ...A, disabled: true }, B] }));
    expect(host.show).toHaveBeenCalledWith(B, {});
    expect(last("select")).toEqual({ type: "select", key: "builtin/orb" });
  });

  it("clicking a library card selects it and sends select", () => {
    const { app, root, host, last, press } = setup();
    app.handle(hello());
    press("l");
    const cards = root.querySelectorAll("#library .card button.card-main");
    /** @type {HTMLButtonElement} */ (cards[1]).click();
    expect(host.show).toHaveBeenLastCalledWith(B, {});
    expect(last("select")).toEqual({ type: "select", key: "builtin/orb" });
  });

  it("params panel forwards changes to the plugin live and saves full values on change", () => {
    const { app, root, host, last } = setup();
    app.handle(hello());
    /** @type {HTMLButtonElement} */ (root.querySelector('button[title="Parameters"]')).click();
    const hue = /** @type {HTMLInputElement} */ (root.querySelector("#param-hue"));
    expect(hue.value).toBe("120");
    hue.value = "300";
    hue.dispatchEvent(new Event("input"));
    expect(host.setParams).toHaveBeenLastCalledWith({ hue: 300 });
    expect(last("params")).toBeUndefined(); // each params message rewrites settings.json
    hue.dispatchEvent(new Event("change"));
    expect(last("params")).toEqual({ type: "params", key: "builtin/bars", values: { hue: 300 } });
    expect(host.setParams).toHaveBeenCalledTimes(1);
    // switching away and back keeps the value
    app.select("builtin/orb");
    app.select("builtin/bars");
    expect(host.show).toHaveBeenLastCalledWith(A, { hue: 300 });
  });

  it("hot reload goes to the plugin host for the active key only, with current values", () => {
    const { app, host } = setup();
    app.handle(hello());
    app.handle({ type: "reload", key: "builtin/orb" });
    expect(host.reload).not.toHaveBeenCalled();
    app.handle({ type: "reload", key: "builtin/bars" });
    expect(host.reload).toHaveBeenCalledWith(A, { hue: 120 });
  });

  it("visualizers update refreshes the library; removal of the active one falls back", () => {
    const { app, root, host, press } = setup();
    app.handle(hello());
    press("l");
    app.handle({ type: "visualizers", visualizers: [B, C], repos: [] });
    expect(root.querySelectorAll("#library .card")).toHaveLength(2);
    expect(host.show).toHaveBeenLastCalledWith(B, {});
  });

  it("frames go to the plugin host", () => {
    const { app, host } = setup();
    const buf = new ArrayBuffer(4);
    app.frame(buf);
    expect(host.frame).toHaveBeenCalledWith(buf);
  });
});

describe("app: keys", () => {
  it("N / Shift+N cycle through enabled visualizers", () => {
    const { app, host, press } = setup();
    app.handle(hello({ visualizers: [A, { ...B, disabled: true }, C] }));
    press("n");
    expect(host.show).toHaveBeenLastCalledWith(C, {});
    press("n");
    expect(host.show).toHaveBeenLastCalledWith(A, { hue: 120 });
    press("N", { shiftKey: true });
    expect(host.show).toHaveBeenLastCalledWith(C, {});
  });

  it("F and T send window actions", () => {
    const { app, press, sent } = setup();
    app.handle(hello());
    press("f");
    press("t");
    expect(sent.filter((m) => m.type === "window")).toEqual([
      { type: "window", action: "fullscreen" },
      { type: "window", action: "floatOnTop" },
    ]);
  });

  it("closed panels aren't rebuilt on a switch; they render when opened", () => {
    const { app, root, press } = setup();
    app.handle(hello());
    expect(root.querySelectorAll("#library .card")).toHaveLength(0);
    expect(root.querySelector("#param-hue")).toBeNull();
    press("l");
    const card = root.querySelector("#library .card");
    expect(root.querySelectorAll("#library .card")).toHaveLength(3);
    press("Escape");
    app.select("builtin/orb");
    expect(card?.isConnected).toBe(true); // not rebuilt while closed
    press("l");
    expect(card?.isConnected).toBe(false);
    expect(root.querySelector('#library .card[aria-current="true"]')?.textContent).toContain("Orb");
  });

  it("L toggles the library, Esc closes panels", () => {
    const { app, root, press } = setup();
    app.handle(hello());
    const lib = /** @type {HTMLElement} */ (root.querySelector("#library"));
    expect(lib.hidden).toBe(true);
    press("l");
    expect(lib.hidden).toBe(false);
    expect(root.classList.contains("panel-open")).toBe(true);
    press("Escape");
    expect(lib.hidden).toBe(true);
    expect(root.classList.contains("panel-open")).toBe(false);
  });

  it("P toggles the HUD and persists it", () => {
    const { app, root, press, last } = setup();
    app.handle(hello());
    const hud = /** @type {HTMLElement} */ (root.querySelector("#hud"));
    expect(hud.hidden).toBe(true);
    press("p");
    expect(hud.hidden).toBe(false);
    expect(last("settings")).toEqual({ type: "settings", hudVisible: true });
  });

  it("H hides overlays until pressed again", () => {
    const { app, root, press } = setup();
    app.handle(hello());
    press("h");
    expect(root.classList.contains("overlays-hidden")).toBe(true);
    document.dispatchEvent(new Event("mousemove"));
    expect(root.classList.contains("overlays-hidden")).toBe(true);
    press("h");
    expect(root.classList.contains("overlays-hidden")).toBe(false);
  });

  it("overlays fade after 3 s without mouse movement", () => {
    const { app, root } = setup();
    app.handle(hello());
    vi.advanceTimersByTime(3100);
    expect(root.classList.contains("idle")).toBe(true);
    document.dispatchEvent(new Event("mousemove"));
    expect(root.classList.contains("idle")).toBe(false);
  });
});

describe("app: plugin events", () => {
  it("a fatal error in the active plugin reports and falls back to the previous visualizer", () => {
    const { app, host, last } = setup();
    app.handle(hello());
    app.select("builtin/orb");
    host.activeKey = null;
    host.emit({ kind: "fatal", key: "builtin/orb", error: { type: "error", message: "boom", fatal: true }, wasActive: true });
    expect(last("pluginError")).toEqual({ type: "pluginError", key: "builtin/orb", message: "boom", fatal: true });
    expect(host.show).toHaveBeenLastCalledWith(A, { hue: 120 });
    expect(last("select")).toEqual({ type: "select", key: "builtin/bars" });
    host.emit({ kind: "ready", key: "builtin/bars" });
    expect(/** @type {HTMLElement} */ (document.querySelector("#error")).hidden).toBe(false);
  });

  it("a successful hot reload of the errored visualizer clears the error", () => {
    const { app, host } = setup();
    app.handle(hello());
    host.emit({ kind: "error", key: "builtin/bars", error: { type: "error", message: "x", fatal: true }, reload: true });
    host.emit({ kind: "ready", key: "builtin/bars" });
    expect(/** @type {HTMLElement} */ (document.querySelector("#error")).hidden).toBe(true);
  });

  it("a fatal error in an incoming plugin re-selects the one still running", () => {
    const { app, host, last } = setup();
    app.handle(hello());
    host.show.mockImplementation(() => {}); // B never becomes active
    app.select("builtin/orb");
    host.emit({ kind: "fatal", key: "builtin/orb", error: { type: "error", message: "x", file: "m.js", line: 2, fatal: true }, wasActive: false });
    expect(last("pluginError")).toEqual({ type: "pluginError", key: "builtin/orb", message: "x", file: "m.js", line: 2, fatal: true });
    expect(last("select")).toEqual({ type: "select", key: "builtin/bars" });
    expect(app.selected).toBe("builtin/bars");
  });

  it("errors show a text-only overlay with file:line: message", () => {
    const { app, root, last } = setup();
    app.handle(hello());
    const host = /** @type {any} */ (app).pluginHost;
    host.emit({ kind: "error", key: "builtin/bars", error: { type: "error", message: "<b>bad</b>", file: "main.js", line: 9, fatal: true }, reload: true });
    const overlay = /** @type {HTMLElement} */ (root.querySelector("#error"));
    expect(overlay.hidden).toBe(false);
    expect(overlay.textContent).toContain("main.js:9: <b>bad</b>");
    expect(overlay.querySelector("b")).toBeNull();
    expect(last("pluginError")).toMatchObject({ fatal: true, key: "builtin/bars" });
    /** @type {HTMLButtonElement} */ (overlay.querySelector("button")).click();
    expect(overlay.hidden).toBe(true);
  });

  it("a new plugin's click request goes to the host", () => {
    const { app, host, sent } = setup();
    app.handle(hello());
    host.emit({ kind: "unthrottle", key: "builtin/bars" });
    expect(sent.filter((m) => m.type === "unthrottle")).toEqual([{ type: "unthrottle", key: "builtin/bars" }]);
  });

  it("focus moving into a plugin iframe tells the plugin host the click landed", () => {
    const { app, root, host } = setup();
    app.handle(hello());
    const iframe = document.createElement("iframe");
    iframe.tabIndex = -1;
    /** @type {HTMLElement} */ (root.querySelector("#stage")).append(iframe);
    window.dispatchEvent(new Event("blur")); // the user left for another window
    vi.advanceTimersByTime(0);
    expect(host.clickLanded).not.toHaveBeenCalled();
    iframe.focus();
    window.dispatchEvent(new Event("blur"));
    vi.advanceTimersByTime(0);
    expect(host.clickLanded).toHaveBeenCalledTimes(1);
  });

  // In a window that is not focused no `blur` follows a click into the plugin, so the shell has to look for itself.
  /** @returns a setup whose plugin iframe holds the focus */
  const focusInPlugin = () => {
    const s = setup();
    s.app.handle(hello());
    const iframe = document.createElement("iframe");
    iframe.tabIndex = -1;
    /** @type {HTMLElement} */ (s.root.querySelector("#stage")).append(iframe);
    iframe.focus();
    expect(document.activeElement).toBe(iframe);
    return { ...s, iframe };
  };
  const reading = { fps: 60, frameMsP50: 3, frameMsP99: 7, pluginMsP50: 1, renderScale: 1, dropped: 0 };

  it("takes the focus back when a new plugin's click window has ended", () => {
    const { host, iframe } = focusInPlugin();
    const own = vi.spyOn(window, "focus");
    host.emit({ kind: "clickEnded", key: "builtin/bars" });
    expect(document.activeElement).not.toBe(iframe);
    expect(own).toHaveBeenCalledTimes(1); // blur() alone leaves WebKit's keys in the frame
    own.mockRestore();
  });

  it("takes the focus back on a perf report, which covers the click that comes later", () => {
    const { host, iframe } = focusInPlugin();
    host.emit({ kind: "perf", key: "builtin/bars", perf: reading, throttled: false, clickable: false });
    expect(document.activeElement).not.toBe(iframe);
    expect(host.clickLanded).toHaveBeenCalledTimes(1);
  });

  it("leaves a throttled plugin's iframe alone: the host is about to click it", () => {
    const { host, iframe } = focusInPlugin();
    host.emit({ kind: "perf", key: "builtin/bars", perf: reading, throttled: true, clickable: true });
    expect(document.activeElement).toBe(iframe);
    expect(host.clickLanded).not.toHaveBeenCalled();
  });

  it("never takes the focus from a shell control", () => {
    const { app, root, host } = setup();
    app.handle(hello());
    const control = /** @type {HTMLElement} */ (root.querySelector("button, select, input"));
    control.focus();
    expect(document.activeElement).toBe(control);
    const own = vi.spyOn(window, "focus");
    host.emit({ kind: "clickEnded", key: "builtin/bars" });
    host.emit({ kind: "perf", key: "builtin/bars", perf: reading, throttled: false, clickable: false });
    expect(document.activeElement).toBe(control);
    expect(own).not.toHaveBeenCalled();
    own.mockRestore();
  });

  it("perf goes to the host with shell time, and onsetSeen is forwarded", () => {
    const { app, host, last } = setup();
    app.handle(hello());
    host.emit({ kind: "perf", key: "builtin/bars", perf: { fps: 20, frameMsP50: 3, frameMsP99: 7, pluginMsP50: 1, renderScale: 1, dropped: 0 }, throttled: true, clickable: false });
    expect(last("perf")).toEqual({ type: "perf", key: "builtin/bars", fps: 20, frameMsP50: 3, frameMsP99: 7, pluginMsP50: 1, shellMs: 0.05, renderScale: 1, dropped: 0, throttled: true, clickable: false });
    host.emit({ kind: "onsetSeen", key: "builtin/bars", frameIndex: 42 });
    expect(last("onsetSeen")).toEqual({ type: "onsetSeen", frameIndex: 42 });
  });

  it("log lines go to the dev console as text", () => {
    const { app, root, host } = setup();
    app.handle(hello());
    host.emit({ kind: "log", key: "builtin/bars", text: "<img src=x>" });
    const log = /** @type {HTMLElement} */ (root.querySelector("#devlog"));
    expect(log.textContent).toContain("<img src=x>");
    expect(log.querySelector("img")).toBeNull();
  });
});

describe("app: chatty plugins", () => {
  it("outside dev mode log lines stay out of the DOM until dev mode turns on", () => {
    const { app, root, host } = setup();
    app.handle(hello({ dev: false }));
    host.emit({ kind: "log", key: "builtin/bars", text: "early" });
    const log = /** @type {HTMLElement} */ (root.querySelector("#devlog"));
    expect(log.childNodes).toHaveLength(0);
    app.handle(hello({ dev: true }));
    expect(log.textContent).toBe("[builtin/bars] early\n");
  });

  it("non-fatal errors are reported at most 5 times a second; fatal ones always", () => {
    const { app, root, host, sent } = setup();
    app.handle(hello());
    const errors = () => sent.filter((m) => m.type === "pluginError");
    for (let i = 0; i < 20; i++) {
      host.emit({ kind: "error", key: "builtin/bars", error: { type: "error", message: `e${i}`, fatal: false }, reload: false });
    }
    expect(errors()).toHaveLength(5);
    expect(root.querySelector("#error")?.textContent).toContain("e4");
    host.emit({ kind: "fatal", key: "builtin/bars", error: { type: "error", message: "dead", fatal: true }, wasActive: false });
    expect(errors().at(-1)).toMatchObject({ message: "dead", fatal: true });
    vi.advanceTimersByTime(1000);
    host.emit({ kind: "error", key: "builtin/bars", error: { type: "error", message: "later", fatal: false }, reload: false });
    expect(errors().at(-1)).toMatchObject({ message: "later" });
    expect(root.querySelector("#devlog")?.textContent).toContain("15 more errors from builtin/bars not shown");
  });

  it("a chatty plugin's errors don't use up another plugin's allowance", () => {
    const { app, host, sent } = setup();
    app.handle(hello());
    for (let i = 0; i < 20; i++) {
      host.emit({ kind: "error", key: "builtin/bars", error: { type: "error", message: `e${i}`, fatal: false }, reload: false });
    }
    host.emit({ kind: "error", key: "builtin/orbit", error: { type: "error", message: "orbit", fatal: false }, reload: false });
    expect(sent.filter((m) => m.type === "pluginError").at(-1)).toMatchObject({ key: "builtin/orbit", message: "orbit" });
  });
});

describe("app: host messages", () => {
  it("status updates the status line", () => {
    const { app, root } = setup();
    app.handle(hello());
    app.handle({ type: "status", level: "warn", text: "Hmm <i>" });
    const s = /** @type {HTMLElement} */ (root.querySelector("#status"));
    expect(s.textContent).toBe("Hmm <i>");
    expect(s.dataset.level).toBe("warn");
  });

  it("silence shows permission help with a button that sends openPermissions", () => {
    const { app, root, last } = setup();
    app.handle(hello());
    const p = /** @type {HTMLElement} */ (root.querySelector("#permission"));
    expect(p.hidden).toBe(true);
    app.handle({ type: "silence", silent: true, seconds: 4 });
    expect(p.hidden).toBe(false);
    /** @type {HTMLButtonElement} */ (p.querySelector("button")).click();
    expect(last("openPermissions")).toEqual({ type: "openPermissions" });
    app.handle({ type: "silence", silent: false, seconds: 0 });
    expect(p.hidden).toBe(true);
  });

  it("source picker lists All audio plus apps and sends setSource", () => {
    const { app, root, last } = setup();
    app.handle(hello());
    const sel = /** @type {HTMLSelectElement} */ (root.querySelector("#source"));
    expect([...sel.options].map((o) => o.textContent)).toEqual(["All audio", "Music"]);
    sel.value = "app:7";
    sel.dispatchEvent(new Event("change"));
    expect(last("setSource")).toEqual({ type: "setSource", id: "app:7" });
    app.handle({ type: "sources", sources: [{ id: "system", name: "All audio" }], active: "system", transport: false });
    expect(sel.options).toHaveLength(1);
  });

  it("install prompt shows URL, commit, visualizers and the sandbox note; confirm/cancel", () => {
    const { app, root, last } = setup();
    app.handle(hello());
    app.handle({ type: "installPrompt", id: "i1", url: "https://github.com/a/b", commit: "abcdef123456", visualizers: [{ id: "v", name: "Vortex" }] });
    const d = /** @type {HTMLElement} */ (root.querySelector("#install"));
    expect(d.hidden).toBe(false);
    expect(d.textContent).toContain("https://github.com/a/b");
    expect(d.textContent).toContain("abcdef1");
    expect(d.textContent).toContain("Vortex");
    expect(d.textContent).toMatch(/sandbox/i);
    /** @type {HTMLButtonElement} */ (d.querySelector("button.primary")).click();
    expect(last("installConfirm")).toEqual({ type: "installConfirm", id: "i1", accept: true });
    expect(d.hidden).toBe(true);
    app.handle({ type: "installPrompt", id: "i2", url: "u", commit: "c", visualizers: [] });
    /** @type {HTMLButtonElement} */ (d.querySelector("button.cancel")).click();
    expect(last("installConfirm")).toEqual({ type: "installConfirm", id: "i2", accept: false });
  });

  it("disabled marks the visualizer and falls back if it was active", () => {
    const { app, root, host, press } = setup();
    app.handle(hello());
    press("l");
    app.handle({ type: "disabled", key: "builtin/bars", reason: "It stopped responding" });
    expect(host.show).toHaveBeenLastCalledWith(B, {});
    expect(root.querySelector("#status")?.textContent).toContain("It stopped responding");
    expect(root.querySelector("#library .card.is-disabled")).not.toBeNull();
  });

  it("library actions send install/addFolder/enable", () => {
    const { app, root, last, press } = setup();
    app.handle(hello());
    press("l");
    /** @type {HTMLButtonElement} */ (root.querySelector("button.add-folder")).click();
    expect(last("addFolder")).toEqual({ type: "addFolder" });
  });
});

describe("app: settings", () => {
  it("first launch shows the photosensitivity notice; dismissing persists it", () => {
    const { app, root, last } = setup();
    app.handle(hello({ settings: {} }));
    const n = /** @type {HTMLElement} */ (root.querySelector("#notice"));
    expect(n.hidden).toBe(false);
    /** @type {HTMLButtonElement} */ (n.querySelector("button.primary")).click();
    expect(n.hidden).toBe(true);
    expect(last("settings")).toEqual({ type: "settings", photosensitivityNoticeSeen: true });
  });

  it("reduce flashing is on by default and toggling goes to host and plugins", () => {
    const { app, root, host, last } = setup();
    app.handle(hello({ settings: { photosensitivityNoticeSeen: true } }));
    const cb = /** @type {HTMLInputElement} */ (root.querySelector("#reduce-flashing"));
    expect(cb.checked).toBe(true);
    cb.checked = false;
    cb.dispatchEvent(new Event("change"));
    expect(last("settings")).toEqual({ type: "settings", reduceFlashing: false });
    expect(host.setSettings).toHaveBeenLastCalledWith({ reduceFlashing: false });
  });

  it("quality picker maps to DPR/fps caps", () => {
    const { app, root, host, last } = setup();
    app.handle(hello());
    const q = /** @type {HTMLSelectElement} */ (root.querySelector("#quality"));
    q.value = "battery";
    q.dispatchEvent(new Event("change"));
    expect(last("settings")).toEqual({ type: "settings", quality: "battery" });
    expect(host.setSettings).toHaveBeenLastCalledWith({ quality: "battery", maxDpr: 1, fpsCap: 30, renderScaleMax: 1 });
  });

  it("auto-cycle moves to the next visualizer every N seconds", () => {
    const { app, root, host, last } = setup();
    app.handle(hello());
    const sel = /** @type {HTMLSelectElement} */ (root.querySelector("#auto-cycle"));
    expect(sel.value).toBe("0");
    sel.value = "30";
    sel.dispatchEvent(new Event("change"));
    expect(last("settings")).toEqual({ type: "settings", autoCycleSeconds: 30 });
    vi.advanceTimersByTime(30_000);
    expect(host.show).toHaveBeenLastCalledWith(B, {});
    vi.advanceTimersByTime(30_000);
    expect(host.show).toHaveBeenLastCalledWith(C, {});
  });

  it("auto-cycle pauses while the window is hidden", () => {
    const { app, host } = setup();
    app.handle(hello({ settings: { photosensitivityNoticeSeen: true, autoCycleSeconds: 30 } }));
    const hidden = (/** @type {boolean} */ h) => {
      Object.defineProperty(document, "visibilityState", { configurable: true, get: () => (h ? "hidden" : "visible") });
      document.dispatchEvent(new Event("visibilitychange"));
    };
    try {
      vi.advanceTimersByTime(20_000);
      hidden(true);
      host.show.mockClear();
      vi.advanceTimersByTime(120_000);
      expect(host.show).not.toHaveBeenCalled();
      hidden(false); // a fresh interval
      vi.advanceTimersByTime(29_000);
      expect(host.show).not.toHaveBeenCalled();
      vi.advanceTimersByTime(1_000);
      expect(host.show).toHaveBeenLastCalledWith(B, {});
    } finally {
      hidden(false);
    }
  });

  it("visibility changes are forwarded to plugins", () => {
    const { app, host } = setup();
    app.handle(hello());
    document.dispatchEvent(new Event("visibilitychange"));
    expect(host.setVisible).toHaveBeenCalled();
  });
});


describe("app: pointer input", () => {
  it("drags on the stage go to the plugin host as down/move/up with deltas", () => {
    const { app, root, host } = setup();
    app.handle(hello());
    const stage = /** @type {HTMLElement} */ (root.querySelector("#stage"));
    const fire = (/** @type {string} */ type, /** @type {number} */ x, /** @type {number} */ y) =>
      stage.dispatchEvent(new PointerEvent(type, { clientX: x, clientY: y, bubbles: true, pointerId: 1 }));
    fire("pointerdown", 100, 100);
    fire("pointermove", 110, 95);
    fire("pointerup", 110, 95);
    fire("pointermove", 200, 200); // not dragging: ignored
    expect(host.pointer.mock.calls).toEqual([
      ["down", 100, 100, 0, 0],
      ["move", 110, 95, 10, -5],
      ["up", 110, 95, 0, 0],
    ]);
  });
});

describe("app: transparent background and borderless window", () => {
  it("applies the transparent setting from hello and lets the user turn it off", () => {
    const { app, root, sent } = setup();
    app.handle(hello({ settings: { transparent: true } }));
    expect(root.classList.contains("transparent")).toBe(true);
    const box = /** @type {HTMLInputElement} */ (root.querySelector("#transparent"));
    expect(box.checked).toBe(true);
    box.checked = false;
    box.dispatchEvent(new Event("change"));
    expect(root.classList.contains("transparent")).toBe(false);
    expect(sent).toContainEqual({ type: "settings", transparent: false });
  });

  it("stays opaque when the setting is off", () => {
    const { app, root } = setup();
    app.handle(hello({ settings: { transparent: false } }));
    expect(root.classList.contains("transparent")).toBe(false);
  });

  /** @param {HTMLElement} root @param {string} name */
  const cssVar = (root, name) => root.style.getPropertyValue(name);
  /** @param {HTMLElement} root @param {string} id */
  const slider = (root, id) => /** @type {HTMLInputElement} */ (root.querySelector(`#${id}`));

  it("has a background slider (0 to 1) and a visual slider (0.1 to 1) that follow the saved values", () => {
    const { app, root } = setup();
    app.handle(hello({ settings: { transparent: true, backgroundOpacity: 0.6, visualOpacity: 0.4 } }));
    const bg = slider(root, "background-opacity"), vis = slider(root, "visual-opacity");
    expect([bg.type, bg.min, bg.max, bg.value, bg.disabled]).toEqual(["range", "0", "1", "0.6", false]);
    expect([vis.type, vis.min, vis.max, vis.value, vis.disabled]).toEqual(["range", "0.1", "1", "0.4", false]);
    expect(cssVar(root, "--bg-alpha")).toBe("0.6");
    expect(cssVar(root, "--visual-opacity")).toBe("0.4");
  });

  it("defaults to a see-through backdrop and a full-strength visual", () => {
    const { app, root } = setup();
    app.handle(hello({ settings: { transparent: true } }));
    expect(cssVar(root, "--bg-alpha")).toBe("0");
    expect(cssVar(root, "--visual-opacity")).toBe("1");
  });

  it("the transparent checkbox gates both sliders, whatever the saved values", () => {
    const { app, root } = setup();
    app.handle(hello({ settings: { transparent: false, backgroundOpacity: 0.6, visualOpacity: 0.3 } }));
    expect(slider(root, "background-opacity").disabled).toBe(true);
    expect(slider(root, "visual-opacity").disabled).toBe(true);
    expect(cssVar(root, "--visual-opacity")).toBe("1");
    expect(root.classList.contains("transparent")).toBe(false);
    const box = /** @type {HTMLInputElement} */ (root.querySelector("#transparent"));
    box.checked = true;
    box.dispatchEvent(new Event("change"));
    expect(slider(root, "background-opacity").disabled).toBe(false);
    expect(slider(root, "visual-opacity").disabled).toBe(false);
    expect(cssVar(root, "--bg-alpha")).toBe("0.6");
    expect(cssVar(root, "--visual-opacity")).toBe("0.3");
    box.checked = false;
    box.dispatchEvent(new Event("change"));
    expect(slider(root, "visual-opacity").disabled).toBe(true);
    expect(cssVar(root, "--visual-opacity")).toBe("1");
  });

  it("the sliders are independent: each changes only its own variable, live, and saves on release", () => {
    const { app, root, sent } = setup();
    app.handle(hello({ settings: { transparent: true } }));
    const bg = slider(root, "background-opacity"), vis = slider(root, "visual-opacity");
    bg.value = "0.7";
    bg.dispatchEvent(new Event("input"));
    expect(cssVar(root, "--bg-alpha")).toBe("0.7");
    expect(cssVar(root, "--visual-opacity")).toBe("1");
    vis.value = "0.25";
    vis.dispatchEvent(new Event("input"));
    expect(cssVar(root, "--visual-opacity")).toBe("0.25");
    expect(cssVar(root, "--bg-alpha")).toBe("0.7");
    expect(sent.filter((m) => "backgroundOpacity" in m || "visualOpacity" in m)).toEqual([]);
    bg.dispatchEvent(new Event("change"));
    expect(sent).toContainEqual({ type: "settings", backgroundOpacity: 0.7 });
    vis.dispatchEvent(new Event("change"));
    expect(sent).toContainEqual({ type: "settings", visualOpacity: 0.25 });
  });

  it("never lets the visual go below its floor", () => {
    const { app, root } = setup();
    app.handle(hello({ settings: { transparent: true } }));
    const vis = slider(root, "visual-opacity");
    vis.value = "0.02";
    vis.dispatchEvent(new Event("input"));
    expect(Number(cssVar(root, "--visual-opacity"))).toBeGreaterThanOrEqual(0.1);
  });

  it("the top bar drags the frameless window", () => {
    const { app, root } = setup();
    app.handle(hello());
    expect(root.querySelector(".topbar")?.classList.contains("pywebview-drag-region")).toBe(true);
  });
});

describe("app: visibility", () => {
  it("tells the host when the window is hidden so the hang watchdog pauses", () => {
    const { app, sent, host } = setup();
    app.handle(hello());
    Object.defineProperty(document, "visibilityState", { configurable: true, get: () => "hidden" });
    document.dispatchEvent(new Event("visibilitychange"));
    Object.defineProperty(document, "visibilityState", { configurable: true, get: () => "visible" });
    document.dispatchEvent(new Event("visibilitychange"));
    expect(sent.filter((m) => m.type === "visibility")).toEqual([
      { type: "visibility", visible: true }, // on hello
      { type: "visibility", visible: false },
      { type: "visibility", visible: true },
    ]);
    expect(host.setVisible.mock.calls).toEqual([[false], [true]]);
  });

  it("a window the host reports off screen pauses plugins like a hidden page", () => {
    const { app, sent, host } = setup();
    app.handle(hello());
    expect(host.deps.visible()).toBe(true);
    app.handle({ type: "windowVisibility", visible: true }); // after every hello: no change
    expect(host.setVisible).not.toHaveBeenCalled();
    app.handle({ type: "windowVisibility", visible: false });
    expect(host.deps.visible()).toBe(false); // new iframes start hidden, ready timers wait
    app.handle({ type: "windowVisibility", visible: true });
    expect(host.deps.visible()).toBe(true);
    expect(host.setVisible.mock.calls).toEqual([[false], [true]]);
    expect(sent.filter((m) => m.type === "visibility")).toEqual([
      { type: "visibility", visible: true }, // on hello
      { type: "visibility", visible: false },
      { type: "visibility", visible: true },
    ]);
  });

  it("visible means both the page and the host say so", () => {
    const { app, host } = setup();
    app.handle(hello());
    const page = (/** @type {boolean} */ v) => {
      Object.defineProperty(document, "visibilityState", { configurable: true, get: () => (v ? "visible" : "hidden") });
      document.dispatchEvent(new Event("visibilitychange"));
    };
    try {
      app.handle({ type: "windowVisibility", visible: false });
      page(false);
      page(true); // the page is back but the window is still off screen
      expect(host.deps.visible()).toBe(false);
      expect(host.setVisible).toHaveBeenLastCalledWith(false);
      app.handle({ type: "windowVisibility", visible: true });
      expect(host.setVisible).toHaveBeenLastCalledWith(true);
    } finally {
      page(true);
    }
  });

  it("auto-cycle pauses while the host reports the window off screen", () => {
    const { app, host } = setup();
    app.handle(hello({ settings: { photosensitivityNoticeSeen: true, autoCycleSeconds: 30 } }));
    vi.advanceTimersByTime(20_000);
    app.handle({ type: "windowVisibility", visible: false });
    host.show.mockClear();
    vi.advanceTimersByTime(120_000);
    expect(host.show).not.toHaveBeenCalled();
    app.handle({ type: "windowVisibility", visible: true }); // a fresh interval
    vi.advanceTimersByTime(29_000);
    expect(host.show).not.toHaveBeenCalled();
    vi.advanceTimersByTime(1_000);
    expect(host.show).toHaveBeenLastCalledWith(B, {});
  });

  it("every connection tells the host the shell's visibility, so a reconnect while hidden is no hang", () => {
    const { app, sent } = setup();
    app.handle(hello());
    expect(sent.filter((m) => m.type === "visibility")).toEqual([{ type: "visibility", visible: true }]);
    app.handle({ type: "windowVisibility", visible: false });
    sent.length = 0;
    app.handle(hello()); // the control socket reconnected; the page did not reload
    app.handle({ type: "windowVisibility", visible: false }); // unchanged: nothing more to send
    // The host keeps its watchdog state across connections; without this it would arm on connect.
    expect(sent.filter((m) => m.type === "visibility")).toEqual([{ type: "visibility", visible: false }]);
  });

  it("a hello re-arms auto-cycle only while the window is on screen", () => {
    const { app, host } = setup();
    app.handle(hello({ settings: { photosensitivityNoticeSeen: true, autoCycleSeconds: 30 } }));
    app.handle({ type: "windowVisibility", visible: false });
    app.handle(hello({ settings: { photosensitivityNoticeSeen: true, autoCycleSeconds: 30 } })); // reconnect
    host.show.mockClear();
    vi.advanceTimersByTime(120_000);
    expect(host.show).not.toHaveBeenCalled();
  });
});

describe("app: unload while hidden", () => {
  const MIN = 60_000;
  /** @param {Record<string, unknown>} [settings] */
  const greet = (settings = {}) => hello({ dev: false, settings: { photosensitivityNoticeSeen: true, ...settings } });
  /** @param {ReturnType<typeof setup>["app"]} app @param {boolean} visible */
  const win = (app, visible) => app.handle({ type: "windowVisibility", visible });
  /** The page's own visibility. @param {boolean} visible */
  const setPage = (visible) =>
    Object.defineProperty(document, "visibilityState", { configurable: true, get: () => (visible ? "visible" : "hidden") });
  /** @param {boolean} visible */
  const page = (visible) => {
    setPage(visible);
    document.dispatchEvent(new Event("visibilitychange"));
  };
  afterEach(() => setPage(true));

  it("drops the plugins after 5 minutes hidden by default, and loads the selection again on show", () => {
    const { app, host, sent } = setup();
    app.handle(greet());
    win(app, false);
    vi.advanceTimersByTime(5 * MIN - 1);
    expect(host.dispose).not.toHaveBeenCalled();
    sent.length = 0;
    vi.advanceTimersByTime(1);
    expect(host.dispose).toHaveBeenCalledTimes(1);
    expect(app.selected).toBe("builtin/bars");
    expect(sent).toEqual([]); // nothing persisted or reported: not a switch, not a failure
    host.show.mockClear();
    win(app, true);
    expect(host.show.mock.calls).toEqual([[A, { hue: 120 }]]);
    // The plugin host is told it's visible first, so the new frame starts as visible.
    expect(host.setVisible.mock.invocationCallOrder.at(-1)).toBeLessThan(host.show.mock.invocationCallOrder[0]);
  });

  it("a hidden page counts like an off-screen window", () => {
    const { app, host } = setup();
    app.handle(greet({ unloadHiddenSeconds: 60 }));
    page(false);
    vi.advanceTimersByTime(MIN);
    expect(host.dispose).toHaveBeenCalledTimes(1);
    host.show.mockClear();
    page(true);
    expect(host.show).toHaveBeenCalledTimes(1);
  });

  it("the time starts over on every show", () => {
    const { app, host } = setup();
    app.handle(greet({ unloadHiddenSeconds: 60 }));
    host.show.mockClear();
    for (let i = 0; i < 3; i++) {
      win(app, false);
      vi.advanceTimersByTime(MIN - 1000);
      win(app, true);
    }
    vi.advanceTimersByTime(10 * MIN);
    expect(host.dispose).not.toHaveBeenCalled();
    expect(host.show).not.toHaveBeenCalled(); // nothing was unloaded, so nothing loads again
  });

  it("the page hiding after the window went off screen doesn't restart the time", () => {
    const { app, host } = setup();
    app.handle(greet({ unloadHiddenSeconds: 60 }));
    win(app, false);
    vi.advanceTimersByTime(40_000);
    page(false);
    vi.advanceTimersByTime(20_000);
    expect(host.dispose).toHaveBeenCalledTimes(1);
  });

  it("leaves it to a host that ends the web process itself: nothing is timed or dropped here", () => {
    const { app, host } = setup();
    app.handle(hello({ hostUnloads: true, settings: { photosensitivityNoticeSeen: true, unloadHiddenSeconds: 60 } }));
    host.show.mockClear();
    win(app, false);
    page(false);
    vi.advanceTimersByTime(24 * 60 * MIN);
    page(true);
    win(app, true);
    expect(host.dispose).not.toHaveBeenCalled();
    expect(host.show).not.toHaveBeenCalled();
  });

  it("keeps the plugins where the host says so (--dev and benchmark runs)", () => {
    const { app, host } = setup();
    app.handle(hello({ keepLoaded: true, settings: { photosensitivityNoticeSeen: true, unloadHiddenSeconds: 60 } }));
    win(app, false);
    vi.advanceTimersByTime(24 * 60 * MIN);
    expect(host.dispose).not.toHaveBeenCalled();
  });

  /** @type {import("./validate.js").HostMessage} */
  const prompt = { type: "installPrompt", id: "i1", url: "u", commit: "abc", visualizers: [] };
  /** @type {[string, (root: HTMLElement) => void][]} */
  const answers = [
    ["Install", (root) => /** @type {HTMLButtonElement} */ (root.querySelector("#install .primary")).click()],
    ["Cancel", (root) => /** @type {HTMLButtonElement} */ (root.querySelector("#install .cancel")).click()],
    ["Escape", () => document.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true }))],
  ];

  it.each(answers)("an open install prompt keeps the plugins until %s answers it", (_name, answer) => {
    const { app, root, host } = setup();
    app.handle(greet({ unloadHiddenSeconds: 60 }));
    win(app, false);
    vi.advanceTimersByTime(30_000);
    app.handle(prompt); // the fetch finished while hidden, with the time running
    vi.advanceTimersByTime(10 * MIN);
    expect(host.dispose).not.toHaveBeenCalled();
    answer(root);
    vi.advanceTimersByTime(0); // already hidden longer than the setting
    expect(host.dispose).toHaveBeenCalledTimes(1);
  });

  it("a prompt answered before the time is up leaves the rest of the time to run", () => {
    const { app, root, host } = setup();
    app.handle(greet({ unloadHiddenSeconds: 60 }));
    app.handle(prompt);
    win(app, false);
    vi.advanceTimersByTime(30_000);
    answers[1][1](root);
    vi.advanceTimersByTime(29_999);
    expect(host.dispose).not.toHaveBeenCalled();
    vi.advanceTimersByTime(1);
    expect(host.dispose).toHaveBeenCalledTimes(1);
  });

  it("Off never unloads", () => {
    const { app, host } = setup();
    app.handle(greet({ unloadHiddenSeconds: 0 }));
    win(app, false);
    vi.advanceTimersByTime(24 * 60 * MIN);
    expect(host.dispose).not.toHaveBeenCalled();
    expect(vi.getTimerCount()).toBeLessThanOrEqual(1); // at most the overlay's idle timer
  });

  it("applies a changed setting at once, counting from when the window was hidden", () => {
    const { app, host } = setup();
    app.handle(greet({ unloadHiddenSeconds: 0 }));
    win(app, false);
    vi.advanceTimersByTime(10 * MIN);
    app.handle(greet({ unloadHiddenSeconds: 15 * 60 }));
    vi.advanceTimersByTime(5 * MIN - 1);
    expect(host.dispose).not.toHaveBeenCalled();
    app.handle(greet({ unloadHiddenSeconds: 60 })); // already past it
    vi.advanceTimersByTime(0);
    expect(host.dispose).toHaveBeenCalledTimes(1);
  });

  it("the panel's own control applies at once too", () => {
    const { app, root, host } = setup();
    app.handle(greet({ unloadHiddenSeconds: 0 }));
    win(app, false);
    const s = /** @type {HTMLSelectElement} */ (root.querySelector("#unload-hidden"));
    s.value = "60";
    s.dispatchEvent(new Event("change"));
    vi.advanceTimersByTime(MIN);
    expect(host.dispose).toHaveBeenCalledTimes(1);
  });

  it("turning it off while hidden cancels the pending unload", () => {
    const { app, host } = setup();
    app.handle(greet({ unloadHiddenSeconds: 60 }));
    win(app, false);
    app.handle(greet({ unloadHiddenSeconds: 0 }));
    vi.advanceTimersByTime(10 * MIN);
    expect(host.dispose).not.toHaveBeenCalled();
  });

  it("never unloads a visible window, even before the show has been announced", () => {
    const { app, host } = setup();
    app.handle(greet({ unloadHiddenSeconds: 60 }));
    page(false);
    setPage(true); // visible again; visibilitychange is still queued behind the timer
    vi.advanceTimersByTime(MIN);
    expect(host.dispose).not.toHaveBeenCalled();
  });

  it("loads what was selected while unloaded, and nothing before the show", () => {
    const { app, host, last } = setup();
    app.handle(greet({ unloadHiddenSeconds: 60 }));
    win(app, false);
    vi.advanceTimersByTime(MIN);
    host.show.mockClear();
    app.select("builtin/orb");
    expect(host.show).not.toHaveBeenCalled();
    expect(last("select")).toEqual({ type: "select", key: "builtin/orb" });
    win(app, true);
    expect(host.show.mock.calls).toEqual([[B, {}]]);
  });

  it("a removed or disabled selection gives way to another, loaded on show", () => {
    for (const msg of /** @type {import("./validate.js").HostMessage[]} */ ([
      { type: "visualizers", visualizers: [C], repos: [] },
      { type: "disabled", key: "builtin/bars", reason: "test" },
    ])) {
      const { app, host } = setup();
      app.handle(greet({ unloadHiddenSeconds: 60 }));
      win(app, false);
      vi.advanceTimersByTime(MIN);
      host.show.mockClear();
      app.handle(msg);
      expect(host.show).not.toHaveBeenCalled();
      win(app, true);
      expect(host.show).toHaveBeenCalledTimes(1);
      expect(host.show.mock.calls[0][0].key).toBe(app.selected);
      expect(app.selected).not.toBe("builtin/bars");
    }
  });

  it("loads the newest version of the selection after a dev reload while unloaded", () => {
    const { app, host } = setup();
    app.handle(greet({ unloadHiddenSeconds: 60 }));
    win(app, false);
    vi.advanceTimersByTime(MIN);
    host.show.mockClear();
    const edited = { ...A, name: "Bars 2", pageUrl: "about:blank#2" };
    app.handle({ type: "visualizers", visualizers: [edited, B, C], repos: [] });
    app.handle({ type: "reload", key: A.key });
    expect(host.show).not.toHaveBeenCalled();
    win(app, true);
    expect(host.show.mock.calls).toEqual([[edited, { hue: 120 }]]);
  });

  it("a reconnect while unloaded loads nothing until the show", () => {
    const { app, host } = setup();
    app.handle(greet({ unloadHiddenSeconds: 60 }));
    win(app, false);
    vi.advanceTimersByTime(MIN);
    host.show.mockClear();
    app.handle(greet({ unloadHiddenSeconds: 60 }));
    win(app, false);
    vi.advanceTimersByTime(10 * MIN);
    expect(host.show).not.toHaveBeenCalled();
    expect(host.dispose).toHaveBeenCalledTimes(1);
  });

  it("a page hidden from the start unloads too, and a second hide unloads again", () => {
    const { app, host } = setup();
    setPage(false);
    app.handle(greet({ unloadHiddenSeconds: 60 }));
    vi.advanceTimersByTime(MIN);
    expect(host.dispose).toHaveBeenCalledTimes(1);
    page(true);
    page(false);
    vi.advanceTimersByTime(MIN);
    expect(host.dispose).toHaveBeenCalledTimes(2);
  });

  it("doesn't step the auto-cycle for an unload", () => {
    const { app, host } = setup();
    app.handle(greet({ unloadHiddenSeconds: 60, autoCycleSeconds: 30 }));
    win(app, false);
    host.show.mockClear();
    vi.advanceTimersByTime(10 * MIN);
    expect(host.show).not.toHaveBeenCalled();
    expect(app.selected).toBe("builtin/bars");
    win(app, true);
    expect(host.show.mock.calls).toEqual([[A, { hue: 120 }]]);
    vi.advanceTimersByTime(30_000);
    expect(host.show).toHaveBeenLastCalledWith(B, {});
  });
});

describe("app: the unload-while-hidden setting", () => {
  /** @param {HTMLElement} root */
  const select = (root) => /** @type {HTMLSelectElement} */ (root.querySelector("#unload-hidden"));
  const choices = (/** @type {HTMLSelectElement} */ s) => [...s.options].map((o) => [o.value, o.textContent]);

  it("offers Off to 1 hour, on 5 minutes unless the host says otherwise, and says what it does", () => {
    const { app, root } = setup();
    app.handle(hello());
    const s = select(root);
    expect(root.querySelector('label[for="unload-hidden"]')?.textContent).toBe("Free memory when hidden");
    expect(choices(s)).toEqual([
      ["0", "Off"], ["60", "After 1 min"], ["300", "After 5 min"], ["900", "After 15 min"],
      ["1800", "After 30 min"], ["3600", "After 1 hour"],
    ]);
    expect(s.value).toBe("300");
    expect(s.closest(".field")?.nextElementSibling?.textContent).toBe(
      "Unloads the visualizer once the window has been out of sight this long. It starts over when you return; music keeps playing.",
    );
  });

  it("saves a choice", () => {
    const { app, root, last } = setup();
    app.handle(hello());
    const s = select(root);
    s.value = "0";
    s.dispatchEvent(new Event("change"));
    expect(last("settings")).toEqual({ type: "settings", unloadHiddenSeconds: 0 });
  });

  it("keeps and names a value that isn't among the choices", () => {
    for (const [value, label] of [[90, "After 90 s"], [120, "After 2 min"], [7200, "After 2 hours"]]) {
      const { app, root } = setup();
      app.handle(hello({ settings: { unloadHiddenSeconds: Number(value) } }));
      expect(select(root).value).toBe(String(value));
      expect(select(root).selectedOptions[0].textContent).toBe(label);
    }
  });
});

describe("app: unload while hidden, with the real plugin host", () => {
  /** The app over the real plugin host; only the iframes' insides are faked. */
  function real() {
    document.body.innerHTML = '<div id="app"></div>';
    const root = /** @type {HTMLElement} */ (document.getElementById("app"));
    /** @type {{ port: any, iframe: HTMLIFrameElement }[]} */ const frames = [];
    /** @type {any[]} */ const sent = [];
    /** @type {any[]} */ const inits = [];
    const app = createApp({
      root,
      send: (m) => (sent.push(m), true),
      createPluginHost: (deps) =>
        createPluginHost({
          ...deps,
          createFrame: () => {
            const iframe = document.createElement("iframe");
            Object.defineProperty(iframe, "contentWindow", { get: () => ({ postMessage: (/** @type {any} */ m) => inits.push(m) }) });
            frames.push({ iframe, port: null });
            return iframe;
          },
          createChannel: () => {
            const port = { posted: /** @type {any[]} */ ([]), onmessage: null, postMessage(/** @type {any} */ m) { this.posted.push(m); }, close() {} };
            /** @type {any} */ (frames.at(-1)).port = port;
            return /** @type {any} */ ({ port1: port, port2: {} });
          },
        }),
    });
    const start = (/** @type {number} */ i) => {
      frames[i].iframe.dispatchEvent(new Event("load"));
      frames[i].port.onmessage?.({ data: { type: "ready" } });
    };
    const live = () => [...root.querySelectorAll("iframe.viz-frame")];
    return { app, root, frames, sent, inits, start, live };
  }

  it("drops the active, the fading and the waiting frame, with no error, and shows one directly on return", () => {
    const { app, root, frames, sent, start, live } = real();
    app.handle(hello({ settings: { photosensitivityNoticeSeen: true, unloadHiddenSeconds: 1 } }));
    start(0);
    app.select(B.key);
    start(1); // crossfading: 0 fades out
    app.select(C.key);
    start(2); // waits for the fade
    expect(live()).toHaveLength(3);
    app.handle({ type: "windowVisibility", visible: false });
    sent.length = 0;
    vi.advanceTimersByTime(1100);
    expect(live()).toHaveLength(0);
    for (const f of frames) expect(f.port.posted.at(-1)).toEqual({ type: "dispose" });
    vi.advanceTimersByTime(60_000); // no fade, ready or click timer comes back to life
    expect(sent).toEqual([]);
    expect(frames).toHaveLength(3);
    expect(/** @type {HTMLElement} */ (root.querySelector("#error")).hidden).toBe(true);

    app.handle({ type: "windowVisibility", visible: true });
    expect(live()).toHaveLength(1);
    expect(frames[3].iframe.style.opacity).toBe("1"); // no fade from an empty stage
    start(3);
    expect(app.pluginHost.activeKey).toBe(C.key);
  });

  it("survives quick hides and shows, during unloading and before the new frame is ready", () => {
    const { app, frames, sent, start, live } = real();
    app.handle(hello({ settings: { photosensitivityNoticeSeen: true, unloadHiddenSeconds: 1 } }));
    const win = (/** @type {boolean} */ visible) => app.handle({ type: "windowVisibility", visible });
    win(false);
    vi.advanceTimersByTime(1000); // unloaded; the old frame is still being removed
    win(true);
    win(false);
    win(true);
    expect(frames).toHaveLength(2); // one reload, not one per show
    vi.advanceTimersByTime(100);
    expect(live()).toEqual([frames[1].iframe]);
    win(false); // hidden again before it was ever ready
    vi.advanceTimersByTime(1100);
    expect(live()).toHaveLength(0);
    win(true);
    start(2);
    vi.advanceTimersByTime(20_000);
    expect(live()).toEqual([frames[2].iframe]);
    expect(sent.filter((m) => m.type === "pluginError")).toEqual([]);
  });

  it("the new frame gets the settings and params a first load would", () => {
    const { app, root, inits, start } = real();
    app.handle(hello({ scale: 1.5, refreshHz: 30, settings: { photosensitivityNoticeSeen: true, unloadHiddenSeconds: 1, reduceFlashing: false } }));
    start(0);
    app.handle({ type: "windowVisibility", visible: false });
    vi.advanceTimersByTime(1100);
    app.handle({ type: "windowVisibility", visible: true });
    start(1);
    expect(inits[1]).toEqual(inits[0]);
    expect(inits[1]).toMatchObject({ params: { hue: 120 }, maxDpr: 1.5, fpsCap: 30, reduceFlashing: false, visible: true });
    expect(root.querySelector(".now-name")?.textContent).toBe("Bars");
  });
});
