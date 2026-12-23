// Measurement probe for tools.footprint (switch timeline). Injected by tools/footprint_app.py as a
// document-start user script in every frame of the shell's web view; not part of the product.
// Each plugin frame also reports `draws`, one stamp per animation frame in which it drew: that is its
// frame delivery, which our own animation-frame loop (`raf`, a stall proxy) does not show.
// Every time is epoch milliseconds (performance.timeOrigin + performance.now(), 1 ms resolution),
// so events from the shell and from the plugin iframes (same web process) sort on one axis.
(() => {
  const isTop = window.top === window;
  const now = () => performance.timeOrigin + performance.now();
  const iid = Math.random().toString(36).slice(2, 8);
  const path = location.pathname;
  /** @type {Array<[number, string, unknown]>} */
  const ev = [];
  const mark = (name, detail) => ev.push([now(), name, detail === undefined ? null : detail]);

  // A requestAnimationFrame loop of our own: its gaps are the time this frame's main thread was
  // unable to run a frame callback (a stall, or a throttled frame), whatever the plugin does.
  const raf = new Float64Array(1 << 17);
  let rafN = 0;
  // The plugin's own frames: the time of its first draw call in each animation frame. Our loop was
  // registered first (document start), so it runs first in every frame and re-arms the flag.
  let drew = false;
  /** @type {number[]} */
  const draws = [];
  const noteDraw = () => {
    if (!drew) {
      drew = true;
      draws.push(now());
    }
  };
  const loop = (ts) => {
    drew = false;
    if (rafN < raf.length) raf[rafN++] = performance.timeOrigin + ts;
    requestAnimationFrame(loop);
  };
  requestAnimationFrame(loop);

  const gl = { compile: [0, 0], link: [0, 0], progParam: [0, 0], shaderParam: [0, 0], maxCall: 0 };
  let firstDraw = false;
  let first2d = false;

  function timed(proto, name, bucket) {
    const orig = proto[name];
    if (typeof orig !== "function") return;
    proto[name] = function (...a) {
      const t = performance.now();
      const r = orig.apply(this, a);
      const d = performance.now() - t;
      gl[bucket][0]++;
      gl[bucket][1] += d;
      if (d > gl.maxCall) gl.maxCall = d;
      return r;
    };
  }
  function onceDraw(proto, names) {
    for (const name of names) {
      const orig = proto[name];
      if (typeof orig !== "function") continue;
      proto[name] = function (...a) {
        noteDraw();
        if (!firstDraw) {
          firstDraw = true;
          mark("first_draw", name);
        }
        return orig.apply(this, a);
      };
    }
  }

  if (!isTop) {
    mark("doc_start", { path, readyState: document.readyState });
    mark("env", { dpr: window.devicePixelRatio, w: window.innerWidth, h: window.innerHeight });
    // Canvas drawing-buffer size changes (the SDK's resize and the auto-quality controller).
    for (const dim of ["width", "height"]) {
      const d = Object.getOwnPropertyDescriptor(HTMLCanvasElement.prototype, dim);
      if (!d || !d.set) continue;
      Object.defineProperty(HTMLCanvasElement.prototype, dim, {
        configurable: true,
        get: d.get,
        set(v) {
          d.set.call(this, v);
          mark("canvas_size", { w: this.width, h: this.height });
        },
      });
    }
    // The host's synthetic click (lifts WebKit's iframe rAF throttle) as the iframe receives it.
    window.addEventListener("mousedown", () => mark("click_received"), true);
    document.addEventListener("DOMContentLoaded", () => mark("DOMContentLoaded"));
    window.addEventListener("load", () => mark("load"));
    const getContext = HTMLCanvasElement.prototype.getContext;
    HTMLCanvasElement.prototype.getContext = function (type, ...rest) {
      const t = performance.now();
      const r = getContext.call(this, type, ...rest);
      mark("getContext", { type, ms: performance.now() - t, w: this.width, h: this.height });
      return r;
    };
    for (const C of [window.WebGL2RenderingContext, window.WebGLRenderingContext]) {
      if (!C) continue;
      timed(C.prototype, "compileShader", "compile");
      timed(C.prototype, "linkProgram", "link");
      timed(C.prototype, "getProgramParameter", "progParam");
      timed(C.prototype, "getShaderParameter", "shaderParam");
      onceDraw(C.prototype, ["drawArrays", "drawElements", "drawArraysInstanced", "drawElementsInstanced"]);
    }
    const C2 = window.CanvasRenderingContext2D;
    if (C2) {
      for (const name of ["fillRect", "fill", "stroke", "drawImage"]) {
        const orig = C2.prototype[name];
        C2.prototype[name] = function (...a) {
          noteDraw();
          if (!first2d) {
            first2d = true;
            mark("first_draw", "2d." + name);
          }
          return orig.apply(this, a);
        };
      }
    }
    const post = MessagePort.prototype.postMessage;
    MessagePort.prototype.postMessage = function (data, ...rest) {
      const t = data && typeof data === "object" ? data.type : undefined;
      if (t === "ready" || t === "error" || t === "disposed") mark("port_" + t);
      else if (t === "perf") {
        mark("perf", { fps: data.fps, renderScale: data.renderScale, throttledGuess: data.fps > 15 && data.fps < 35 });
      }
      return post.call(this, data, ...rest);
    };
    window.addEventListener("pagehide", () => {
      mark("pagehide");
      flush(true);
    });

    let sentEv = 0;
    let sentRaf = 0;
    let resSent = -1;
    const flush = (final) => {
      const res = performance.getEntriesByType("resource");
      const msg = {
        __fp: 1,
        iid,
        path,
        ev: ev.slice(sentEv),
        raf: Array.from(raf.subarray(sentRaf, rafN)),
        draws: draws.splice(0),
        gl,
        final: !!final,
      };
      if (res.length !== resSent) {
        resSent = res.length;
        const o = performance.timeOrigin;
        msg.res = res.map((r) => ({
          name: r.name.replace(location.origin, ""),
          type: r.initiatorType,
          start: o + r.startTime,
          end: o + r.responseEnd,
          transfer: r.transferSize,
          encoded: r.encodedBodySize,
          decoded: r.decodedBodySize,
        }));
      }
      sentEv = ev.length;
      sentRaf = rafN;
      window.parent.postMessage(msg, "*");
    };
    setInterval(() => flush(false), 500);
  } else {
    const frames = {};
    window.addEventListener("message", (e) => {
      const d = e.data;
      if (!d || d.__fp !== 1) return;
      const f = (frames[d.iid] ||= { path: d.path, ev: [], raf: [], draws: [], res: [], gl: null });
      for (const x of d.ev) f.ev.push(x);
      for (const x of d.raf) f.raf.push(x);
      for (const x of d.draws) f.draws.push(x);
      if (d.res) f.res = d.res;
      f.gl = d.gl;
      if (d.final) f.final = true;
    });
    // First binary frame and every distinct JSON message type, as seen by the shell's sockets.
    const OrigWS = window.WebSocket;
    const seenTypes = new Set();
    let firstBinary = false;
    window.WebSocket = class extends OrigWS {
      constructor(...a) {
        super(...a);
        mark("ws_open_request", String(a[0]));
        this.addEventListener("open", () => mark("ws_open"));
        this.addEventListener("message", (e) => {
          if (typeof e.data === "string") {
            const m = e.data.match(/"type":"(\w+)"/);
            const t = m ? m[1] : "?";
            if (!seenTypes.has(t)) {
              seenTypes.add(t);
              mark("ws_text_first", t);
            }
          } else if (!firstBinary) {
            firstBinary = true;
            mark("ws_binary_first");
          }
        });
      }
    };
    const origSet = Element.prototype.setAttribute;
    Element.prototype.setAttribute = function (name, value) {
      if (name === "src" && this.tagName === "IFRAME") mark("iframe_src", String(value));
      return origSet.call(this, name, value);
    };
    window.addEventListener(
      "load",
      (e) => {
        if (e.target && e.target.tagName === "IFRAME") mark("iframe_load", e.target.title);
      },
      true,
    );
    window.addEventListener(
      "click",
      (e) => {
        const card = e.target && e.target.closest && e.target.closest(".card");
        if (card) mark("card_click", card.querySelector(".card-name")?.textContent);
      },
      true,
    );
    const mo = new MutationObserver((list) => {
      for (const m of list) {
        if (m.type === "childList") {
          for (const n of m.addedNodes) if (n.tagName === "IFRAME") mark("iframe_added", n.title);
          for (const n of m.removedNodes) if (n.tagName === "IFRAME") mark("iframe_removed", n.title);
        } else if (m.type === "attributes" && m.target.tagName === "IFRAME") {
          mark("iframe_style", { title: m.target.title, opacity: m.target.style.opacity, visibility: m.target.style.visibility });
        }
      }
    });
    const arm = () => mo.observe(document, { subtree: true, childList: true, attributes: true, attributeFilter: ["style"] });
    if (document.documentElement) arm();
    else document.addEventListener("DOMContentLoaded", arm);

    window.__fp = {
      mark,
      dump() {
        const q = document.getElementById("quality");
        const env = {
          dpr: window.devicePixelRatio,
          w: window.innerWidth,
          h: window.innerHeight,
          quality: q ? q.value : null,
          transparent: !!document.querySelector(".transparent"),
        };
        return { now: now(), env, ev, raf: Array.from(raf.subarray(0, rafN)), frames };
      },
      reset() {
        ev.length = 0;
        rafN = 0;
        for (const k of Object.keys(frames)) delete frames[k];
      },
    };
  }
})();
