// A page for the picker's browser tests: the one file as a host vendors it, under a policy that allows nothing but the
// page's own origin, and a form that works with no script. Every answer is held until a test gives it.
import { createServer } from "node:http";
import { readFileSync } from "node:fs";

const BUNDLE = readFileSync(new URL("../../picker.bundle.js", import.meta.url), "utf8");
const POLICY = "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; form-action 'self'; base-uri 'none'";
const PAGE = `<!doctype html><html lang=en><head><meta charset=utf-8><meta name=viewport content="width=device-width"><title>t</title>
<script type=module src=/boot.js></script></head><body><form id=f action=/done><label>Name <input id=a name=q></label> <button id=go>Go</button></form>
<p><input id=other></p><p id=picked></p></body></html>`;
const BOOT = `import { attach, post } from "/picker.js";
const q = new URLSearchParams(location.search), o = JSON.parse(q.get("o") ?? "{}");
const take = (id, more = {}) => attach(document.getElementById(id), { label: "Names", say: (facts, rows) => rows.length + " names. ",
  sources: (o.sources ?? ["a"]).map((name) => ({ name, ask: post("/suggest/" + name), wait: 40, quiet: o.quiet ?? null, ...o.source })),
  onChoose: (row) => { document.getElementById("picked").textContent = row.source + ":" + row.id; }, ...o.options, ...(o.take ? { limit: o.take.limit, context: () => ({ in: o.take.within }) } : {}), ...more,
  onFacts: (facts) => { window.told = (window.told ?? 0) + 1; more.onFacts?.(facts); } });
window.p = take("a"); window.take = take; if (o.two) window.p2 = take("other");
if (o.hold) document.getElementById("f").addEventListener("submit", (e) => e.preventDefault());`;

/** @param {(source: string) => string} [change] what to change of the one file, for a rule knocked out */
export async function serve(change = (s) => s) {
  const seen = [];
  const server = createServer((request, response) => {
    seen.push(`${request.method} ${request.url}`);
    const path = new URL(request.url, "http://x").pathname;
    const found = { "/": [PAGE, "text/html; charset=utf-8"], "/boot.js": [BOOT, "text/javascript"], "/picker.js": [change(BUNDLE), "text/javascript"], "/done": ["done", "text/html"] }[path];
    response.writeHead(found ? 200 : 404, { "content-type": found?.[1] ?? "text/plain", "content-security-policy": POLICY, "cache-control": "no-store" });
    response.end(found?.[0] ?? "");
  });
  await new Promise((ready) => server.listen(0, "127.0.0.1", ready));
  return { url: `http://127.0.0.1:${server.address().port}`, seen, close: () => new Promise((done) => { server.closeAllConnections(); server.close(done); }) };
}

/** One test's page, with the questions it has asked and what to answer them with. */
export async function open(browser, url, o = {}, context = {}) {
  const ctx = await browser.newContext(context);
  const page = await ctx.newPage();
  page.setDefaultTimeout(2500);
  const errors = [];
  page.on("pageerror", (e) => errors.push(String(e)));
  const asked = [];
  await page.route("**/suggest/**", (route) => { asked.push({ source: route.request().url().split("/").pop(), method: route.request().method(), url: route.request().url(), question: JSON.parse(route.request().postData()), route }); });
  await page.goto(`${url}/?o=${encodeURIComponent(JSON.stringify(o))}`);
  await page.waitForFunction(() => window.p);
  // An answer given, then waited for until the picker has taken it: its draw tells the app what there is (onFacts,
  // counted by the page), where a fixed wait was a guess a slow runner lost (a row not yet drawn when the next key
  // came, 2026-12-20). An answer to a question already cancelled is taken by nothing: its fulfil fails, or nothing
  // is told, and the wait ends at its bound. Then the old 40 ms, which scenarios timed after an answer still count on.
  const settled = async (give) => {
    const before = await page.evaluate(() => window.told ?? 0);
    const given = await give().then(() => true, () => false);
    if (given) await page.waitForFunction((n) => (window.told ?? 0) > n, before, { timeout: 1000 }).catch(() => {});
    await page.waitForTimeout(40);
  };
  const until = async (n) => { for (let i = 0; i < 150 && asked.length < n; i += 1) await page.waitForTimeout(10); if (asked.length < n) throw new Error(`asked ${asked.length}, not ${n}`); };
  return {
    page, ctx, asked, errors, until,
    answer: async (which, ids = ["one", "two"], extra = {}) => {
      const a = typeof which === "number" ? asked[which] : asked.findLast((x) => x.source === which);
      await settled(() => a.route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ v: 1, searched: "all", rows: ids.map((id) => ({ id, label: [[id, false]] })), ...extra }) }));
    },
    reply: async (which, r) => { await settled(() => asked[which].route.fulfill(r)); },
    type: async (text) => { await page.focus("#a"); await page.keyboard.type(text); },
    key: (k) => page.keyboard.press(k),
    quiet: (ms = 150) => page.waitForTimeout(ms),
    shown: () => page.$$eval("#a", () => [...document.querySelectorAll("[role=listbox]:not([hidden]) [role=option]")].map((x) => x.querySelector("[data-suggest=label]").textContent)),
    lit: () => page.$eval("#a", (i) => { const x = document.getElementById(i.getAttribute("aria-activedescendant")); return x ? x.querySelector("[data-suggest=label]").textContent : null; }),
    picked: () => page.textContent("#picked"),
    said: () => page.$eval("[data-suggest=live]", (x) => x.textContent),
    box: (selector, n = 0) => page.locator(selector).nth(n).boundingBox(),
    down: async (b) => { await page.mouse.move(b.x + 6, b.y + 6); await page.mouse.down(); },
    up: () => page.mouse.up(),
    submitted: () => page.waitForURL("**/done**"),
  };
}
