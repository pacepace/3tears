# Suggestions while typing: requirements

**Status:** agreed by the owner, 2026-12-01 (issue #1357), after an adversarial review and a port written from the first
draft alone. The first step is built on a branch, unreleased. The design is
[suggest-design.md](suggest-design.md).

Marks: **[owner]** the owner said it, **[seen]** read in an existing app, **[measured]**, **[ours]** a rule this
document originates, which the owner may drop in a word.

## 1. What it is for

A person, an agent or a program has part of a name and wants the thing. The family's apps each solve this by hand.
The work gives them one way to say what matches, one question and answer, and one account of when to ask, usable from
any language, with a screen or without one. Screens are a separate, optional layer **[owner, 2026-11-30]**.

## 2. Who uses it

A profile is what a client takes. A client may be several. None needs a profile below it in the table.

| | Profile | Example seen | Takes |
|---|---|---|---|
| P1 | **Asker**: sends a question, reads an answer | a React picker; a CLI; any language, with no 3tears package | contract |
| P2 | **Answerer**: a service that answers | a host's route, a NATS responder, an MCP tool | contract; text if its rule is ours |
| P3 | **Resolver**: no screen; must act on one thing, or be told why not | agent tools that resolve a member, a house device, a todo, an entry | contract (its resolve half) |
| P4 | **Local list**: the rows are already in the process | a command palette, a settings search, an offline page | text |
| P5 | **Typist's session**: asks as text changes | every live picker, a terminal UI, a native field | contract, session |
| P6 | **Widget**: draws it | web, React, later native | any of the above |

What a survey of twelve app repositories found (2026-12-01), which the requirements answer:

- No app cancels a superseded picker request. Two drop neither the request nor its late answer.
- Seven or more endpoints take the typed text in a URL. Two apps can write it to a log.
- No picker checks for composition. No app has a native search field, and the one chat-platform autocomplete handler
  answers with an empty list.
- Resolving a name with no screen is as common as picking one on a screen, and each copy has its own rule for "several
  match". It is the case the first draft of the issue did not cover.
- The text matched is often not the label: aliases, keywords, an email, a second name.
- Lists mix kinds of thing. Namesakes need a second line to tell them apart.
- The most common rule is "contains". Others are all-words, any-word with a rank, subsequence, meaning and sound. No one
  rule serves them, so a source's rule is its own, and the contract can't assume ours.

## 3. Requirements

### Text (T)
- **T1** One rule, the same result in every language, on every runtime version. **[measured: written naively, Python
  and JavaScript differ on 327 code points when folding and 4,699 when finding words]**
- **T2** It needs no Unicode library, locale, collation or regular-expression class of the runtime's.
- **T3** Case, accents, width, ligatures, invisible characters, the alphabet's own digits and the choice of apostrophe or
  dash never hide a name. Too many rows is a smaller fault than a missing one.
- **T4** A mark that carries a vowel or a tone in an Indic or Southeast Asian script, or voicing in Japanese, is kept.
  Diacritics are dropped even where they make another letter (ñ, й), by T3. Marks in another order are the same text.
- **T5** Once a letter, digit or symbol is typed, every later stage of typing a name finds it, a Korean syllable half
  composed included.
- **T6** Folding twice is folding once.
- **T7** Every name that shows something can be found. One of punctuation alone (`!!!`) is found by typing that.
- **T8** A match starts any word. A word begins after a space, a symbol, or an apostrophe inside a word (*Oréal* in
  *L'Oréal*). What was typed is one run.
- **T9** An entry may be matched on several texts, and the answer says which one matched.
- **T10** The matched part comes back as pieces of the text as written, never as offsets.
- **T11** The rule has one name, covering fold, keys, word starts, near and pieces. It changes whenever any result does.
- **T12** A misspelling is offered only when an exact search looked at everything and found nothing
  **[owner, 2026-12-01]**, and only in the scripts it was measured for or that are like them **[ours]**.
- **T13** Cost grows with the text given, linearly, and every text is bounded.
- **T14** A list in the process may match anywhere, every typed word in any order. It is what the surveyed palettes and
  filters do, so without it none of them can adopt this without a visible loss **[seen; owner, 2026-12-01; widens the issue]**.
- **T15** Telling two names apart uses a second, strict fold: case and canonical form only. *C#* is not *C*, *Hồng* is not
  *Hông*.

### Contract (C)
- **C1** JSON, independent of transport. HTTP is a binding; NATS, MCP and in-process calls carry the same messages.
- **C2** A client is writable in an afternoon in a language with JSON, from the schema and the recorded cases alone.
- **C3** It assumes nothing of how a source matches, ranks or stores.
- **C4** A row is enough to choose by without knowing its payload: identity, label, kind, and a line that tells namesakes
  apart.
- **C5** An empty list has one meaning: everything was searched and nothing matched. Nothing searched, a bound reached
  and a failure are each something else. A source that doesn't know whether it reached the end can say so.
- **C6** Suggesting and resolving are different questions. A resolver is told one, several, none or can't-say, and how
  the one was found, and by default acts only on an id or a strictly equal name. Nothing is inferred from a list of
  suggestions.
- **C7** An additive change breaks no deployed client or server. An unknown field is ignored; an unknown word in an open
  vocabulary has a stated safe reading, which is never "act" and never "there is none".
- **C8** A failure carries a stable code and may carry words. An unknown code is read by the transport's own status.
- **C9** Every text, list and payload is bounded, in the schema where JSON Schema can say it and by a recorded case where
  it can't.

### Session (S)
- **S1** It holds no clock, timer, socket, thread or screen. Events and the time go in; a snapshot and effects come out.
- **S2** It waits for at most one answer from each source. A new text cancels the old question, and an answer to an
  older text is dropped however it arrives. (A transport that can't cancel may still be working: the session can't know.)
- **S3** A slow or failing source never holds back another.
- **S4** It reports facts, and no words, highlight or focus.
- **S5** No source stays `asking` for ever, whatever the clock does.
- **S6** A change of context is a new question, and rows of another context are never shown.
- **S7** A source that said when to come back is not asked before then.
- **S8** The first change after a quiet is asked at once, and those that follow soon wait little (60 ms in the picker)
  **[owner, 2026-12-01]**.
- **S9** A source may remember its answers in memory, up to 30 of them for up to 30 seconds (the picker refuses more): off
  unless the app turns it on, forgotten when the context changes or the app says so, never a failure, never on disk. The cost is that a name may
  be shown for that long after access to it was lost, to a person it was already shown to **[owner, 2026-12-01]**.

### Security and privacy (P)
- **P1** Typed text is never logged, traced, measured or put in a URL by any part of this, nor by an error or a `repr`.
- **P2** Who is asking is authenticated, never asserted: by the HTTP session, or in the family's NATS envelope by its
  identity token. The question's own fields never establish a caller or a tenant.
- **P3** Access is decided on the server, and nothing about a hidden row leaves it: no row, label, id, count or total. A
  list handed to a client to match in its own process holds only rows that viewer may see, since everything in it has
  reached them. Where a host applies access, in its query or after it, is its own business. What the contract asks is
  about the answer: `all`, `none` and `one` are said only when every row the asker may see was looked at, and otherwise
  the answer says `some` or `unsure`.
  What is left is an inference. A host that reads a bounded number of rows and then drops the hidden ones can be seen to
  have met its bound, or to have had less room, because of rows it did not show. A host whose names are themselves
  secret puts visibility in the key it reads by, so hidden rows are never read. Timing is out of scope, and said to be.
- **P4** A stored index and any word list are kept per tenant.
- **P5** Labels are text. No part of this produces or accepts markup.
- **P6** Derived rows hold personal data: erasing a name erases them, in the same transaction, by an indexed read.

### Scale and cost (N)
- **N1** An answer reads a bounded number of stored rows, whatever the list holds and however short the text.
- **N2** No store extension, and no index shape YugabyteDB refuses.
- **N3** An asker or a session loads no text table. Budget for the browser, compressed: 12 KB without text, the picker
  included **[owner, 2026-12-01]**; 40 KB with **[ours]**.
- **N4** A local list of 10,000 rows answers an exact keystroke within a 16 ms frame on a mid-range phone **[ours; 0.5 ms
  on a desktop, not yet measured on a phone]**. A near search, which runs only after an exact one found nothing, may
  take longer (57 ms on a desktop, unoptimised) and never blocks the exact one.

### Family (F)
- **F1** Lockstep version, bounds, namespace packages, no heavy dependency, no build step for a browser app.
- **F2** Every public name has a caller, here or recorded.
- **F3** Layers are separate and a test holds them so: text imports no contract, contract no text or session, none a
  store or a screen.
- **F5** A change to the specification runs every implementation's cases in CI, its prose included.
- **F4** Current stable platforms only.

### Widgets (W)
The picker of the first step. **A page without its script still works**: the picker takes over an existing input in an
existing form, adds no method or address of its own, and where the script fails to load, or a browser lacks what it
needs, the input and the form are what they were. A page that forbids every origin but its own, with no inline script
and no bundler, can use it.

- **W1 The list never changes under the person.** Nothing is drawn while a pointer is down on the list, or while a row is
  highlighted: what arrived waits, undrawn, and what is drawn is what they saw when they began. A press is of the row
  that was under it at pointer down, with the release on the same row. Waiting ends at the click that follows, which on a
  touch screen comes well after the release, so a press let go on its row is kept for it, half a second at most; and where
  none comes, at a release off the row, a cancelled pointer, the window losing focus, or a move with no button down. Nor
  does anything move between a press and its release anywhere on the page: a list that closed at pointer down would pull
  what is below it from under the pointer, so leaving the box waits for the click or the release. Only drawing waits:
  events and time go on.
- **W2 Nothing old is chosen.** When the text changes the highlight goes back to the box, where the keys mean what they
  mean in a plain field, and rows of the earlier text cannot be reached or pressed, only seen, marked old. The picker keeps
  them while it asks, unless an app says not to **[owner, 2026-12-01]**.
- **W3 Escape** with the list open closes it and sends `stop`, and is the picker's alone. With the list closed and a
  question waiting or out, it sends `stop` too, so a late answer opens nothing, and is also the browser's. Otherwise it
  is the browser's. A composition that ends with the text it had asks nothing.
- **W4 Finishing is said.** A choice, a submit, and focus going elsewhere send `stop`; a blur while a pointer is down on
  the list, or that only puts the keyboard away, does not. Leaving the page is `stop` too.
- **W5 Composition.** Text being composed is asked as any other, since some keyboards hold a whole word in it. Keys
  are ignored while composing (`isComposing` or `keyCode` 229), Enter and Escape among them, and nothing is announced
  until it ends. An app may turn asking off.
- **W6 Highlight** is by position within the answer drawn, with `aria-activedescendant` naming an element whose id the
  picker made, unique on the page. The highlighted option has `aria-selected` true, the others false. The row is scrolled
  into view, and the box is never blurred by it.
- **W7 Roles**: the input is a `combobox` with `aria-autocomplete="list"`, `aria-expanded` and `aria-controls`; the list
  is a `listbox` of `option`s, named, placed after the input, or after the label that holds it. Roles and attributes are set last,
  when everything else has worked. The label, the detail and `via` are each one element with `dir="auto"`, a label's
  pieces plain spans inside its one. The app gives each row its accessible name, since a screen reader hears nothing of
  links or buttons inside an option.
- **W8 Announcing** is the app's words from the session's facts, once an answer has come and not while asking, in one
  live region of the page, written by the box that has focus. Nothing is announced for a question that was too short,
  and what is pending goes at `stop`. With no rows there are no words of the picker's own and no empty list.
- **W9 Defaults**: no row is highlighted at first, focus opens nothing, Tab leaves, and Enter with nothing highlighted is
  the form's. An app may choose otherwise, and W1 and W2 hold whatever it chooses. An approximate row is never
  highlighted until the person moves to it.
- **W10** An answer that is not JSON, or fails its schema, is read by its transport's status. One with a status that says
  it succeeded and a body that is not JSON is a failure, code `not_json` (a sign-in page after a redirect is one).
- **W11** The file is one ES module, not minified, with its parts exported, naming its package, contract and session. A file can't
  name its own commit, so a host that vendors it records the commit and the file's hash **[owner, 2026-12-01]**. The cases
  and the checker are files of that commit. How several sources' rows sit in one list is the app's, in a stated order.
- WCAG 2.2 AA by keyboard and screen reader in a real browser.

## 4. Out of scope

Ranking, sound-alike and meaning-based search, word breaks in scripts written without spaces, paging, streaming,
combining several sources into one resolve, several picks at once, and a trigger inside longer text (`@name`). A source
may rank or match by meaning and still speak the contract. The word index and its word list stay in the issue until a
host has shipped its own (the issue's order, step 3).

## 5. Accepted when

1. Every implementation passes the recorded cases for the profiles it claims, and a host's own route passes the checker.
2. A client in a language with no 3tears package is written from the published files alone, by someone who did not write
   them, and passes the cases with no question left to answer. The first draft failed this: 36 points were undetermined.
3. Hearsay uses the contract, the session and the picker (the owner, 2026-12-01; the issue asked for the text rule too).
4. One React picker replaces its copy with no change its users see but the composition fix (the issue's).
5. One local list, and one resolver with no screen, in different apps, use it.

## Late requirements

- **LR-1** (2026-12-01 · why: constraint · surfaced: Chunk 03) — What an answerer sends over HTTP is in the specification
  and not only in the design, so that a checker and a host in any language read the same rules.
  - `web/packages/suggest/spec/spec.txt`: change (section 12). From the design: POST, `no-store`, the codes and their
    statuses, ids unique within an answer, no typed text in a failure. **[owner, 2026-12-01]**, originated here and kept: no more rows than
    `limit`; a question of 16384 bytes or fewer is read; `unsupported_version` is for a number other than 1 and any other
    `v` is `invalid`; nothing is redirected; a question that is one is not refused.
  - `web/packages/suggest/spec/cases/questions.jsonl`, `spec/check.py`: change (new).
  - `contract.js`, `session.js`, `picker.js`, sections 1 to 11 and their cases: checked, unaffected; a reader's rules are
    as they were.
- **LR-2** (2026-12-01 · why: constraint · surfaced: Chunk 03) — W11 asked the one file to name the commit it is from, which
  a file can't do: its header names the package and the version, and the host records the commit and the hash
  **[owner, 2026-12-01]**. SUPERSEDED 2026-12-01: LR-5, as to the version.
  - `build.js`, `picker.bundle.js`: change (the header's link to `HEAD` is gone). W11: change.
  - `README.md`, "Use the picker": checked, unaffected; it has the host write the commit beside the hash.
- **LR-3** (2026-12-01 · why: owner-change · surfaced: Chunk 03) — `unsupported_version` does not say which versions an
  answerer takes, as there is one **[owner, 2026-12-01]**.
  - `docs/suggest-design.md`, section 3, Failure: change. `spec.txt` section 12, `failure.json`, `check.py`: checked,
    unaffected; none of them had it.
- **LR-4** (2026-12-01 · why: constraint · surfaced: Chunk 03) — When an answerer may send each word of an answer is in the
  specification and not only in the design, so that a resolver written from the specification alone can't have a client act
  on the wrong thing.
  - `spec.txt` section 12: change, from the design's section 3. `docs/suggest-design.md`: change; an answerer without the
    tables says `other` for anything looser, as the owner ruled, where an edit had it say `loose`.
  - The schemas, the cases and the JavaScript: checked, unaffected; the words are those they had.
- **LR-5** (2026-12-01 · why: operating · surfaced: Chunk 03) — The one file's header names no version: the family's bump does
  not rebuild the file, and a version in it changes the hash a host pins by when nothing else changed
  **[owner, 2026-12-01]**.
  - `build.js`, `picker.bundle.js`: change. W11: change. `README.md`: checked, unaffected; it has the host record the commit
    and the hash.
