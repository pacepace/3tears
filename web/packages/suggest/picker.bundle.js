// @3tears/web-suggest: contract 1, session 1 and the picker, in one file that imports nothing. MIT.
// Made by build.js from src/ in web/packages/suggest of https://github.com/pacepace/3tears; do not edit.

// --- contract ---

/**
 * Contract 1, as a client reads and writes it. `spec/spec.txt` sections 1 to 5 are what this does; the cases in
 * `spec/cases/contract.jsonl` hold it to them. It imports nothing and touches no DOM.
 */

/** @typedef {[string, boolean]} Piece */
/** @typedef {{id: string, label: Piece[], match: "exact" | "approximate", kind?: string, detail?: string, via?: Piece[], data?: unknown}} Row */
/** @typedef {{rows: Row[], searched: "all" | "some" | "skipped", more: "yes" | "no" | "unknown", reason?: string, as_of?: string, total?: number, data?: unknown}} Suggested */
/** @typedef {{outcome: "one" | "several" | "none" | "unsure", rows: Row[], how?: string, reason?: string}} Resolved */
/** @typedef {{code: string, retry_after_ms?: number}} Failure */

const MAX_TEXT = 256;
const MAX_LABEL = 512, MAX_ROWS = 100, MAX_CONTEXT_BYTES = 4096, MAX_CODE = 64;
/** How much of a body a client reads. */
export const MAX_BODY_BYTES = 262144;
/** @param {string} s */ const bytes = (s) => new TextEncoder().encode(s).length;

/** How many code points `s` has. @param {string} s */
export const codePoints = (s) => { let n = 0; for (const _ of s) n += 1; return n; };

/** Whether `s` holds a surrogate on its own. @param {string} s */
const isBroken = (s) => /[\ud800-\udfff]/u.test(s);

// The specification's white space, never the runtime's.
const SPACE = new Set([9, 10, 11, 12, 13, 0x20, 0x85, 0xa0, 0x1680, 0x2000, 0x2001, 0x2002, 0x2003, 0x2004, 0x2005, 0x2006, 0x2007,
  0x2008, 0x2009, 0x200a, 0x2028, 0x2029, 0x202f, 0x205f, 0x3000]);

/** `s` without the specification's white space at its two ends. @param {string} s */
export function trimmed(s) {
  const points = [...s];
  let from = 0, to = points.length;
  while (from < to && SPACE.has(/** @type {number} */ (points[from].codePointAt(0)))) from += 1;
  while (to > from && SPACE.has(/** @type {number} */ (points[to - 1].codePointAt(0)))) to -= 1;
  return points.slice(from, to).join("");
}

/** @param {unknown} x @returns {x is Record<string, unknown>} */
const isObject = (x) => typeof x === "object" && x !== null && !Array.isArray(x);
/** @param {unknown} x @returns {x is number} */
const isCount = (x) => typeof x === "number" && Number.isInteger(x) && x >= 0;

/** Whether every number in it is finite. @param {unknown} x @returns {boolean} */
const finite = (x) => (typeof x === "number" ? Number.isFinite(x) : typeof x !== "object" || x === null || Object.values(x).every(finite));

/** Why these may not be a question, or null: the first that is so. @param {string} text @param {unknown} limit @param {unknown} context */
export function refusal(text, limit = 10, context = {}) {
  if (typeof text !== "string" || isBroken(text)) return "invalid";
  if (codePoints(text) > MAX_TEXT) return "too_long";
  if (typeof limit !== "number" || !Number.isInteger(limit) || limit < 1 || limit > 100) return "limit";
  return isObject(context) && finite(context) && bytes(JSON.stringify(context)) <= MAX_CONTEXT_BYTES ? null : "context";
}

/**
 * A suggest question. Throws a `RangeError` whose message holds a code and never the text.
 * @param {string} text @param {{limit?: number, context?: object}} [options]
 */
export function suggestQuestion(text, options = {}) {
  const { limit = 10, context = {} } = options;
  const why = refusal(text, limit, context);
  if (why !== null) throw new RangeError(`not a question: ${why}`);
  return { v: 1, ask: "suggest", text, limit, context };
}

/** @param {string} text @param {{kinds?: string[], context?: object}} [options] */
export function resolveQuestion(text, options = {}) {
  const { context = {}, kinds } = options;
  const why = refusal(text, 10, context) ?? (kinds === undefined || (Array.isArray(kinds) && kinds.every((k) => typeof k === "string")) ? null : "kinds");
  if (why !== null) throw new RangeError(`not a question: ${why}`);
  return kinds === undefined ? { v: 1, ask: "resolve", text, context } : { v: 1, ask: "resolve", text, kinds, context };
}

