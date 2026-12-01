import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { gzipSync } from "node:zlib";
import { bundle } from "../build.js";

test("the one file is what the sources make", () => assert.equal(readFileSync(new URL("../picker.bundle.js", import.meta.url), "utf8"), bundle()));

test("the one file imports nothing and exports every part's names", async () => {
  assert.doesNotMatch(bundle(), /^import |import\(["'`]/m);
  const one = await import("../picker.bundle.js");
  for (const name of ["contract", "session", "picker"]) for (const key of Object.keys(await import(`../src/${name}.js`))) assert.ok(key in one, key);
});

test("layers are separate: the contract imports nothing, the session only the contract, and neither touches a page", () => {
  const imports = (name) => [...readFileSync(new URL(`../src/${name}.js`, import.meta.url), "utf8").matchAll(/^import .* from "(.*)";/gm)].map((m) => m[1]);
  assert.deepEqual(imports("contract"), []);
  assert.deepEqual(imports("session"), ["./contract.js"]);
  assert.deepEqual(imports("picker"), ["./contract.js", "./session.js"]);
  for (const name of ["contract", "session"]) assert.doesNotMatch(readFileSync(new URL(`../src/${name}.js`, import.meta.url), "utf8"), /\b(document|window|fetch|setTimeout|performance)\b/);
});

test("the one file is within its budget, compressed", () => {
  const size = gzipSync(bundle(), { level: 9 }).length;
  assert.ok(size <= 12_000, `${size} bytes; docs/suggest-requirements.md N3 allows 12 KB`);
});

test("the README's words never say there is nothing but where everything was looked at", () => {
  const readme = readFileSync(new URL("../README.md", import.meta.url), "utf8");
  const say = new Function(`return ${/  say: (\(facts, rows\) => \{.*?\n  \}),\n/s.exec(readme)[1]}`)();
  const said = (source, rows = []) => say({ sources: [{ failed: null, searched: "all", ...source }] }, rows);
  assert.equal(said({}), "No artists found");
  for (const other of [{ failed: "unavailable", searched: undefined }, { searched: "some" }, { searched: "skipped" }]) assert.doesNotMatch(said(other), /No artists/);
  assert.equal(said({}, [1, 2]), "2 artists");
});

test("every name a part exports has a caller, here or recorded in docs/suggest-design.md section 6", async () => {
  const WAITS = ["resolveQuestion", "readResolve", "decide"]; // for the resolver of the acceptance, section 5 of the requirements
  const source = (name) => readFileSync(new URL(`../src/${name}.js`, import.meta.url), "utf8");
  for (const name of ["contract", "session"]) for (const key of Object.keys(await import(`../src/${name}.js`))) {
    const others = ["contract", "session", "picker"].filter((each) => each !== name);
    assert.ok(WAITS.includes(key) || others.some((each) => new RegExp(`\\b${key}\\(|import .*\\b${key}\\b`).test(source(each))), `${name}: ${key}`);
  }
});

test("the one file changes with what it does, and not with the family's version", () => {
  const { version } = JSON.parse(readFileSync(new URL("../package.json", import.meta.url), "utf8"));
  assert.match(bundle(), /^\/\/ @3tears\/web-suggest: contract 1, session 1 /);
  assert.ok(!bundle().includes(version));
});
