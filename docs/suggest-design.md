# Suggestions while typing: design

**Status:** agreed by the owner, 2026-12-01 (issue #1357). Answers
[suggest-requirements.md](suggest-requirements.md); ids in brackets are its requirements. Nothing is built. It settles
the shape. The exact text, every constant and every case belong to the specification, which is the first thing built.

## 1. Shape

The product is a published specification with recorded cases. The Python and JavaScript packages are its first two
implementations, with no standing over a third.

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
| `searched` | `all`: everything that could match was looked at. `some`: a bound was reached, or the source can't say. `none`: nothing was asked (too short) | `some` |
| `more` | `yes`, `no` or `unknown`: further matching rows exist beyond these | `unknown` |
| `total` | how many match, where known | absent |
| `rows[].match` | `exact` or `approximate`; an answer holds one or the other, and `approximate` only with `searched` `all` | absent: `exact`; an unknown word: `approximate` |
| `rows[].via` | the other text that matched, in pieces [T9] | absent |
| `rows[].kind`, `.detail`, `.data` | the app's | absent |

Ids are unique within an answer. A row missing its `id` or `label` makes the answer a failure.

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
id prefix, a unique part of a title). An unknown `how` reads as `other`. A client acts on `one` by `id` or `name`, and on
the rest only where its app says so [C6], so an app with a looser rule keeps it, in the open. Equal names are few, so a
host reads them to the end and applies access wherever it likes; one that stops early answers `unsure`, never `one` or
`none` [P3].

### Failure
`{"error": {"code": "throttled", "message": "...", "retry_after_ms": 500}}`, the family's shape
(`sidecar-http-contract.md`).

| `code` | HTTP | |
|---|---|---|
| `invalid` | 400 | the question breaks the schema |
| `unsupported_version` | 400 | names the versions it takes |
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

`step(state, event, now) -> (state, effects)`, over suggestions only. `now` is whole milliseconds, taken as
`max(now, last)`, so a clock going back delays nothing [S1, S5].

| Event | Carries |
|---|---|
| `ask` | text, context, limit. The same three again do nothing [S6] |
| `wake` | |
| `answered` | source, number, answer |
| `failed` | source, number, code, when to come back [S7] |
| `retry` | source |
| `reset`, `close` | after `close`, nothing has an effect |

Effects are `send(source, number, question)`, `cancel(source, number)` and `wake_at(time)`, the one earliest time, sent
only when it changes. Numbers count up for the whole session and never restart, so a late answer can't be taken for a new
one. Each source sets its wait, least letters (letters and digits of the key, or code points where no text layer is
used), whether empty text is asked, whether rows of the last answer in the same context stay while asking (marked so),
and when to give up. `cancel` goes out when the text changes, not when the wait ends [S2].

A loaded list is a source that answers at once, by the text layer, near fallback included.

## 5. Files and packages

| | |
|---|---|
| `packages/suggest/src/threetears/suggest/spec/` | the single source: the normative text (`spec.txt`, so CI does not take it for documentation), the tables with the Unicode licence, JSON Schemas (2020-12), and the cases as JSON lines |
| `3tears-suggest` | `.text`, `.contract`: standard library only |
| `3tears-suggest[wire]` | `.wire`: `TolerantWireModel` for questions, answers and failures, from core. It parses bytes itself and raises its own error, built of a code and a place, since pydantic's `.errors()` and `JSONDecodeError.doc` hold what was typed [P1] |
| `@3tears/web-suggest` | `/contract`, `/session`, `/text`: no dependency, no DOM, no bundler. The tables ship as a generated module, held to the source by a test |

A C probe of the text rule, about a hundred and fifty lines, runs in CI, so a step that needs a Unicode library fails
there **[ours]**.

## 6. Conformance to the family's rules

| Rule | |
|---|---|
| Lockstep, bounds, minor for a new package, namespace, imports declared, underscores | conforms; both packages join the release lists and `.testament.toml`'s areas |
| A web package joins when two apps need it, **extracted from code proven in one** (`web/README.md`) | excepted by the owner, 2026-12-01, for this package: needed by more than two apps, and their copies disagree |
| A wire model read across a deployment is a `TolerantWireModel` | conforms: question, answer and failure are all inventoried |
| Sender posture on NATS receivers | conforms: the envelope and its declaration |
| Every public name has a caller | each is recorded with the app that calls it, and one with none is not exported |
| A failure reaches the caller or an operator | pure code raises; the driver turns a rejected send into `failed` |
| CI runs what changed | `spec.txt` is not `*.md`; `web.yml` gains the spec's path [F5] |
| Typed text unrecorded | a marked text goes through every failure path and is searched for in every message, `repr`, `.errors()` and log |
| Tables, migrations, epochs, partitions, whole reads, KV, UUIDv7 | inapplicable: nothing here stores |
| Text under its heading, no work-cycle names, changelog names consumer changes | conforms |

## 7. Order

Each is its own plan and release.

1. **The specification**: text, tables, schemas and cases, with a Python implementation that produces none of its cases.
   It is frozen when a second port, in another language and by someone new, passes with no question left.
2. **The packages**: Python wire, JavaScript text, contract and session, proven by one resolver and one local list.
3. **The web listbox, then React**, proven on two apps' pickers.
4. The word index, once a host has shipped its own. Native, with its first app.

## 8. What differs from the issue

| Issue | Here | Why |
|---|---|---|
| `loose` from each side's Unicode functions | frozen tables | 327 code points folded differently, 4,699 were words to one side only |
| every mark dropped | diacritics only | Hindi and Tamil lost their vowels; が became か |
| `plain` beside `loose` | left out; `strict` is for telling names apart | `plain` breaks prefixes and has no taker |
| run from a word's start only | and, for a list in the process, anywhere | no surveyed palette or filter uses word starts |
| near: five letters | and four after collapsing, one alphabet | `zzzzz` matched everything; two Korean syllables qualified |
| one question | suggest and resolve | acting on a list of suggestions picked C for C#, and one of two namesakes |
| complete or stopped | `all`, `some`, `none`; `more` apart | a source that can't say, and "nothing was asked" |
| label only | `via`, `kind`, `detail` | aliases, mixed lists and namesakes are in most apps |
| access checked after the range | still the host's, in its query or after; the answer may not claim more than it looked at | a visible thing behind hidden ones was reported as absent |
| session in JavaScript | a reducer any language can port | timers and sockets are what don't port |
| the word index and word list | stay in the issue | the issue's own order; what the review found goes there |
| a chat platform and native as takers | none today | the one chat autocomplete handler found answers empty, and no native search field was found |
