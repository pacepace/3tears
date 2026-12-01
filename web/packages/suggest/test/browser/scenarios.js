// What a person does, and what must come of it. Each runs in every engine named (both unless said), and each rule is
// knocked out of the one file by knockouts.test.js, where the scenarios it names must then fail.
import assert from "node:assert/strict";

/** @type {Record<string, {o?: object, context?: object, only?: string, run: (t: any) => Promise<void>}>} */
export const SCENARIOS = {};
const it = (name, run, more = {}) => { SCENARIOS[name] = { run, ...more }; };
const eq = assert.deepEqual;
const TWO = { o: { sources: ["a", "b"] } };
const TOUCH = { context: { hasTouch: true, isMobile: true, viewport: { width: 390, height: 800 } }, only: "chromium" };

it("a highlighted row is not chosen after the text changes", async (t) => {
  await t.type("ma"); await t.until(1); await t.answer(0); await t.key("ArrowDown"); eq(await t.lit(), "one");
  await t.page.keyboard.type("r"); eq(await t.lit(), null); await t.key("Enter"); await t.submitted(); assert.match(t.page.url(), /q=mar$/);
});
it("a row of an earlier text is shown, and cannot be reached or pressed", async (t) => {
  await t.type("ma"); await t.until(1); await t.answer(0); await t.page.keyboard.type("r"); await t.quiet(30); eq(await t.shown(), ["one", "two"]);
  eq(await t.page.locator("[role=option][aria-disabled=true]").count(), 2); await t.key("ArrowDown"); eq(await t.lit(), null);
  const b = await t.box("[role=option]"); await t.down(b); await t.up(); await t.quiet(40); eq(await t.picked(), "");
});
it("an answer waits while a row is highlighted, and Enter chooses what was seen", async (t) => {
  await t.type("ma"); await t.until(2); await t.answer("b", ["one", "two"]); await t.key("ArrowDown"); await t.answer("a", ["first"]);
  eq(await t.shown(), ["one", "two"]); await t.key("Enter"); eq(await t.picked(), "b:one");
}, TWO);
it("a row the waiting answer lacks is still the one Enter chooses", async (t) => {
  await t.type("ma"); await t.until(1); await t.answer(0, ["gone", "stays"]); await t.key("ArrowDown");
  await t.page.evaluate(() => window.p.forget()); eq(await t.lit(), "gone"); await t.key("Enter"); eq(await t.picked(), "a:gone");
});
it("what waited is drawn when the highlight returns to the box, and announced once", async (t) => {
  await t.type("ma"); await t.until(3); await t.answer("a", ["one"]); await t.answer("b", ["two"]); eq(await t.said(), "");
  await t.key("ArrowDown"); await t.answer("c", ["six"]); eq(await t.shown(), ["one", "two"]);
  await t.page.evaluate(() => { window.heard = []; new MutationObserver(() => window.heard.push(document.querySelector("[data-suggest=live]").textContent)).observe(document.querySelector("[data-suggest=live]"), { childList: true }); });
  await t.key("ArrowDown"); await t.key("ArrowDown"); await t.quiet(60); eq(await t.lit(), null); eq(await t.shown(), ["one", "two", "six"]);
  eq((await t.page.evaluate(() => window.heard)).filter((x) => x !== ""), ["3 names. "]);
}, { o: { sources: ["a", "b", "c"] } });
it("a row under a press is the one that is chosen", async (t) => {
  await t.type("ma"); await t.until(2); await t.answer("b", ["one"]); await t.down(await t.box("[role=option]")); await t.answer("a", ["first", "second"]);
  await t.up(); await t.quiet(60); eq(await t.picked(), "b:one");
}, TWO);
it("a press that ends on another row chooses nothing, and the list goes on", async (t) => {
  await t.type("ma"); await t.until(2); await t.answer("a", ["one", "two"]); const [x, y] = [await t.box("[role=option]", 0), await t.box("[role=option]", 1)];
  await t.down(x); await t.page.mouse.move(y.x + 6, y.y + 6); await t.answer("b", ["three"]); eq(await t.shown(), ["one", "two"]); await t.up(); await t.quiet(60);
  eq(await t.picked(), ""); eq(await t.shown(), ["one", "two", "three"]);
}, TWO);
it("a press that is cancelled does not freeze the list", async (t) => {
  await t.type("ma"); await t.until(2); await t.answer("a", ["one"]); await t.down(await t.box("[role=option]")); await t.answer("b", ["two"]); eq(await t.shown(), ["one"]);
  await t.page.evaluate(() => document.dispatchEvent(new PointerEvent("pointercancel"))); await t.quiet(30); eq(await t.shown(), ["one", "two"]);
}, TWO);
it("a press below an open list lands where it was aimed", async (t) => {
  await t.type("ma"); await t.until(1); await t.answer(0, ["one", "two", "three"]); await t.down(await t.box("#go")); await t.quiet(60); await t.up(); await t.submitted();
});
it("a press elsewhere closes the list after it, not under it", async (t) => {
  await t.type("ma"); await t.until(1); await t.answer(0); await t.down(await t.box("#other")); await t.quiet(50); eq(await t.shown(), ["one", "two"]); await t.up(); await t.quiet(60); eq(await t.shown(), []);
});
it("a press that becomes a long one still closes the list", async (t) => {
  await t.type("ma"); await t.until(1); await t.answer(0); await t.page.evaluate(() => document.getElementById("other").dispatchEvent(new PointerEvent("pointerdown", { bubbles: true })));
  await t.quiet(30); eq(await t.shown(), ["one", "two"]); await t.page.evaluate(() => document.dispatchEvent(new PointerEvent("pointerup", { bubbles: true }))); await t.quiet(650); eq(await t.shown(), []);
});
it("Escape closes the list, and a late answer does not open it", async (t) => {
  await t.type("ma"); await t.until(1); await t.answer(0); await t.page.keyboard.type("r"); await t.until(2); await t.key("Escape"); eq(await t.shown(), []);
  await t.answer(1, ["late"]); eq(await t.shown(), []); await t.key("Enter"); await t.submitted();
});
it("Escape with the list open closes it and is the picker's alone; closed, with nothing waiting, it is the browser's", async (t) => {
  await t.page.evaluate(() => { window.mine = []; addEventListener("keydown", (e) => window.mine.push(e.defaultPrevented)); });
  await t.type("ma"); await t.until(1); await t.answer(0); await t.page.evaluate(() => { window.mine = []; }); await t.key("Escape"); eq(await t.shown(), []); await t.key("Escape"); eq(await t.page.evaluate(() => window.mine), [true, false]);
});
it("a click that began on another row chooses nothing", async (t) => {
  await t.type("ma"); await t.until(1); await t.answer(0); await t.page.evaluate(() => { const [x, y] = document.querySelectorAll("[role=option]"); x.dispatchEvent(new PointerEvent("pointerdown", { bubbles: true })); y.dispatchEvent(new MouseEvent("click", { bubbles: true })); });
  await t.quiet(40); eq(await t.picked(), "");
});
it("a press on the list keeps the box's focus", async (t) => { await t.type("ma"); await t.until(1); await t.answer(0); await t.down(await t.box("[role=option]")); eq(await t.page.evaluate(() => document.activeElement.id), "a"); await t.up(); });
it("a box without focus says nothing", async (t) => { await t.type("ma"); await t.until(1); await t.page.evaluate(() => document.getElementById("a").blur()); await t.answer(0); eq(await t.said(), ""); eq(await t.shown(), ["one", "two"]); });
it("a closed picker's keys are the browser's", async (t) => { await t.page.evaluate(() => window.p.close()); eq(await t.page.evaluate(() => document.getElementById("a").dispatchEvent(new KeyboardEvent("keydown", { key: "ArrowDown", bubbles: true, cancelable: true }))), true); });
it("Escape while a question waits ends it, so its answer opens nothing", async (t) => {
  await t.type("ma"); await t.until(1); await t.key("Escape"); await t.answer(0); await t.quiet(); eq(await t.shown(), []);
});
it("an arrow after Escape asks the same text again", async (t) => {
  await t.type("ma"); await t.until(1); await t.answer(0); await t.key("Escape"); await t.key("ArrowDown"); await t.until(2); await t.answer(1, ["again"]); eq(await t.shown(), ["again"]);
});
it("a submit sends no later question", async (t) => {
  await t.type("ma"); await t.key("Enter"); await t.quiet(400); eq(t.asked.length, 0);
}, { o: { hold: true, source: { wait: 150 } } });
it("a choice cancels what is out and asks nothing more", async (t) => {
  await t.type("ma"); await t.until(2); await t.answer("a", ["one"]); await t.key("ArrowDown"); await t.key("Enter"); await t.quiet(); eq(await t.picked(), "a:one"); eq(await t.shown(), []);
  await t.answer("b", ["two"]); eq(await t.shown(), []); eq(t.asked.length, 2);
}, TWO);
it("Enter with nothing highlighted is the form's", async (t) => { await t.type("ma"); await t.until(1); await t.answer(0); await t.key("Enter"); await t.submitted(); assert.match(t.page.url(), /q=ma$/); });
it("Tab leaves, and closes the list", async (t) => {
  await t.type("ma"); await t.until(1); await t.answer(0); await t.key("ArrowDown"); await t.key("Tab"); await t.quiet(30); eq(await t.shown(), []); eq(await t.picked(), "");
});
it("Tab chooses where the app says so", async (t) => { await t.type("ma"); await t.until(1); await t.answer(0); await t.key("ArrowDown"); await t.key("Tab"); eq(await t.picked(), "a:one"); }, { o: { options: { tabChooses: true } } });
it("the first row is highlighted where the app says so, and an approximate one never", async (t) => {
  await t.type("ma"); await t.until(1); await t.answer(0); eq(await t.lit(), "one"); await t.page.keyboard.type("r"); await t.until(2);
  await t.answer(1, [], { rows: [{ id: "x", label: [["near", false]], match: "approximate" }] }); eq(await t.shown(), ["near"]); eq(await t.lit(), null);
}, { o: { options: { first: true } } });
it("an arrow past the end goes to the box, and the other end where the app says so", async (t) => {
  await t.type("ma"); await t.until(1); await t.answer(0); await t.key("ArrowDown"); await t.key("ArrowDown"); eq(await t.lit(), "two"); await t.key("ArrowDown"); eq(await t.lit(), null); await t.key("ArrowUp"); eq(await t.lit(), "two");
});
it("an arrow past the end goes to the other end where the app says so", async (t) => {
  await t.type("ma"); await t.until(1); await t.answer(0); await t.key("ArrowUp"); eq(await t.lit(), "two"); await t.key("ArrowDown"); eq(await t.lit(), "one");
}, { o: { options: { wrap: true } } });
it("focus going elsewhere closes the list", async (t) => { await t.type("ma"); await t.until(1); await t.answer(0); await t.page.focus("#other"); await t.quiet(40); eq(await t.shown(), []); });
it("a blur that only puts the keyboard away keeps the list", async (t) => { await t.type("ma"); await t.until(1); await t.answer(0); await t.page.evaluate(() => document.getElementById("a").blur()); await t.quiet(60); eq(await t.shown(), ["one", "two"]); });
it("text being composed is asked", async (t) => {
  await t.page.focus("#a"); await t.page.evaluate(() => { const i = document.getElementById("a"); i.dispatchEvent(new CompositionEvent("compositionstart")); i.value = "mat"; i.dispatchEvent(new InputEvent("input", { bubbles: true, isComposing: true })); });
  await t.until(1); eq(t.asked[0].question.text, "mat");
});
it("where an app turns that off, what a composition leaves is asked", async (t) => {
  await t.page.focus("#a"); await t.page.evaluate(() => { const i = document.getElementById("a"); i.dispatchEvent(new CompositionEvent("compositionstart")); i.value = "ni"; i.dispatchEvent(new InputEvent("input", { bubbles: true, isComposing: true })); });
  await t.quiet(); eq(t.asked.length, 0); await t.page.evaluate(() => { const i = document.getElementById("a"); i.value = "日"; i.dispatchEvent(new CompositionEvent("compositionend")); }); await t.until(1); eq(t.asked[0].question.text, "日");
}, { o: { options: { composing: false } } });
it("keys while composing move and choose nothing", async (t) => {
  await t.type("ma"); await t.until(1); await t.answer(0);
  await t.page.evaluate(() => { const i = document.getElementById("a"); i.dispatchEvent(new CompositionEvent("compositionstart")); for (const key of ["ArrowDown", "Enter", "Escape"]) i.dispatchEvent(new KeyboardEvent("keydown", { key, bubbles: true, cancelable: true })); });
  eq(await t.lit(), null); eq(await t.shown(), ["one", "two"]); eq(await t.picked(), "");
});
it("the key that ends a composition after it has ended does nothing", async (t) => {
  await t.type("ma"); await t.until(1); await t.answer(0); await t.key("ArrowDown");
  await t.page.evaluate(() => document.getElementById("a").dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", keyCode: 229, bubbles: true, cancelable: true }))); eq(await t.picked(), "");
});
it("nothing is announced while composing, and once when it ends", async (t) => {
  await t.page.focus("#a"); await t.page.evaluate(() => { const i = document.getElementById("a"); i.dispatchEvent(new CompositionEvent("compositionstart")); i.value = "mat"; i.dispatchEvent(new InputEvent("input", { bubbles: true, isComposing: true })); });
  await t.until(1); await t.answer(0); eq(await t.said(), ""); await t.page.evaluate(() => document.getElementById("a").dispatchEvent(new CompositionEvent("compositionend"))); eq(await t.said(), "2 names. ");
});
it("a composition that ends after Escape with the text it had asks nothing", async (t) => {
  await t.type("ma"); await t.until(1); await t.answer(0); await t.key("Escape"); await t.page.evaluate(() => document.getElementById("a").dispatchEvent(new CompositionEvent("compositionend"))); await t.quiet(200); eq(t.asked.length, 1); eq(await t.shown(), []);
});
it("a word held in composition by the input method is asked before any space", async (t) => {
  await t.page.focus("#a"); await (await t.ctx.newCDPSession(t.page)).send("Input.imeSetComposition", { text: "mat", selectionStart: 3, selectionEnd: 3 }); await t.until(1); eq(t.asked[0].question.text, "mat");
}, { only: "chromium" });
it("nothing is announced while a question is out", async (t) => { await t.type("ma"); await t.until(2); await t.answer("a", ["one"]); eq(await t.said(), ""); await t.answer("b", ["two"]); eq(await t.said(), "2 names. "); }, TWO);
it("no words are said of a text that was too short, and none of the picker's own ever", async (t) => {
  await t.type("ma"); await t.until(1); await t.answer(0, []); eq(await t.said(), "0 names. "); await t.key("Backspace"); await t.quiet(60); eq(await t.said(), "");
}, { o: { source: { least: 2 } } });
it("with no rows there is no list", async (t) => { await t.type("ma"); await t.until(1); await t.answer(0, []); eq(await t.page.$eval("[role=listbox]", (x) => x.hidden), true); eq(await t.page.getAttribute("#a", "aria-expanded"), "false"); });
it("what a screen reader is told", async (t) => {
  await t.type("ma"); await t.until(1); await t.answer(0, [], { rows: [{ id: "1", label: [["An", true], ["a", false]], detail: "1869", via: [["Annie", true]] }, { id: "2", label: [["Bo", false]] }] }); await t.key("ArrowDown");
  eq(await t.page.evaluate(() => {
    const i = document.getElementById("a"), l = document.getElementById(i.getAttribute("aria-controls")), o = document.getElementById(i.getAttribute("aria-activedescendant")), g = (n, a) => n.getAttribute(a);
    return { role: g(i, "role"), auto: g(i, "aria-autocomplete"), expanded: g(i, "aria-expanded"), list: g(l, "role"), name: g(l, "aria-label"), option: g(o, "role"), selected: [...l.children].map((x) => g(x, "aria-selected")), said: g(o, "aria-label"),
      inLabel: l.closest("label") !== null, dirs: [...o.children].map((x) => [x.dataset.suggest, x.dir]), pieces: [...o.children[0].children].map((x) => [x.textContent, x.dataset.suggest, x.dir]), focus: document.activeElement.id };
  }), { role: "combobox", auto: "list", expanded: "true", list: "listbox", name: "Names", option: "option", selected: ["true", "false"], said: "Ana, 1869", inLabel: false, dirs: [["label", "auto"], ["via", "auto"], ["detail", "auto"]], pieces: [["An", "hit", ""], ["a", "piece", ""]], focus: "a" });
});
it("a long list scrolls to the row and keeps the box's focus", async (t) => {
  await t.page.evaluate(() => { document.querySelector("[role=listbox]").style.cssText = "max-height:60px;overflow:auto"; }); await t.type("ma"); await t.until(1); await t.answer(0, Array.from({ length: 30 }, (_, i) => `n${i}`)); await t.key("ArrowUp");
  eq(await t.page.evaluate(() => { const l = document.querySelector("[role=listbox]"), o = l.lastChild; return [o.getBoundingClientRect().bottom <= l.getBoundingClientRect().bottom + 1, document.activeElement.id]; }), [true, "a"]);
});
it("a name holding markup is text", async (t) => { await t.type("ma"); await t.until(1); await t.answer(0, ["<img src=x onerror=alert(1)>"]); eq(await t.page.locator("[role=listbox] img").count(), 0); eq(await t.shown(), ["<img src=x onerror=alert(1)>"]); });
it("an id a row could not be given as an element is only a row's", async (t) => { await t.type("ma"); await t.until(1); await t.answer(0, ["a b", "a b"]); eq(await t.page.$$eval("[role=option]", (x) => [new Set(x.map((n) => n.id)).size, x.some((n) => /\s/.test(n.id))]), [2, false]); await t.key("ArrowDown"); await t.key("ArrowDown"); await t.key("Enter"); eq(await t.picked(), "a:a b"); });
it("questions are POSTed, and what was typed is in no address", async (t) => {
  await t.type("secret"); await t.until(1); await t.quiet(); for (const a of t.asked) { eq(a.method, "POST"); assert.doesNotMatch(a.url, /secret/); } eq(t.asked.at(-1).question, { v: 1, ask: "suggest", text: "secret", limit: 10, context: {} });
});
it("what a page says with a good status is a failure, and never nothing found", async (t) => {
  await t.type("ma"); await t.until(1); await t.reply(0, { status: 200, contentType: "text/html", body: "<html>sign in" }); eq(await t.page.evaluate(() => window.p.facts().sources[0].failed), "not_json"); eq(await t.said(), "0 names. ");
});
it("a body that is not UTF-8 is not JSON, and one too large is said to be", async (t) => {
  await t.type("ma"); await t.until(1); await t.reply(0, { status: 200, body: Buffer.concat([Buffer.from('{"v":1,"rows":[],"z":"'), Buffer.from([0xff]), Buffer.from('"}')]) }); eq(await t.page.evaluate(() => window.p.facts().sources[0].failed), "not_json");
  await t.page.keyboard.type("r"); await t.until(2); await t.reply(1, { status: 200, body: JSON.stringify({ v: 1, rows: [], z: "é".repeat(140000) }) }); await t.quiet(80); eq(await t.page.evaluate(() => window.p.facts().sources[0].failed), "too_large");
});
it("a source that throws is a failure, and the others go on", async (t) => {
  await t.page.evaluate(() => { window.p.close(); window.p = window.take("a"); }); await t.type("ma"); await t.until(1); await t.answer(0); eq(await t.shown(), ["one", "two"]); eq(t.errors, []);
});
it("a time to come back holds the next question", async (t) => {
  await t.type("ma"); await t.until(1); await t.reply(0, { status: 429, contentType: "application/json", body: '{"error":{"code":"throttled","retry_after_ms":700}}' }); await t.page.keyboard.type("r"); await t.quiet(300); eq(t.asked.length, 1); await t.until(2);
});
it("the first change is asked at once, and one soon after waits", async (t) => {
  await t.page.evaluate(() => { window.at = []; const f = window.fetch; window.fetch = (...a) => { window.at.push(performance.now()); return f(...a); }; document.getElementById("a").addEventListener("input", () => window.at.push(-performance.now())); });
  await t.type("m"); await t.until(1); const [typed, sent] = await t.page.evaluate(() => window.at); assert.ok(sent + typed < 60, `${sent + typed} ms`);
}, { o: { quiet: 600, source: { wait: 400 } } });
it("what is remembered costs no question", async (t) => {
  await t.type("ma"); await t.until(1); await t.answer(0); await t.page.keyboard.type("r"); await t.until(2); await t.answer(1, ["three"]); await t.key("Backspace"); await t.quiet(); eq(await t.shown(), ["one", "two"]); eq(t.asked.length, 2);
  await t.page.evaluate(() => window.p.forget()); await t.page.keyboard.type("r"); await t.until(3);
}, { o: { source: { remember: 5, fresh: 9000 } } });
it("where the app says so, focus opens the list", async (t) => { await t.page.focus("#a"); await t.until(1); await t.answer(0, ["recent"]); eq(await t.shown(), ["recent"]); }, { o: { options: { openOnFocus: true }, source: { empty: true } } });
it("two pickers are told apart, and only the one with focus speaks", async (t) => {
  await t.type("ma"); await t.until(1); await t.answer(0); await t.page.focus("#other"); await t.page.keyboard.type("bo"); await t.until(2); await t.answer(1, ["x"]); eq(await t.said(), "1 names. ");
  eq(await t.page.evaluate(() => new Set([...document.querySelectorAll("[role=listbox]")].map((x) => x.id)).size), 2); eq(await t.page.locator("[data-suggest=live]").count(), 1);
}, { o: { two: true } });
it("closing gives the input back as it was", async (t) => {
  const attrs = () => t.page.$eval("#a", (i) => [...i.attributes].map((a) => `${a.name}=${a.value}`).sort()); await t.page.evaluate(() => window.p.close()); eq(await attrs(), ["id=a", "name=q"]); eq(await t.page.locator("[role=listbox]").count(), 0);
  await t.type("ma"); await t.quiet(); eq(t.asked.length, 0); await t.key("Enter"); await t.submitted();
});
it("a phone's keyboard is asked not to change what is typed, unless the app said otherwise", async (t) => { eq(await t.page.$eval("#a", (i) => [i.getAttribute("autocapitalize"), i.getAttribute("autocorrect"), i.getAttribute("spellcheck")]), ["none", "off", "false"]); });
it("a page left sends no question, and can be come back to", async (t) => { await t.type("ma"); await t.page.evaluate(() => dispatchEvent(new PageTransitionEvent("pagehide", { persisted: true }))); await t.quiet(300); eq(t.asked.length, 0); await t.page.keyboard.type("r"); await t.until(1); eq(t.asked[0].question.text, "mar"); }, { o: { source: { wait: 120 } } });
for (const [label, hold, move, picked] of [["a tap", 40, 0, "a:one"], ["a press held", 900, 0, "a:one"], ["a press that slides off", 200, 30, ""]]) {
  it(`by touch, ${label} ${picked ? "chooses" : "chooses nothing"}`, async (t) => {
    await t.page.tap("#a"); await t.page.keyboard.type("ma"); await t.until(1); await t.answer(0, ["one", "two", "three"]); const b = await t.box("[role=option]"), cdp = await t.ctx.newCDPSession(t.page), at = { x: b.x + 10, y: b.y + b.height / 2 };
    await cdp.send("Input.dispatchTouchEvent", { type: "touchStart", touchPoints: [at] }); await t.quiet(hold); if (move) await cdp.send("Input.dispatchTouchEvent", { type: "touchMove", touchPoints: [{ x: at.x, y: at.y + move }] });
    await cdp.send("Input.dispatchTouchEvent", { type: "touchEnd", touchPoints: [] }); await t.quiet(120); eq(await t.picked(), picked);
  }, TOUCH);
}
it("a click that comes well after the release is still the press's", async (t) => {
  await t.type("ma"); await t.until(1); await t.answer(0); await t.page.evaluate(async () => {
    const o = document.querySelector("[role=option]"), b = o.getBoundingClientRect(), at = { bubbles: true, clientX: b.x + 4, clientY: b.y + 4, pointerType: "touch" };
    o.dispatchEvent(new PointerEvent("pointerdown", at)); o.dispatchEvent(new PointerEvent("pointerup", at)); await new Promise((r) => setTimeout(r, 300)); o.dispatchEvent(new MouseEvent("click", at));
  }); eq(await t.picked(), "a:one");
});
