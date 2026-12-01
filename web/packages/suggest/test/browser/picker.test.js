import test, { after, before } from "node:test";
import assert from "node:assert/strict";
import { chromium, firefox } from "playwright";
import { open, serve } from "./page.js";
import { SCENARIOS } from "./scenarios.js";

// A machine without an engine skips it, with the launch error. THREETEARS_REQUIRE_CHROMIUM=1 (CI) fails instead for
// Chromium; Firefox is run where it is installed.
for (const engine of [chromium, firefox]) {
  const name = engine.name();
  let browser, site, missing = "";
  before(async () => {
    site = await serve();
    try { browser = await engine.launch(name === "chromium" ? { args: ["--disable-dev-shm-usage"] } : {}); } catch (e) {
      if (name === "chromium" && process.env.THREETEARS_REQUIRE_CHROMIUM === "1") throw e;
      missing = `headless ${name} cannot launch: ${String(e).split("\n")[0]}`;
    }
  });
  after(async () => { await browser?.close(); await site?.close(); });

  for (const [scenario, { o, context, only, run }] of Object.entries(SCENARIOS)) {
    if (only !== undefined && only !== name) continue;
    test(`${name}: ${scenario}`, async (t) => {
      if (missing) return t.skip(missing);
      const page = await open(browser, site.url, o, context);
      try { await run(page); assert.deepEqual(page.errors, []); } finally { await page.ctx.close(); }
    });
  }

  test(`${name}: with no script the form is a form`, async (t) => {
    if (missing) return t.skip(missing);
    const ctx = await browser.newContext({ javaScriptEnabled: false }), page = await ctx.newPage();
    await page.goto(site.url); await page.fill("#a", "ma"); await page.press("#a", "Enter"); await page.waitForURL("**/done**"); assert.match(page.url(), /q=ma$/); await ctx.close();
  });

  test(`${name}: nothing typed is in anything the server was asked for`, async (t) => {
    if (missing) return t.skip(missing);
    assert.deepEqual(site.seen.filter((x) => /secret/.test(x)), []);
  });
}
