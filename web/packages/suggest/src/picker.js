/**
 * The listbox: it takes over an input in a form, asks as the text changes and shows rows to choose from. The rules are
 * docs/suggest-requirements.md, section 3, Widgets (W1 to W11). The session decides when to ask and what counts; this
 * draws, listens, waits and sends. It is the one module of the package that touches the DOM.
 *
 * The one rule the rest lean on (W1): nothing is drawn while a pointer is down or a row is highlighted, and nothing moves
 * between a press and its release. Only drawing waits: events and time go on.
 */
import { MAX_BODY_BYTES, readSuggest } from "./contract.js";
import { createState, snapshot, step } from "./session.js";

/** @typedef {import("./contract.js").Row} Row */
/** @typedef {import("./contract.js").Piece} Piece */
/** @typedef {Row & {source: string, old: boolean}} Shown */
/** @typedef {{status: number | null, body: string}} Response */
/** @typedef {(question: object, signal: AbortSignal) => Promise<Response>} Ask */
/** @typedef {Partial<Omit<import("./session.js").Source, "name">> & {name: string, ask: Ask}} PickerSource */
/** @typedef {ReturnType<typeof snapshot>} Facts */
/**
 * @typedef {object} Options
 * @property {PickerSource[]} sources in the order their rows are shown
 * @property {(row: Shown) => void} onChoose what a choice does. The app's own check is what refuses a row that has gone.
 * @property {string} label the list's name, for a screen reader
 * @property {(facts: Facts, rows: Shown[]) => string} [say] the words to announce; none of them are the picker's own
 * @property {(row: Shown) => string} [name] a row's name, for a screen reader; its label, and its detail, unless given
 * @property {() => object} [context]
 * @property {number} [limit]
 * @property {boolean} [composing] whether text being composed is asked (default true)
 * @property {boolean} [first] whether the first row is highlighted when rows are drawn (default false)
 * @property {boolean} [wrap] whether an arrow past an end goes to the other (default: to the box)
 * @property {boolean} [openOnFocus] whether focus opens the list (default false)
 * @property {boolean} [tabChooses] whether Tab chooses the highlighted row (default false)
 * @property {(facts: Facts) => void} [onFacts] called after every change: what there is, and what failed, for the app's words
 */

/** How long a press is kept for its click, on a touch screen well after the release, and a page for its own. */
const CLICK_MS = 500;
/** What a source has unless it says otherwise: the first change after a quiet at once, then a short wait, old rows kept. */
const SOURCE = { wait: 60, quiet: 600, least: 1, give_up: 10_000, keep: true };

let pickers = 0;

/**
 * A source's `ask` that POSTs to `url`. No question is ever in an address, and no more of a body is read than may count.
 * @param {string} url @param {RequestInit} [init] headers and credentials of the app's own
 * @returns {Ask}
 */
export function post(url, init = {}) {
  return async (question, signal) => {
    const headers = new Headers(init.headers);
    headers.set("content-type", "application/json");
    const response = await fetch(url, { ...init, method: "POST", headers, body: JSON.stringify(question), cache: "no-store", signal });
    const reader = response.body?.getReader();
    if (reader === undefined) return { status: response.status, body: "" };
    const chunks = [];
    let size = 0;
    for (let part = await reader.read(); !part.done; part = await reader.read()) {
      chunks.push(part.value);
      size += part.value.length;
      if (size > MAX_BODY_BYTES) { await reader.cancel(); break; }
    }
    const bytes = new Uint8Array(size);
    let at = 0;
    for (const chunk of chunks) { bytes.set(chunk, at); at += chunk.length; }
    try {
      return { status: response.status, body: new TextDecoder("utf-8", { fatal: true, ignoreBOM: true }).decode(bytes) };
    } catch {
      // cut off inside a character is too large; anything else is not UTF-8, and so not JSON
      return { status: response.status, body: size > MAX_BODY_BYTES ? "x".repeat(size) : "\u0000" };
    }
  };
}

/** @param {string} tag @param {string} part @param {string} [text] */
function make(tag, part, text) {
  const node = document.createElement(tag);
  node.dataset.suggest = part;
  if (text !== undefined) node.textContent = text;
  return node;
}

