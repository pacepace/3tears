import test from "node:test";
import assert from "node:assert/strict";
import { RELOADED_FOR_KEY, buildOf, openChatSocket, pageBuild, parseFrame, retryDelay, socketUrl } from "../src/index.js";
import { SOCKET_HANDLERS } from "../src/socket.js";

// a WebSocket stand-in: every one made is kept; the test opens, closes and talks to it
class FakeSocket {
  static made = /** @type {FakeSocket[]} */ ([]);
  /** @param {string} url */
  constructor(url) {
    this.url = url;
    this.readyState = 0;
    this.sent = /** @type {string[]} */ ([]);
    this.closed = false;
    this.onopen = this.onclose = this.onmessage = /** @type {any} */ (null);
    FakeSocket.made.push(this);
  }
  /** @param {string} d */
  send(d) {
    this.sent.push(d);
  }
  close() {
    this.closed = true;
    this.readyState = 3;
  }
  open() {
    this.readyState = 1;
    this.onopen?.({});
  }
  /** @param {{ code?: number, reason?: string, wasClean?: boolean }} [ev] */
  drop(ev = {}) {
    this.readyState = 3;
    this.onclose?.(ev);
  }
  /** @param {unknown} f */
  frame(f) {
    this.onmessage?.({ data: typeof f === "string" ? f : JSON.stringify(f) });
  }
}

// timers run by hand: `due` lists what waits, `run()` fires the next
function fakeTimers() {
  /** @type {{ id: number, fn: () => void, ms: number }[]} */
  const due = [];
  let n = 0;
  return {
    due,
    setTimeout: /** @type {any} */ ((/** @type {() => void} */ fn, /** @type {number} */ ms) => {
      due.push({ id: ++n, fn, ms });
      return n;
    }),
    clearTimeout: /** @type {any} */ ((/** @type {number} */ id) => {
      const i = due.findIndex((t) => t.id === id);
      if (i >= 0) due.splice(i, 1);
    }),
    run() {
      const t = due.shift();
      t?.fn();
      return t?.ms;
    },
  };
}

const tick = () => new Promise((r) => setImmediate(r));

function setup(handlers = {}, options = {}) {
  FakeSocket.made = [];
  const timers = fakeTimers();
  const s = openChatSocket("ws://h/api/v1/ws", handlers, { WebSocket: /** @type {any} */ (FakeSocket), timers, ...options });
  return { s, timers, last: () => FakeSocket.made[FakeSocket.made.length - 1] };
}

test("the socket URL follows the page: ws for http, wss for https", () => {
  assert.equal(socketUrl("/api/v1/ws", { protocol: "http:", host: "a:8750" }), "ws://a:8750/api/v1/ws");
  assert.equal(socketUrl("/api/v1/ws", { protocol: "https:", host: "a.b" }), "wss://a.b/api/v1/ws");
});

test("the wait before reopening doubles each try up to the cap", () => {
  assert.deepEqual([0, 1, 2, 3, 4, 5, 40].map((n) => retryDelay(n)), [1000, 2000, 4000, 8000, 15000, 15000, 15000]);
});

test("status goes connecting, connected, reconnecting, and back once it reopens", () => {
  const seen = [];
  const { s, timers, last } = setup({ onStatus: (/** @type {string} */ st) => seen.push(st) });
  assert.equal(s.status, "connecting");
  last().open();
  last().drop();
  assert.equal(s.status, "reconnecting");
  assert.equal(timers.run(), 1000);
  last().drop();
  assert.equal(timers.run(), 2000);
  last().open();
  last().drop();
  assert.equal(timers.run(), 1000, "an open starts the waits over");
  assert.deepEqual(seen, ["connected", "reconnecting", "connected", "reconnecting"]);
  assert.equal(FakeSocket.made.length, 4);
});

test("the server's heartbeat ping is answered with a pong and reaches no handler", () => {
  const frames = [];
  const { last } = setup({ onFrame: (/** @type {unknown} */ f) => frames.push(f) });
  last().open();
  last().frame({ type: "ping" });
  assert.deepEqual(last().sent.map((d) => JSON.parse(d)), [{ type: "pong" }]);
  assert.deepEqual(frames, []);
});

