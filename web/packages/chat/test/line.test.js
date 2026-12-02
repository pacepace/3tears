import test from "node:test";
import assert from "node:assert/strict";
import {
  IDLE,
  applyLineFrame,
  markStopping,
  parseLineFrame,
  stopFrame,
  takeBackFrame,
  waitingFrame,
} from "../src/index.js";

const C = "conv-1";
const m = (id, text = id) => ({ message_id: id, text, by: "user:p", metadata: {}, date_queued: "2026-11-28T08:00:00Z" });
const f = (kind, messages = [], extra = {}) => ({ type: "turn_line", kind, conversation_id: C, messages, ...extra });
const run = (frames, state = IDLE) => frames.reduce((s, fr) => applyLineFrame(s, fr, C), state);

test("messages sent while a turn runs wait in order, then go together into the next turn", () => {
  let s = run([f("started"), f("queued", [m("a")]), f("queued", [m("b")])]);
  assert.equal(s.busy, true);
  assert.deepEqual(s.waiting.map((x) => x.message_id), ["a", "b"]);
  s = run([f("ended"), f("taken", [m("a"), m("b")]), f("started")], s);
  assert.deepEqual(s.waiting, []);
  assert.equal(s.busy, true);
});

test("a message taken back leaves the line; the others keep their order", () => {
  const s = run([f("started"), f("queued", [m("a")]), f("queued", [m("b")]), f("queued", [m("c")]), f("taken_back", [m("b")])]);
  assert.deepEqual(s.waiting.map((x) => x.message_id), ["a", "c"]);
});

test("stop shows as stopping until the server says it stopped; what waits stays", () => {
  let s = run([f("started"), f("queued", [m("a")])]);
  s = markStopping(s);
  assert.equal(s.stopping, true);
  s = applyLineFrame(s, f("stopped"), C);
  assert.equal(s.busy, false);
  assert.equal(s.stopping, false);
  assert.deepEqual(s.waiting.map((x) => x.message_id), ["a"]);
});

test("asking to stop when nothing runs changes nothing", () => {
  assert.equal(markStopping(IDLE), IDLE);
});

test("a failed turn ends the busy state like any other end", () => {
  const s = run([f("started"), f("failed", [], { error: "boom" })]);
  assert.equal(s.busy, false);
});

test("a snapshot replaces what the page knew", () => {
  const s = run([f("queued", [m("old")]), f("waiting", [m("x"), m("y")], { busy: true })]);
  assert.deepEqual(s.waiting.map((x) => x.message_id), ["x", "y"]);
  assert.equal(s.busy, true);
});

test("a message queued twice (a replayed frame) shows once", () => {
  const s = run([f("queued", [m("a")]), f("queued", [m("a")])]);
  assert.equal(s.waiting.length, 1);
});

test("frames for another conversation leave this one as it is", () => {
  const s = run([f("started")]);
  assert.equal(applyLineFrame(s, { ...f("ended"), conversation_id: "other" }, C), s);
});

test("a line frame is read from an object or its JSON text, anything else is none", () => {
  assert.equal(parseLineFrame(JSON.stringify(f("started"))).kind, "started");
  assert.equal(parseLineFrame(f("ended")).kind, "ended");
  assert.equal(parseLineFrame({ type: "stream", content: "x" }), null);
  assert.equal(parseLineFrame("not json"), null);
  assert.equal(parseLineFrame({ type: "turn_line", kind: "started" }), null);
});

test("the frames a page sends carry their arguments as JSON text in payload", () => {
  const read = (f) => ({ type: f.type, ...JSON.parse(f.payload) });
  assert.deepEqual(read(stopFrame(C)), { type: "turn_line.stop", conversation_id: C });
  assert.deepEqual(read(takeBackFrame(C, "a")), { type: "turn_line.take_back", conversation_id: C, message_id: "a" });
  assert.deepEqual(read(waitingFrame(C)), { type: "turn_line.waiting", conversation_id: C });
});

test("an ack changes nothing: the line's own events say what happened", () => {
  const s = run([f("started"), f("queued", [m("a")])]);
  assert.equal(applyLineFrame(s, f("ack", [], { op: "take_back", done: false }), C), s);
});
