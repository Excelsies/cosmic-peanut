// Validation of every untrusted message the shell receives (docs/protocols.md §4, §5).
// Parsers return a fresh, well-typed object containing only known fields, or null.
// Invalid list items (a visualizer, a param, a source) are dropped rather than failing the
// whole message, so one bad manifest entry can't blank the library.

/**
 * @typedef {"auto" | "high" | "balanced" | "battery"} QualityMode
 * @typedef {number | string | boolean} ParamValue
 * @typedef {Record<string, ParamValue>} ParamValues
 * @typedef {{ id: string; type: "number"; label: string; min: number; max: number; step?: number; default: number }
 *   | { id: string; type: "color"; label: string; default: string }
 *   | { id: string; type: "boolean"; label: string; default: boolean }
 *   | { id: string; type: "select"; label: string; options: string[]; default: string }} ParamSpec
 * @typedef {{ key: string; repo: string; id: string; name: string; description: string; author: string;
 *   renderer: string; thumbnailUrl: string | null; params: ParamSpec[]; values: ParamValues;
 *   disabled: boolean; dev: boolean; entryUrl: string; pageUrl: string }} VizInfo
 * @typedef {{ repo: string; url: string | null; path: string | null; commit: string | null;
 *   previous: string | null; dev: boolean; builtin: boolean }} RepoInfo
 * @typedef {{ id: string; name: string }} SourceInfo
 * @typedef {{ artist: string; album: string; title: string; duration: number | null; position: number;
 *   playing: boolean; index: number | null; count: number; hostTime: number; serial: number }} NowPlaying
 * @typedef {{ title: string; artist: string; album: string; duration: number | null; playable: boolean }} QueueEntry
 * @typedef {{ entries: QueueEntry[] }} Queue
 * @typedef {{ quality?: QualityMode; reduceFlashing?: boolean; autoCycleSeconds?: number; unloadHiddenSeconds?: number;
 *   hudVisible?: boolean; photosensitivityNoticeSeen?: boolean; transparent?: boolean;
 *   backgroundOpacity?: number; visualOpacity?: number }} Settings
 * @typedef {{ hostCpu: number; rssMb: number; analysisMsP50: number; captureToSendMsP95: number;
 *   droppedFrames: number; latencyMsP95?: number }} Stats
 *
 * @typedef {{ type: "hello"; version: number; pluginOrigin: string; visualizers: VizInfo[]; repos: RepoInfo[];
 *     settings: Settings; sources: SourceInfo[]; activeSource: string | null; active: string | null; dev: boolean; hostUnloads: boolean; keepLoaded: boolean;
 *     refreshHz: number; scale: number; transport: boolean; nowPlaying: NowPlaying | null; queue: Queue | null }
 *   | { type: "visualizers"; visualizers: VizInfo[]; repos: RepoInfo[] }
 *   | { type: "reload"; key: string }
 *   | { type: "manifestError"; repo: string; errors: { path: string; message: string }[] }
 *   | { type: "sources"; sources: SourceInfo[]; active: string | null; transport: boolean }
 *   | { type: "status"; level: "info" | "warn" | "error"; text: string; id?: string }
 *   | { type: "silence"; silent: boolean; seconds: number }
 *   | ({ type: "stats" } & Stats)
 *   | ({ type: "nowPlaying" } & NowPlaying)
 *   | ({ type: "queue" } & Queue)
 *   | { type: "installPrompt"; id: string; url: string; commit: string; visualizers: { id: string; name: string }[] }
 *   | { type: "installResult"; id: string; ok: boolean; error?: string }
 *   | { type: "updates"; repos: { repo: string; commit: string; message: string }[] }
 *   | { type: "disabled"; key: string; reason: string }
 *   | { type: "display"; refreshHz: number; scale: number }
 *   | { type: "windowVisibility"; visible: boolean }} HostMessage
 *
 * @typedef {{ fps: number; frameMsP50: number; frameMsP99: number; pluginMsP50: number;
 *   renderScale: number; dropped: number }} PluginPerf
 * @typedef {{ type: "ready" }
 *   | { type: "error"; message: string; file?: string; line?: number; fatal: boolean }
 *   | ({ type: "perf" } & PluginPerf)
 *   | { type: "onsetSeen"; frameIndex: number }
 *   | { type: "log"; text: string }
 *   | { type: "contextLost" }} PluginMessage
 */