test("frames go to the handler for their type; text that is no frame is dropped", () => {
  /** @type {[string, unknown][]} */
  const got = [];
  const on = (/** @type {string} */ k) => (/** @type {unknown} */ f) => got.push([k, f]);
  const { last } = setup({
    onConnected: on("connected"),
    onStream: on("stream"),
    onResponse: on("response"),
    onError: on("error"),
    onFrame: on("other"),
  });
  last().open();
  last().frame({ type: "connected" });
  last().frame({ type: "stream", content: '{"event":"delta"}' });
  last().frame({ type: "response", content: "done" });
  last().frame({ type: "error", message: "no" });
  last().frame({ type: "turn_line", kind: "started", conversation_id: "c" });
  last().frame("not json");
  last().frame("[1, 2]");
  assert.deepEqual(got.map(([k]) => k), ["connected", "stream", "response", "error", "other"]);
  assert.deepEqual(got[1][1], { type: "stream", content: '{"event":"delta"}' });
  assert.equal(parseFrame(42), null);
});

test("send reports whether the frame went out", () => {
  const { s, last } = setup();
  assert.equal(s.send({ type: "message" }), false, "not open yet");
  last().open();
  assert.equal(s.send({ type: "message", content: "hi" }), true);
  assert.equal(s.send('{"type":"raw"}'), true);
  assert.deepEqual(last().sent, ['{"type":"message","content":"hi"}', '{"type":"raw"}']);
  last().drop();
  assert.equal(s.send({ type: "message" }), false, "dropped");
});

test("onOpen fires on every open, so the app can ask what is current after being away", () => {
  let opens = 0;
  const { timers, last } = setup({ onOpen: () => opens++ });
  last().open();
  last().drop();
  timers.run();
  last().open();
  assert.equal(opens, 2);
});

test("stop closes it for good: no reopening, no more callbacks", () => {
  const seen = [];
  const { s, timers, last } = setup({ onStatus: (/** @type {string} */ st) => seen.push(st), onFrame: () => seen.push("frame") });
  last().open();
  const sock = last();
  s.stop();
  assert.equal(sock.closed, true);
  sock.drop();
  sock.frame({ type: "x" });
  assert.equal(timers.due.length, 0);
  assert.equal(s.status, "stopped");
  assert.equal(s.send({ type: "message" }), false);
  assert.deepEqual(seen, ["connected"]);
});

test("stop while waiting to reopen cancels the try", () => {
  const { s, timers, last } = setup();
  last().drop();
  assert.equal(timers.due.length, 1);
  s.stop();
  assert.equal(timers.due.length, 0);
  assert.equal(FakeSocket.made.length, 1);
});

test("onClose hears each socket's close event and its attempt number, and reopening goes on", () => {
  /** @type {[unknown, number][]} */
  const heard = [];
  const { s, timers, last } = setup({ onClose: (/** @type {unknown} */ ev, /** @type {number} */ n) => void heard.push([ev, n]) });
  last().open();
  last().drop({ code: 1006, reason: "", wasClean: false });
  timers.run();
  last().drop({ code: 1011, reason: "busy", wasClean: true });
  assert.deepEqual(heard, [
    [{ code: 1006, reason: "", wasClean: false }, 1],
    [{ code: 1011, reason: "busy", wasClean: true }, 2],
  ]);
  assert.equal(s.status, "reconnecting");
  assert.equal(timers.due.length, 1);
});

test("onClose returning false stops it: no reopen, status stopped and told, no more callbacks", () => {
  const seen = [];
  const { s, timers, last } = setup({
    onStatus: (/** @type {string} */ st) => seen.push(st),
    onClose: (/** @type {{ code?: number }} */ ev) => (ev.code === 4401 ? false : undefined),
    onFrame: () => seen.push("frame"),
  });
  last().open();
  const sock = last();
  sock.drop({ code: 4401, reason: "identity changed" });
  sock.frame({ type: "x" });
  assert.equal(timers.due.length, 0);
  assert.equal(FakeSocket.made.length, 1);
  assert.equal(s.status, "stopped");
  assert.equal(s.send({ type: "message" }), false);
  assert.deepEqual(seen, ["connected", "stopped"]);
});

test("an onClose that throws still reopens, and the throw is raised", () => {
  const { s, timers, last } = setup({
    onClose: () => {
      throw new Error("app bug");
    },
  });
  last().open();
  assert.throws(() => last().drop({ code: 1006 }), /app bug/);
  assert.equal(s.status, "reconnecting");
  assert.equal(timers.due.length, 1);
});

test("every callback the socket reads is in SOCKET_HANDLERS, so a wrapper forwarding that list misses none", async () => {
  const { readFile } = await import("node:fs/promises");
  const source = await readFile(new URL("../src/socket.js", import.meta.url), "utf8");
  const read = new Set([...source.matchAll(/handlers\.(on[A-Za-z]+)/g)].map((m) => m[1]));
  assert.ok(read.size >= 8, `the scan found too few callbacks: ${[...read]}`);
  assert.deepEqual([...read].sort(), [...SOCKET_HANDLERS].sort());
});

