# Suggestions while typing: design

**Status:** agreed by the owner, 2026-12-01 (issue #1357). Answers
[suggest-requirements.md](suggest-requirements.md); ids in brackets are its requirements. Step 1 of section 7 is built
on a branch, unreleased. It settles
the shape. The exact text, every constant and every case belong to the specification, which is the first thing built.

## 1. Shape

The product is a published specification with recorded cases. The first build is one working picker for a web page,
and a checker for a host's own route (section 5). The Python and JavaScript packages are implementations of the
specification, with no standing over a third.

```
   widgets: web · React · native      (optional, per platform)
             |
         session                      pure reducer
             |
   contract: suggest · resolve        what is asked and answered

   text: fold · match · near · pieces     strict fold
```

Text and contract do not import each other: a source may match by any rule [C3], and an asker needs no table [N3].

## 2. Text: rule `loose-1`

### All the language knowledge is data
Four small tables, generated once from Unicode 16.0 and frozen. Nothing reads the runtime's Unicode tables, so no
browser, Python or Swift upgrade changes a result [T1, T2].

| Table | Gives |
|---|---|
| `loose` | code point to code points |
| `strict` | code point to code points: case and canonical form only [T15] |
| `class` | kept marks with their order; letters of an alphabet (Latin, Greek, Cyrillic); symbols; apostrophes; white space |
| `hangul` | the syllable formula's constants, written out |

To fold: replace each code point by its entry (or itself), sort each run of kept marks by class, keep one space of each
run, trim. That is about thirty lines in any language. A code point not assigned in Unicode 16.0 is itself.

| What | In `loose` |
|---|---|
| Case, width, ligatures, any script's decimal digits | full case folding and compatibility decomposition; digits become 0 to 9 |
| Diacritics | dropped: combining marks of Latin, Greek and Cyrillic, Hebrew points, Arabic marks, enclosing marks |
| Other marks | kept, and sorted, so canonically equal texts agree [T4] |
| Letters Unicode does not decompose | ø æ œ ł đ ð þ ı and every Latin letter "with stroke" or "with hook" |
| Arabic | tatweel dropped; Persian ی and ک, and ى, as ي and ك |
| Apostrophes | dropped, whichever was used: ʻokina, geresh, ʿ and ʾ among them |
| Korean | a final consonant is the same letter as an initial one, and compound vowels and finals are their parts, so every stage of composing a name is a prefix of it [T5] |
| Invisible characters | dropped: every Default_Ignorable one |
| Punctuation, controls, the minus sign | one space |
| Symbols | themselves; a word starts after one |

Measured on the rebuilt table (9,492 entries, 36 KB compressed; `strict` 3,197, 15 KB): three forms (as typed, composed,
decomposed) of 60,000 random strings, heavy in Indic, Thai, Lao, Hebrew and Arabic, fold alike; folding twice is folding
once on all of them and on every code point; 163,301 prefixes cut anywhere but inside a letter's marks fold to prefixes;
all 1,833 Korean mid-syllable stages tried are prefixes. The first draft's simpler table gave the same result on 312,562
cases in Python (Unicode 16), Node (Unicode 17), Perl with no Unicode function and C with libc only. The rebuilt one adds
the mark sort, and is run in all four before the specification is frozen.

### Keys, starts, matching
- The **key** is the folded text. A text whose key is empty has its `strict` fold, with invisible characters and controls
  removed, as its **bare** key; if that is empty too, it can't be found, and shows nothing [T7].
- Typed text is keyed the same way, trailing space and all else. Typed text with only a bare key matches bare keys alone.
  With neither, nothing was asked.
- **Run** mode (the default): the typed key begins what follows a start, in order. **Anywhere** mode [T14]: each word of
  the typed key is found somewhere in the key.
- Of several matching texts the label wins, then the order given. Of several places in a text the first does.
- **Pieces** cover every code point the match's entries came from, whole, and the dropped code points that follow one.
  Dropped code points at the front join the first piece. Neighbours with the same flag are one, and none is empty. An
  anywhere match marks the first place of each word. A near match marks nothing.

### Near
One typed word, of five letters or more before doubled letters are collapsed and four after, all of one alphabet. Both
sides collapsed, at most one edit against the beginning of some start's word, one shorter or longer allowed. *Four after*
is ours: without it `zzzzz` is one edit from everything. Measured on Latin names only.

## 3. Contract

JSON in UTF-8. `v` is 1. Every text is bounded: typed text 256 code points, label and `detail` 512, `id` 256, `context`
4 KB of JSON, an answer 256 KB, `limit` 1 to 100 (10 if absent).

### Suggest
`{"v": 1, "ask": "suggest", "text": "mati", "limit": 10, "context": {}}` is answered by

```json
{"v": 1, "searched": "all", "rows": [
  {"id": "artist:31", "label": [["Henri ", false], ["Matisse", true]],
   "kind": "artist", "detail": "1869-1954"}]}
```

| Field | Meaning | Unknown or absent reads as |
|---|---|---|
| `searched` | `all`: everything that could match was looked at. `some`: a bound was reached, or the source can't say. `skipped`: nothing was asked | `some` |
| `reason` | why `some` or `skipped`, open: `bound`, `deadline`, `unknown`, `too_short`, `too_long` | absent |
| `as_of` | what state the answer was read at, the app's own, never compared by the session | absent |
| `data` | the app's, about the answer whole: which part stopped, what was left out, what its page must say | absent |
| `more` | `yes`, `no` or `unknown`: further matching rows exist beyond these | `unknown` |
| `total` | how many match, where known | absent |
| `rows[].match` | `exact` or `approximate`; an answer holds one or the other, and `approximate` only with `searched` `all` | absent: `exact`; an unknown word: `approximate` |
| `rows[].via` | the other text that matched, in pieces [T9] | absent |
| `rows[].kind`, `.detail`, `.data` | the app's | absent |

Rows are in the order the answerer sent, and nothing sorts them again. Everything said of the answer is said of the whole
answer; a source that has parts says which one stopped in `data`. No rows with `searched` `some` means nothing was found
in what was read, not that there is nothing [C5]. Ids are unique within an answer, and mean nothing between answers: no
element, selection or session rule is keyed on one. A row missing its `id` or `label` makes the answer a failure.

### Resolve
`{"v": 1, "ask": "resolve", "text": "Kitchen lamp", "kinds": ["device"], "context": {}}` is answered by

`{"v": 1, "outcome": "one", "how": "name", "rows": [...]}`

| `outcome` | When | Unknown reads as |
|---|---|---|
| `one` | exactly one thing, every visible one having been looked at | |
| `several` | two or more; `rows` are candidates, told apart by `kind` and `detail` | |
| `none` | every visible one was looked at and none is it; `rows` may hold close ones, to offer and never to act on | |
| `unsure` | anything else, a bound included; `reason` says which | `unsure` |

`how` is `id`, `name` (strictly equal, [T15]), `loose` (equal only when folded), or `other` (the app's own rule: a unique
id prefix, a unique part of a title). An unknown `how` is none of these. A client acts on `one` only where its app
lists that `how`; the default list is `id` and `name`, an app may list fewer (none at all, for a picker that never acts
by name) or more, and an unknown `how` is never acted on [C6]. So an app with a looser rule keeps it, in the open. A
`one` that is not acted on is shown as an offer, as `several` of one row would be, never as nothing found, an error or
silence; with no screen it is told as found and not acted on. Equal names
are few, so a host reads them to the end and applies access wherever it likes; one that stops early answers `unsure`,
never `one` or `none` [P3].

**An answerer without the text tables** may resolve all the same, in this way and no other. It looks for every visible
thing whose label, or another of its names, is equal to the typed text by Unicode's canonical caseless match (both in
NFD, given full case folding, in NFD again), by its own runtime. Two or more are `several`. One is `one`, with
`how` `name` only where the two texts are the same code points, and `other` otherwise **[owner, 2026-12-01]**. None is `none`. A runtime that
cannot do that folding, a database's `lower()` among them, reads candidates with what it has and compares them in code
that can; where its candidates might leave an equal one out, it says `unsure`, never `one` or `none`.

