/**
 * The wait before try number `tries` (0 for the first after a drop).
 * @param {number} tries
 * @param {number} [firstMs]
 * @param {number} [maxMs]
 */
export function retryDelay(tries: number, firstMs?: number, maxMs?: number): number;
/**
 * The socket URL for a path on the page's own host: `ws:` for an `http:` page, `wss:` for `https:`.
 * @param {string} path   e.g. "/api/v1/ws"
 * @param {{ protocol: string, host: string }} [loc]
 */
export function socketUrl(path: string, loc?: {
    protocol: string;
    host: string;
}): string;
/**
 * The build a page's HTML names: its module scripts' `src`s, sorted and joined (a bundler names each by
 * its content's hash, so a new build names new ones). Null when it names none.
 * @param {string} html
 * @returns {string | null}
 */
export function buildOf(html: string): string | null;
/**
 * The default build check: this page's module scripts against the ones the server's copy of this page names
 * (fetched past every cache). A page answer that is no page of this build's kind (an error, a redirect to a
 * login page) says nothing.
 * @param {{ url?: string, doc?: { querySelectorAll: (s: string) => ArrayLike<{ getAttribute: (n: string) => string | null }> },
 *   fetch?: typeof fetch }} [options]  `url`: default the page's own address
 * @returns {BuildCheck}
 */
export function pageBuild(options?: {
    url?: string;
    doc?: {
        querySelectorAll: (s: string) => ArrayLike<{
            getAttribute: (n: string) => string | null;
        }>;
    };
    fetch?: typeof fetch;
}): BuildCheck;
/**
 * The frame's text as a frame, or null when it is none.
 * @param {unknown} data
 * @returns {Frame | null}
 */
export function parseFrame(data: unknown): Frame | null;
/**
 * Opens the chat socket and keeps it open until `stop()`.
 * @param {string | (() => string)} url   a function is asked again on every try
 * @param {SocketHandlers} [handlers]
 * @param {SocketOptions} [options]
 * @returns {ChatSocket}
 */
export function openChatSocket(url: string | (() => string), handlers?: SocketHandlers, options?: SocketOptions): ChatSocket;
/**
 * Where the socket stands:
 * - `connecting`: the first open is on its way
 * - `connected`: open
 * - `reconnecting`: it dropped (or never opened); the next try waits its turn
 * - `stopped`: `stop()` was called, or `onClose` said to reopen no more; nothing more happens
 * @typedef {"connecting" | "connected" | "reconnecting" | "stopped"} SocketStatus
 */
/**
 * A frame from the server, parsed. `type` names it; the rest is the frame's own.
 * @typedef {{ type?: string } & Record<string, unknown>} Frame
 */
/**
 * What the app is told. Every callback is optional; each gets the parsed frame.
 * @typedef {object} SocketHandlers
 * @property {() => void} [onOpen]          the socket (re)opened: ask what is current now (the page may have been away)
 * @property {(status: SocketStatus) => void} [onStatus]   the status changed
 * @property {(frame: Frame) => void} [onConnected]  the server's `connected` frame
 * @property {(frame: Frame) => void} [onStream]     a `stream` frame (its `content`: one piece of the reply)
 * @property {(frame: Frame) => void} [onResponse]   a `response` frame (the turn's end)
 * @property {(frame: Frame) => void} [onError]      an `error` frame
 * @property {(frame: Frame) => void} [onFrame]      any other frame (a `turn_line` frame, the app's own)
 * @property {() => void} [onStale]   the server's pages are a newer build than this page (once per page)
 * @property {(event: SocketClose, attempt: number) => boolean | void} [onClose]   one socket closed, before any
 *   reopen: `event` is what its close carried, `attempt` numbers the sockets this one has made, from 1. Return
 *   false to reopen no more (a close code that says retrying is pointless): the status becomes `stopped`, as
 *   after `stop()`. Anything else, or a throw, reopens as usual (the throw is raised again after the reopen is
 *   scheduled).
 */
/**
 * Every callback `openChatSocket` calls, by name: a wrapper that hands the socket its own handlers (the React
 * hook does) forwards each one in this list, so a new callback reaches it without the wrapper naming it.
 * @type {readonly (keyof SocketHandlers)[]}
 */