/** @typedef {Record<string, unknown>} Obj */

/** @param {unknown} v @returns {v is string} */
const isStr = (v) => typeof v === "string";
/** @param {unknown} v @returns {v is number} */
const isNum = (v) => typeof v === "number" && Number.isFinite(v);
/** @param {unknown} v @returns {v is boolean} */
const isBool = (v) => typeof v === "boolean";
/** @param {unknown} v @returns {v is Obj} */
const isObj = (v) => typeof v === "object" && v !== null && !Array.isArray(v) && !(v instanceof ArrayBuffer);
/** @param {unknown} v @returns {v is string | null} */
const isStrOrNull = (v) => v === null || isStr(v);
/** @param {unknown} v @returns {v is number} */
const isCount = (v) => isNum(v) && v >= 0 && Number.isInteger(v);

/** docs/protocols.md §4: `nowPlaying` strings, and the queue's length. */
export const MAX_TEXT = 200;
export const MAX_QUEUE = 2000;

const LEVELS = ["info", "warn", "error"];
const QUALITIES = ["auto", "high", "balanced", "battery"];
const HEX = /^#[0-9a-fA-F]{6}$/;

/**
 * @template T
 * @param {unknown} v
 * @param {(item: unknown) => T | null} parse
 * @returns {T[] | null}
 */
function list(v, parse) {
  if (!Array.isArray(v)) return null;
  /** @type {T[]} */
  const out = [];
  for (const item of v) {
    const p = parse(item);
    if (p !== null) out.push(p);
  }
  return out;
}

/** @param {unknown} v @returns {ParamSpec | null} */
export function parseParamSpec(v) {
  if (!isObj(v) || !isStr(v.id) || !isStr(v.label)) return null;
  const { id, label } = v;
  switch (v.type) {
    case "number": {
      if (!isNum(v.min) || !isNum(v.max) || !isNum(v.default) || v.min > v.max) return null;
      /** @type {ParamSpec} */
      const p = { id, type: "number", label, min: v.min, max: v.max, default: v.default };
      if (isNum(v.step) && v.step > 0) p.step = v.step;
      return p;
    }
    case "color":
      return isStr(v.default) && HEX.test(v.default) ? { id, type: "color", label, default: v.default } : null;
    case "boolean":
      return isBool(v.default) ? { id, type: "boolean", label, default: v.default } : null;
    case "select": {
      const opts = v.options;
      if (!Array.isArray(opts) || opts.length === 0 || !opts.every(isStr)) return null;
      if (!isStr(v.default) || !opts.includes(v.default)) return null;
      return { id, type: "select", label, options: [...opts], default: v.default };
    }
    default:
      return null;
  }
}

/** @param {unknown} v @returns {ParamValues} */
function parseValues(v) {
  /** @type {ParamValues} */
  const out = {};
  if (!isObj(v)) return out;
  for (const [k, val] of Object.entries(v)) {
    if (isStr(val) || isNum(val) || isBool(val)) out[k] = val;
  }
  return out;
}

/** @param {unknown} v @returns {VizInfo | null} */
function parseViz(v) {
  if (!isObj(v)) return null;
  for (const f of ["key", "repo", "id", "name", "renderer", "entryUrl", "pageUrl"]) {
    if (!isStr(v[f])) return null;
  }
  if (!isStrOrNull(v.thumbnailUrl ?? null)) return null;
  const params = list(v.params ?? [], parseParamSpec);
  if (!params) return null;
  return {
    key: /** @type {string} */ (v.key),
    repo: /** @type {string} */ (v.repo),
    id: /** @type {string} */ (v.id),
    name: /** @type {string} */ (v.name),
    description: isStr(v.description) ? v.description : "",
    author: isStr(v.author) ? v.author : "",
    renderer: /** @type {string} */ (v.renderer),
    thumbnailUrl: /** @type {string | null} */ (v.thumbnailUrl ?? null),
    params,
    values: parseValues(v.values),
    disabled: v.disabled === true,
    dev: v.dev === true,
    entryUrl: /** @type {string} */ (v.entryUrl),
    pageUrl: /** @type {string} */ (v.pageUrl),
  };
}