Measured on Unicode 16: that match and a table built one code point at a time agree on every single code point, and on
400,000 random strings of letters and marks differ only where an iota subscript is followed by other marks (580 pairs,
none of them ordinary Greek). The canonical match is the definition; the strict table must reproduce it, with a case for
that mark, before the text rule is frozen. A database's NFC and `lower()` leave 224 pairs of code points apart that the
match joins, so on their own they can't say `none`.

### Failure
`{"error": {"code": "throttled", "message": "...", "retry_after_ms": 500}}`, the family's shape
(`sidecar-http-contract.md`).

| `code` | HTTP | |
|---|---|---|
| `invalid` | 400 | the question breaks the schema |
| `unsupported_version` | 400 | its `v` is a number other than 1 |
| `too_large` | 413 | |
| `unauthenticated`, `forbidden` | 401, 403 | |
| `throttled` | 429 | may say when |
| `unavailable` | 503 | |

Codes are open. An unknown one is read by its status [C8]. No message holds the typed text.

### Bindings
- **HTTP**: POST, `application/json`, `Cache-Control: no-store`; never GET [P1]. QUERY (RFC 10008, June 2026) may follow.
  A page of results may have an address of its own; that is a page, not a question.
- **NATS**: the family's envelope, `{identity_token, question}`, its receiver declaring its sender posture [P2].
- **MCP tool**: structured content. **In process**: the same values.