export const SOCKET_HANDLERS: readonly (keyof SocketHandlers)[];
/**
 * What a socket's close carried: the WebSocket's own close event, as the browser gave it.
 * @typedef {{ code?: number, reason?: string, wasClean?: boolean }} SocketClose
 */
/**
 * How a page tells which build it is and which build the server serves now. Two strings that differ mean
 * the page is stale; null from either means "can't tell", never stale.
 * @typedef {object} BuildCheck
 * @property {() => string | null} current           this page's build
 * @property {() => Promise<string | null>} latest   the build the server serves now
 */
/**
 * Reloading a stale page. The page reloads only while `when()` says so (no turn running for it, nothing
 * typed); until then it asks again every `everyMs`. A page that reloaded for a build and still sees that
 * same build as newer does not reload again (no loop when the two can never agree).
 * @typedef {object} ReloadOptions
 * @property {() => boolean} when   the app's "safe to reload now"
 * @property {BuildCheck} [build]   default: the page's module scripts against the ones the server's page names
 * @property {number} [everyMs]     how often to ask `when()` again while stale (default STALE_RETRY_MS)
 * @property {() => void} [reload]  default: location.reload()
 * @property {Pick<Storage, "getItem" | "setItem"> | null} [storage]  remembers the build reloaded for
 *   (default: sessionStorage, when there is one)
 */
/**
 * @typedef {object} SocketOptions
 * @property {number} [firstRetryMs]   the first wait before reopening (default RETRY_FIRST_MS); it doubles each try
 * @property {number} [maxRetryMs]     the longest wait (default RETRY_MAX_MS)
 * @property {ReloadOptions | null} [reload]   reload a stale page when safe; null or absent: never
 * @property {new (url: string) => WebSocketLike} [WebSocket]   default: globalThis.WebSocket
 * @property {{ setTimeout: typeof setTimeout, clearTimeout: typeof clearTimeout }} [timers]
 */
/**
 * The part of a WebSocket this uses.
 * @typedef {object} WebSocketLike
 * @property {number} readyState
 * @property {(data: string) => void} send
 * @property {() => void} close
 * @property {((ev: unknown) => void) | null} onopen
 * @property {((ev: unknown) => void) | null} onclose
 * @property {((ev: { data: unknown }) => void) | null} onmessage
 */
/**
 * @typedef {object} ChatSocket
 * @property {(frame: Record<string, unknown> | string) => boolean} send   put a frame (an object, or JSON
 *   text) on the socket; false when it is not open (the frame went nowhere)
 * @property {() => void} stop   close it for good: no reopening, no reload, no more callbacks
 * @property {SocketStatus} status
 * @property {boolean} stale     the server's pages are a newer build than this page
 */
/** The first wait before reopening a dropped socket; it doubles each try. */
export const RETRY_FIRST_MS: 1000;
/** The longest wait between tries. */
export const RETRY_MAX_MS: 15000;
/** While stale and not safe to reload, how often to ask the app again. */
export const STALE_RETRY_MS: 3000;
/** The server's heartbeat (threetears.channels' WebSocketHandler); a page that answers nothing is closed. */
export const PING: "ping";
/** The answer to the heartbeat. */
export const PONG: "pong";
/** Where a page remembers the build it reloaded for. */
export const RELOADED_FOR_KEY: "@3tears/web-chat:reloaded-for";
/**
 * Where the socket stands:
 * - `connecting`: the first open is on its way
 * - `connected`: open
 * - `reconnecting`: it dropped (or never opened); the next try waits its turn
 * - `stopped`: `stop()` was called, or `onClose` said to reopen no more; nothing more happens
 */
export type SocketStatus = "connecting" | "connected" | "reconnecting" | "stopped";
/**
 * A frame from the server, parsed. `type` names it; the rest is the frame's own.
 */
export type Frame = {
    type?: string;
} & Record<string, unknown>;
/**
 * What the app is told. Every callback is optional; each gets the parsed frame.
 */
