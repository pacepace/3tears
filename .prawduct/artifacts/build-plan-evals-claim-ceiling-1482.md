---
artifact: build-plan
version: 2
scope: evals-claim-ceiling-1482
branch: evals/claim-ceiling-1482
base: evals/main
working-branches: []
last_validated: 2026-12-13
depends_on:
  - artifact: api-contract
governed_by:
  - artifact: project-preferences
    dispositions:
      - "a failure reaches the caller or is recorded (docs/exceptions.md) → conforms: no handler added; the refusal's figures ride the existing stop record and log line"
      - "leading underscores are a stability contract → conforms: tests reach the hold through execute_run, the stored run and run_get"
      - "lockstep family versions; API growth ships in a MINOR → conforms: no version bump (work PRs never bump)"
      - "subagents run no heavy tests (owner) → conforms: the builder runs named files only; the main session runs the suite"
partition: "serial, one delegate (Opus) in an isolated worktree off evals/main; the main session integrates, runs the Critic and the evals suite on the pool"
---

# Build plan: a claim criterion's hold, disclosed and then tightened (#1482)

## Goals

**Response taken:** Proceed, citing the ruling. The owner, 2026-12-13 (`.prawduct/owner-rulings.md`, entry "six asks",
item 5): "disclose the hold now; then tighten the ceiling, repairs counted at the evidence actually sent and output at
the reply schema's maximum; a tokenizer comes last."

**The defect.** `criterion_ceiling` (from `criterion_steps`, `ClaimVerifier.price_ceiling`, `Model.price_ceiling`) is
the hold a claim criterion asks the run's cost cap for. It sits far above what grading bills, so a cap sized from
expected spend refuses claim grading with little spent, and nothing says how big the refused hold was.

**Out of scope (owner):** a tokenizer, or a measured bytes-per-token bound. Follow-up.

## Before: the issue's synthetic cells, recomputed with the engine's code

Script: the shapes of the issue comment (`units segs_per_unit seg_chars ndocs doc_chars` = `5|7|11 2 400 50 6000`
and `7 2 400 10 1500`), `grounded_in: ["run"]`, pages 6000 per document, 60000 in all, windows of 1500; repairs
2 rounds, 6 items; a web budget of 2 queries a claim, 4 claims checked, 3 results a query, 4000-character pages,
1000-character windows; one search $0.005; every token at $0.125 per million, 10240 output tokens a call. The issue
did not state the web budget, the per-document share or the output rate, so these are assumptions and the figures
differ from the issue's table; the ratios are what the plan reads.

| cell shape | issue's ceiling | recomputed ceiling |
|---|---|---|
| 5 stops, 50 run pages | $3.20 | $2.69 |
| 7 stops, 50 run pages | $3.75 | $3.23 |
| 11 stops, 50 run pages | $4.85 | $4.32 |
| 7 stops, 10 small documents | $2.08 | $1.38 |

## Chunk 01: disclose the hold