### Versions
`v` moves only for a change an old reader would misread. Otherwise fields are added, and vocabularies grow with the
readings above, none of which is "act" or "there is none" [C7]. The specification's version is its own: a port says
"text loose-1, contract 1, session 1".

## 4. Session

`step(state, event, now) -> (state, effects)`, over suggestions only. `now` is whole milliseconds from the driver's clock,
which should be one that never goes back. The session adds an offset of its own whenever one does, so time continues
from where it was and delays nothing but the change itself [S1, S5]. A delay needs no clock shared with the driver.

| Event | Carries |
|---|---|
| `ask` | text, context, limit. The same three again do nothing, a `stop` since or not [S6] |
| `wake` | |
| `answered` | source, number, answer |
| `failed` | source, number, code, when to come back [S7] |
| `retry` | source |
| `stop` | the person has finished with the list: chose, submitted, pressed Escape, or went elsewhere. Cancels what is waiting or out, drops the rows, and remembers the text: the same text is not asked again until it changes or `open` is sent |
| `forget` | what is remembered is not to be shown again: a sign-out, a change of what this person may see |
| `open` | the person asks for the list as it is: an arrow key, or the app's own control |
| `close` | the box is gone. Nothing has an effect after it |

Leaving a page is `stop`, not `close`: the page may come back from the browser's own cache. A driver calls `step` for one
event at a time, and hands over every effect of it before the next; an event that arrives meanwhile waits its turn, and
none is lost where handing one over throws. What the session reports of a source goes with the rows it describes:
`searched`, `reason`, `as_of` and `data`, of the rows shown and no others.

Effects are `send(source, number, question)`, `cancel(source, number)` and `wake_in(ms)`, the earliest time anything
waits for, as a delay, replacing the one before. It is sent after every event that leaves something to wait for, so a
timer that fires early is set again. Numbers count up for the whole session and never restart, `stop` included, so a
late answer can't be taken for a new one; an answer to a number cancelled, stopped or given up on is dropped, and giving
up cancels. A failure that says when to come back keeps that time, whatever became of its number, and `stop` does not
forget it [S7].

What each source sets: its wait, and the quiet after which a change is not made to wait [S8]; its least letters; whether
empty text is asked; whether old rows stay while asking; how many answers it remembers and for how long [S9]; and when
to give up. The specification says exactly how: `web/packages/suggest/spec/spec.txt`, with its schemas and cases, is the
contract and the session from here on, and this section is why.

**Tried**: a model of the first rules ran 4,000 random sequences with timers firing early, the clock set back, late answers
and stops, and left a question stuck in a third of them. A model of these, driven in real time with a clock that jumps,
holds on 3,000: none stuck, none cancelled late, none sent before its time, none after a stop, and no rows of an earlier
text. Dropping any of three of the rules breaks one of these.

A throwaway picker of these rules was run in Chromium 148 and Firefox 150, and each rule's test fails with the rule
switched off. It found two faults in the rules that reading had not: an Escape pressed while a question waited, and a
list that landed inside the label. Chromium's own input-method pipeline was used for composition. The built
picker was tried by hand in Safari 27 on macOS **[owner, 2026-12-01]**: a change of text, Escape while waiting, an answer
held while a row is highlighted or pressed, a press that slides off, and Tab each did what its rule says. That was
before the second review's fixes; after them, a submit before any answer ended its question there too. **Not tried, or with no record of it**: VoiceOver beyond the owner's own
pass, composing in WebKit, a phone, any other screen reader.

A loaded list is a source that answers at once, by the text layer, near fallback included.

## 5. Files and packages

**Step 1, as built.** Everything is in `web/packages/suggest/`: `spec/` (the specification, its schemas and cases, and the
checker, `spec/check.py`, one script a host runs on Python 3.12 or later), `src/`, and the one file, `picker.bundle.js`.
A Python package now would need a release of the family, which this step has none of **[owner, 2026-12-01]**. `spec/` moves
to `packages/suggest` in step 2 **[ours]**, and there is one copy of it before and after. The table is the shape after step 2.

