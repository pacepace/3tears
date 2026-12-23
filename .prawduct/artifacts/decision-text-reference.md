---
artifact: decision
scope: cross-stack text reference (3tears evals, Discodon, Hearsay)
status: decided (owner, 2026-12-11: "Yes to all")
date: 2026-12-11
inputs: Discodon develop 5fe37322b (code read, no data); Hearsay main 61e6ec65 (v0.28.25, contract 1.43)
---

# Decision: how a text shown to a reader is tied to the document it came from

## Why

3tears grades a candidate's claims against the evidence the candidate was shown. Hearsay holds documents and the
statements read from them. To join a 3tears citation to Hearsay's statements by code, both must name the same text and
the same positions. Today they mostly do not: Discodon hands 3tears a 16 KiB cut and sentence excerpts of a page while
Hearsay keeps the page; 3tears gets a MusicBrainz render while Hearsay keeps the raw JSON; lone surrogates are replaced
on one side only.

## The model

1. **A document** is `doc_<sha256>` of its exact UTF-8 text: no normalization, no trimming, no line-ending change. This
   is Hearsay's existing rule, enforced by its database.
2. **Positions** are `[start, end)` in Unicode code points (Python `str` indices) everywhere, including Hearsay's
   `GET /documents/{id}?start=&end=`. A UTF-16 or byte-counting client converts.
3. **A shown text X is described by a text map onto its source Y:** an ordered list of pieces, each either
   - a span of Y, read through a named decoder: `identity` (plain text) or `json_string` (a JSON string value, escapes
     counted in Y's positions, Hearsay's `Passage.json_string` convention); or
   - joiner text from a fixed, versioned rule (an excerpt's `" "` and `" <EXCERPT_GAP> "`).

   Whoever holds Y verifies X exactly: decode each piece's span, insert the joiners, compare. Every case is an
   instance: a prefix cut is one `identity` piece `(0, n)`; an inner-agent excerpt is several `identity` pieces with
   joiners; a MusicBrainz render is `json_string` pieces of the raw body; a Hearsay statement excerpt is one `identity`
   piece.
4. **Transforms belong to whoever applies them.** The host that cuts, excerpts or renders (Discodon) emits the map.
   Hearsay stores canonical texts and statements only, with no derived documents. 3tears stores the X it grades, X's
   SHA-256, its sentence-id spans into X, and the host's map when given.
5. **The canonical text of a JSON source is the raw body.** Hearsay's MusicBrainz, Discogs and Wikipedia-summary mappings
   read its JSON paths, with spans into the raw text. The render a candidate is shown maps onto it, so a citation in the
   render reaches Hearsay's statements by code. (The alternative, the shown text as canonical, leaves Hearsay's JSON
   statements never sitting in the text 3tears grades: the owner's trade, below.)

## Conditions

- **Nothing is cut before it is told.** Hearsay refuses over 2 MiB (`field_too_large`); a larger page goes in parts
  (`tell.part`, same address and offsets). Discodon's cuts for 3tears are then pieces of the told text.
- **Refused characters are replaced once, before every tell and every evidence hand-off:** lone surrogates and NUL.
- **Eval cells tell Hearsay nothing today** (`EVAL_CELLS_TELL = False`, owner 2026-11-29, #3727). Until that lands, the
  join resolves only for production reads, never for eval evidence.
- **Statements exist only after Hearsay reads** (median 44 minutes, later past its daily cap). The join waits on
  `reading.reached` and is never in the grading path.
- **3tears needs a Hearsay product key**; reads answer only a product that may see the witness (eval cells are a product
  of their own, Hearsay 2026-12-09).
- **The join read today** is `POST /lookup/said` keyed by the told event, filtered by span overlap; a read keyed by
  document and span is a new contract minor, built only if that proves short.

## What each side builds

- **Discodon:** the render span map in the MusicBrainz renderer (and any other renderer of a told JSON body); excerpts as
  span lists (its sentence splitter returns offsets into Y); surrogate and NUL replacement before both hand-offs; parts
  for pages over 2 MiB instead of a cut; the local reference (`sha256` of Y plus the map) on each evidence document.
  Separately, an existing defect: the Wikipedia summary tell sends only `extract`, with no media type, where Hearsay's
  route needs the summary JSON.
- **3tears:** in `.14`, each evidence document's SHA-256 and each sentence id's code-point span, and each candidate
  output segment's SHA-256. After `.14`: accept and store the host's text map per evidence document, check what can be
  checked without Y (pieces in order cover X, joiners match their rule), and record the join's outcome when Hearsay is
  read.
- **Hearsay:** nothing now. Later, a product key for evals and, only if needed, a read by document and span.

## Out of scope

Music tool reads (renders of the room's own library, no Hearsay witness) and the persona's web searches (Hearsay gets a
structured search, not a document) stay free-standing 3tears documents; the same map would apply if ever wanted.

## Decisions for the owner

1. Adopt the model: documents by exact SHA-256, code-point positions, shown texts as verifiable text maps, transforms
   owned by whoever applies them.
2. For JSON sources, the raw body is canonical and renders map onto it (both Discodon and Hearsay recommend), rather
   than the shown render being canonical.
3. Sequencing: Discodon's host work first; 3tears accepts the map in a follow-up after `.14`; the eval join waits on
   #3727.

## Draft shape of the host's map (for the follow-up after `.14`; not in `.14`)

Optional, on a host-supplied evidence document X (revised with Discodon's critique of its excerpt builder and
MusicBrainz renderer):

```json
"source": {
  "document": "doc_<sha256 of the default source's exact UTF-8>",
  "pieces": [
    {"at": [0, 31],    "literal": "Found 12 result(s) (40 in all)\n"},
    {"at": [31, 58],   "from": [1180, 1207], "decoder": "json_string@1"},
    {"at": [58, 65],   "literal": " score "},
    {"at": [65, 67],   "from": [1240, 1242], "decoder": "json_literal@1"},
    {"at": [67, 70],   "rule": "excerpt-gap@1"},
    {"at": [70, 402],  "from": [88, 420], "decoder": "identity@1", "document": "doc_<sha256 of a second page>"}
  ]
}
```

- Positions are code points. The `at` ranges are in order and cover X exactly; any kind of piece may start or end X.
- A **span** piece reads `from` in its `document` (the top-level one by default, so a render built from several raw
  responses names each) through a versioned decoder: `identity@1` (plain text); `json_string@1` (a JSON string's
  content without its quotes, a partial span allowed if it splits no escape; positions count escapes, Hearsay's
  `Passage.json_string` convention); `json_literal@1` (a JSON number, `true`, `false` or `null`, read as the raw token
  as written; where a renderer prints a number differently, that piece is a literal).
- A **literal** piece is host-written text, inline: template words and computed values ("Found 12 result(s)", "?" for
  a missing date). It reaches no source: a claim citing it is grounded on the host's own words, which is what the
  candidate read.
- A **rule** piece names a versioned joiner whose text is fixed (`excerpt-gap@1`): a named special case of a literal.
- 3tears checks without the sources: the pieces cover X in order, and every literal and rule text equals X at `at`.
  Whoever holds a source checks each span through its decoder.
