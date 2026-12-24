/** @typedef {import("./turns.js").Part} Part */
/** @typedef {import("./turns.js").NewPart} NewPart */
/**
 * The conversation's parts and what changes them, for a chat the app draws:
 * - `apply(event)`: a stream event (an object, or its JSON text); returns false when it was none.
 * - `addLocal(part)`: a part the page shows itself (the person's message as sent, an error).
 * - `settle(saved)`: the stored history arrived; what is shown settles onto it (nothing jumps).
 * - `reset(saved)`: another conversation: show `saved` as it is.
 * @param {Part[]} [initial]
 * @returns {{ parts: Part[], apply: (event: unknown) => boolean,
 *   addLocal: (part: NewPart) => void,
 *   settle: (saved: Part[]) => void, reset: (saved?: Part[]) => void }}
 */
export function useChatTurns(initial?: Part[]): {
    parts: Part[];
    apply: (event: unknown) => boolean;
    addLocal: (part: NewPart) => void;
    settle: (saved: Part[]) => void;
    reset: (saved?: Part[]) => void;
};
/** @typedef {import("./line.js").Waiting} Waiting */
/** @typedef {import("./line.js").LineState} LineState */
/**
 * The shown conversation's turn line and what the person can do to it, for a page the app draws:
 * - `busy`, `stopping`, `waiting`: a turn runs, a stop is on its way, the messages waiting (oldest first)
 * - `apply(frame)`: a frame from the server (an object, or its JSON text); returns false when it was no line frame
 * - `stop()`: stop the running turn (what waits stays, and runs next)
 * - `takeBack(messageId)`: take a waiting message back before its turn
 * - `refresh()`: ask what waits now (on opening the conversation, after a reconnect)
 * - `reset()`: another conversation: nothing known yet
 * `send` puts a frame (an object) on the app's transport. A new conversationId starts from nothing known.
 * @param {string} conversationId
 * @param {(frame: Record<string, unknown>) => void} send
 * @returns {LineState & { apply: (frame: unknown) => boolean, stop: () => void,
 *   takeBack: (messageId: string) => void, refresh: () => void, reset: () => void }}
 */
export function useTurnLine(conversationId: string, send: (frame: Record<string, unknown>) => void): LineState & {
    apply: (frame: unknown) => boolean;
    stop: () => void;
    takeBack: (messageId: string) => void;
    refresh: () => void;
    reset: () => void;
};
/** @typedef {import("./socket.js").SocketHandlers} SocketHandlers */
/** @typedef {import("./socket.js").SocketOptions} SocketOptions */
/** @typedef {import("./socket.js").SocketStatus} SocketStatus */
/** @typedef {import("./socket.js").ChatSocket} ChatSocket */
/**
 * The chat's WebSocket, for a page the app draws (`openChatSocket` under it):
 * - `status`: `connecting`, `connected`, `reconnecting`, and `stopped` once `onClose` said to reopen no more
 *   (shown however the app likes)
 * - `stale`: the server's pages are a newer build than this page (it reloads once `reload.when()` says so)
 * - `send(frame)`: put a frame on the socket; false when it is not open (the frame went nowhere)
 * `url` null: no socket yet (not logged in, still loading); a new url opens a new socket. The handlers and
 * `options.reload` are read when needed, so they may be new objects every render without reopening it;
 * the other options are read when the socket opens.
 * @param {string | null} url
 * @param {SocketHandlers} handlers
 * @param {SocketOptions} [options]
 * @returns {{ status: SocketStatus, stale: boolean, send: (frame: Record<string, unknown> | string) => boolean }}
 */
export function useChatSocket(url: string | null, handlers: SocketHandlers, options?: SocketOptions): {
    status: SocketStatus;
    stale: boolean;
    send: (frame: Record<string, unknown> | string) => boolean;
};
export type Part = import("./turns.js").Part;
export type NewPart = import("./turns.js").NewPart;
export type Waiting = import("./line.js").Waiting;
export type LineState = import("./line.js").LineState;
export type SocketHandlers = import("./socket.js").SocketHandlers;
export type SocketOptions = import("./socket.js").SocketOptions;
export type SocketStatus = import("./socket.js").SocketStatus;
export type ChatSocket = import("./socket.js").ChatSocket;
