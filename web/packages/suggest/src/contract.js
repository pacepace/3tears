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
