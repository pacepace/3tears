---
artifact: build-plan
version: 1
scope: evals-claim-view-drops
branch: evals/claim-view-drops
base: evals/main
partition: "One chunk, built in the main session (small: one view field, its type, the synthetic launch view, tests, generated surface docs). The main session runs the Critic and the evals suite, merges into evals/main and the Discodon integration line, and cuts discodon-search-extract.23."
last_validated: 2026-12-15
---

# Build plan: a host's claim reader sees the items a cell's extraction dropped (#1478 follow-up)

## Goals

**Response taken:** Proceed, as the completion of #1478 (owner-approved 2026-12-14, "do what you think is best"),
on Discodon's report of 2026-12-15 with evidence.

**Problem:** #1478 grades a cell whose extraction dropped items, where before the criterion was lost. A host's
`ClaimReader` is handed `ClaimView`, which `claim_view` (`packages/evals/src/threetears/evals/kernel/claims/derived.py`)
builds from `grade.claims` alone. A reader therefore computes per-unit and share readings over the claims kept, with
no way to know the population shrank, and an arm whose extractor drops items reads cleaner than one that drops none.
Under `.21` such a cell never reached a reader. Discodon's `read_caveats` and `read_session_claims` are affected.

**Success:**
- `ClaimView` gains `dropped: tuple[ViewedDroppedClaim, ...]`, in the grade's order: each dropped item's text and
  excerpt as the model gave them, its scope, specific, hedged and attributed tags, its unit (its segment's under the
  view's evidence, as a kept claim's is), its segment, and the failure that dropped it. Added at the end with a default
  of `()`, so a host constructing a view (in its own tests) keeps working; `ClaimView`'s docstring already promises it
  grows by adding fields.
- `ViewedDroppedClaim` (`packages/evals/src/threetears/evals/kernel/host/measures.py`) is exported where `ViewedClaim`
  is, at its tier, and appears in the generated surface docs and API snapshot.
- The launch's synthetic views (`_SYNTHETIC_VIEWS`) include a cell whose only listed item was dropped, so a reader that
  breaks on drops is refused at launch, before any spend.
- The engine does not itself mark a host reading on a cell with drops as a bound: what a host reading means is the
  host's. The view gives the host what it needs to withhold or bound, and the reader's docs say so.

**Out of scope:** any schema change (the view is not stored); the report's per-arm drop caveat (#1510).

## Chunk 01: the view carries the drops

Deliverables:
- `packages/evals/src/threetears/evals/kernel/host/measures.py`: `ViewedDroppedClaim`; `ClaimView.dropped`; the
  `ClaimReader` comment names the drops.
- `packages/evals/src/threetears/evals/kernel/host/__init__.py`: export.
- `packages/evals/src/threetears/evals/kernel/claims/derived.py`: `claim_view` fills `dropped`; a third synthetic view.
- `packages/evals/tests/test_claim_derived_readings.py`: the view carries a grade's drops with their units; a reader
  failing on a dropped item is refused at launch; the view's field set.
- Generated: `packages/evals/api/surface.json` and the tier entry in
  `packages/evals/src/threetears/evals/surface_tiers.json` (the reference and surface docs list no view type, so their
  generators change nothing).
- `CHANGELOG.md`, `.prawduct/changes/evals-claim-view-drops.md`.

Done when: the evals suite passes, the Critic finds nothing blocking, and the change is merged into `evals/main` and
tagged `discodon-search-extract.23` on the Discodon integration line.
