/**
 * Session 1: when to ask, what to cancel and which answer counts. `spec/spec.txt` sections 6 to 10 are what this does; the
 * cases in `spec/cases/session.jsonl` hold it to them. Pure: no clock, timer, socket or screen. A state is plain JSON,
 * never changed in place.
 */
import { codePoints, refusal, suggestQuestion, trimmed } from "./contract.js";

/** @typedef {import("./contract.js").Suggested} Suggested */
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