| | |
|---|---|
| `packages/suggest/src/threetears/suggest/spec/` | the single source: the normative text (`spec.txt`, so CI does not take it for documentation), the tables with the Unicode licence, JSON Schemas (2020-12), and the cases as JSON lines |
| `3tears-suggest` | `.text`, `.contract`: standard library only. `.check` runs the recorded questions against a host's own route and says where an answer breaks the contract, so a host in any language can be checked [C2] |
| `3tears-suggest[wire]` | `.wire`: `TolerantWireModel` for questions, answers and failures, from core. It parses bytes itself and raises its own error, built of a code and a place, since pydantic's `.errors()` and `JSONDecodeError.doc` hold what was typed [P1] |
| `@3tears/web-suggest` | `/contract`, `/session`, `/text`: no dependency, no DOM, no bundler. The tables ship as a generated module, held to the source by a test. `/picker`: the listbox, the one module that touches the DOM |
| `picker.bundle.js` | the contract, the session and the picker in one file that imports nothing, generated from the modules above and held to them by a test, so a page with no bundler can vendor it by its hash |

A C probe of the text rule, about a hundred and fifty lines, runs in CI, so a step that needs a Unicode library fails
there **[ours]**.

## 6. Conformance to the family's rules

| Rule | |
|---|---|
| Lockstep, bounds, minor for a new package, namespace, imports declared, underscores | conforms; both packages join the release lists and `.testament.toml`'s areas |
| A web package joins when two apps need it, **extracted from code proven in one** (`web/README.md`) | excepted by the owner, 2026-12-01, for this package: needed by more than two apps, and their copies disagree |
| A wire model read across a deployment is a `TolerantWireModel` | conforms: question, answer and failure are all inventoried |
| Sender posture on NATS receivers | conforms: the envelope and its declaration |
| Every public name has a caller | each is recorded with the app that calls it, and one with none is not exported. Waiting for theirs: `resolveQuestion`, `readResolve` and `decide`, for the resolver with no screen (requirements, section 5), and the session's `retry`, which a page with a button to try again sends |
| A failure reaches the caller or an operator | pure code raises; the driver turns a rejected send into `failed` |
| CI runs what changed | `spec.txt` is not `*.md`; `web.yml` gains the spec's path [F5] |
| Typed text unrecorded | a marked text goes through every failure path and is searched for in every message, `repr`, `.errors()` and log |
| Tables, migrations, epochs, partitions, whole reads, KV, UUIDv7 | inapplicable: nothing here stores |
| Text under its heading, no work-cycle names, changelog names consumer changes | conforms |

## 7. Order

Each is its own plan. A step that needs no family release says so, and may ship as a vendored file from a commit.

1. **One picker** (no family release): the contract, whole, with its schemas and cases; the session with its cases; the
   web listbox; the one file; and the checker. A second port of the contract and session, in another language and by
   someone new, passes with no question left before the version is frozen. It is a pre-release, and may still change,
   until a second, different app has used it. A host in any language can build its route against the checker first.
2. **The text rule**: the specification of it, its tables and cases, the Python implementation that produces none of
   them, and JavaScript. Local lists, misspellings and the strict fold's `name` come with it. Proven by one resolver
   and one local list. React follows the listbox, proven on a second app's picker.
3. The word index, once a host has shipped its own. Native, with its first app.

## 8. What differs from the issue

| Issue | Here | Why |
|---|---|---|
| `loose` from each side's Unicode functions | frozen tables | 327 code points folded differently, 4,699 were words to one side only |
| every mark dropped | diacritics only | Hindi and Tamil lost their vowels; が became か |
| `plain` beside `loose` | left out; `strict` is for telling names apart | `plain` breaks prefixes and has no taker |
| run from a word's start only | and, for a list in the process, anywhere | no surveyed palette or filter uses word starts |
| near: five letters | and four after collapsing, one alphabet | `zzzzz` matched everything; two Korean syllables qualified |
| one question | suggest and resolve | acting on a list of suggestions picked C for C#, and one of two namesakes |
| complete or stopped | `all`, `some`, `skipped`; `more` apart | a source that can't say, and "nothing was asked" |
| label only | `via`, `kind`, `detail` | aliases, mixed lists and namesakes are in most apps |
| access checked after the range | still the host's, in its query or after; the answer may not claim more than it looked at | a visible thing behind hidden ones was reported as absent |
| session in JavaScript | a reducer any language can port | timers and sockets are what don't port |
| the text rule first | a whole picker first, the text rule second | the list is what apps get wrong, and no picker the survey found needs our matching to be drawn |
| the word index and word list | stay in the issue | the issue's own order; what the review found goes there |
| a chat platform and native as takers | none today | the one chat autocomplete handler found answers empty, and no native search field was found |
