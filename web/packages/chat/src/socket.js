// A chat page's WebSocket to a threetears.channels server: opened at the app's URL, reopened with a capped,
// growing wait when it drops, the server's heartbeat answered, each frame parsed and handed to the app's
// callbacks by type, and a page left open across a deploy reloaded once it is safe (the app says when).
// No framework and no display: the app shows the status and everything the frames carry.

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
export const SOCKET_HANDLERS = Object.freeze([
  "onOpen",
  "onStatus",
  "onConnected",
  "onStream",
  "onResponse",
  "onError",
  "onFrame",
  "onStale",
  "onClose",
]);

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
export const RETRY_FIRST_MS = 1000;
/** The longest wait between tries. */
export const RETRY_MAX_MS = 15000;
/** While stale and not safe to reload, how often to ask the app again. */
export const STALE_RETRY_MS = 3000;
/** The server's heartbeat (threetears.channels' WebSocketHandler); a page that answers nothing is closed. */
export const PING = "ping";
/** The answer to the heartbeat. */
export const PONG = "pong";
/** Where a page remembers the build it reloaded for. */
export const RELOADED_FOR_KEY = "@3tears/web-chat:reloaded-for";

const OPEN = 1;

/**
 * The wait before try number `tries` (0 for the first after a drop).
 * @param {number} tries
 * @param {number} [firstMs]
 * @param {number} [maxMs]
 */
export function retryDelay(tries, firstMs = RETRY_FIRST_MS, maxMs = RETRY_MAX_MS) {
  return Math.min(firstMs * 2 ** Math.min(tries, 30), maxMs);
}

/**
 * The socket URL for a path on the page's own host: `ws:` for an `http:` page, `wss:` for `https:`.
 * @param {string} path   e.g. "/api/v1/ws"
 * @param {{ protocol: string, host: string }} [loc]
 */
export function socketUrl(path, loc = globalThis.location) {
  return `${loc.protocol === "https:" ? "wss" : "ws"}://${loc.host}${path}`;
}

/**
 * The build a page's HTML names: its module scripts' `src`s, sorted and joined (a bundler names each by
 * its content's hash, so a new build names new ones). Null when it names none.
 * @param {string} html
 * @returns {string | null}
 */
export function buildOf(html) {
  const srcs = [];
  for (const tag of html.match(/<script\b[^>]*>/gi) ?? []) {
    if (!/\btype\s*=\s*["']?module["']?/i.test(tag)) continue;
    const src = /\bsrc\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+))/i.exec(tag);
    if (src) srcs.push(src[1] ?? src[2] ?? src[3]);
  }
  return srcs.length ? srcs.sort().join(" ") : null;
}

/**
 * The default build check: this page's module scripts against the ones the server's copy of this page names
 * (fetched past every cache). A page answer that is no page of this build's kind (an error, a redirect to a
 * login page) says nothing.
 * @param {{ url?: string, doc?: { querySelectorAll: (s: string) => ArrayLike<{ getAttribute: (n: string) => string | null }> },
 *   fetch?: typeof fetch }} [options]  `url`: default the page's own address
 * @returns {BuildCheck}
 */
export function pageBuild(options = {}) {
  return {
    current() {
      const doc = options.doc ?? globalThis.document;
      if (!doc) return null;
      const srcs = Array.from(doc.querySelectorAll('script[type="module"][src]'), (s) => s.getAttribute("src") ?? "");
      return srcs.length ? srcs.sort().join(" ") : null;
    },
    async latest() {
      const get = options.fetch ?? globalThis.fetch?.bind(globalThis);
      const url = options.url ?? globalThis.location?.href;
      if (!get || !url) return null;
      try {
        const r = await get(url, { cache: "no-store", credentials: "same-origin" });
        if (!r.ok || r.redirected) return null;
        return buildOf(await r.text());
      } catch {
        return null; // the server away: no news
      }
    },
  };
}

/**
 * The frame's text as a frame, or null when it is none.
 * @param {unknown} data
 * @returns {Frame | null}
 */
export function parseFrame(data) {
  if (typeof data !== "string") return null;
  try {
    const f = JSON.parse(data);
    return f && typeof f === "object" && !Array.isArray(f) ? f : null;
  } catch {
    return null;
  }
}

/**
 * Opens the chat socket and keeps it open until `stop()`.
 * @param {string | (() => string)} url   a function is asked again on every try
 * @param {SocketHandlers} [handlers]
 * @param {SocketOptions} [options]
 * @returns {ChatSocket}
 */
