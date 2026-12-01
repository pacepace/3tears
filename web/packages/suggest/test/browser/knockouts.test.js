// Each rule of the picker taken out of the one file, and the scenarios that hold it, which must then fail. A rule whose
// scenarios pass without it is not held by them.
import test, { after, before } from "node:test";
import assert from "node:assert/strict";
import { chromium } from "playwright";
import { open, serve } from "./page.js";
import { SCENARIOS } from "./scenarios.js";

/** @type {[string, string, string, string[]][]} the rule, what of the file, what instead, the scenarios */
const RULES = [
  ["nothing is drawn while a row is highlighted", "if (press !== null || highlighted >= 0) { undrawn = true; return; }", "if (press !== null) { undrawn = true; return; }", ["an answer waits while a row is highlighted, and Enter chooses what was seen", "what waited is drawn when the highlight returns to the box, and announced once"]],
  ["nothing is drawn while a pointer is down", "if (press !== null || highlighted >= 0) { undrawn = true; return; }", "if (highlighted >= 0) { undrawn = true; return; }", ["a row under a press is the one that is chosen", "a press that ends on another row chooses nothing, and the list goes on"]],
  ["what waited is drawn when the highlight goes", "boxed = state.question; highlight(-1); if (undrawn) draw();", "boxed = state.question; highlight(-1);", ["what waited is drawn when the highlight returns to the box, and announced once"]],
  ["what waited is drawn when a press ends", "if (leaves) stop(); else if (undrawn) draw();", "if (leaves) stop();", ["a press that ends on another row chooses nothing, and the list goes on", "a press that is cancelled does not freeze the list"]],
  ["a press is of the row it began on", "if (row === null || row !== press.row)", "if (row === null)", ["a click that began on another row chooses nothing"]],
  ["a press waits for its click", "const CLICK_MS = 500;", "const CLICK_MS = 0;", ["a click that comes well after the release is still the press's"]],
  ["a cancelled pointer ends a press", 'on(document, "pointercancel", release, true);', "", ["a press that is cancelled does not freeze the list"]],
  ["a window that loses focus ends a press", 'on(window, "blur", release);', "", ["a window that loses focus ends a press"]],
  ["a move with no button down ends a press", 'if (event.buttons === 0 && event.pointerType === "mouse") release();', "", ["a move with no button down ends a press on the list", "a move with no button down ends a press elsewhere"]],
  ["wherever the press is", 'if (event.buttons === 0 && event.pointerType === "mouse") release();', 'if (press?.list && event.buttons === 0 && event.pointerType === "mouse") release();', ["a move with no button down ends a press elsewhere"]],
  ["leaving waits for a press to end", "if (press !== null) press.leaves = true; else stop();", "stop();", ["a press elsewhere closes the list after it, not under it", "a press below an open list lands where it was aimed"]],
  ["a press elsewhere leaves", "leaves: outside(target)", "leaves: false", ["a press that becomes a long one still closes the list"]],
  ["a press with no click ends", "else releaseIn(CLICK_MS);", "", ["a press that becomes a long one still closes the list"]],
  ["a closed picker's press does nothing", "if (press === null || closed) return;", "", ["a picker closed from a button pressed outside it leaves the input as it was"]],
  ["a row of another question cannot be used", "!drawn[i].old && drawnFor === state.question && state.question?.text === input.value;", "!drawn[i].old;", ["a row of an earlier text cannot be reached though a pointer is down while the text changes", "where composed text is not asked, rows of the text before it cannot be pressed, and can again when it is undone"]],
  ["nor one of a text the box no longer holds", " && state.question?.text === input.value;", ";", ["where composed text is not asked, rows of the text before it cannot be pressed, and can again when it is undone"]],
  ["a row that cannot be used says so", "else { highlight(-1); mark();", "else { highlight(-1);", ["where composed text is not asked, rows of the text before it cannot be pressed, and can again when it is undone"]],
  ["and says so no longer when it can", "else { drawnFor = state.question; mark(); }", "else { drawnFor = state.question; }", ["where composed text is not asked, rows of the text before it cannot be pressed, and can again when it is undone"]],
  ["rows are made before anything changes", "const nodes = rows.map(option);", "drawn = rows; drawnAs = JSON.stringify(rows); drawnFor = state.question; const nodes = rows.map(option);", ["rows that could not be drawn cannot be chosen, by a press or a key", "a first answer that could not be drawn opens nothing"]],
  ["nothing is highlighted unasked once the person is in the box", "boxed !== state.question && ", "", ["where the app highlights the first row, an arrow past the end still goes to the box, and stays there"]],
  ["a source given undefined has the default", ".filter(([, value]) => value !== undefined)", "", ["an option given as undefined is the default"]],
  ["a source's numbers are numbers", "if (!good) throw new RangeError(`not a source: ${name}`);", "", ["where the picker cannot start, the input is what it was"]],
  ["what can throw is read before the input is touched", "{ form } = input, { label } = options;", "{ label } = options; input.setAttribute('role', 'combobox'); const { form } = input;", ["where the picker cannot start, the input is what it was"]],
  ["a request that is lost is a failure", "read = readSuggest(null, \"\");", "return;", ["a source that throws is a failure, and the others go on"]],
  ["what is pending goes at stop", 'if (document.activeElement === input) region.textContent = "";', "", ["what was announced goes when the list does"]],
  ["focus opens nothing by default", "if (options.openOnFocus === true) open();", "if (true) open();", ["focus opens nothing unless the app says so"]],
  ["a short wait between questions", "wait: 60,", "wait: 0,", ["the first change is asked at once, one soon after waits 60 ms, and one after a quiet of 600 ms is at once"]],
  ["and no longer than that", "wait: 60,", "wait: 90,", ["the first change is asked at once, one soon after waits 60 ms, and one after a quiet of 600 ms is at once"]],
  ["the first change is asked at once", "quiet: 600,", "quiet: null,", ["the first change is asked at once, one soon after waits 60 ms, and one after a quiet of 600 ms is at once"]],
  ["a quiet is 600 ms", "quiet: 600,", "quiet: 500,", ["the first change is asked at once, one soon after waits 60 ms, and one after a quiet of 600 ms is at once"]],
  ["a press on the list keeps the box's focus", 'on(list, "mousedown", (event) => event.preventDefault());', 'on(list, "mousedown", () => input.blur());', ["a press on the list keeps the box's focus"]],
  ["an old row cannot be used", "drawn[i] !== undefined && !drawn[i].old && ", "drawn[i] !== undefined && ", ["a row of an earlier text is shown, and cannot be reached or pressed"]],
  ["old rows are kept", "give_up: 10_000, keep: true", "give_up: 10_000", ["a row of an earlier text is shown, and cannot be reached or pressed"]],
  ["Escape closes the list", "if (drawn.length > 0 || snapshot(state).sources.some", "if (snapshot(state).sources.some", ["Escape with the list open closes it and is the picker's alone; closed, with nothing waiting, it is the browser's"]],
  ["Escape on an open list is the picker's alone", "if (drawn.length > 0) event.preventDefault();", "", ["Escape with the list open closes it and is the picker's alone; closed, with nothing waiting, it is the browser's"]],
  ["Escape ends a question that waits", "if (drawn.length > 0 || snapshot(state).sources.some((source) => source.asking)) stop();", "if (drawn.length > 0) stop();", ["Escape while a question waits ends it, so its answer opens nothing"]],
  ["a submit stops", 'if (form !== null) on(form, "submit", () => stop());', "", ["a submit sends no later question"]],
  ["a choice stops", "    stop();\n    options.onChoose(row);", "    options.onChoose(row);", ["a choice cancels what is out and asks nothing more"]],
  ["a page left stops", 'on(window, "pagehide", () => stop());', "", ["a page left sends no question, and can be come back to"]],
  ["focus elsewhere leaves", 'on(document, "focusin", (event) => { if (outside(event.target)) leave(); });', "", ["focus going elsewhere closes the list", "Tab leaves, and closes the list"]],
  ["leaving is focus elsewhere, never a blur", 'on(document, "focusin"', 'on(input, "blur", () => stop());\n  on(document, "focusin"', ["a blur that only puts the keyboard away keeps the list"]],
  ["keys while composing are ignored", "if (composing || event.isComposing || event.keyCode === 229) return;", "", ["keys while composing move and choose nothing", "the key that ends a composition after it has ended does nothing"]],
  ["and the one that comes after it ended", " || event.keyCode === 229) return;", ") return;", ["the key that ends a composition after it has ended does nothing"]],
  ["text being composed is asked", "if (!composing || options.composing !== false) ask(); else", "if (!composing) ask(); else", ["text being composed is asked"]],
  ["an app may turn that off", "if (!composing || options.composing !== false) ask(); else", "if (true) ask(); else", ["where an app turns that off, what a composition leaves is asked"]],
  ["the end of a composition asks", "composing = false; ask(); });", "composing = false; });", ["where an app turns that off, what a composition leaves is asked"]],
  ["nothing is said while composing", "if (composing || document.activeElement !== input) return;", "if (document.activeElement !== input) return;", ["nothing is announced while composing, and once when it ends"]],
  ["only the picker with focus speaks", "if (composing || document.activeElement !== input) return;", "if (composing) return;", ["a box without focus says nothing"]],
  ["nothing is said while a question is out", "if (known.length === 0 || facts.sources.some((source) => source.asking)) return;", "if (known.length === 0) return;", ["nothing is announced while a question is out"]],
  ["what is known is said though nothing was drawn again", "mark(); }\n    announce();", "mark(); }\n    if (drawnAgain) announce();", ["no words are said of a text that was too short, and none of the picker's own ever"]],
  ["too short says nothing", 'region.textContent = tooShort ? "" : ', "region.textContent = ", ["no words are said of a text that was too short, and none of the picker's own ever"]],
  ["with no rows there is no list", "list.hidden = rows.length === 0;", "list.hidden = false;", ["with no rows there is no list"]],
  ["the list is outside the label", '(input.closest("label") ?? input).after(list);', "input.after(list);", ["what a screen reader is told"]],
  ["the highlighted option alone is selected", 'node.setAttribute("aria-selected", String(n === i));', "", ["what a screen reader is told"]],
  ["the row is scrolled into view", ' node.scrollIntoView({ block: "nearest" });', "", ["a long list scrolls to the row and keeps the box's focus"]],
  ["an element's id is the picker's own", 'node.id = `${id}-${i}`;', 'node.id = `suggest-${row.id}`;', ["an id a row could not be given as an element is only a row's"]],
  ["a row has a name of its own", 'node.setAttribute("aria-label", options.name?.(row)', 'void (options.name?.(row)', ["what a screen reader is told"]],
  ["an approximate row is never highlighted unasked", 'usable(0) && rows[0].match === "exact"', "usable(0)", ["the first row is highlighted where the app says so, and an approximate one never"]],
  ["an app may highlight the first", "options.first === true &&", "false &&", ["the first row is highlighted where the app says so, and an approximate one never"]],
  ["an arrow opens a closed list", 'if (drawn.length === 0) { open(); return; }', "if (drawn.length === 0) return;", ["an arrow after Escape asks the same text again"]],
  ["an arrow past the end goes to the box", "else if (options.wrap === true)", "else if (true)", ["an arrow past the end goes to the box, and the other end where the app says so"]],
  ["an app may wrap", "else if (options.wrap === true)", "else if (false)", ["an arrow past the end goes to the other end where the app says so"]],
  ["an app may let Tab choose", 'options.tabChooses === true', "false", ["Tab chooses where the app says so"]],
  ["focus opens nothing unless the app says so", "if (options.openOnFocus === true) open();", "if (false) open();", ["where the app says so, focus opens the list"]],
  ["a body is decoded as UTF-8, or not at all", '{ fatal: true, ignoreBOM: true }', "{ ignoreBOM: true }", ["a body that is not UTF-8 is not JSON, and one too large is said to be"]],
  ["no more of a body is read than may count", "if (size > MAX_BODY_BYTES) { await reader.cancel(); break; }", "if (size > MAX_BODY_BYTES) { size = 0; chunks.length = 0; break; }", ["a body that is not UTF-8 is not JSON, and one too large is said to be"]],
  ["a time to come back is heard", "tell({ type: \"failed\", source, number, ...read.failure });", "tell({ type: \"failed\", source, number, code: read.failure.code });", ["a time to come back holds the next question"]],
  ["closing gives the input back", "for (const [name, value] of before) if (value === null) input.removeAttribute(name); else input.setAttribute(name, value);", "", ["closing gives the input back as it was"]],
  ["closing stops listening", "closing.abort();", "", ["a closed picker's keys are the browser's"]],
  ["a phone's keyboard is asked not to change text", "if (!input.hasAttribute(name)) input.setAttribute(name, value);", "void 0;", ["a phone's keyboard is asked not to change what is typed, unless the app said otherwise"]],
  ["labels are text", 'if (text !== undefined) node.textContent = text;', "if (text !== undefined) node.innerHTML = text;", ["a name holding markup is text"]],
  ["there is one live region", "if (found) return found;", "", ["two pickers are told apart, and only the one with focus speaks"]],
  ["a press whose click asks for the list leaves nothing", "function open() { stays(); ask();", "function open() { ask();", ["a press on an app's own button that opens the list opens it"]],
  ["nor does one that comes back to the box", "on(input, \"focus\", () => { stays(); ", "on(input, \"focus\", () => { ", ["a press on the box's own label leaves the list open"]],
  ["a question that changed takes the highlight", "if (changed) highlight(-1);", "", ["a question changed while a row is highlighted, opened by the app, takes the highlight and draws what comes", "a question changed while a row is highlighted, focused again, takes the highlight and draws what comes", "a highlighted row is not chosen after the text changes"]],
  ["and only one that changed", "if (changed) highlight(-1);", "highlight(-1);", ["the same question asked again keeps the highlight"]],
  ["text not asked takes the highlight too", "else { highlight(-1); mark();", "else { mark();", ["composed text that is not asked takes the highlight"]],
  ["a row may be activated with no press", "if (row !== null && event.detail === 0) choose", "if (false) choose", ["a row activated with no press, as assistive technology may, is chosen"]],
  ["but not by a pointer", "if (row !== null && event.detail === 0) choose", "if (row !== null) choose", ["but not a pointer's click whose press is over"]],
  ["a context reaches the question", "context: options.context?.() ?? {}", "context: {}", ["what a question is asked within, and how many rows, reach it", "rows of another context are never shown"]],
  ["a limit reaches the question", "limit: options.limit ?? 10 });", "limit: 10 });", ["what a question is asked within, and how many rows, reach it"]],
  ["the app is told what there is", "options.onFacts?.(snapshot(state));", "", ["the app is told what there is after every change, failures too"]],
  ["sources have distinct names", "if (asks.size < sources.length) throw", "if (false) throw", ["a source that is not one is refused when the picker is attached"]],
  ["a source has a name", "typeof source.name === \"string\" && source.name !== \"\"", "true", ["a source that is not one is refused when the picker is attached"]],
  ["a source has an ask", "need(\"ask\", typeof ask === \"function\");", "", ["a source that is not one is refused when the picker is attached"]],
  ["what is remembered is fresh for a time", "need(\"fresh\", !source.remember || source.fresh > 0);", "", ["a source that is not one is refused when the picker is attached"]],
  ["no more is remembered than may be", "remember: 30, fresh: 30_000 };", "remember: 31, fresh: 30_000 };", ["a source that is not one is refused when the picker is attached"]],
  ["nor for longer", "remember: 30, fresh: 30_000 };", "remember: 30, fresh: 30_001 };", ["a source that is not one is refused when the picker is attached"]],
  ["a picker is closed once", "if (closed) return;\n      closed = true;", "closed = true;", ["a picker closed twice leaves the one attached since alone"]],
  ["a source's fault is said", "if (!abort.signal.aborted) console.error(", "void (", ["a source's own fault is said to the developer by its kind, and nothing of what was typed is"]],
  ["by its kind alone", "error instanceof Error ? error.name : typeof error", "String(error)", ["a source's own fault is said to the developer by its kind, and nothing of what was typed is"]],
  ["a question cancelled is no fault", "if (!abort.signal.aborted) console.error(", "console.error(", ["a question cancelled is not a fault, and nothing is said of it"]],
  ["nor does one whose click changes the text", "on(input, \"input\", () => {\n    stays();", "on(input, \"input\", () => {", ["a press on an app's own button that changes the text asks, and the list opens"]],
];