/** @param {unknown} v @returns {RepoInfo | null} */
function parseRepo(v) {
  if (!isObj(v) || !isStr(v.repo)) return null;
  const n = (/** @type {unknown} */ x) => (isStr(x) ? x : null);
  return {
    repo: v.repo,
    url: n(v.url),
    path: n(v.path),
    commit: n(v.commit),
    previous: n(v.previous),
    dev: v.dev === true,
    builtin: v.builtin === true,
  };
}

/** @param {unknown} v @returns {SourceInfo | null} */
function parseSource(v) {
  return isObj(v) && isStr(v.id) && isStr(v.name) ? { id: v.id, name: v.name } : null;
}

/** @param {unknown} v @returns {string | null} A string cut to MAX_TEXT, or null if it is not one. */
const text = (v) => (isStr(v) ? v.slice(0, MAX_TEXT) : null);
/** @param {unknown} v @returns {v is number | null} */
const isDuration = (v) => v === null || (isNum(v) && v >= 0);

/** The fields of a `nowPlaying` message, also `hello.nowPlaying`. @param {unknown} v @returns {NowPlaying | null} */
function parseNowPlaying(v) {
  if (!isObj(v)) return null;
  const artist = text(v.artist), album = text(v.album), title = text(v.title);
  const { duration, position, playing, index, count, hostTime, serial } = v;
  if (artist === null || album === null || title === null) return null;
  if (!isDuration(duration) || !isNum(position) || position < 0 || !isBool(playing) || !isNum(hostTime) || !isCount(serial)) return null;
  if (!isCount(count) || count > MAX_QUEUE) return null;
  if (index !== null && !(isCount(index) && index < count)) return null;
  return { artist, album, title, duration, position, playing, index, count, hostTime, serial };
}

/** @param {unknown} v @returns {QueueEntry | null} */
function parseEntry(v) {
  if (!isObj(v)) return null;
  const title = text(v.title), artist = text(v.artist), album = text(v.album);
  if (title === null || artist === null || album === null || !isDuration(v.duration) || !isBool(v.playable)) return null;
  return { title, artist, album, duration: v.duration, playable: v.playable };
}

/**
 * The whole queue or nothing: an entry can't be skipped, since every later entry's index would
 * stop matching the host's (`playerSelect` sends indexes).
 * @param {unknown} v @returns {Queue | null}
 */
function parseQueue(v) {
  if (!isObj(v) || !Array.isArray(v.entries) || v.entries.length > MAX_QUEUE) return null;
  /** @type {QueueEntry[]} */
  const entries = [];
  for (const raw of v.entries) {
    const e = parseEntry(raw);
    if (e === null) return null;
    entries.push(e);
  }
  return { entries };
}

/** Same floor as VISUAL_OPACITY_MIN in src/tidalviz/settings.py. */
export const VISUAL_OPACITY_MIN = 0.1;

/** Same ceiling as UNLOAD_HIDDEN_MAX_S in src/tidalviz/settings.py (a longer delay would also
 * overflow setTimeout and fire at once). */
export const UNLOAD_HIDDEN_MAX_S = 86_400;