/** @param {unknown} x @param {number} least @returns {x is Piece[]} */
function isPieces(x, least) {
  if (!Array.isArray(x) || x.length === 0) return false;
  let n = 0;
  for (const piece of x) {
    if (!Array.isArray(piece) || piece.length !== 2 || typeof piece[0] !== "string" || typeof piece[1] !== "boolean") return false;
    n += codePoints(piece[0]);
  }
  return n >= least && n <= MAX_LABEL;
}

/** @param {unknown} x @returns {Row | null} */
function readRow(x) {
  if (!isObject(x) || typeof x.id !== "string" || codePoints(x.id) < 1 || codePoints(x.id) > 256 || !isPieces(x.label, 1)) return null;
  /** @type {Row} */
  const row = { id: x.id, label: x.label, match: x.match === undefined || x.match === "exact" ? "exact" : "approximate" };
  if (typeof x.kind === "string") row.kind = x.kind;
  if (typeof x.detail === "string" && codePoints(x.detail) <= MAX_LABEL) row.detail = x.detail;
  if (isPieces(x.via, 1)) row.via = x.via;
  if (x.data !== undefined) row.data = x.data;
  return row;
}

/** The rows of an answer, or null where one of them fails it. @param {unknown} x @returns {Row[] | null} */
function readRows(x) {
  if (!Array.isArray(x) || x.length > MAX_ROWS) return null;
  const rows = x.map(readRow);
  return rows.includes(null) ? null : /** @type {Row[]} */ (rows);
}

const TOO_LARGE = Symbol("too large");
/**
 * A body as section 1 reads it: its text, or that it is too large, or null where it is not UTF-8 and so not JSON. Bytes are
 * what a response has; a string is for a caller whose transport has decoded them already, strictly.
 * @param {string | Uint8Array} body
 */
function textOfBody(body) {
  if ((typeof body === "string" ? bytes(body) : body.length) > MAX_BODY_BYTES) return TOO_LARGE;
  if (typeof body === "string") return body;
  try { return new TextDecoder("utf-8", { fatal: true, ignoreBOM: true }).decode(body); } catch { return null; }
}

/** @typedef {ReturnType<typeof textOfBody>} Raw */
/** @param {Raw} raw @returns {{json: unknown} | null} */
function parsed(raw) { try { return typeof raw === "string" ? { json: JSON.parse(raw) } : null; } catch { return null; } }

/** Section 5. @param {number | null} status @param {Raw} raw @returns {Failure} */
function readFailure(status, raw) {
  if (raw === TOO_LARGE) return { code: "too_large" };
  const body = parsed(raw)?.json;
  const error = isObject(body) && isObject(body.error) ? body.error : {};
  const code = typeof error.code === "string" && codePoints(error.code) >= 1 && codePoints(error.code) <= MAX_CODE ? error.code : byStatus(status, raw);
  return isCount(error.retry_after_ms) ? { code, retry_after_ms: error.retry_after_ms } : { code };
}

/** @param {number | null} status @param {Raw} raw */
function byStatus(status, raw) {
  if (status === null) return "unavailable";
  if (status >= 200 && status <= 299) return parsed(raw) === null ? "not_json" : "bad_answer";
  /** @type {Record<number, string>} */
  const known = { 400: "invalid", 422: "invalid", 401: "unauthenticated", 403: "forbidden", 413: "too_large", 429: "throttled", };
  return known[status] ?? (status >= 400 && status <= 499 ? "invalid" : "unavailable");
}

/**
 * What a client reads of a suggest answer: the answer, or a failure.
 * @param {number | null} status @param {string | Uint8Array} sent the body, as bytes
 * @returns {{answer: Suggested} | {failure: Failure}}
 */
export function readSuggest(status, sent) {
  const raw = textOfBody(sent), body = parsed(raw)?.json;
  const good = status !== null && status >= 200 && status <= 299 && isObject(body) && body.v === 1;
  const rows = good ? readRows(body.rows) : null;
  if (!good || rows === null) return { failure: readFailure(status, raw) };
  /** @type {Suggested} */
  const answer = {
    rows, searched: body.searched === "all" || body.searched === "skipped" ? body.searched : "some",
    more: body.more === "yes" || body.more === "no" ? body.more : "unknown",
  };
  if (typeof body.reason === "string") answer.reason = body.reason;
  if (typeof body.as_of === "string") answer.as_of = body.as_of;
  if (isCount(body.total)) answer.total = body.total;
  if (body.data !== undefined) answer.data = body.data;
  return { answer };
}

