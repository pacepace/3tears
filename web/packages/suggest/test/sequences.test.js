// What must hold of any order of events: a driver in real time, its clock jumping, timers firing early and late, answers
// late. Each rule here is also knocked out, and the same sequences must then break something, so a check that could not
// fail is seen. Seeded, so a failure is the same on every machine.
import test from "node:test";
import assert from "node:assert/strict";
import { createState, snapshot, step } from "../src/session.js";

const SOURCES = [{ name: "a", wait: 200, least: 1, give_up: 3000 }, { name: "b", wait: 80, least: 1, give_up: 900, keep: true }];
const random = (seed) => () => { seed = (seed + 0x6d2b79f5) | 0; let t = Math.imul(seed ^ (seed >>> 15), 1 | seed); t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t; return ((t ^ (t >>> 14)) >>> 0) / 4294967296; };

/** @param {(state: any, event: any, at: number) => [any, any[]]} move */
function broken(move, runs = 1500) {
  const bad = { stuck: 0, two_out: 0, of_another_text: 0, before_its_time: 0, after_a_stop: 0, number_again: 0, not_cancelled: 0, sent_late: 0 };
  for (let run = 0; run < runs; run += 1) {
    const r = random(run + 1), pick = (xs) => xs[Math.floor(r() * xs.length)];
    let state = createState(SOURCES), real = 0, jump = Math.floor(r() * 1e7), timer = null;
    const live = new Map(), seen = new Set(), notBefore = new Map();
    let stopped = false, changed = 0, typed = null;
    const all = () => [...live].flatMap(([name, n]) => (n === null ? [] : [[name, n]]));
    const go = (event) => {
      let effects;
      [state, effects] = move(state, event, Math.floor(real) + jump);
      for (const f of effects) {
        if (f.do === "send") {
          if (seen.has(f.number)) bad.number_again += 1;
          seen.add(f.number);
          if (live.get(f.source)) bad.two_out += 1;
          live.set(f.source, f.number);
          if (real + 1 < (notBefore.get(f.source) ?? -Infinity)) bad.before_its_time += 1;
          if (stopped) bad.after_a_stop += 1;
          if (real > changed + 20_000) bad.sent_late += 1;
        } else if (f.do === "cancel") { if (live.get(f.source) === f.number) live.set(f.source, null); } else timer = real + f.ms;
      }
      state.held.forEach((h, i) => { const n = SOURCES[i].name; if (live.get(n) && h.out !== live.get(n) && event.type !== "answered" && event.type !== "failed") bad.not_cancelled += 1; });
    };
    for (let k = 0; k < 4 + r() * 12; k += 1) {
      real += r() * 450;
      if (r() < 0.15) jump -= Math.floor(r() * 4e6);
      const x = r();
      if (x < 0.42) { stopped = false; changed = real; typed = pick(["a", "b", "c", "d"]); go({ type: "ask", text: typed }); }
      else if (x < 0.54) { stopped = true; go({ type: "stop" }); if (r() < 0.6 && typed !== null) go({ type: "ask", text: typed }); }
      else if (x < 0.62) { stopped = false; changed = real; go({ type: "open" }); }
      else if (all().length > 0 && x < 0.82) { const [s, n] = pick(all()); live.set(s, null); go({ type: "answered", source: s, number: n, answer: { rows: [{ id: `${n}`, label: [["x", false]], match: "exact" }], searched: "all", more: "unknown" } }); }
      else if (seen.size > 0) {
        const n = pick([...seen]), s = pick(["a", "b"]), ms = Math.floor(r() * 1500) + 1;
        if (live.get(s) === n) live.set(s, null);
        notBefore.set(s, Math.max(notBefore.get(s) ?? 0, Math.floor(real) + ms));
        go({ type: "failed", source: s, number: n, code: "throttled", retry_after_ms: ms });
      }
      for (let w = 0; w < 4 && timer !== null && timer <= real + 3; w += 1) { timer = null; go({ type: "wake" }); }
      const rows = snapshot(state).sources;
      for (const [i, s] of rows.entries()) if (s.rows.length > 0 && !s.old && state.held[i].out !== null) bad.of_another_text += 1;
    }
    for (let w = 0; w < 60 && timer !== null; w += 1) { real = Math.max(real, timer) + r() * 3; timer = null; go({ type: "wake" }); }
    bad.stuck += state.held.some((h) => h.due !== null || h.out !== null) ? 1 : 0;
  }
  return bad;
}