let browser, skip = "";
before(async () => {
  try { browser = await chromium.launch({ args: ["--disable-dev-shm-usage"] }); } catch (e) {
    if (process.env.THREETEARS_REQUIRE_CHROMIUM === "1") throw e;
    skip = String(e).split("\n")[0];
  }
});
after(() => browser?.close());

/** How a scenario goes: "" where it passes, and otherwise what failed. The same timeout, with a rule and without it. */
async function outcome(url, { o, context, run }) {
  const page = await open(browser, url, o, context);
  page.page.setDefaultTimeout(1500);
  try { await run(page); return page.errors.join("; "); } catch (error) { return String(error); } finally { await page.ctx.close(); }
}

const whole = new Map(); // each scenario with nothing taken out, once
for (const [rule, find, instead, names] of RULES) {
  test(`without it, its scenarios fail: ${rule}`, async (t) => {
    if (skip) return t.skip(skip);
    let found = 0;
    const kept = await serve(), site = await serve((source) => { found = source.split(find).length - 1; return source.replace(find, () => instead); });
    try {
      for (const name of names) {
        if (!whole.has(name)) whole.set(name, await outcome(kept.url, SCENARIOS[name]));
        assert.equal(whole.get(name), "", `with the rule: ${name}`);
        const failed = await outcome(site.url, SCENARIOS[name]);
        assert.equal(found, 1, "what is knocked out is in the file once");
        assert.notEqual(failed, "", name);
      }
    } finally { await site.close(); await kept.close(); }
  });
}