/** @param {number | null} status @param {string | Uint8Array} sent @returns {{answer: Resolved} | {failure: Failure}} */
export function readResolve(status, sent) {
  const raw = textOfBody(sent), body = parsed(raw)?.json;
  const good = status !== null && status >= 200 && status <= 299 && isObject(body) && body.v === 1;
  const rows = good ? (body.rows === undefined ? [] : readRows(body.rows)) : null;
  if (!good || rows === null) return { failure: readFailure(status, raw) };
  let outcome = ["one", "several", "none"].includes(/** @type {string} */ (body.outcome)) ? /** @type {Resolved["outcome"]} */ (body.outcome) : "unsure";
  if ((outcome === "one" && rows.length !== 1) || (outcome === "several" && rows.length < 2)) outcome = "unsure";
  /** @type {Resolved} */
  const answer = { outcome, rows };
  if (outcome === "one" && ["id", "name", "loose", "other"].includes(/** @type {string} */ (body.how))) answer.how = /** @type {string} */ (body.how);
  if (typeof body.reason === "string") answer.reason = body.reason;
  return { answer };
}

/**
 * Section 4: what a client may do with a resolve answer. Only `act` acts, on its one row; `offer` is shown.
 * @param {Resolved} answer @param {string[]} [hows] the hows the app acts on
 * @returns {{do: "act", row: Row} | {do: "offer" | "none" | "unsure", rows: Row[]}}
 */
export function decide(answer, hows = ["id", "name"]) {
  if (answer.outcome === "one" && answer.how !== undefined && hows.includes(answer.how)) return { do: "act", row: answer.rows[0] };
  if (answer.outcome === "one" || answer.outcome === "several") return { do: "offer", rows: answer.rows };
  return { do: answer.outcome, rows: answer.rows };
}

// --- session ---

/**
 * Session 1: when to ask, what to cancel and which answer counts. `spec/spec.txt` sections 6 to 10 are what this does; the
 * cases in `spec/cases/session.jsonl` hold it to them. Pure: no clock, timer, socket or screen. A state is plain JSON,
 * never changed in place.
 */

/**
 * @typedef {{name: string, wait: number, least: number, give_up: number, empty?: boolean, keep?: boolean, quiet?: number,
 *   remember?: number, fresh?: number}} Source
 */
/** @typedef {{text: string, limit: number, answer: Suggested, until: number}} Remembered */
/**
 * @typedef {{due: number | null, out: number | null, ends: number | null, not_before: number | null, rows: Suggested["rows"] | null,
 *   said: Omit<Suggested, "rows"> | null, old: boolean, failed: string | null, remembered: Remembered[], forgets: boolean}} Held
 */
/**
 * @typedef {{sources: Source[], held: Held[], question: {text: string, context: object, limit: number} | null, number: number,
 *   offset: number, last: number | null, changed: number | null, closed: boolean}} State
 */
/** @typedef {{do: "send", source: string, number: number, question: object} | {do: "cancel", source: string, number: number} | {do: "wake_in", ms: number}} Effect */
/**
 * @typedef {{type: "ask", text: string, context?: object, limit?: number} | {type: "wake" | "open" | "stop" | "forget" | "close"}
 *   | {type: "answered", source: string, number: number, answer: Suggested}
 *   | {type: "failed", source: string, number: number, code: string, retry_after_ms?: number} | {type: "retry", source: string}} Event
 */

const NOTHING = { due: null, out: null, ends: null, not_before: null, rows: null, said: null, old: false, failed: null, /** @type {Remembered[]} */ remembered: [], forgets: false };

/** @param {Source[]} sources @returns {State} */
export const createState = (sources) => ({
  sources, held: sources.map(() => ({ ...NOTHING })), question: null, number: 0, offset: 0, last: null, changed: null, closed: false,
});

/** The later of a time and one there may not be. @param {number} at @param {number | null} other */
const later = (at, other) => (other === null ? at : Math.max(at, other));

/** The same JSON value, members in any order. @param {unknown} a @param {unknown} b @returns {boolean} */
function same(a, b) {
  if (Array.isArray(a) && Array.isArray(b)) return a.length === b.length && a.every((x, i) => same(x, b[i]));
  if (typeof a === "object" && typeof b === "object" && a !== null && b !== null && !Array.isArray(a) && !Array.isArray(b)) {
    const x = /** @type {Record<string, unknown>} */ (a), y = /** @type {Record<string, unknown>} */ (b);
    const names = Object.keys(x);
    return names.length === Object.keys(y).length && names.every((n) => Object.hasOwn(y, n) && same(x[n], y[n]));
  }
  return a === b;
}

/**
 * One event. @param {State} state @param {Event} event @param {number} time the driver's
 * @returns {[State, Effect[]]}
 */
