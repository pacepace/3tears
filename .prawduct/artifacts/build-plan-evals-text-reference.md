---
artifact: build-plan
version: 1
scope: evals-text-reference
branch: evals/text-reference
base: evals/main
working-branches: []
partition: "Chunks 01 and 02 sequential, one Opus builder in an isolated worktree reset to this branch's tip; the main session integrates on evals/text-reference, runs each chunk Critic, the full suite once and the boundary review, then merges into evals/main with the owner's go."
last_validated: 2026-12-11
---

# Build plan: an evidence document carries the host's text map onto its source

## Goals

**Response taken:** Proceed, citing the owner's decision of 2026-12-11 on the text-reference record
(`.prawduct/artifacts/decision-text-reference.md`, status decided: "Yes to all") and the owner's "yes to all" of
2026-12-11 that starts this follow-up after `.14`. The shape is the record's "Draft shape of the host's map", revised
with Discodon's critique (b5e69e30a); the open points were settled with Discodon on 2026-12-11, against what it emits on its feat/text-reference branch.

**Problem:** a candidate is often shown a text X that is not the document a source holds: a prefix cut, sentence
excerpts joined by a gap marker, or a render of a raw JSON response. Since `.14`, 3tears stores X's SHA-256
(`ClaimGrade.documents`) and each cited sentence id's code-point span into X. But nothing ties X to the document it came
from, so a citation in X cannot reach a source's statements by code. The decided model says the host that cuts,
excerpts or renders emits a **text map** from X onto its source Y, and 3tears accepts and stores it.

**Success:**
- An evidence document may carry `source`: a text map from its text X onto one or more source documents, each named
  `doc_<sha256 of its exact UTF-8>`.
- 3tears checks everything that can be checked without the sources, at construction, and refuses a map that fails,
  naming the piece and the rule it broke.
- The map is stored with the evidence, survives every round trip (trace, export, re-grade) byte-for-byte, and is read
  back unchanged.
- The map decides nothing: no claim grade, fingerprint, verifier identity, pooling key or evidence digest reads it. A
  cell graded with and without a map grades the same.
- A host that sends no map sees no change.

**The shape:**
- `EvidenceDocument.source` (optional, left out while None): `{document, pieces}`. `document` is the default source.
- A document id is `"doc_"` + the SHA-256 (lowercase hex) of the source's UTF-8 encoding: exact text, no normalization.
  For a UTF-8 response body with no BOM, kept as decoded, this equals the fetch record's `body_sha256` (#1473), which
  joins a map to its fetch for free. The spec says so.
- Each piece has `at: [s, e)`, code points in X, and is exactly one of:
  - a **span** (`from: [s, e)` in its source, `decoder`, and an optional per-piece `document` that overrides the
    default);
  - a **literal** (`literal`: host-written text);
  - a **rule** (`rule`: a versioned joiner label such as `excerpt@1`, and `text`: the joiner text it wrote).
- Decoders are a closed, versioned set: `identity@1` and `json_string@1`. An unknown decoder is refused.
  `json_literal@1`, from the draft, is left out because no host emits it (Discodon copies numbers and dates as
  strings, or writes them as host text). Adding it later is an additive minor.
- Rules carry their text, and the label is a name only. 3tears holds no joiner registry, for three reasons
  (Discodon, 2026-12-11):
  - One rule writes several texts. `excerpt@1` writes `" "` between adjacent passages, `" … "` between non-adjacent
    ones, and `"…"` at a cut end.
  - Which text is right depends on adjacency in the source, which 3tears cannot see.
  - A registry would tie every host joiner change to a 3tears release.

  Host separators that come from a template (`", "`, `" to "`) are literals.

**What 3tears checks without the sources:**
- The `at` ranges are contiguous and in order, and cover X exactly: the first starts at 0, each starts where the last
  ended, and the last ends at `len(X)`.
- No piece is empty.
- A literal's text equals X[at], and a rule's text equals X[at]. A rule label matches `<name>@<version>`.
- `identity@1`: the `from` length equals the `at` length.
- `json_string@1`: the `from` length is at least the `at` length, since escapes only lengthen the source.
- `from` is a valid range (0 <= s < e), and every document id is well formed.
- At most 16,384 pieces per map, with a refusal naming the count. Discodon's largest render is a MusicBrainz credits
  render: about 3,500 pieces at the worst, a few hundred typically, at its default line cap, which an operator can
  raise. `CLAIM_TRACE_BYTES` bounds the bytes anyway.

Whoever holds a source checks each span through its decoder. That is not 3tears' job and is out of scope.

**Out of scope:**
- The join's outcome record (waits on #3727, eval cells telling Hearsay).
- A helper that maps a citation's span in X onto source pieces (Discodon: not needed now, since the join waits on #3727).
- Verifying spans against a source.
- Any Hearsay call.

**Decisions made in planning (mine, flagged for the boundary review):**
- The map is provenance only and sits outside every identity, so a host can add or fix a map without moving a single
  fingerprint or splitting a pool. It counts toward `CLAIM_TRACE_BYTES` like the rest of the evidence.
- Core schema minor 15.29, additive. 15.28 shipped in `.14` (pinned by Discodon), so it is never reshaped (learning:
  a minor a consumer pinned is shipped).
