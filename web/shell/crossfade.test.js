// @vitest-environment happy-dom
// What shell.css makes of the roles pluginHost.js puts on the frames of a crossfade. The fade
// itself is the engine's; these are the computed styles it starts from, and for repeated switches
// a model of CSS transitions runs them against the real host to bound what stays covered.
import { afterEach, beforeAll, describe, expect, it, vi } from "vitest";
import { createPluginHost } from "./pluginHost.js";

// Node built-ins are loaded untyped so node's globals don't leak into the DOM-typed program.
/** @type {(specifier: string) => Promise<any>} */
const load = (specifier) => import(specifier);
const { readFileSync } = await load("node:fs");

beforeAll(() => {
  const style = document.createElement("style");
  style.textContent = readFileSync("shell/shell.css", "utf8");
  document.head.append(style);
});

/** Computed styles of both frames, with the inline opacities the host sets. @param {string} shell */
function frames(shell) {
  document.body.innerHTML = `<main class="${shell}">
    <iframe class="viz-frame leaving" style="opacity: 0"></iframe>
    <iframe class="viz-frame entering" style="opacity: 1"></iframe>
  </main>`;
  const [leaving, entering] = [...document.querySelectorAll("iframe")].map((f) => getComputedStyle(f));
  return { leaving, entering };
}

/** Progress at time `x` (0..1) of a CSS timing function: `ease` or `cubic-bezier(a, b, c, d)`.
 * @param {string} timing */
function easing(timing) {
  const points = timing === "ease" ? [0.25, 0.1, 0.25, 1] : timing.slice("cubic-bezier(".length, -1).split(",").map(Number);
  expect(points.length === 4 && points.every(Number.isFinite), `unknown timing function: "${timing}"`).toBe(true);
  const [x1, y1, x2, y2] = points;
  const at = (/** @type {number} */ s, /** @type {number} */ a, /** @type {number} */ b) =>
    3 * (1 - s) ** 2 * s * a + 3 * (1 - s) * s ** 2 * b + s ** 3;
  return (/** @type {number} */ x) => {
    let lo = 0;
    let hi = 1;
    for (let i = 0; i < 30; i++) {
      const mid = (lo + hi) / 2;
      if (at(mid, x1, x2) < x) lo = mid;
      else hi = mid;
    }
    return at(lo, y1, y2);
  };
}

describe("shell.css: the crossfade", () => {
  it("opaque: holds the old frame whole and backs the new one so that it hides it", () => {
    const { leaving, entering } = frames("shell");
    expect(leaving.opacity).toBe("1");
    expect(entering.backgroundColor).toBe("#000");
  });

  it("transparent: fades the old frame out, two solid pictures covering 0.9 throughout", () => {
    const { leaving, entering } = frames("shell transparent");
    expect(leaving.opacity).toBe("0");
    const out = easing(leaving.transitionTimingFunction);
    // happy-dom leaves the longhand empty when only the `transition` shorthand sets it
    const into = easing(entering.transitionTimingFunction || entering.transition.split(" ")[2]);
    let lowest = 1;
    for (let i = 0; i <= 100; i++) lowest = Math.min(lowest, 1 - (1 - into(i / 100)) * out(i / 100));
    expect(lowest).toBeGreaterThanOrEqual(0.9);
    expect(entering.backgroundColor).toBe("transparent");
  });
});

/** Seconds or milliseconds as CSS writes them, in ms. @param {string} value */
const ms = (value) => parseFloat(value) * (value.endsWith("ms") ? 1 : 1000);

/** What shell.css says about a frame's transition. Longhands win over the `.viz-frame` shorthand,
 * which happy-dom does not expand. @param {HTMLElement} el */
function transitionOf(el) {
  if (el.classList.contains("instant")) return { duration: 0, delay: 0, timing: "ease" };
  const s = getComputedStyle(el);
  const [, duration, timing] = s.transition.split(" ");
  return {
    duration: ms(s.transitionDuration || duration),
    delay: ms(s.transitionDelay || "0s"),
    timing: s.transitionTimingFunction || timing,
  };
}

/** The real host on a stage, with CSS transitions of `opacity` modelled after css-transitions-1:
 * a changed computed value starts from the current one, and one that turns back to where the
 * running transition started is shortened by how far that one had got.
 * @param {string} shell the shell's classes */