test("a page's build is its module scripts, in any order; a page naming none says nothing", () => {
  const a = '<script type="module" crossorigin src="/assets/index-AAA.js"></script><script src="/x.js"></script>';
  const b = "<head><script src='/assets/b-2.js' type=module></script><script type=\"module\" src=\"/assets/a-1.js\"></script>";
  assert.equal(buildOf(a), "/assets/index-AAA.js");
  assert.equal(buildOf(b), "/assets/a-1.js /assets/b-2.js");
  assert.equal(buildOf("<p>login</p>"), null);
});

test("pageBuild reads this page's scripts and fetches the server's copy past every cache", async () => {
  const calls = [];
  const doc = { querySelectorAll: () => [{ getAttribute: () => "/assets/index-OLD.js" }] };
  const ok = (/** @type {string} */ html, extra = {}) =>
    /** @type {any} */ (async (/** @type {string} */ url, /** @type {RequestInit} */ init) => {
      calls.push([url, init.cache]);
      return { ok: true, redirected: false, text: async () => html, ...extra };
    });
  const b = pageBuild({ url: "http://h/", doc, fetch: ok('<script type="module" src="/assets/index-NEW.js"></script>') });
  assert.equal(b.current(), "/assets/index-OLD.js");
  assert.equal(await b.latest(), "/assets/index-NEW.js");
  assert.deepEqual(calls, [["http://h/", "no-store"]]);
  assert.equal(await pageBuild({ url: "http://h/", doc, fetch: ok("x", { redirected: true }) }).latest(), null, "sent to a login page");
  assert.equal(await pageBuild({ url: "http://h/", doc, fetch: ok("x", { ok: false }) }).latest(), null);
  const away = /** @type {any} */ (async () => {
    throw new Error("offline");
  });
  assert.equal(await pageBuild({ url: "http://h/", doc, fetch: away }).latest(), null);
});

// a reload setup: the build check and storage stood in for
function staleSetup({ mine = "old", theirs = "new", safe = () => true, stored = /** @type {string | null} */ (null) } = {}) {
  const reloads = [];
  const store = new Map(stored === null ? [] : [[RELOADED_FOR_KEY, stored]]);
  let stales = 0;
  const t = setup(
    { onStale: () => stales++ },
    {
      reload: {
        when: safe,
        build: { current: () => mine, latest: async () => theirs },
        reload: () => reloads.push(store.get(RELOADED_FOR_KEY)),
        storage: { getItem: (/** @type {string} */ k) => store.get(k) ?? null, setItem: (/** @type {string} */ k, /** @type {string} */ v) => store.set(k, v) },
        everyMs: 500,
      },
    },
  );
  return { ...t, reloads, stales: () => stales };
}

test("a page on an old build reloads when the socket opens and the app says it is safe", async () => {
  const { s, last, reloads, stales } = staleSetup();
  last().open();
  await tick();
  assert.equal(s.stale, true);
  assert.equal(stales(), 1);
  assert.deepEqual(reloads, ["new"], "it remembers the build it reloaded for");
});

test("a page on the server's build does nothing", async () => {
  const { s, last, reloads } = staleSetup({ theirs: "old" });
  last().open();
  await tick();
  assert.equal(s.stale, false);
  assert.deepEqual(reloads, []);
});

test("can't tell is never stale", async () => {
  for (const [mine, theirs] of [[null, "new"], ["old", null]]) {
    const { s, last, reloads } = staleSetup({ mine, theirs });
    last().open();
    await tick();
    assert.equal(s.stale, false);
    assert.deepEqual(reloads, []);
  }
});

test("a stale page waits until the app says it is safe, asking again", async () => {
  let safe = false;
  const { timers, last, reloads } = staleSetup({ safe: () => safe });
  last().open();
  await tick();
  assert.deepEqual(reloads, []);
  assert.equal(timers.run(), 500);
  assert.deepEqual(reloads, [], "still not safe");
  safe = true;
  timers.run();
  assert.deepEqual(reloads, ["new"]);
});

test("a page that reloaded for a build and still is not on it does not reload again", async () => {
  const { s, last, reloads, timers } = staleSetup({ stored: "new" });
  last().open();
  await tick();
  assert.equal(s.stale, true);
  assert.deepEqual(reloads, []);
  assert.equal(timers.due.length, 0);
});

test("stop ends the wait for a safe moment", async () => {
  const { s, timers, last, reloads } = staleSetup({ safe: () => false });
  last().open();
  await tick();
  s.stop();
  assert.equal(timers.due.length, 0);
  assert.deepEqual(reloads, []);
});

test("without reload options nothing is fetched and nothing reloads", async () => {
  const { s, last } = setup();
  last().open();
  await tick();
  assert.equal(s.stale, false);
});