test("whatever the order of events, nothing is stuck, doubled, early, stale or uncancelled", () => {
  assert.deepEqual(broken(step), { stuck: 0, two_out: 0, of_another_text: 0, before_its_time: 0, after_a_stop: 0, number_again: 0, not_cancelled: 0, sent_late: 0 });
});

/** Each is the session with one rule broken, as a wrapper, and what the sequences must then find. @type {[string, string, any][]} */
const KNOCKED_OUT = [
  ["a wake_in only when it changes", "stuck", () => { let last = null; return (s, e, t) => { const [n, fx] = step(s, e, t); const w = fx.find((f) => f.do === "wake_in"); const same = w && n.last !== undefined && last === (n.last + w.ms); last = w ? n.last + w.ms : null; return [n, same ? fx.filter((f) => f !== w) : fx]; }; }],
  ["no offset for a clock set back", "stuck", () => (s, e, t) => step({ ...s, offset: 0 }, e, s.last === null ? t : Math.max(t, s.last))],
  ["a stop that forgets the text", "after_a_stop", () => (s, e, t) => { const [n, fx] = step(s, e, t); return [e.type === "stop" ? { ...n, question: n.question && { ...n.question, text: `${n.question.text}!` } } : n, fx]; }],
  ["a time to come back forgotten at a stop", "before_its_time", () => (s, e, t) => { const [n, fx] = step(s, e, t); return [e.type === "stop" ? { ...n, held: n.held.map((h) => ({ ...h, not_before: null })) } : n, fx]; }],
  ["a time to come back heard only from the live number", "before_its_time", () => (s, e, t) => (e.type === "failed" && !s.held.some((h, i) => s.sources[i].name === e.source && h.out === e.number) ? step(s, { ...e, retry_after_ms: 0 }, t) : step(s, e, t))],
  ["numbers that start again at a stop", "number_again", () => (s, e, t) => { const [n, fx] = step(s, e, t); return [e.type === "stop" ? { ...n, number: 0 } : n, fx]; }],
  ["no cancel when the text changes", "not_cancelled", () => (s, e, t) => { const [n, fx] = step(s, e, t); return [n, e.type === "ask" ? fx.filter((f) => f.do !== "cancel") : fx]; }],
  ["no cancel at giving up", "not_cancelled", () => (s, e, t) => { const [n, fx] = step(s, e, t); return [n, e.type === "wake" ? fx.filter((f) => f.do !== "cancel") : fx]; }],
  ["rows that stay when the text changes", "of_another_text", () => (s, e, t) => { const [n, fx] = step(s, e, t); return [e.type === "ask" ? { ...n, held: n.held.map((h, i) => ({ ...h, rows: s.held[i].rows, old: false })) } : n, fx]; }],
];
for (const [name, finds, make] of KNOCKED_OUT) test(`the sequences find ${name}`, () => assert.ok(broken(make(), 1500)[finds] > 0, finds));

test("a state keeps its own copy of what an event carried", () => {
  const context = { t: [1] }, answer = { rows: [{ id: "1", label: [["x", false]], match: "exact" }], searched: "all", more: "unknown" };
  let [s] = step(createState(SOURCES.slice(0, 1)), { type: "ask", text: "m", context }, 0);
  context.t.push(2);
  assert.deepEqual(step(s, { type: "ask", text: "m", context: { t: [1] } }, 10)[1], [{ do: "wake_in", ms: 190 }]);
  [s] = step(s, { type: "wake" }, 200);
  [s] = step(s, { type: "answered", source: "a", number: 1, answer }, 210);
  answer.rows.length = 0;
  assert.equal(snapshot(s).sources[0].rows.length, 1);
});
