/**
 * A conversation as an ordered list of parts, built from the server's stream events and its stored
 * history, so a turn reads the same while it streams and after a reload.
 *
 * A part is one thing shown: the model's reasoning, its answer text, a tool call (its arguments,
 * status and result), or anything the app adds (the person's message, a note, a picture). Every part
 * has a stable `id` the server gives it, the same live and in the history, so:
 *
 * - **nothing shown is replaced or moved.** A delta appends to its part; an update adds fields to
 *   its part; a part never seen before goes at the end. A later step of a turn (another tool, more
 *   text) only ever adds below.
 * - **a reload settles onto what is shown**, never resets it: `settle` keeps every part on screen,
 *   takes the saved fields, and keeps parts the page added itself (`local`) where they were.
 *
 * The core knows three kinds (`reasoning`, `text`, `tool`); every other kind is the app's and is
 * carried as it comes. It decides nothing about how a part looks.
 */

/** The kinds the core gives meaning to. */
export const PART_KINDS = Object.freeze({ reasoning: "reasoning", text: "text", tool: "tool" });

/** A tool call's statuses, as the server sends them. */
export const TOOL_STATUSES = Object.freeze({
  running: "running",
  done: "done",
  failed: "failed",
  /** paused on the person: a question or a "may I?" */
  waiting: "waiting",
  /** the turn ended without its result (a failure, a restart) */
  stopped: "stopped",
});

/**
 * @typedef {{ id: string, kind: string, text?: string, local?: boolean, [field: string]: unknown }} Part
 * One thing shown. `text` for `reasoning` and `text`; a `tool` part has `name`, `args`, `status`, and
 * when it ended `result` (and `seconds`, how long it ran). `local` marks a part the page added itself
 * (the person's message before the server confirms it, an error the server never stored).
 */

/**
 * @typedef {{ kind: string, id?: string, text?: string, [field: string]: unknown }} NewPart
 * A part the page adds itself; an id is made for it when it brings none.
 */

/**
 * @typedef {{ event: "part", part: Part }
 *   | { event: "delta", id: string, kind: string, text: string }
 *   | { event: "update", id: string, set: Record<string, unknown> }} TurnEvent
 * What the server streams:
 * - `part`: a part, whole. New: it goes at the end, or takes the place of the page's own `local` part
 *   of the same kind and text (the server confirming the person's message). Known: its fields are
 *   added to the part where it is.
 * - `delta`: more text for a `reasoning` or `text` part, made at the end when it is new.
 * - `update`: fields added to a part (a tool's status, result, time); ignored for an unknown id.
 */

/**
 * The event in a streamed piece: an event object, or its JSON text (a transport whose stream carries
 * strings). Null for anything else.
 * @param {unknown} raw
 * @returns {TurnEvent | null}
 */
export function parseEvent(raw) {
  let value = raw;
  if (typeof raw === "string") {
    try {
      value = JSON.parse(raw);
    } catch {
      return null;
    }
  }
  if (!value || typeof value !== "object") return null;
  const ev = /** @type {Record<string, unknown>} */ (value);
  if (ev.event === "part" && isPart(ev.part)) return /** @type {TurnEvent} */ (ev);
  if (ev.event === "delta" && typeof ev.id === "string" && typeof ev.kind === "string" && typeof ev.text === "string") {
    return /** @type {TurnEvent} */ (ev);
  }
  if (ev.event === "update" && typeof ev.id === "string" && ev.set && typeof ev.set === "object") {
    return /** @type {TurnEvent} */ (ev);
  }
  return null;
}

/**
 * @param {unknown} p
 * @returns {p is Part}
 */
function isPart(p) {
  return !!p && typeof p === "object" && typeof (/** @type {Part} */ (p).id) === "string" && typeof (/** @type {Part} */ (p).kind) === "string";
}

/**
 * The parts after one event. Returns the same array when the event changes nothing.
 * @param {readonly Part[]} parts
 * @param {TurnEvent} event
 * @returns {Part[]}
 */