export function step(state, event, time) {
  if (state.closed) return [state, []];
  const s = { ...state, held: state.held.map((h) => ({ ...h })) };
  if (s.last !== null && time + s.offset < s.last) s.offset = s.last - time;
  const now = time + s.offset;
  s.last = now;
  /** @type {Effect[]} */ const cancels = [];
  /** @type {Effect[]} */ const sends = [];
  /** @param {number} i */
  const cancel = (i) => {
    const h = s.held[i];
    if (h.out !== null) cancels.push({ do: "cancel", source: s.sources[i].name, number: h.out });
    h.out = null; h.ends = null;
  };
  /** @param {number} i */
  const drop = (i) => { s.held[i].rows = null; s.held[i].said = null; s.held[i].old = false; };
  /** @param {Held} h @param {Suggested} answer */
  const answered = (h, answer) => { const { rows, ...said } = answer; h.rows = rows; h.said = said; h.old = false; };
  /** The last four rules of `ask`. @param {number} i @param {number} at */
  const asking = (i, at) => {
    const q = /** @type {NonNullable<State["question"]>} */ (s.question), src = s.sources[i], h = s.held[i];
    const why = refusal(q.text, q.limit, q.context);
    const n = why === null ? codePoints(trimmed(q.text)) : 0;
    const short = why === null && (n === 0 ? !src.empty : n < src.least);
    if (why !== null || short) {
      drop(i); h.said = { searched: "skipped", more: "unknown", reason: why === null ? "too_short" : why === "too_long" ? why : "invalid" };
    } else {
      const found = h.remembered.findLast((r) => r.text === q.text && r.limit === q.limit);
      if (found !== undefined && now < found.until) answered(h, found.answer); else h.due = later(at, h.not_before);
    }
  };
  switch (event.type) {
    case "ask": {
      const { context = {}, limit = 10 } = event, q = s.question;
      if (q !== null && q.text === event.text && q.limit === limit && same(q.context, context)) break;
      const moved = q !== null && !same(q.context, context);
      s.question = { text: event.text, context: structuredClone(context), limit };
      if (moved) s.held.forEach((h) => { h.remembered = []; });
      const { changed } = s;
      s.changed = now;
      s.held.forEach((h, i) => {
        cancel(i); h.due = null; h.failed = null;
        if (s.sources[i].keep && h.rows !== null && !moved) h.old = true; else drop(i);
        const { quiet, wait } = s.sources[i];
        asking(i, quiet !== undefined && (changed === null || now - changed >= quiet) ? now : now + wait);
      });
      break;
    }
    case "wake":
      s.held.forEach((h, i) => {
        if (h.due !== null && now >= h.due) {
          const q = /** @type {NonNullable<State["question"]>} */ (s.question);
          s.number += 1; h.out = s.number; h.due = null; h.ends = now + s.sources[i].give_up; h.forgets = false;
          sends.push({ do: "send", source: s.sources[i].name, number: s.number, question: suggestQuestion(q.text, { limit: q.limit, context: structuredClone(q.context) }) });
        } else if (h.out !== null && h.ends !== null && now >= h.ends) { cancel(i); drop(i); h.failed = "gave_up"; }
      });
      break;
    case "answered":
    case "failed": {
      const i = s.sources.findIndex((x) => x.name === event.source);
      if (i < 0) break;
      const h = s.held[i];
      if (event.type === "failed" && typeof event.retry_after_ms === "number" && Number.isInteger(event.retry_after_ms) && event.retry_after_ms > 0) {
        h.not_before = later(now + event.retry_after_ms, h.not_before);
        if (h.due !== null) h.due = later(h.due, h.not_before);
      }
      if (h.out !== event.number) break;
      h.out = null; h.ends = null;
      if (event.type === "answered") {
        const answer = structuredClone(event.answer), q = s.question, { remember = 0, fresh = 0 } = s.sources[i];
        answered(h, answer);
        if (q !== null && remember > 0 && !h.forgets && answer.searched !== "skipped") {
          h.remembered = [...h.remembered, { text: q.text, limit: q.limit, answer, until: now + fresh }].slice(-remember);
        }
      } else { drop(i); h.failed = typeof event.code === "string" ? event.code : "unavailable"; }
      break;
    }
    case "retry": {
      const i = s.sources.findIndex((x) => x.name === event.source);
      const h = s.held[i];
      if (h && h.failed !== null && h.out === null && h.due === null && s.question !== null) { h.failed = null; h.due = later(now, h.not_before); }
      break;
    }
    case "open":
      if (s.question === null) break;
      s.held.forEach((h, i) => { if (h.out === null && h.due === null && h.rows === null) { h.failed = null; asking(i, now); } });
      break;
    case "stop":
      s.held.forEach((h, i) => { cancel(i); h.due = null; drop(i); h.failed = null; });
      break;
    case "forget":
      s.held.forEach((h) => { h.remembered = []; h.forgets = h.out !== null; });
      break;
    case "close":
      s.held.forEach((h, i) => { cancel(i); h.due = null; h.remembered = []; });
      s.closed = true;
      return [s, cancels];
  }
  const times = s.held.flatMap((h) => [h.due, h.ends]).filter((t) => t !== null);
  /** @type {Effect[]} */
  const effects = [...cancels, ...sends];
  if (times.length > 0) effects.push({ do: "wake_in", ms: Math.min(2147483647, Math.max(0, Math.min(...times) - now)) });
  return [s, effects];
}