/** @param {unknown} v @returns {Settings} */
export function parseSettings(v) {
  /** @type {Settings} */
  const out = {};
  if (!isObj(v)) return out;
  if (isStr(v.quality) && QUALITIES.includes(v.quality)) out.quality = /** @type {QualityMode} */ (v.quality);
  if (isBool(v.reduceFlashing)) out.reduceFlashing = v.reduceFlashing;
  if (isNum(v.autoCycleSeconds) && v.autoCycleSeconds >= 0) out.autoCycleSeconds = v.autoCycleSeconds;
  if (isNum(v.unloadHiddenSeconds) && v.unloadHiddenSeconds >= 0 && v.unloadHiddenSeconds <= UNLOAD_HIDDEN_MAX_S) {
    out.unloadHiddenSeconds = v.unloadHiddenSeconds;
  }
  if (isBool(v.hudVisible)) out.hudVisible = v.hudVisible;
  if (isBool(v.photosensitivityNoticeSeen)) out.photosensitivityNoticeSeen = v.photosensitivityNoticeSeen;
  if (isBool(v.transparent)) out.transparent = v.transparent;
  if (isNum(v.backgroundOpacity) && v.backgroundOpacity >= 0 && v.backgroundOpacity <= 1) out.backgroundOpacity = v.backgroundOpacity;
  if (isNum(v.visualOpacity) && v.visualOpacity >= VISUAL_OPACITY_MIN && v.visualOpacity <= 1) out.visualOpacity = v.visualOpacity;
  return out;
}

/** A monitor's scale, 0 = unknown. @param {unknown} v */
const parseScale = (v) => (isNum(v) && v > 0 ? v : 0);

/** @param {string} text @returns {HostMessage | null} */
export function parseHostMessage(text) {
  /** @type {unknown} */
  let m;
  try {
    m = JSON.parse(text);
  } catch {
    return null;
  }
  if (!isObj(m)) return null;
  switch (m.type) {
    case "hello": {
      const visualizers = list(m.visualizers, parseViz);
      const repos = list(m.repos ?? [], parseRepo);
      const sources = list(m.sources ?? [], parseSource);
      if (!visualizers || !repos || !sources || !isStr(m.pluginOrigin)) return null;
      return {
        type: "hello",
        version: isNum(m.version) ? m.version : 0,
        pluginOrigin: m.pluginOrigin,
        visualizers,
        repos,
        settings: parseSettings(m.settings),
        sources,
        activeSource: isStr(m.activeSource) ? m.activeSource : null,
        active: isStr(m.active) ? m.active : null,
        dev: m.dev === true,
        hostUnloads: m.hostUnloads === true,
        keepLoaded: m.keepLoaded === true,
        refreshHz: isNum(m.refreshHz) && m.refreshHz >= 0 ? m.refreshHz : 0,
        scale: parseScale(m.scale),
        transport: m.transport === true,
        nowPlaying: parseNowPlaying(m.nowPlaying),
        queue: parseQueue(m.queue),
      };
    }
    case "visualizers": {
      const visualizers = list(m.visualizers, parseViz);
      const repos = list(m.repos ?? [], parseRepo);
      return visualizers && repos ? { type: "visualizers", visualizers, repos } : null;
    }
    case "reload":
      return isStr(m.key) ? { type: "reload", key: m.key } : null;
    case "manifestError": {
      const errors = list(m.errors, (e) =>
        isObj(e) && isStr(e.message) ? { path: isStr(e.path) ? e.path : "", message: e.message } : null,
      );
      return isStr(m.repo) && errors ? { type: "manifestError", repo: m.repo, errors } : null;
    }
    case "sources": {
      const sources = list(m.sources, parseSource);
      return sources
        ? { type: "sources", sources, active: isStr(m.active) ? m.active : null, transport: m.transport === true }
        : null;
    }
    case "status": {
      if (!isStr(m.text) || !isStr(m.level) || !LEVELS.includes(m.level)) return null;
      const level = /** @type {"info" | "warn" | "error"} */ (m.level);
      return isStr(m.id) ? { type: "status", level, text: m.text, id: m.id } : { type: "status", level, text: m.text };
    }
    case "nowPlaying": {
      const np = parseNowPlaying(m);
      return np && { type: "nowPlaying", ...np };
    }
    case "queue": {
      const q = parseQueue(m);
      return q && { type: "queue", ...q };
    }
    case "silence":
      return isBool(m.silent) && isNum(m.seconds) ? { type: "silence", silent: m.silent, seconds: m.seconds } : null;
    case "stats": {
      const { hostCpu, rssMb, analysisMsP50, captureToSendMsP95, droppedFrames, latencyMsP95 } = m;
      if (![hostCpu, rssMb, analysisMsP50, captureToSendMsP95, droppedFrames].every(isNum)) return null;
      /** @type {HostMessage} */
      const s = {
        type: "stats",
        hostCpu: /** @type {number} */ (hostCpu),
        rssMb: /** @type {number} */ (rssMb),
        analysisMsP50: /** @type {number} */ (analysisMsP50),
        captureToSendMsP95: /** @type {number} */ (captureToSendMsP95),
        droppedFrames: /** @type {number} */ (droppedFrames),
      };
      if (isNum(latencyMsP95)) s.latencyMsP95 = latencyMsP95;
      return s;
    }
    case "installPrompt": {
      const visualizers = list(m.visualizers, (v) =>
        isObj(v) && isStr(v.id) && isStr(v.name) ? { id: v.id, name: v.name } : null,
      );
      if (!isStr(m.id) || !isStr(m.url) || !isStr(m.commit) || !visualizers) return null;
      return { type: "installPrompt", id: m.id, url: m.url, commit: m.commit, visualizers };
    }
    case "installResult": {
      if (!isStr(m.id) || !isBool(m.ok)) return null;
      return isStr(m.error)
        ? { type: "installResult", id: m.id, ok: m.ok, error: m.error }
        : { type: "installResult", id: m.id, ok: m.ok };
    }
    case "updates": {
      const repos = list(m.repos, (r) =>
        isObj(r) && isStr(r.repo) && isStr(r.commit)
          ? { repo: r.repo, commit: r.commit, message: isStr(r.message) ? r.message : "" }
          : null,
      );
      return repos ? { type: "updates", repos } : null;
    }
    case "disabled":
      return isStr(m.key) && isStr(m.reason) ? { type: "disabled", key: m.key, reason: m.reason } : null;
    case "display":
      return isNum(m.refreshHz) && m.refreshHz >= 0 ? { type: "display", refreshHz: m.refreshHz, scale: parseScale(m.scale) } : null;
    case "windowVisibility":
      return isBool(m.visible) ? { type: "windowVisibility", visible: m.visible } : null;
    default:
      return null;
  }
}

