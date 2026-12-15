---
artifact: build-plan
version: 1
scope: evals-aa-disclosure-1550
branch: evals/aa-disclosure-1550
base: evals/main
partition: "One builder in the worktree .claude/wt/evals-aa-disclosure-1550, cut at origin/evals/main; one chunk. The main session runs the declared suites and the merge into evals/main."
last_validated: 2026-12-15
---

# Build plan: every A/A check is on the page, and on the first screen unless it is met (#1550)

## Goals

**Response taken:** Proceed, citing #1550 and the A/A check's plan (build-plan-evals-aa-replicate-842.md).

**Problem:** `assemble_aspects` stores each aspect's A/A checks on `bundle.checks`, but the only consumer
(`report_input_build._aa_check`) reaches the page through `_set_aside_by`, which fires only for an `improved` contrast
whose A/A separated. A `met`, `undecided` or `insufficient` result, or a separated one beside no improved contrast, was
printed nowhere.

**Success (the issue's Ask):**
1. Each aspect's A/A result is printed in every `report_read` format: its verdict, the readings it covered, the arms it
   covers.
2. It is on the first screen when it is anything but `met`.

**Decisions (mine, flagged for the boundary review):**
1. **Where it prints.** Three blocks, the shape every other per-aspect setup disclosure takes
   (`campaign/provenance.py`): a first-screen line (`caveat-aa`, section `warnings` on a campaign's page, `header` on an
   aspect's) only where some check is not `met`, naming the aspects (separated ones first); an aspect's own methods line
   (`setup-aa`, folded in Disclosures), the full statement, every result including `met`; and a row of the campaign's
   Test setup table. One owner for the words: `report/campaign/aa_words.py`. Markdown and HTML draw blocks, so both
   forms hold them.
2. **JSON.** An aspect's JSON is its bundle, which already holds `checks`. A campaign's JSON gains `aspects[].aa` (the
   checks), so `CAMPAIGN_JSON_SHAPE` moves 6 to 7 (never reshape a shape; the two pins on 6 are updated).
3. **Typed side.** `Aspect.aa` on the report input (left out while empty, and outside the digest beside `looks`, being read off the bundle's checks; `report-input/1` has no minor and every addition has been a left-out-when-empty field) and one caveat per
   aspect and reason, kind `aa_check`, class B (the evidence is not what it appears), reach `report`, raised for any check but
   `met`; it ranks by the existing rows (rank 2 where separated, the class B row otherwise), is silenced by the
   set-aside caveat on the same readings, and its remedy by reason, `add_cases` where it has none. This feeds the typed
   `first_screen`.
4. **Not done: naming the arm that was set up twice.** `Check` records the arms it covers, not the arm set up again or
   its replicate; the page says "an arm set up twice". Recording it is a `Check` field and a bundle change of its own.
5. The writer's report-document page draws its own words; its evidence record folds the aspects' pages, which carry the
   new lines.

## Build Chunks

### Chunk 01: the A/A check on the page, the campaign JSON and the typed first screen

- `packages/evals/src/threetears/evals/analysis/report/campaign/aa_words.py` (new), `packages/evals/src/threetears/evals/analysis/report/campaign/provenance.py`, `packages/evals/src/threetears/evals/analysis/report/aspect/method.py`,
  `packages/evals/src/threetears/evals/analysis/report/model.py` (shape 7, `aa`), `packages/evals/src/threetears/evals/analysis/report/doc_page/words.py` (the caveat's label), `packages/evals/src/threetears/evals/analysis/report_input.py`,
  `packages/evals/src/threetears/evals/analysis/report_input_build.py`, `packages/evals/src/threetears/evals/analysis/caveats.py`, `docs/eval-report-kit/schema/report-input.schema.json`.
- Tests: `packages/evals/tests/test_aa_disclosure.py`; the two shape pins; the hot-path goldens' json entries.
