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