- Refused at construction, never repaired: a malformed map is the host's defect, and silently dropping it would lose
  the provenance the host meant to give.

**Decisions made mid-build (mine, flagged for the boundary review):**
- Chunk 01: the decoder vocabulary is open, not closed. Under `versioning.py` a new value in a closed vocabulary is a
  major, so adding a decoder later is an additive minor only if the vocabulary is open. An unknown decoder is still
  refused at this build's minor. A new piece KIND, by contrast, is a major.
- Chunk 01: rule labels are `[a-z][a-z0-9_.-]*@[1-9][0-9]*`. The grammar is stated in the field description.
- After the Chunk 01 review: the map yields to everything else at the byte caps, so it never costs a grade.
  Documents are measured against `CLAIM_DOCUMENT_BYTES`, and the trace against `CLAIM_TRACE_BYTES`, without their maps
  for every decision: the evidence check, the runner's evidence-alone check, `within_the_trace` trimming, and the
  re-grade's room check. Where the maps would not also fit, every map in the cell is dropped before storing, and the
  drop is recorded (a disclosed flag on the evidence, read by the report as a caveat), never silently. The alternative,
  qualifying the prose to "a map can cost web checks near a cap", lets a provenance field change readings.
- Rule labels `[a-z][a-z0-9_.-]*@[1-9][0-9]*`, why: the grammar covers every label a host writes today
  (`excerpt@1`, and `excerpt-gap@1` from the decision record), and a label is a name, not prose. Widening it later is
  not additive: every older build would refuse a stored trace carrying a wider label. So widening needs a major, or
  newer-minor tolerance added first.
- After the boundary review: fields an evidence fingerprint derives automatically are left out at their declared
  default, so a field added with a False or 0 default moves no stored fingerprint. One public owner on `ClaimEvidence`
  states what counts as map provenance, and every cap decision, the trace check, the digest and the re-cut comparison
  read it. A stored read never refuses a trace over the cap because of its maps (an older build can write one): it
  drops them and records the drop.
- After the Chunk 01 review: a re-cut whose documents differ from the stored ones only in `source` is not a change of
  documents. The stored map stays as it was, since ClaimCut stores no documents.

**Level:** Medium: a stored-shape addition with validation, no grading change.

## Build Chunks

### Chunk 01: the map is accepted, checked and stored

- **Deliverables:**
  - The map's models in the evals schema, beside `EvidenceDocument`, exported where `EvidenceDocument` is.
  - `EvidenceDocument.source`.
  - Validators for every check above.
  - Core minor 15.29 in `packages/evals/src/threetears/evals/schema/versioning.py`, with the MIGRATIONS 15.29 note and the CHANGELOG Unreleased entry
    (Hosts: how to send a map, the checks, and that it decides nothing).
  - Surface tiers (provisional) and `packages/evals/api/surface.json` regenerated.
- **Tests:**
  - Each check refuses its own failure, naming the piece: a gap, an overlap, out of order, short of `len(X)`, an empty
    piece, a literal or rule text that differs from X, a malformed rule label, a decoder length rule broken, an unknown
    decoder (including `json_literal@1`), a malformed document id, and past the cap.
  - A map in Discodon's actual form passes: excerpt passages joined by `excerpt@1` rule pieces carrying `" "`, `" … "`
    and `"…"`, and a render of `json_string@1` spans and literals across two source documents.
  - A code-point case: X with an emoji and a combining mark, so positions are code points, not UTF-16 or bytes.
  - Round trip through JSON and through the trace store.
  - A 15.28 reader keeps `source` under its newer-minor tolerance.
- **Acceptance:** Discodon-form maps validate; every check has a refusing test; no existing test or golden
  moves except the surface and core pins.

### Chunk 02: the map travels and decides nothing

- **Deliverables:**
  - The map survives every path that carries evidence:
    - the claim trace;
    - `campaign_export`'s claim evidence;
    - a re-grade under either definition (`regrade`, `result_regrade_claims`), which keeps the stored map;
    - the held-out and writer-case exports, if they carry evidence.
  - A test that a cell graded with and without a map yields identical grades, fingerprints, verifier identity and
    pooling coordinates.
  - The map yields at the caps (see the mid-build decisions): measurement without maps for every cap decision; maps
    dropped as a whole, and the drop disclosed, when they don't fit; tests that a near-cap cell grades identically with
    and without a map, at the document cap, at the trace cap with web checks, and at the re-grade room check. The
    CHANGELOG, MIGRATIONS 15.29, versioning ledger and field description say exactly that.
  - `packages/evals/src/threetears/evals/kernel/claims/cuts.py`: compare re-cut documents without `source`, with a test.
  - Forward-compatibility notes beside the model and `TEXT_MAP_PIECES`: a new piece kind is a major, and raising the
    cap makes older builds refuse newer traces. Check whether `counted_evidence` re-validates without the newer-minor
    context, and fix it if it refuses a newer decoder on a stored map.
  - The docs page on host evidence (where `EvidenceDocument` is documented) gains the map, with the record's example.
- **Acceptance:**
  - Every carrying path round-trips the map byte-for-byte.
  - The decides-nothing test passes.
  - The full unit suite runs once and is recorded.
  - Boundary review (`cumulative`), then the owner's go to merge into `evals/main`.
