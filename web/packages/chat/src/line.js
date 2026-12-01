// A conversation's turn line as a page sees it: is a turn running, is a stop on its way, and the messages
// the person sent meanwhile that wait for the next turn (each one can be taken back until it is taken).
// Pure functions over the server's `turn_line` frames (threetears.conversations' TurnLine events) and the
// frames a page sends back (threetears.channels' frame shape: the arguments as JSON text in `payload`, read by
// threetears.conversations.turnline's turn_line_frames). The app draws all of it.

/**
 * A message waiting for the next turn.
 * @typedef {object} Waiting
 * @property {string} message_id
 * @property {string} text
 * @property {string} [by]
 * @property {Record<string, unknown>} [metadata]
 * @property {string} [date_queued]
 */

/**
 * One conversation's line.
 * @typedef {object} LineState
 * @property {boolean} busy        a turn runs now
 * @property {boolean} stopping    the person asked to stop it and it has not stopped yet
 * @property {Waiting[]} waiting   oldest first: they go together, in this order, as the next turn
 */

/**
 * A frame the server sends about a line.
 * @typedef {object} LineFrame
 * @property {"turn_line"} type
 * @property {string} kind   queued, taken_back, taken, started, stopped, ended, failed, waiting (a snapshot), or
 *   ack (a stop or take-back answered: `op`, `done`)
 * @property {string} conversation_id
 * @property {Waiting[]} [messages]
 * @property {boolean} [busy]   on a snapshot
 * @property {string | null} [error]
 */

/** The frame type the server's line events come as. */
export const LINE_FRAME = "turn_line";

/** What a line event says happened. */
export const LINE_KINDS = Object.freeze(["queued", "taken_back", "taken", "started", "stopped", "ended", "failed", "waiting"]);

/** @type {LineState} */
export const IDLE = Object.freeze({ busy: false, stopping: false, waiting: /** @type {Waiting[]} */ ([]) });

/**
 * The frame as a line frame (an object, or its JSON text), or null when it is none.
 * @param {unknown} raw
 * @returns {LineFrame | null}
 */
export function parseLineFrame(raw) {
  let f = raw;
  if (typeof f === "string") {
    try {
      f = JSON.parse(f);
    } catch {
      return null; // not JSON: not a line frame
    }
  }
  if (!f || typeof f !== "object") return null;
  const o = /** @type {Record<string, unknown>} */ (f);
  if (o.type !== LINE_FRAME || typeof o.kind !== "string" || typeof o.conversation_id !== "string") return null;
  return /** @type {LineFrame} */ (o);
}

/**
 * @param {Waiting[]} list
 * @param {Waiting[] | undefined} gone
 */
function without(list, gone) {
  const ids = new Set((gone ?? []).map((m) => m.message_id));
  return ids.size ? list.filter((m) => !ids.has(m.message_id)) : list;
}

/**
 * The line after one of the server's frames. A frame for another conversation leaves it as it is.
 * @param {LineState} state
 * @param {LineFrame} frame
 * @param {string} conversationId   the conversation the page shows
 * @returns {LineState}
 */
export function applyLineFrame(state, frame, conversationId) {
  if (frame.conversation_id !== conversationId) return state;
  const msgs = frame.messages ?? [];
  switch (frame.kind) {
    case "queued": {
      const have = new Set(state.waiting.map((m) => m.message_id));
      const added = msgs.filter((m) => !have.has(m.message_id));
      return added.length ? { ...state, waiting: [...state.waiting, ...added] } : state;
    }
    case "taken_back":
    case "taken":
      return { ...state, waiting: without(state.waiting, msgs) };
    case "started":
      return { ...state, busy: true, stopping: false };
    case "stopped":
    case "ended":
    case "failed":
      return { ...state, busy: false, stopping: false };
    case "waiting":
      return { busy: Boolean(frame.busy), stopping: state.stopping && Boolean(frame.busy), waiting: [...msgs] };
    default:
      return state;
  }
}

/**
 * The line after the person asked to stop: shown as stopping until the server says it stopped.
 * @param {LineState} state
 * @returns {LineState}
 */
export function markStopping(state) {
  return state.busy ? { ...state, stopping: true } : state;
}

/**
 * The frame that stops the running turn (the messages waiting stay, and run next).
 * @param {string} conversationId
 */
export function stopFrame(conversationId) {
  return { type: "turn_line.stop", payload: JSON.stringify({ conversation_id: conversationId }) };
}

/**
 * The frame that takes a waiting message back before its turn.
 * @param {string} conversationId
 * @param {string} messageId
 */
export function takeBackFrame(conversationId, messageId) {
  return {
    type: "turn_line.take_back",
    payload: JSON.stringify({ conversation_id: conversationId, message_id: messageId }),
  };
}

/**
 * The frame that asks what waits now (the answer is a `waiting` snapshot): a page that opens or reconnects.
 * @param {string} conversationId
 */
export function waitingFrame(conversationId) {
  return { type: "turn_line.waiting", payload: JSON.stringify({ conversation_id: conversationId }) };
}
