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
export function parseEvent(raw: unknown): TurnEvent | null;
/**
 * The parts after one event. Returns the same array when the event changes nothing.
 * @param {readonly Part[]} parts
 * @param {TurnEvent} event
 * @returns {Part[]}
 */
export function applyEvent(parts: readonly Part[], event: TurnEvent): Part[];
/**
 * The parts after several events, in order.
 * @param {readonly Part[]} parts
 * @param {Iterable<TurnEvent>} events
 * @returns {Part[]}
 */
export function applyEvents(parts: readonly Part[], events: Iterable<TurnEvent>): Part[];
/**
 * A part the page shows before (or instead of) the server: the person's message as it is sent, an
 * error the server never stored. It goes at the end, marked `local`, with an id of its own unless it
 * brings one. The server's part of the same kind and text takes its place when it comes.
 * @param {readonly Part[]} parts
 * @param {NewPart} part
 * @returns {Part[]}
 */
export function addLocal(parts: readonly Part[], part: NewPart): Part[];
/**
 * What is shown, settled onto the saved history: the saved parts in the saved order, each keeping the
 * object already shown when nothing in it changed (a renderer keyed by id redraws nothing); a part
 * shown that the history has no copy of stays, after the part it followed; a `local` part the history
 * now holds (same kind and text, not shown under its saved id yet) gives way to the saved one.
 * @param {readonly Part[]} shown
 * @param {readonly Part[]} saved
 * @returns {Part[]}
 */
export function settle(shown: readonly Part[], saved: readonly Part[]): Part[];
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
export const PART_KINDS: Readonly<{
    reasoning: "reasoning";
    text: "text";
    tool: "tool";
}>;
/** A tool call's statuses, as the server sends them. */
export const TOOL_STATUSES: Readonly<{
    running: "running";
    done: "done";
    failed: "failed";
    /** paused on the person: a question or a "may I?" */
    waiting: "waiting";
    /** the turn ended without its result (a failure, a restart) */
    stopped: "stopped";
}>;
/**
 * One thing shown. `text` for `reasoning` and `text`; a `tool` part has `name`, `args`, `status`, and
 * when it ended `result` (and `seconds`, how long it ran). `local` marks a part the page added itself
 * (the person's message before the server confirms it, an error the server never stored).
 */
export type Part = {
    id: string;
    kind: string;
    text?: string;
    local?: boolean;
    [field: string]: unknown;
};
/**
 * A part the page adds itself; an id is made for it when it brings none.
 */
export type NewPart = {
    kind: string;
    id?: string;
    text?: string;
    [field: string]: unknown;
};
/**
 * What the server streams:
 * - `part`: a part, whole. New: it goes at the end, or takes the place of the page's own `local` part
 * of the same kind and text (the server confirming the person's message). Known: its fields are
 * added to the part where it is.
 * - `delta`: more text for a `reasoning` or `text` part, made at the end when it is new.
 * - `update`: fields added to a part (a tool's status, result, time); ignored for an unknown id.
 */
export type TurnEvent = {
    event: "part";
    part: Part;
} | {
    event: "delta";
    id: string;
    kind: string;
    text: string;
} | {
    event: "update";
    id: string;
    set: Record<string, unknown>;
};
