/**
 * The frame as a line frame (an object, or its JSON text), or null when it is none.
 * @param {unknown} raw
 * @returns {LineFrame | null}
 */
export function parseLineFrame(raw: unknown): LineFrame | null;
/**
 * The line after one of the server's frames. A frame for another conversation leaves it as it is.
 * @param {LineState} state
 * @param {LineFrame} frame
 * @param {string} conversationId   the conversation the page shows
 * @returns {LineState}
 */
export function applyLineFrame(state: LineState, frame: LineFrame, conversationId: string): LineState;
/**
 * The line after the person asked to stop: shown as stopping until the server says it stopped.
 * @param {LineState} state
 * @returns {LineState}
 */
export function markStopping(state: LineState): LineState;
/**
 * The frame that stops the running turn (the messages waiting stay, and run next).
 * @param {string} conversationId
 */
export function stopFrame(conversationId: string): {
    type: string;
    payload: string;
};
/**
 * The frame that takes a waiting message back before its turn.
 * @param {string} conversationId
 * @param {string} messageId
 */
export function takeBackFrame(conversationId: string, messageId: string): {
    type: string;
    payload: string;
};
/**
 * The frame that asks what waits now (the answer is a `waiting` snapshot): a page that opens or reconnects.
 * @param {string} conversationId
 */
export function waitingFrame(conversationId: string): {
    type: string;
    payload: string;
};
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
export const LINE_FRAME: "turn_line";
/** What a line event says happened. */
export const LINE_KINDS: readonly string[];
/** @type {LineState} */
export const IDLE: LineState;
/**
 * A message waiting for the next turn.
 */
export type Waiting = {
    message_id: string;
    text: string;
    by?: string | undefined;
    metadata?: Record<string, unknown> | undefined;
    date_queued?: string | undefined;
};
/**
 * One conversation's line.
 */
export type LineState = {
    /**
     * a turn runs now
     */
    busy: boolean;
    /**
     * the person asked to stop it and it has not stopped yet
     */
    stopping: boolean;
    /**
     * oldest first: they go together, in this order, as the next turn
     */
    waiting: Waiting[];
};
/**
 * A frame the server sends about a line.
 */
export type LineFrame = {
    type: "turn_line";
    /**
     * queued, taken_back, taken, started, stopped, ended, failed, waiting (a snapshot), or
     * ack (a stop or take-back answered: `op`, `done`)
     */
    kind: string;
    conversation_id: string;
    messages?: Waiting[] | undefined;
    /**
     * on a snapshot
     */
    busy?: boolean | undefined;
    error?: string | null | undefined;
};