/** @param {unknown} m @returns {PluginMessage | null} */
export function parsePluginMessage(m) {
  if (!isObj(m)) return null;
  switch (m.type) {
    case "ready":
      return { type: "ready" };
    case "contextLost":
      return { type: "contextLost" };
    case "error": {
      if (!isStr(m.message) || !isBool(m.fatal)) return null;
      /** @type {PluginMessage} */
      const e = { type: "error", message: m.message, fatal: m.fatal };
      if (isStr(m.file)) e.file = m.file;
      if (isCount(m.line)) e.line = m.line;
      return e;
    }
    case "perf": {
      const { fps, frameMsP50, frameMsP99, pluginMsP50, renderScale, dropped } = m;
      if (![fps, frameMsP50, frameMsP99, pluginMsP50, renderScale, dropped].every(isNum)) return null;
      return {
        type: "perf",
        fps: /** @type {number} */ (fps),
        frameMsP50: /** @type {number} */ (frameMsP50),
        frameMsP99: /** @type {number} */ (frameMsP99),
        pluginMsP50: /** @type {number} */ (pluginMsP50),
        renderScale: /** @type {number} */ (renderScale),
        dropped: /** @type {number} */ (dropped),
      };
    }
    case "onsetSeen":
      return isCount(m.frameIndex) ? { type: "onsetSeen", frameIndex: m.frameIndex } : null;
    case "log":
      return isStr(m.text) ? { type: "log", text: m.text } : null;
    default:
      return null;
  }
}
