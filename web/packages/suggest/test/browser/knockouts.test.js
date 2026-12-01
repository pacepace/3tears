// Each rule of the picker taken out of the one file, and the scenarios that hold it, which must then fail. A rule whose
// scenarios pass without it is not held by them.
import test, { after, before } from "node:test";
import assert from "node:assert/strict";
import { chromium } from "playwright";
import { open, serve } from "./page.js";
import { SCENARIOS } from "./scenarios.js";

/** @type {[string, string, string, string[]][]} the rule, what of the file, what instead, the scenarios */
const RULES = [
  ["nothing is drawn while a row is highlighted", "if (onList || anywhere || highlighted >= 0) { undrawn = true; return; }", "if (onList || anywhere) { undrawn = true; return; }", ["an answer waits while a row is highlighted, and Enter chooses what was seen", "what waited is drawn when the highlight returns to the box, and announced once"]],
  ["nothing is drawn while a pointer is down", "if (onList || anywhere || highlighted >= 0) { undrawn = true; return; }", "if (highlighted >= 0) { undrawn = true; return; }", ["a row under a press is the one that is chosen", "a press that ends on another row chooses nothing, and the list goes on"]],
  ["what waited is drawn when the highlight goes", "if (i < 0 && undrawn) draw();", "", ["what waited is drawn when the highlight returns to the box, and announced once"]],
  ["what waited is drawn when a press ends", "if (leaving) leave(); else if (undrawn) draw();", "if (leaving) leave();", ["a press that ends on another row chooses nothing, and the list goes on", "a press that is cancelled does not freeze the list"]],
  ["a press is of the row it began on", "onList && i !== null && i === pressed ? i : null", "onList && i !== null ? i : null", ["a click that began on another row chooses nothing"]],
  ["a press waits for its click", "const CLICK_MS = 500;", "const CLICK_MS = 0;", ["a click that comes well after the release is still the press's"]],
  ["a cancelled pointer ends a press", 'on(document, "pointercancel", ended, true);', "", ["a press that is cancelled does not freeze the list"]],
  ["leaving waits for a press to end", "if (anywhere) { leaving = true; return; }", "", ["a press elsewhere closes the list after it, not under it", "a press below an open list lands where it was aimed"]],
  ["a press elsewhere leaves", "if (outside(event.target)) leaving = true;", "", ["a press that becomes a long one still closes the list"]],
  ["a press with no click ends", "ending = setTimeout(ended, CLICK_MS); }", "}", ["a press that becomes a long one still closes the list"]],
  ["a press on the list keeps the box's focus", 'on(list, "mousedown", (event) => event.preventDefault());', 'on(list, "mousedown", () => input.blur());', ["a press on the list keeps the box's focus"]],
  ["a change of text takes the highlight", 'on(input, "input", () => {\n    highlight(-1);', 'on(input, "input", () => {', ["a highlighted row is not chosen after the text changes"]],
  ["an old row cannot be used", "drawn[i] !== undefined && !drawn[i].old", "drawn[i] !== undefined", ["a row of an earlier text is shown, and cannot be reached or pressed"]],
  ["old rows are kept", "give_up: 10_000, keep: true", "give_up: 10_000", ["a row of an earlier text is shown, and cannot be reached or pressed"]],
  ["Escape closes the list", "if (shown || snapshot(state).sources.some", "if (snapshot(state).sources.some", ["Escape with the list open closes it and is the picker's alone; closed, with nothing waiting, it is the browser's"]],
  ["Escape on an open list is the picker's alone", "if (shown) event.preventDefault();", "", ["Escape with the list open closes it and is the picker's alone; closed, with nothing waiting, it is the browser's"]],
  ["Escape ends a question that waits", "if (shown || snapshot(state).sources.some((source) => source.asking)) stop();", "if (shown) stop();", ["Escape while a question waits ends it, so its answer opens nothing"]],
  ["a submit stops", 'if (input.form !== null) on(input.form, "submit", () => stop());', "", ["a submit sends no later question"]],
  ["a choice stops", "    stop();\n    options.onChoose(row);", "    options.onChoose(row);", ["a choice cancels what is out and asks nothing more"]],
  ["a page left stops", 'on(window, "pagehide", () => stop());', "", ["a page left sends no question, and can be come back to"]],
  ["focus elsewhere leaves", 'on(document, "focusin", (event) => { if (outside(event.target)) leave(); });', "", ["focus going elsewhere closes the list", "Tab leaves, and closes the list"]],
  ["leaving is focus elsewhere, never a blur", 'on(document, "focusin"', 'on(input, "blur", () => stop());\n  on(document, "focusin"', ["a blur that only puts the keyboard away keeps the list"]],
  ["keys while composing are ignored", "if (composing || event.isComposing || event.keyCode === 229) return;", "", ["keys while composing move and choose nothing", "the key that ends a composition after it has ended does nothing"]],
  ["and the one that comes after it ended", " || event.keyCode === 229) return;", ") return;", ["the key that ends a composition after it has ended does nothing"]],
  ["text being composed is asked", "if (!composing || options.composing !== false) ask();", "if (!composing) ask();", ["text being composed is asked"]],
  ["an app may turn that off", "if (!composing || options.composing !== false) ask();", "ask();", ["where an app turns that off, what a composition leaves is asked"]],
  ["the end of a composition asks", "composing = false; ask(); });", "composing = false; });", ["where an app turns that off, what a composition leaves is asked"]],
  ["nothing is said while composing", "if (composing || document.activeElement !== input) return;", "if (document.activeElement !== input) return;", ["nothing is announced while composing, and once when it ends"]],
  ["only the picker with focus speaks", "if (composing || document.activeElement !== input) return;", "if (composing) return;", ["a box without focus says nothing"]],
  ["nothing is said while a question is out", "if (known.length === 0 || facts.sources.some((source) => source.asking)) return;", "if (known.length === 0) return;", ["nothing is announced while a question is out"]],
  ["what is known is said though nothing was drawn again", "if (as === drawnAs) { announce(); return; }", "if (as === drawnAs) return;", ["no words are said of a text that was too short, and none of the picker's own ever"]],
  ["too short says nothing", 'region.textContent = tooShort ? "" : ', "region.textContent = ", ["no words are said of a text that was too short, and none of the picker's own ever"]],
  ["with no rows there is no list", "list.hidden = !shown;", "list.hidden = false;", ["with no rows there is no list"]],
  ["the list is outside the label", '(input.closest("label") ?? input).after(list);', "input.after(list);", ["what a screen reader is told"]],
  ["the highlighted option alone is selected", 'node.setAttribute("aria-selected", String(n === i));', "", ["what a screen reader is told"]],
  ["the row is scrolled into view", ' node.scrollIntoView({ block: "nearest" });', "", ["a long list scrolls to the row and keeps the box's focus"]],
  ["an element's id is the picker's own", 'node.id = `${id}-${i}`;', 'node.id = `suggest-${row.id}`;', ["an id a row could not be given as an element is only a row's"]],
  ["a row has a name of its own", 'node.setAttribute("aria-label", options.name?.(row)', 'void (options.name?.(row)', ["what a screen reader is told"]],
  ["an approximate row is never highlighted unasked", 'usable(0) && rows[0].match === "exact"', "usable(0)", ["the first row is highlighted where the app says so, and an approximate one never"]],
  ["an app may highlight the first", "if (options.first === true &&", "if (false &&", ["the first row is highlighted where the app says so, and an approximate one never"]],
  ["an arrow opens a closed list", 'if (!shown) { ask(); tell({ type: "open" }); return; }', "if (!shown) return;", ["an arrow after Escape asks the same text again"]],
  ["an arrow past the end goes to the box", 'options.wrap === true ? ', "true ? ", ["an arrow past the end goes to the box, and the other end where the app says so"]],
  ["an app may wrap", "options.wrap === true ? ", "false ? ", ["an arrow past the end goes to the other end where the app says so"]],
  ["an app may let Tab choose", 'options.tabChooses === true', "false", ["Tab chooses where the app says so"]],
  ["focus opens nothing unless the app says so", "if (options.openOnFocus === true) {", "if (false) {", ["where the app says so, focus opens the list"]],
  ["a body is decoded as UTF-8, or not at all", '{ fatal: true, ignoreBOM: true }', "{ ignoreBOM: true }", ["a body that is not UTF-8 is not JSON, and one too large is said to be"]],
  ["no more of a body is read than may count", "if (size > MAX_BODY_BYTES) { await reader.cancel(); break; }", "if (size > MAX_BODY_BYTES) { size = 0; chunks.length = 0; }", ["a body that is not UTF-8 is not JSON, and one too large is said to be"]],
  ["a time to come back is heard", "tell({ type: \"failed\", source, number, ...read.failure });", "tell({ type: \"failed\", source, number, code: read.failure.code });", ["a time to come back holds the next question"]],
  ["closing gives the input back", "for (const [name, value] of before) if (value === null) input.removeAttribute(name); else input.setAttribute(name, value);", "", ["closing gives the input back as it was"]],
  ["closing stops listening", "closing.abort();", "", ["a closed picker's keys are the browser's"]],
  ["a phone's keyboard is asked not to change text", "if (!input.hasAttribute(name)) input.setAttribute(name, value);", "void 0;", ["a phone's keyboard is asked not to change what is typed, unless the app said otherwise"]],
  ["labels are text", 'if (text !== undefined) node.textContent = text;', "if (text !== undefined) node.innerHTML = text;", ["a name holding markup is text"]],
  ["there is one live region", "if (found) return found;", "", ["two pickers are told apart, and only the one with focus speaks"]],
];

let browser, skip = "";
before(async () => {
  try { browser = await chromium.launch({ args: ["--disable-dev-shm-usage"] }); } catch (e) {
    if (process.env.THREETEARS_REQUIRE_CHROMIUM === "1") throw e;
    skip = String(e).split("\n")[0];
  }
});
after(() => browser?.close());

for (const [rule, find, instead, names] of RULES) {
  test(`without it, its scenarios fail: ${rule}`, async (t) => {
    if (skip) return t.skip(skip);
    let found = 0;
    const site = await serve((source) => { found = source.split(find).length - 1; return source.replace(find, () => instead); });
    try {
      for (const name of names) {
        const { o, context, run } = SCENARIOS[name];
        const page = await open(browser, site.url, o, context).catch((error) => ({ error }));
        assert.equal(found, 1, "what is knocked out is in the file once");
        if ("error" in page) continue; // it does not start without it
        page.page.setDefaultTimeout(700);
        let failed = false;
        try { await run(page); failed = page.errors.length > 0; } catch { failed = true; } finally { await page.ctx.close(); }
        assert.ok(failed, name);
      }
    } finally { await site.close(); }
  });
}