export function openChatSocket(url, handlers = {}, options = {}) {
  const Ws = options.WebSocket ?? /** @type {new (url: string) => WebSocketLike} */ (globalThis.WebSocket);
  const timers = options.timers ?? globalThis;
  const firstMs = options.firstRetryMs ?? RETRY_FIRST_MS;
  const maxMs = options.maxRetryMs ?? RETRY_MAX_MS;
  const reloadOpts = options.reload ?? null;
  /** @type {WebSocketLike | null} */
  let sock = null;
  /** @type {SocketStatus} */
  let status = "connecting";
  let tries = 0;
  let attempts = 0;
  let stopped = false;
  let stale = false;
  /** @type {string | null} */
  let staleFor = null;
  /** @type {ReturnType<typeof setTimeout> | undefined} */
  let retryTimer;
  /** @type {ReturnType<typeof setTimeout> | undefined} */
  let staleTimer;
  let checking = false;

  const setStatus = (/** @type {SocketStatus} */ s) => {
    if (s === status) return;
    status = s;
    handlers.onStatus?.(s);
  };

  const storage = () => {
    if (reloadOpts?.storage !== undefined) return reloadOpts.storage;
    try {
      return globalThis.sessionStorage ?? null;
    } catch {
      return null; // storage blocked: no memory of a reload, so at most the loop guard is lost
    }
  };

  const tryReload = () => {
    staleTimer = undefined;
    if (stopped || !stale || !reloadOpts) return;
    let safe = false;
    try {
      safe = reloadOpts.when();
    } catch {
      safe = false;
    }
    if (!safe) {
      staleTimer = timers.setTimeout(tryReload, reloadOpts.everyMs ?? STALE_RETRY_MS);
      return;
    }
    try {
      storage()?.setItem(RELOADED_FOR_KEY, staleFor ?? "");
    } catch {
      /* storage full or blocked: reload anyway */
    }
    (reloadOpts.reload ?? (() => globalThis.location.reload()))();
  };

  const checkBuild = async () => {
    if (!reloadOpts || stale || checking) return;
    checking = true;
    try {
      const build = reloadOpts.build ?? pageBuild();
      const mine = build.current();
      const theirs = mine ? await build.latest() : null;
      if (stopped || !mine || !theirs || mine === theirs) return;
      stale = true;
      staleFor = theirs;
      handlers.onStale?.();
      let reloadedFor = null;
      try {
        reloadedFor = storage()?.getItem(RELOADED_FOR_KEY) ?? null;
      } catch {
        reloadedFor = null;
      }
      if (reloadedFor === theirs) return; // reloaded for this build already and still not on it: don't loop
      tryReload();
    } finally {
      checking = false;
    }
  };

  const connect = () => {
    retryTimer = undefined;
    if (stopped) return;
    const s = new Ws(typeof url === "function" ? url() : url);
    const attempt = ++attempts;
    sock = s;
    s.onopen = () => {
      if (stopped || sock !== s) return;
      tries = 0;
      setStatus("connected");
      handlers.onOpen?.();
      // a server restart drops the socket: each (re)open is when a deploy may have changed the pages
      void checkBuild();
    };
    s.onclose = (ev) => {
      if (stopped || sock !== s) return;
      sock = null;
      let reopen = true;
      let thrown;
      let threw = false;
      try {
        reopen = handlers.onClose?.(/** @type {SocketClose} */ (ev ?? {}), attempt) !== false;
      } catch (e) {
        thrown = e;
        threw = true;
      }
      if (reopen) {
        setStatus("reconnecting");
        retryTimer = timers.setTimeout(connect, retryDelay(tries++, firstMs, maxMs));
      } else {
        stopped = true;
        if (staleTimer !== undefined) timers.clearTimeout(staleTimer);
        setStatus("stopped"); // told: the socket ended itself on the app's word, and a status display reads it here
      }
      if (threw) throw thrown;
    };
    s.onmessage = (ev) => {
      if (stopped || sock !== s) return;
      const f = parseFrame(ev.data);
      if (!f) return;
      switch (f.type) {
        case PING:
          // the server's heartbeat: a page that answers nothing is closed as gone, and a reply streaming then is lost
          s.send(JSON.stringify({ type: PONG }));
          return;
        case "connected":
          handlers.onConnected?.(f);
          return;
        case "stream":
          handlers.onStream?.(f);
          return;
        case "response":
          handlers.onResponse?.(f);
          return;
        case "error":
          handlers.onError?.(f);
          return;
        default:
          handlers.onFrame?.(f);
      }
    };
  };

  connect();

  return {
    send(frame) {
      if (stopped || !sock || sock.readyState !== OPEN) return false;
      try {
        sock.send(typeof frame === "string" ? frame : JSON.stringify(frame));
        return true;
      } catch {
        return false;
      }
    },
    stop() {
      if (stopped) return;
      stopped = true;
      if (retryTimer !== undefined) timers.clearTimeout(retryTimer);
      if (staleTimer !== undefined) timers.clearTimeout(staleTimer);
      const s = sock;
      sock = null;
      s?.close();
      status = "stopped"; // told to no one: the app asked for it
    },
    get status() {
      return status;
    },
    get stale() {
      return stale;
    },
  };
}