/** @param {State} state */
export function snapshot(state) {
  return structuredClone({
    text: typeof state.question?.text === "string" ? state.question.text : null,
    sources: state.sources.map((source, i) => {
      const h = state.held[i];
      return { name: source.name, asking: h.due !== null || h.out !== null, rows: h.rows ?? [], old: h.old, failed: h.failed, ...(h.said ?? {}) };
    }),
  });
}

// --- picker ---

/**
 * The listbox: it takes over an input in a form, asks as the text changes and shows rows to choose from. The rules are
 * docs/suggest-requirements.md, section 3, Widgets (W1 to W11). The session decides when to ask and what counts; this
 * draws, listens, waits and sends. It is the one module of the package that touches the DOM.
 *
 * The one rule the rest lean on (W1): nothing is drawn while a pointer is down or a row is highlighted, and nothing moves
 * between a press and its release. Only drawing waits: events and time go on.
 */

/** @typedef {Row & {source: string, old: boolean}} Shown */
/** @typedef {{status: number | null, body: string | Uint8Array}} Response */
/** @typedef {(question: object, signal: AbortSignal) => Promise<Response>} Ask */
/** @typedef {Partial<Omit<Source, "name" | "quiet">> & {name: string, ask: Ask, quiet?: number | null}} PickerSource */
/** @typedef {ReturnType<typeof snapshot>} Facts */
/**
 * @typedef {object} Options
 * @property {PickerSource[]} sources in the order their rows are shown
 * @property {(row: Shown) => void} onChoose what a choice does. The app's own check is what refuses a row that has gone.
 * @property {string} label the list's name, for a screen reader
 * @property {(facts: Facts, rows: Shown[]) => string} [say] the words to announce; none of them are the picker's own
 * @property {(row: Shown) => string} [name] a row's name, for a screen reader; its label, and its detail, unless given
 * @property {() => object} [context]
 * @property {number} [limit]
 * @property {boolean} [composing] whether text being composed is asked (default true)
 * @property {boolean} [first] whether the first row is highlighted when rows are drawn (default false)
 * @property {boolean} [wrap] whether an arrow past an end goes to the other (default: to the box)
 * @property {boolean} [openOnFocus] whether focus opens the list (default false)
 * @property {boolean} [tabChooses] whether Tab chooses the highlighted row (default false)
 * @property {(facts: Facts) => void} [onFacts] called after every change: what there is, and what failed, for the app's words
 */

/** How long a press is kept for its click, on a touch screen well after the release, and a page for its own. */
const CLICK_MS = 500;
/** What a source has unless it says otherwise: the first change after a quiet at once, then a short wait, old rows kept. */
const SOURCE = { wait: 60, quiet: 600, least: 1, give_up: 10_000, keep: true };

/** The most an app may have remembered, so that a name a person has lost is shown for no longer than this. */
const MOST = { remember: 30, fresh: 30_000 };

/** A source as the session takes it: what section 7 says of one, checked. @param {PickerSource} given @returns {Source} */
function sourceOf({ ask, ...given }) {
  const set = Object.fromEntries(Object.entries(given).filter(([, value]) => value !== undefined));
  const source = /** @type {any} */ ({ ...SOURCE, ...set });
  if (source.quiet === null) delete source.quiet;
  /** @param {string} name @param {boolean} good */
  const need = (name, good) => { if (!good) throw new RangeError(`not a source: ${name}`); };
  need("name", typeof source.name === "string" && source.name !== "");
  need("ask", typeof ask === "function");
  for (const name of ["wait", "quiet", "least", "give_up", "remember", "fresh"]) {
    const most = name === "remember" || name === "fresh" ? MOST[name] : Infinity;
    need(name, !(name in source) || (Number.isInteger(source[name]) && source[name] >= 0 && source[name] <= most));
  }
  need("fresh", !source.remember || source.fresh > 0);
  return source;
}

let pickers = 0;

/**
 * A source's `ask` that POSTs to `url`. No question is ever in an address, and no more of a body is read than may count.
 * @param {string} url @param {RequestInit} [init] headers and credentials of the app's own
 * @returns {Ask}
 */
export function post(url, init = {}) {
  return async (question, signal) => {
    const headers = new Headers(init.headers);
    headers.set("content-type", "application/json");
    const response = await fetch(url, { ...init, method: "POST", headers, body: JSON.stringify(question), cache: "no-store", signal });
    const reader = response.body?.getReader();
    if (reader === undefined) return { status: response.status, body: "" };
    const chunks = [];
    let size = 0;
    for (let part = await reader.read(); !part.done; part = await reader.read()) {
      chunks.push(part.value);
      size += part.value.length;
      if (size > MAX_BODY_BYTES) { await reader.cancel(); break; }
    }
    const body = new Uint8Array(size);
    let at = 0;
    for (const chunk of chunks) { body.set(chunk, at); at += chunk.length; }
    return { status: response.status, body };
  };
}