export function applyEvent(parts, event) {
  const list = /** @type {Part[]} */ (parts);
  if (event.event === "delta") {
    if (!event.text) return list;
    const at = list.findIndex((p) => p.id === event.id);
    if (at < 0) return [...list, { id: event.id, kind: event.kind, text: event.text }];
    const old = list[at];
    return replaceAt(list, at, { ...old, text: (old.text ?? "") + event.text });
  }
  if (event.event === "update") {
    const at = list.findIndex((p) => p.id === event.id);
    if (at < 0) return list;
    return replaceAt(list, at, { ...list[at], ...event.set, id: list[at].id, kind: list[at].kind });
  }
  const part = event.part;
  const at = list.findIndex((p) => p.id === part.id);
  if (at >= 0) return replaceAt(list, at, { ...list[at], ...part, kind: list[at].kind });
  const mine = list.findIndex((p) => p.local && claims(part, p));
  if (mine >= 0) return replaceAt(list, mine, withoutLocal(part));
  return [...list, withoutLocal(part)];
}

/**
 * The parts after several events, in order.
 * @param {readonly Part[]} parts
 * @param {Iterable<TurnEvent>} events
 * @returns {Part[]}
 */
export function applyEvents(parts, events) {
  let out = /** @type {Part[]} */ (parts);
  for (const ev of events) out = applyEvent(out, ev);
  return out;
}

let localCount = 0;

/**
 * A part the page shows before (or instead of) the server: the person's message as it is sent, an
 * error the server never stored. It goes at the end, marked `local`, with an id of its own unless it
 * brings one. The server's part of the same kind and text takes its place when it comes.
 * @param {readonly Part[]} parts
 * @param {NewPart} part
 * @returns {Part[]}
 */
export function addLocal(parts, part) {
  localCount += 1;
  const id = part.id ?? `local:${Date.now().toString(36)}:${localCount}`;
  return [...parts, { ...part, kind: part.kind, id, local: true }];
}

/**
 * What is shown, settled onto the saved history: the saved parts in the saved order, each keeping the
 * object already shown when nothing in it changed (a renderer keyed by id redraws nothing); a part
 * shown that the history has no copy of stays, after the part it followed; a `local` part the history
 * now holds (same kind and text, not shown under its saved id yet) gives way to the saved one.
 * @param {readonly Part[]} shown
 * @param {readonly Part[]} saved
 * @returns {Part[]}
 */
export function settle(shown, saved) {
  const byId = new Map(shown.map((p) => [p.id, p]));
  const savedIds = new Set(saved.map((p) => p.id));
  const out = saved.map((p) => {
    const was = byId.get(p.id);
    return was && sameFields(was, p) ? was : p;
  });
  // saved parts not on screen yet, which a local part may stand for
  const unclaimed = saved.filter((p) => !byId.has(p.id));
  let after = -1; // where in `out` the last shown part common to both is
  for (const p of shown) {
    if (savedIds.has(p.id)) {
      after = out.findIndex((q) => q.id === p.id);
      continue;
    }
    if (p.local) {
      const twin = unclaimed.findIndex((q) => claims(q, p));
      if (twin >= 0) {
        unclaimed.splice(twin, 1);
        continue;
      }
    }
    after += 1;
    out.splice(after, 0, p);
  }
  return out;
}

/**
 * Whether the server's part `part` is the page's local part `mine`: the same kind and the same text.
 * @param {Part} part
 * @param {Part} mine
 */
function claims(part, mine) {
  return part.kind === mine.kind && typeof part.text === "string" && part.text.trim() === (mine.text ?? "").trim();
}

/**
 * @param {Part} part
 * @returns {Part}
 */
function withoutLocal(part) {
  if (!part.local) return part;
  const { local: _local, ...rest } = part;
  return /** @type {Part} */ (rest);
}

/**
 * @param {Part[]} list
 * @param {number} at
 * @param {Part} part
 */
function replaceAt(list, at, part) {
  const out = list.slice();
  out[at] = part;
  return out;
}

/**
 * @param {Part} a
 * @param {Part} b
 */
function sameFields(a, b) {
  return JSON.stringify(a) === JSON.stringify(b);
}
