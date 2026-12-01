import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { decide, readResolve, readSuggest, resolveQuestion, suggestQuestion, trimmed } from "../src/contract.js";
import { createState, snapshot, step } from "../src/session.js";

const cases = (name) => readFileSync(new URL(`../spec/cases/${name}.jsonl`, import.meta.url), "utf8").trim().split("\n").map((line) => JSON.parse(line));
const asked = (make) => { try { return { question: make() }; } catch (error) { return { refused: error.message.replace("not a question: ", "") }; } };

// a long body is written as pieces and how often each is repeated
const raw = (x) => (typeof x === "string" ? x : x.map(([piece, times]) => piece.repeat(times)).join(""));

const READ = {
  suggest: (c) => readSuggest(c.status, raw(c.raw)),
  resolve: (c) => readResolve(c.status, raw(c.raw)),
  decide: (c) => decide(c.answer, c.hows),
  trimmed: (c) => ({ text: trimmed(c.args.text) }),
  suggest_question: (c) => asked(() => suggestQuestion(c.args.text, c.args)),
  resolve_question: (c) => asked(() => resolveQuestion(c.args.text, c.args)),
};

for (const c of cases("contract")) test(`contract: ${c.case}`, () => assert.deepEqual(READ[c.read](c), c.expect));

for (const c of cases("session")) test(`session: ${c.case}`, () => {
  let state = createState(c.sources), effects;
  for (const [i, s] of c.steps.entries()) {
    [state, effects] = step(state, s.event, s.at);
    assert.deepEqual(effects, s.effects, `effects of step ${i}`);
    if (s.snapshot) assert.deepEqual(snapshot(state), s.snapshot, `snapshot after step ${i}`);
  }
});

// a body is read alike from its bytes, which are what a transport has; what only bytes can hold is in no case
const utf8 = (s) => new TextEncoder().encode(s);
for (const c of cases("contract").filter((each) => (each.read === "suggest" || each.read === "resolve") && raw(each.raw).isWellFormed())) {
  test(`contract, from bytes: ${c.case}`, () => assert.deepEqual((c.read === "suggest" ? readSuggest : readResolve)(c.status, utf8(raw(c.raw))), c.expect));
}
for (const read of [readSuggest, readResolve]) test(`${read.name}: what is not UTF-8, or begins with a byte order mark, is not JSON`, () => {
  const good = utf8('{"v":1,"searched":"all","outcome":"none","rows":[],"z":"x"}');
  assert.ok("answer" in read(200, good));
  assert.deepEqual(read(200, good.with(good.lastIndexOf(0x78), 0xff)), { failure: { code: "not_json" } });
  assert.deepEqual(read(200, Uint8Array.of(0xef, 0xbb, 0xbf, ...good)), { failure: { code: "not_json" } });
});