/** One element with `dir="auto"`, its pieces plain spans inside. @param {string} part @param {Piece[]} pieces */
function makePieces(part, pieces) {
  const node = make("span", part);
  node.dir = "auto";
  for (const [text, hit] of pieces) node.append(make("span", hit ? "hit" : "piece", text));
  return node;
}

/** @param {Piece[]} pieces */
const textOf = (pieces) => pieces.map((piece) => piece[0]).join("");

/** The page's one live region, made by the first picker that needs it. */
function liveRegion() {
  const found = document.querySelector("[data-suggest=live]");
  if (found) return found;
  const region = make("div", "live");
  region.setAttribute("aria-live", "polite");
  // out of sight and not out of hearing, with no style sheet and no inline style attribute in markup
  Object.assign(region.style, { position: "absolute", width: "1px", height: "1px", overflow: "hidden", clipPath: "inset(50%)", whiteSpace: "nowrap" });
  document.body.append(region);
  return region;
}

/**
 * Take over `input`. @param {HTMLInputElement} input @param {Options} options
 * @returns {{open: () => void, forget: () => void, facts: () => Facts, close: () => void}}
 */
export function attach(input, options) {
  const id = `suggest-${(pickers += 1)}`;
  const closing = new AbortController(), { signal } = closing;
  const asks = new Map(options.sources.map((source) => [source.name, source.ask]));
  let state = createState(options.sources.map(({ ask: _, ...source }) => ({ ...SOURCE, ...source })));
  /** @type {Map<number, AbortController>} */ const out = new Map();
  /** @type {import("./session.js").Event[]} */ const waiting = [];
  /** @type {Shown[]} */ let drawn = [];
  let drawnAs = "", highlighted = -1, undrawn = false, shown = false, handing = false;
  let timer = 0, composing = false, said = "", closed = false;
  // a press: whether one is on the list, the row it began on, and whether one is anywhere; leaving waits for its end
  let pressed = /** @type {number | null} */ (null), onList = false, anywhere = false, leaving = false, ending = 0;
  const region = liveRegion();
  const list = make("div", "list");
  list.id = `${id}-list`;
  list.hidden = true;

  // --- the session, one event at a time ---

  /** @param {import("./session.js").Event} event */
  function tell(event) {
    waiting.push(event);
    if (handing) return;
    handing = true;
    try {
      for (let next = waiting.shift(); next !== undefined; next = waiting.shift()) {
        const [after, effects] = step(state, next, Math.floor(performance.now()));
        state = after;
        for (const effect of effects) hand(effect);
      }
    } finally {
      handing = false;
    }
    if (closed) return;
    draw();
    options.onFacts?.(snapshot(state));
  }

  /** @param {import("./session.js").Effect} effect */
  function hand(effect) {
    if (effect.do === "wake_in") {
      clearTimeout(timer);
      timer = setTimeout(() => tell({ type: "wake" }), effect.ms);
    } else if (effect.do === "cancel") {
      out.get(effect.number)?.abort();
      out.delete(effect.number);
    } else send(effect.source, effect.number, effect.question);
  }

  /** @param {string} source @param {number} number @param {object} question */
  async function send(source, number, question) {
    const abort = new AbortController();
    out.set(number, abort);
    /** @type {ReturnType<typeof readSuggest>} */ let read;
    try {
      const response = await /** @type {Ask} */ (asks.get(source))(question, abort.signal);
      read = readSuggest(response.status, response.body);
    } catch {
      // no status: the request did not reach an answerer, or an app's own `ask` threw. Nothing of it is kept: it may
      // hold what was typed.
      read = readSuggest(null, "");
    }
    out.delete(number);
    if ("answer" in read) tell({ type: "answered", source, number, answer: read.answer });
    else tell({ type: "failed", source, number, ...read.failure });
  }

  const ask = () => tell({ type: "ask", text: input.value, context: options.context?.() ?? {}, limit: options.limit ?? 10 });
  const stop = () => { hide(); tell({ type: "stop" }); };

  // --- drawing ---

  /** @returns {Shown[]} */
  const rowsNow = () => snapshot(state).sources.flatMap((source) => source.rows.map((row) => ({ ...row, source: source.name, old: source.old })));
  const usable = (/** @type {number} */ i) => drawn[i] !== undefined && !drawn[i].old;

  function draw() {
    if (onList || anywhere || highlighted >= 0) { undrawn = true; return; }
    undrawn = false;
    const rows = rowsNow(), as = JSON.stringify(rows);
    if (as === drawnAs) { announce(); return; }
    drawnAs = as; drawn = rows; shown = rows.length > 0;
    list.replaceChildren(...rows.map(option));
    list.hidden = !shown;
    input.setAttribute("aria-expanded", String(shown));
    announce();
    if (options.first === true && usable(0) && rows[0].match === "exact") highlight(0);
  }

  /** @param {Shown} row @param {number} i */
  function option(row, i) {
    const node = make("div", "option");
    node.id = `${id}-${i}`;
    node.setAttribute("role", "option");
    node.setAttribute("aria-selected", "false");
    node.dataset.index = String(i);
    if (row.old) node.setAttribute("aria-disabled", "true");
    node.append(makePieces("label", row.label));
    if (row.via !== undefined) node.append(makePieces("via", row.via));
    if (row.detail !== undefined) { const detail = make("span", "detail", row.detail); detail.dir = "auto"; node.append(detail); }
    node.setAttribute("aria-label", options.name?.(row) ?? [textOf(row.label), row.detail].filter((x) => x).join(", "));
    return node;
  }

  /** Once, when everything asked has come: what is said follows what is known, not what was drawn again for it. */
  function announce() {
    if (composing || document.activeElement !== input) return;
    const facts = snapshot(state), known = facts.sources.filter((source) => "searched" in source || source.failed !== null);
    if (known.length === 0 || facts.sources.some((source) => source.asking)) return;
    const as = JSON.stringify(facts);
    if (as === said) return;
    said = as;
    const tooShort = known.every((source) => "reason" in source && source.reason === "too_short");
    region.textContent = tooShort ? "" : (options.say?.(facts, drawn) ?? "");
  }

  function hide() {
    drawn = []; drawnAs = ""; undrawn = false; shown = false; said = ""; highlighted = -1; onList = false; pressed = null;
    list.replaceChildren();
    list.hidden = true;
    input.setAttribute("aria-expanded", "false");
    input.removeAttribute("aria-activedescendant");
    if (document.activeElement === input) region.textContent = "";
  }

  /** @param {number} i */
  function highlight(i) {
    highlighted = i;
    input.removeAttribute("aria-activedescendant");
    for (const [n, node] of [...list.children].entries()) {
      node.setAttribute("aria-selected", String(n === i));
      if (n === i) { input.setAttribute("aria-activedescendant", node.id); node.scrollIntoView({ block: "nearest" }); }
    }
    if (i < 0 && undrawn) draw();
  }

  /** @param {number} i */
  function choose(i) {
    if (!usable(i)) return;
    const row = drawn[i];
    stop();
    options.onChoose(row);
  }

  // --- keys, text and composition ---

  const on = (/** @type {EventTarget} */ target, /** @type {string} */ type, /** @type {(event: any) => void} */ listener, capture = false) =>
    target.addEventListener(type, listener, { signal, capture });

  on(input, "input", () => {
    highlight(-1);
    if (!composing || options.composing !== false) ask();
  });
  on(input, "compositionstart", () => { composing = true; });
  on(input, "compositionend", () => { composing = false; ask(); });
  on(input, "focus", () => { if (options.openOnFocus === true) { ask(); tell({ type: "open" }); } });
  on(input, "keydown", (event) => {
    if (composing || event.isComposing || event.keyCode === 229) return;
    if (event.key === "ArrowDown" || event.key === "ArrowUp") arrow(event);
    else if (event.key === "Enter" && highlighted >= 0) { event.preventDefault(); choose(highlighted); }
    else if (event.key === "Tab" && highlighted >= 0 && options.tabChooses === true) choose(highlighted);
    else if (event.key === "Escape") escape(event);
  });

  /** @param {KeyboardEvent} event */
  function arrow(event) {
    event.preventDefault();
    if (!shown) { ask(); tell({ type: "open" }); return; }
    const choices = drawn.map((_, i) => i).filter(usable);
    if (choices.length === 0) return;
    const down = event.key === "ArrowDown", at = choices.indexOf(highlighted);
    const next = at < 0 ? (down ? 0 : choices.length - 1) : at + (down ? 1 : -1);
    if (choices[next] !== undefined) highlight(choices[next]);
    else highlight(options.wrap === true ? choices[down ? 0 : choices.length - 1] : -1);
  }

  /** @param {KeyboardEvent} event */
  function escape(event) {
    // open, it is the picker's alone; closed with a question waiting, it ends that and is the browser's too
    if (shown) event.preventDefault();
    if (shown || snapshot(state).sources.some((source) => source.asking)) stop();
  }

  // --- presses, and leaving ---

  const optionAt = (/** @type {unknown} */ target) => {
    const node = target instanceof Element ? target.closest("[data-suggest=option]") : null;
    return node !== null && list.contains(node) ? Number(/** @type {HTMLElement} */ (node).dataset.index) : null;
  };
  const outside = (/** @type {unknown} */ target) => target !== input && !(target instanceof Node && list.contains(target));

  function leave() {
    if (anywhere) { leaving = true; return; }
    leaving = false;
    stop();
  }

  function ended() {
    clearTimeout(ending);
    anywhere = false; onList = false; pressed = null;
    if (leaving) leave(); else if (undrawn) draw();
  }

  on(document, "pointerdown", (event) => {
    clearTimeout(ending);
    anywhere = true; leaving = false;
    onList = list.contains(event.target);
    pressed = onList ? optionAt(event.target) : null;
    if (outside(event.target)) leaving = true;
  }, true);
  on(document, "pointerup", (event) => {
    if (!anywhere) return;
    const under = document.elementFromPoint(event.clientX, event.clientY);
    if (onList && optionAt(under) !== pressed) ended();
    else { clearTimeout(ending); ending = setTimeout(ended, CLICK_MS); }
  }, true);
  on(document, "click", (event) => {
    const i = optionAt(event.target);
    const chosen = onList && i !== null && i === pressed ? i : null;
    if (chosen !== null) { clearTimeout(ending); anywhere = false; onList = false; pressed = null; choose(chosen); } else setTimeout(ended, 0);
  }, true);
  on(document, "pointercancel", ended, true);
  on(window, "blur", ended);
  on(document, "pointermove", (event) => { if (onList && event.buttons === 0 && event.pointerType === "mouse") ended(); }, true);
  // the box keeps focus through a press on the list
  on(list, "mousedown", (event) => event.preventDefault());
  on(document, "focusin", (event) => { if (outside(event.target)) leave(); });
  if (input.form !== null) on(input.form, "submit", () => stop());
  on(window, "pagehide", () => stop());

  // --- last, so that where anything above threw the input and its form are what they were ---

  const before = new Map(["role", "aria-autocomplete", "aria-expanded", "aria-controls", "aria-activedescendant", "autocomplete", "autocapitalize", "autocorrect", "spellcheck"].map((name) => [name, input.getAttribute(name)]));
  (input.closest("label") ?? input).after(list);
  list.setAttribute("role", "listbox");
  list.setAttribute("aria-label", options.label);
  for (const [name, value] of [["role", "combobox"], ["aria-autocomplete", "list"], ["aria-expanded", "false"], ["aria-controls", list.id], ["autocomplete", "off"]]) input.setAttribute(name, value);
  for (const [name, value] of [["autocapitalize", "none"], ["autocorrect", "off"], ["spellcheck", "false"]]) if (!input.hasAttribute(name)) input.setAttribute(name, value);

  return {
    open: () => { ask(); tell({ type: "open" }); },
    forget: () => tell({ type: "forget" }),
    facts: () => snapshot(state),
    close: () => {
      closed = true;
      closing.abort();
      clearTimeout(timer);
      clearTimeout(ending);
      tell({ type: "close" });
      hide();
      list.remove();
      for (const [name, value] of before) if (value === null) input.removeAttribute(name); else input.setAttribute(name, value);
    },
  };
}