**Delivers:** when the cap refuses a cell's judging or a claim criterion because it has too little left, the run's
stop log line states the hold the refused phase asked for and what the cap had left for it, and names the criterion
when it was one; later refusals in the same run log the same. The stop record (`BudgetStop`) stores the first
refusal's hold, what was left and the criterion, so `run_get` (the summary's stop line) and a job's status line state
them. Stored fields are a core schema minor (15.32, after #1487 took 15.31) with its ledger line; nothing shipped is reshaped.

**Acceptance:** a run whose $-cap refuses a claim criterion stores the hold and what was left on its stop record,
logs both, and `run_get` states both; a run whose cap refuses a cell's dims does the same without a criterion; an
unpriced refusal says it could not be priced. The figures equal the criterion's own `criterion_ceiling` and the
cap less what was spent and held.

## Chunk 02: the verify steps' evidence bound, at the documents' own characters

**Ruling:** the owner, 2026-12-13 (`.prawduct/owner-rulings.md`, entry "#1482 bound; #1487", item 1): tighten the
claim verify steps' evidence bound for every verify call, batches included, to each document's actual character
widths and only the sentences the page budget can show, still a true upper bound.

**Delivers:** `ClaimVerifier`'s evidence bound counts (a) the bytes of the widest characters the page budget lets the
step read, per document within its share and the widest of those within the step's total, each character at its
UTF-8 bytes as written or decomposed (NFKD), whichever is more, so the bound also covers the NFKC branch of the
prompt's token bound; (b) a heading per tile the step can take, not per tile of every document; (c) a line per
sentence the selected tiles can show: each tile is worth the document's sentences it overlaps plus two (a slice reads
at most two breaks the whole text does not, one where its start cuts a run of letters and dots, one where its end
cuts the last mark's following word), and the most any selection takes is each document's short last tile plus the
worthiest full tiles within the per-document and total counts, which a greedy takes. Repairs re-send their batch's
evidence, so they are priced at it with no separate change.

**Not changed:** the web check's windows bound (pages are not fetched when it is priced, so their widths and
sentences are unknown and four bytes a character with a line every two characters is the bound; a re-grade over
stored searches already prices the stored windows); the id width each line is priced at (the widest ref and index,
24 bytes, where a real id takes about 10), which the ruling did not name and is most of the slack left.

**Acceptance (tests, through `ClaimVerifier.price_ceiling` and `verify`, measured as the prompt's own token bound
counts):** a truth batch over documents of 4-byte letters, 4-byte emoji, U+FDFA and compatibility units, read whole,
is never shown more than its ceiling priced, and the excess is within the id allowance; a character NFKC widens is
priced above four bytes a character; documents of one-letter rows, one-word sentences, wide terminals,
abbreviations, initials, quotes and brackets, read in part at windows of 5, 7 and 11, stay within it; every
selection a claim can steer three documents to (every set of up to four anchors, the densest included) stays within
it, and the bound is under twice the densest; every slice of texts built to cut abbreviations, initials, wide
terminals, quotes and rows shows at most two sentences more than the text's sentences it overlaps, and some cut does
read one more.

## Dropped

- **Output at the reply schema's maximum** (owner, same entry, item 2): no claim step's reply schema bounds its reply
  (no `maxItems` or `maxLength`), and the judge's reasoning bills as output (8192 of its 10240 output tokens asked,
  and for a model taking effort words only the 10240 cap is the only stop), so the output cap stays the bound.
- **A tokenizer or a measured bytes-per-token bound** (owner, 2026-12-13, "six asks" item 5): out of scope; a
  follow-up.

## After

Before is `evals/main` at fd01cd342. The floor column is the same script with every verify call's evidence priced at
exactly the bytes the step sends for that shape: not a bound, the least any true evidence bound could reach.

| cell shape | before | after chunk 01 | after chunk 02 | floor |
|---|---|---|---|---|
| 5 stops, 50 run pages | $2.69 | $2.69 | $1.51 | $1.39 |
| 7 stops, 50 run pages | $3.23 | $3.23 | $1.71 | $1.56 |
| 11 stops, 50 run pages | $4.32 | $4.32 | $2.11 | $1.90 |
| 7 stops, 10 small documents | $1.38 | $1.38 | $1.38 | $1.34 |

For the 50-page shapes one verify call's evidence was bounded at 581,160 bytes and is now bounded at 128,960; the step
sends 85,816. The small-document shape is priced mostly by its web check and the extraction's repairs, which this
does not touch.

## Findings left open

- The web windows bound counts four bytes a character, which a character NFKC widens (U+FDFA, 33 bytes after NFKC)
  passes; a page of such characters would be refused mid-step as `hold_exceeded`, never past the cap. Not fixed here.
- The issue's own figures were not reproduced exactly: it did not state the web budget, the per-document share or the
  judge's output rate, and the plan's script states its assumptions.