/** @param {string} tag @param {string} part @param {string} [text] */
function make(tag, part, text) {
  const node = document.createElement(tag);
  node.dataset.suggest = part;
  if (text !== undefined) node.textContent = text;
  return node;
}

/** One element with `dir="auto"`, its pieces plain spans inside. @param {string} part @param {Piece[]} pieces */
function makePieces(part, pieces) {
  const node = make("span", part);
  node.dir = "auto";
  for (const [text, hit] of pieces) node.append(make("span", hit ? "hit" : "piece", text));
  return node;
}

/** @param {Piece[]} pieces */
const textOf = (pieces) => pieces.map((piece) => piece[0]).join("");

/** The page's one live region, made by the first picker that needs it. */
function liveRegion() {
  const found = document.querySelector("[data-suggest=live]");
  if (found) return found;
  const region = make("div", "live");
  region.setAttribute("aria-live", "polite");
  // out of sight and not out of hearing, with no style sheet and no inline style attribute in markup
  Object.assign(region.style, { position: "absolute", width: "1px", height: "1px", overflow: "hidden", clipPath: "inset(50%)", whiteSpace: "nowrap" });
  document.body.append(region);
  return region;
}

/**
 * Take over `input`. @param {HTMLInputElement} input @param {Options} options
 * @returns {{open: () => void, forget: () => void, facts: () => Facts, close: () => void}}
 */