function stage(shell) {
  document.body.innerHTML = `<main class="${shell}"><div id="stage"></div></main>`;
  const container = /** @type {HTMLElement} */ (document.getElementById("stage"));
  document.elementFromPoint = () => container;
  /** @typedef {{ from: number; to: number; start: number; duration: number; delay: number; ease: (x: number) => number }} Run */
  /** @type {Map<Element, Run>} */
  const runs = new Map();
  let now = 0;
  const progress = (/** @type {Run} */ r) =>
    r.duration <= 0 ? 1 : r.ease(Math.min(1, Math.max(0, (now - r.start - r.delay) / r.duration)));
  const value = (/** @type {Run} */ r) => r.from + (r.to - r.from) * progress(r);
  /** Apply every style change made since the last call. */
  function restyle() {
    for (const el of /** @type {HTMLIFrameElement[]} */ ([...container.children])) {
      const to = Number(getComputedStyle(el).opacity);
      const running = runs.get(el);
      if (!running) {
        runs.set(el, { from: to, to, start: now, duration: 0, delay: 0, ease: (x) => x });
      } else if (running.to !== to) {
        const t = transitionOf(el);
        const back = now < running.start + running.delay + running.duration && to === running.from;
        const factor = back ? progress(running) : 1;
        runs.set(el, { from: value(running), to, start: now, duration: t.duration * factor, delay: t.delay, ease: easing(t.timing) });
      }
    }
  }
  const opacityOf = (/** @type {Element} */ el) => {
    const r = runs.get(el);
    return r ? value(r) : Number(getComputedStyle(el).opacity);
  };
  /** @type {any[]} */
  const ports = [];
  const host = createPluginHost({
    container,
    createFrame() {
      const iframe = document.createElement("iframe");
      Object.defineProperty(iframe, "contentWindow", { get: () => ({ postMessage() {} }) });
      return iframe;
    },
    createChannel() {
      const port = { onmessage: null, postMessage() {}, close() {} };
      ports.push(port);
      return /** @type {any} */ ({ port1: port, port2: {} });
    },
    onEvent() {},
    settings: { quality: "auto", maxDpr: 2, fpsCap: 0, renderScaleMax: 1, reduceFlashing: true },
    visible: () => true,
  });
  const attached = () => /** @type {HTMLIFrameElement[]} */ ([...container.children]).filter((f) => f.style.visibility !== "hidden");
  return {
    /** Press "next" at each of `presses` (ms); each plugin is ready `loadMs` later.
     * `jump` is the largest change in one step of what any frame contributes to the picture.
     * @param {number[]} presses @param {number} loadMs */
    run(presses, loadMs) {
      /** @type {{ at: number; iframe: HTMLIFrameElement } | null} */
      let loading = null;
      let lowest = 1;
      let most = 0;
      let jump = 0;
      /** @type {Map<Element, number>} */
      let shares = new Map();
      let next = 0;
      const show = (/** @type {number} */ i) => host.show({ key: `r/${i}`, pageUrl: "about:blank" }, {});
      const ready = (/** @type {HTMLIFrameElement} */ iframe) => {
        iframe.dispatchEvent(new Event("load"));
        ports.at(-1).onmessage({ data: { type: "ready" } });
      };
      show(0);
      restyle();
      ready(attached()[0]);
      for (; now <= presses[presses.length - 1] + loadMs + 3500; now += 5, vi.advanceTimersByTime(5)) {
        if (next < presses.length && now >= presses[next]) {
          show(++next);
          restyle();
          loading = { at: now + loadMs, iframe: /** @type {HTMLIFrameElement} */ (attached().at(-1)) };
        }
        if (loading && now >= loading.at) {
          ready(loading.iframe);
          loading = null;
        }
        restyle();
        most = Math.max(most, attached().length);
        // top down: each frame shows what those above it let through
        let clear = 1;
        const seen = new Map();
        for (const f of attached().reverse()) {
          seen.set(f, opacityOf(f) * clear);
          clear *= 1 - opacityOf(f);
        }
        for (const f of new Set([...shares.keys(), ...seen.keys()])) {
          jump = Math.max(jump, Math.abs((seen.get(f) ?? 0) - (shares.get(f) ?? 0)));
        }
        // the first step has nothing before it
        if (!shares.size) jump = 0;
        shares = seen;
        lowest = Math.min(lowest, 1 - clear);
      }
      return { lowest, most, jump, left: attached().length };
    },
  };
}

describe("shell.css with pluginHost.js: switching again before the fade is over", () => {
  afterEach(() => vi.useRealTimers());

  const gaps = [100, 200, 300, 400, 500, 600, 700, 800, 900, 1000, 1100, 1200, 1300, 1400];
  for (const [mode, shell, floor] of /** @type {const} */ ([
    ["transparent", "shell transparent", 0.89],
    ["opaque", "shell", 0.999],
  ])) {
    /** @param {number[][]} sequences */
    const sweep = (sequences) => {
      const worst = { lowest: 1, most: 0, jump: 0, left: 1 };
      for (const presses of sequences) {
        vi.useFakeTimers();
        const r = stage(shell).run(presses, 100);
        vi.useRealTimers();
        worst.lowest = Math.min(worst.lowest, r.lowest);
        worst.most = Math.max(worst.most, r.most);
        worst.jump = Math.max(worst.jump, r.jump);
        worst.left = Math.max(worst.left, r.left);
      }
      return worst;
    };

    for (const [what, sequences] of /** @type {[string, number[][]][]} */ ([
      ["two switches 100-1400 ms apart", gaps.map((a) => [0, a])],
      ["three switches at any such spacing", gaps.flatMap((a) => gaps.map((b) => [0, a, a + b]))],
      ["five switches 200 ms apart", [[0, 200, 400, 600, 800]]],
    ])) {
      it(`${mode}: ${what} stay covered, without a jump, with three frames at most`, () => {
        const { lowest, most, jump, left } = sweep(sequences);
        expect(lowest).toBeGreaterThanOrEqual(floor);
        expect(jump).toBeLessThan(0.02);
        expect(most).toBe(3);
        expect(left).toBe(1);
      }, 60_000);
    }
  }
});
