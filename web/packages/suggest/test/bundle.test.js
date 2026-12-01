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