export function attach(input, options) {
  const id = `suggest-${(pickers += 1)}`;
  const closing = new AbortController(), { signal } = closing, { form } = input, { label } = options;
  const asks = new Map(options.sources.map((source) => [source.name, source.ask]));
  const sources = options.sources.map(sourceOf);
  if (asks.size < sources.length) throw new RangeError("not a source: name");
  let state = createState(sources);
  /** @type {Map<number, AbortController>} */ const out = new Map();
  /** @type {Event[]} */ const waiting = [];
  // what is drawn and the question it answers, changed only by `put`, with the list's own children
  /** @type {Shown[]} */ let drawn = [];
  let drawnAs = "", drawnFor = state.question, highlighted = -1, undrawn = false, handing = false;
  // the question the person moved back to the box from, for which nothing is highlighted unasked again
  let boxed = state.question;
  let timer = 0, composing = false, said = "", closed = false;
  // the press there is, from its pointer down until `release`: the row it began on, and whether it leaves the box
  /** @type {{row: Element | null, list: boolean, leaves: boolean} | null} */ let press = null;
  let ending = 0;
  const region = liveRegion();
  const list = make("div", "list");
  list.id = `${id}-list`;
  list.hidden = true;

  // --- the session, one event at a time ---

  /** @param {Event} event */
  function tell(event) {
    waiting.push(event);
    if (handing) return;
    handing = true;
    try {
      for (let next = waiting.shift(); next !== undefined; next = waiting.shift()) {
        const [after, effects] = step(state, next, Math.floor(performance.now()));
        const changed = after.question !== state.question;
        state = after;
        if (changed) highlight(-1);
        for (const effect of effects) hand(effect);
      }
    } finally {
      handing = false;
    }
    if (closed) return;
    draw();
    options.onFacts?.(snapshot(state));
  }

  /** @param {Effect} effect */
  function hand(effect) {
    if (effect.do === "wake_in") {
      clearTimeout(timer);
      timer = setTimeout(() => tell({ type: "wake" }), effect.ms);
    } else if (effect.do === "cancel") {
      out.get(effect.number)?.abort();
      out.delete(effect.number);
    } else send(effect.source, effect.number, effect.question);
  }

  /** @param {string} source @param {number} number @param {object} question */
  async function send(source, number, question) {
    const abort = new AbortController();
    out.set(number, abort);
    /** @type {ReturnType<typeof readSuggest>} */ let read;
    try {
      const response = await /** @type {Ask} */ (asks.get(source))(question, abort.signal);
      read = readSuggest(response.status, response.body);
    } catch (error) {
      // no status: the request did not reach an answerer, or an app's own `ask` threw. Its message may hold what was
      // typed, so the developer is told its kind and nothing else of it.
      if (!abort.signal.aborted) console.error(`suggest: source ${source}: ${error instanceof Error ? error.name : typeof error}`);
      read = readSuggest(null, "");
    }
    out.delete(number);
    if ("answer" in read) tell({ type: "answered", source, number, answer: read.answer });
    else tell({ type: "failed", source, number, ...read.failure });
  }

  const ask = () => tell({ type: "ask", text: input.value, context: options.context?.() ?? {}, limit: options.limit ?? 10 });
  const stop = () => { hide(); tell({ type: "stop" }); };

  // --- drawing ---

  /** @returns {Shown[]} */
  const rowsNow = () => snapshot(state).sources.flatMap((source) => source.rows.map((row) => ({ ...row, source: source.name, old: source.old })));
  /** Whether a drawn row may be reached: it answers the question there is, and the box still holds that question's text. */
  const usable = (/** @type {number} */ i) =>
    drawn[i] !== undefined && !drawn[i].old && drawnFor === state.question && state.question?.text === input.value;

  function draw() {
    if (press !== null || highlighted >= 0) { undrawn = true; return; }
    undrawn = false;
    const rows = rowsNow();
    const drawnAgain = JSON.stringify(rows) !== drawnAs;
    if (drawnAgain) put(rows); else { drawnFor = state.question; mark(); }
    announce();
    if (drawnAgain && options.first === true && boxed !== state.question && usable(0) && rows[0].match === "exact") highlight(0);
  }

  /** Draw `rows`. They are made before anything changes: an app's `name` may throw. @param {Shown[]} rows */
  function put(rows) {
    const nodes = rows.map(option);
    list.replaceChildren(...nodes);
    drawn = rows; drawnAs = JSON.stringify(rows); drawnFor = state.question;
    list.hidden = rows.length === 0;
    input.setAttribute("aria-expanded", String(rows.length > 0));
    mark();
  }

  /** Say of each drawn row whether it can be reached. */
  function mark() {
    for (const [i, node] of [...list.children].entries()) if (usable(i)) node.removeAttribute("aria-disabled"); else node.setAttribute("aria-disabled", "true");
  }

  /** @param {Shown} row @param {number} i */
  function option(row, i) {
    const node = make("div", "option");
    node.id = `${id}-${i}`;
    node.setAttribute("role", "option");
    node.setAttribute("aria-selected", "false");
    node.append(makePieces("label", row.label));
    if (row.via !== undefined) node.append(makePieces("via", row.via));
    if (row.detail !== undefined) { const detail = make("span", "detail", row.detail); detail.dir = "auto"; node.append(detail); }
    node.setAttribute("aria-label", options.name?.(row) ?? [textOf(row.label), row.detail].filter((x) => x).join(", "));
    return node;
  }

  /** Once, when everything asked has come: what is said follows what is known, not what was drawn again for it. */
  function announce() {
    if (composing || document.activeElement !== input) return;
    const facts = snapshot(state), known = facts.sources.filter((source) => "searched" in source || source.failed !== null);
    if (known.length === 0 || facts.sources.some((source) => source.asking)) return;
    const as = JSON.stringify(facts);
    if (as === said) return;
    said = as;
    const tooShort = known.every((source) => "reason" in source && source.reason === "too_short");
    region.textContent = tooShort ? "" : (options.say?.(facts, drawn) ?? "");
  }

  function hide() {
    put([]);
    undrawn = false; said = ""; highlighted = -1;
    if (press !== null) { press.row = null; press.list = false; }
    input.removeAttribute("aria-activedescendant");
    if (document.activeElement === input) region.textContent = "";
  }

  /** @param {number} i */
  function highlight(i) {
    highlighted = i;
    input.removeAttribute("aria-activedescendant");
    for (const [n, node] of [...list.children].entries()) {
      node.setAttribute("aria-selected", String(n === i));
      if (n === i) { input.setAttribute("aria-activedescendant", node.id); node.scrollIntoView({ block: "nearest" }); }
    }
  }

  /** @param {number} i */
  function choose(i) {
    if (!usable(i)) return;
    const row = drawn[i];
    stop();
    options.onChoose(row);
  }

  // --- keys, text and composition ---

  const on = (/** @type {EventTarget} */ target, /** @type {string} */ type, /** @type {(event: any) => void} */ listener, capture = false) =>
    target.addEventListener(type, listener, { signal, capture });

  on(input, "input", () => {
    stays();
    if (!composing || options.composing !== false) ask(); else { highlight(-1); mark(); if (undrawn) draw(); }
  });
  on(input, "compositionstart", () => { composing = true; });
  on(input, "compositionend", () => { composing = false; ask(); });
  on(input, "focus", () => { stays(); if (options.openOnFocus === true) open(); });
  on(input, "keydown", (event) => {
    if (composing || event.isComposing || event.keyCode === 229) return;
    if (event.key === "ArrowDown" || event.key === "ArrowUp") arrow(event);
    else if (event.key === "Enter" && highlighted >= 0) { event.preventDefault(); choose(highlighted); }
    else if (event.key === "Tab" && highlighted >= 0 && options.tabChooses === true) choose(highlighted);
    else if (event.key === "Escape") escape(event);
  });

  /** @param {KeyboardEvent} event */
  function arrow(event) {
    event.preventDefault();
    if (drawn.length === 0) { open(); return; }
    const choices = drawn.map((_, i) => i).filter(usable);
    if (choices.length === 0) return;
    const down = event.key === "ArrowDown", at = choices.indexOf(highlighted);
    const next = at < 0 ? (down ? 0 : choices.length - 1) : at + (down ? 1 : -1);
    if (choices[next] !== undefined) highlight(choices[next]);
    else if (options.wrap === true) highlight(choices[down ? 0 : choices.length - 1]);
    else { boxed = state.question; highlight(-1); if (undrawn) draw(); }
  }

  /** @param {KeyboardEvent} event */
  function escape(event) {
    // open, it is the picker's alone; closed with a question waiting, it ends that and is the browser's too
    if (drawn.length > 0) event.preventDefault();
    if (drawn.length > 0 || snapshot(state).sources.some((source) => source.asking)) stop();
  }

  // --- presses, and leaving ---

  const optionAt = (/** @type {unknown} */ target) => {
    const node = target instanceof Element ? target.closest("[data-suggest=option]") : null;
    return node !== null && list.contains(node) ? node : null;
  };
  const outside = (/** @type {unknown} */ target) => target !== input && !(target instanceof Node && list.contains(target));

  /** A press whose click asks for the list, or comes back to the box, leaves nothing. */
  function stays() { if (press !== null) press.leaves = false; }
  function open() { stays(); ask(); tell({ type: "open" }); }
  function leave() { if (press !== null) press.leaves = true; else stop(); }

  /** The press is over, unless it was already, or the picker is closed. */
  function release() {
    clearTimeout(ending);
    if (press === null || closed) return;
    const { leaves } = press;
    press = null;
    if (leaves) stop(); else if (undrawn) draw();
  }

  /** The press is over in `ms`, unless something ends it first. @param {number} ms */
  const releaseIn = (ms) => { clearTimeout(ending); ending = setTimeout(release, ms); };

  on(document, "pointerdown", ({ target }) => {
    clearTimeout(ending);
    press = { row: optionAt(target), list: list.contains(target), leaves: outside(target) };
  }, true);
  on(document, "pointerup", (event) => {
    if (press === null) return;
    if (press.list && optionAt(document.elementFromPoint(event.clientX, event.clientY)) !== press.row) release(); else releaseIn(CLICK_MS);
  }, true);
  on(document, "click", (event) => {
    const row = optionAt(event.target);
    if (press === null) {
      // no pointer made it, so none can have moved off its row: what assistive technology may send alone
      if (row !== null && event.detail === 0) choose([...list.children].indexOf(row));
      return;
    }
    if (row === null || row !== press.row) { releaseIn(0); return; }
    clearTimeout(ending);
    press = null;
    choose([...list.children].indexOf(row));
    if (undrawn) draw();
  }, true);
  on(document, "pointercancel", release, true);
  on(window, "blur", release);
  on(document, "pointermove", (event) => { if (event.buttons === 0 && event.pointerType === "mouse") release(); }, true);
  // the box keeps focus through a press on the list
  on(list, "mousedown", (event) => event.preventDefault());
  on(document, "focusin", (event) => { if (outside(event.target)) leave(); });
  if (form !== null) on(form, "submit", () => stop());
  on(window, "pagehide", () => stop());

  // --- last, so that where anything above threw the input and its form are what they were ---

  const before = new Map(["role", "aria-autocomplete", "aria-expanded", "aria-controls", "aria-activedescendant", "autocomplete", "autocapitalize", "autocorrect", "spellcheck"].map((name) => [name, input.getAttribute(name)]));
  (input.closest("label") ?? input).after(list);
  list.setAttribute("role", "listbox");
  list.setAttribute("aria-label", label);
  for (const [name, value] of [["role", "combobox"], ["aria-autocomplete", "list"], ["aria-expanded", "false"], ["aria-controls", list.id], ["autocomplete", "off"]]) input.setAttribute(name, value);
  for (const [name, value] of [["autocapitalize", "none"], ["autocorrect", "off"], ["spellcheck", "false"]]) if (!input.hasAttribute(name)) input.setAttribute(name, value);

  return {
    open,
    forget: () => tell({ type: "forget" }),
    facts: () => snapshot(state),
    close: () => {
      if (closed) return;
      closed = true;
      closing.abort();
      tell({ type: "close" });
      hide();
      press = null;
      clearTimeout(timer);
      clearTimeout(ending);
      list.remove();
      for (const [name, value] of before) if (value === null) input.removeAttribute(name); else input.setAttribute(name, value);
    },
  };
}
