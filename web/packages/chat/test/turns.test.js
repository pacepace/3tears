import test from "node:test";
import assert from "node:assert/strict";
import { addLocal, applyEvent, applyEvents, parseEvent, settle } from "../src/index.js";

const ev = {
  part: (part) => ({ event: "part", part }),
  delta: (id, kind, text) => ({ event: "delta", id, kind, text }),
  update: (id, set) => ({ event: "update", id, set }),
};

/** A turn as a server streams it: reasoning, text, a tool, more text, a second tool, the answer. */
const TURN = [
  ev.part({ id: "u1", kind: "user", text: "draw her again" }),
  ev.delta("m1:reasoning", "reasoning", "She asked for "),
  ev.delta("m1:reasoning", "reasoning", "a redraw."),
  ev.delta("m1:text", "text", "Looking at the "),
  ev.delta("m1:text", "text", "queue first."),
  ev.part({ id: "c1", kind: "tool", name: "queue_status", args: {}, status: "running" }),
  ev.update("c1", { status: "done", result: "2 waiting", seconds: 1 }),
  ev.delta("m2:text", "text", "Two are waiting; drawing now."),
  ev.part({ id: "c2", kind: "tool", name: "render", args: { n: 4 }, status: "running" }),
  ev.update("c2", { status: "done", result: "sheet a-1" }),
  ev.part({ id: "c2:sheet", kind: "sheet", name: "a-1" }),
  ev.delta("m3:text", "text", "Here it is."),
];

test("a turn's parts stay in the order they ran", () => {
  const parts = applyEvents([], TURN);
  assert.deepEqual(
    parts.map((p) => p.id),
    ["u1", "m1:reasoning", "m1:text", "c1", "m2:text", "c2", "c2:sheet", "m3:text"],
  );
  assert.equal(parts[1].text, "She asked for a redraw.");
  assert.equal(parts[2].text, "Looking at the queue first.");
  assert.deepEqual(parts[3], { id: "c1", kind: "tool", name: "queue_status", args: {}, status: "done", result: "2 waiting", seconds: 1 });
});

test("a later tool never removes or changes text already shown", () => {
  const before = applyEvents([], TURN.slice(0, 5));
  const after = applyEvents(before, TURN.slice(5));
  for (const p of before) assert.equal(after.find((q) => q.id === p.id)?.text, p.text);
  assert.deepEqual(after.slice(0, before.length).map((p) => p.id), before.map((p) => p.id));
});

test("an event that changes nothing returns the same array", () => {
  const parts = applyEvents([], TURN);
  assert.equal(applyEvent(parts, ev.update("nobody", { status: "done" })), parts);
  assert.equal(applyEvent(parts, ev.delta("m1:text", "text", "")), parts);
});

test("a known part's fields are added where it is; its kind stays", () => {
  const parts = applyEvents([], [...TURN, ev.part({ id: "c1", kind: "text", note: "x" })]);
  assert.equal(parts[3].kind, "tool");
  assert.equal(parts[3].note, "x");
  assert.equal(parts.length, 8);
});

test("the server's part takes the place of the page's own message of the same text", () => {
  let parts = addLocal([], { kind: "user", text: "hello " });
  assert.equal(parts[0].local, true);
  parts = applyEvent(parts, ev.part({ id: "u9", kind: "user", text: "hello" }));
  assert.deepEqual(parts, [{ id: "u9", kind: "user", text: "hello" }]);
});

test("the stored history settles onto what streamed with nothing moved", () => {
  const live = applyEvents(addLocal([], { kind: "user", text: "draw her again" }), TURN);
  const saved = applyEvents([], TURN);
  const settled = settle(live, saved);
  assert.deepEqual(settled, saved);
  // unchanged parts keep the objects shown, so a renderer keyed by id redraws nothing
  for (const p of settled) assert.equal(p, live.find((q) => q.id === p.id));
});

test("settling keeps a local part the history doesn't hold, after the part it followed", () => {
  let live = applyEvents([], TURN.slice(0, 5));
  live = addLocal(live, { kind: "error", text: "the turn failed" });
  const saved = applyEvents([], TURN.slice(0, 5));
  const settled = settle(live, saved);
  assert.deepEqual(settled.map((p) => p.kind), ["user", "reasoning", "text", "error"]);
  // and a later history with more in it puts the newer parts after the shown ones they follow
  const more = applyEvents([], [...TURN.slice(0, 5), ev.part({ id: "u2", kind: "user", text: "again" })]);
  assert.deepEqual(settle(settled, more).map((p) => p.id).slice(0, 4), ["u1", "m1:reasoning", "m1:text", settled[3].id]);
});

test("a local message the history now holds gives way to the saved one", () => {
  const live = addLocal(applyEvents([], TURN), { kind: "user", text: "and again" });
  const saved = applyEvents([], [...TURN, ev.part({ id: "u2", kind: "user", text: "and again" })]);
  const settled = settle(live, saved);
  assert.deepEqual(settled.map((p) => p.id), saved.map((p) => p.id));
});

test("parseEvent reads an event object or its JSON text, and nothing else", () => {
  assert.deepEqual(parseEvent('{"event":"delta","id":"a","kind":"text","text":"x"}'), ev.delta("a", "text", "x"));
  assert.deepEqual(parseEvent(ev.update("a", { status: "done" })), ev.update("a", { status: "done" }));
  assert.equal(parseEvent("plain words"), null);
  assert.equal(parseEvent('"a string"'), null);
  assert.equal(parseEvent({ event: "part", part: { kind: "text" } }), null);
  assert.equal(parseEvent({ event: "mystery" }), null);
});