export type SocketHandlers = {
    /**
     * the socket (re)opened: ask what is current now (the page may have been away)
     */
    onOpen?: (() => void) | undefined;
    /**
     * the status changed
     */
    onStatus?: ((status: SocketStatus) => void) | undefined;
    /**
     * the server's `connected` frame
     */
    onConnected?: ((frame: Frame) => void) | undefined;
    /**
     * a `stream` frame (its `content`: one piece of the reply)
     */
    onStream?: ((frame: Frame) => void) | undefined;
    /**
     * a `response` frame (the turn's end)
     */
    onResponse?: ((frame: Frame) => void) | undefined;
    /**
     * an `error` frame
     */
    onError?: ((frame: Frame) => void) | undefined;
    /**
     * any other frame (a `turn_line` frame, the app's own)
     */
    onFrame?: ((frame: Frame) => void) | undefined;
    /**
     * the server's pages are a newer build than this page (once per page)
     */
    onStale?: (() => void) | undefined;
    /**
     * one socket closed, before any
     * reopen: `event` is what its close carried, `attempt` numbers the sockets this one has made, from 1. Return
     * false to reopen no more (a close code that says retrying is pointless): the status becomes `stopped`, as
     * after `stop()`. Anything else, or a throw, reopens as usual (the throw is raised again after the reopen is
     * scheduled).
     */
    onClose?: ((event: SocketClose, attempt: number) => boolean | void) | undefined;
};
/**
 * What a socket's close carried: the WebSocket's own close event, as the browser gave it.
 */
export type SocketClose = {
    code?: number;
    reason?: string;
    wasClean?: boolean;
};
/**
 * How a page tells which build it is and which build the server serves now. Two strings that differ mean
 * the page is stale; null from either means "can't tell", never stale.
 */
export type BuildCheck = {
    /**
     * this page's build
     */
    current: () => string | null;
    /**
     * the build the server serves now
     */
    latest: () => Promise<string | null>;
};
/**
 * Reloading a stale page. The page reloads only while `when()` says so (no turn running for it, nothing
 * typed); until then it asks again every `everyMs`. A page that reloaded for a build and still sees that
 * same build as newer does not reload again (no loop when the two can never agree).
 */
export type ReloadOptions = {
    /**
     * the app's "safe to reload now"
     */
    when: () => boolean;
    /**
     * default: the page's module scripts against the ones the server's page names
     */
    build?: BuildCheck | undefined;
    /**
     * how often to ask `when()` again while stale (default STALE_RETRY_MS)
     */
    everyMs?: number | undefined;
    /**
     * default: location.reload()
     */
    reload?: (() => void) | undefined;
    /**
     * remembers the build reloaded for
     * (default: sessionStorage, when there is one)
     */
    storage?: Pick<Storage, "getItem" | "setItem"> | null | undefined;
};
export type SocketOptions = {
    /**
     * the first wait before reopening (default RETRY_FIRST_MS); it doubles each try
     */
    firstRetryMs?: number | undefined;
    /**
     * the longest wait (default RETRY_MAX_MS)
     */
    maxRetryMs?: number | undefined;
    /**
     * reload a stale page when safe; null or absent: never
     */
    reload?: ReloadOptions | null | undefined;
    /**
     * default: globalThis.WebSocket
     */
    WebSocket?: (new (url: string) => WebSocketLike) | undefined;
    timers?: {
        setTimeout: typeof setTimeout;
        clearTimeout: typeof clearTimeout;
    } | undefined;
};
/**
 * The part of a WebSocket this uses.
 */
export type WebSocketLike = {
    readyState: number;
    send: (data: string) => void;
    close: () => void;
    onopen: ((ev: unknown) => void) | null;
    onclose: ((ev: unknown) => void) | null;
    onmessage: ((ev: {
        data: unknown;
    }) => void) | null;
};
export type ChatSocket = {
    /**
     * put a frame (an object, or JSON
     * text) on the socket; false when it is not open (the frame went nowhere)
     */
    send: (frame: Record<string, unknown> | string) => boolean;
    /**
     * close it for good: no reopening, no reload, no more callbacks
     */
    stop: () => void;
    status: SocketStatus;
    /**
     * the server's pages are a newer build than this page
     */
    stale: boolean;
};
