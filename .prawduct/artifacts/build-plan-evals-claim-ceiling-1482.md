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
them. Stored fields are a core schema minor (15.31) with its ledger line; nothing shipped is reshaped.

**Acceptance:** a run whose $-cap refuses a claim criterion stores the hold and what was left on its stop record,
logs both, and `run_get` states both; a run whose cap refuses a cell's dims does the same without a criterion; an
unpriced refusal says it could not be priced. The figures equal the criterion's own `criterion_ceiling` and the
cap less what was spent and held.

## Chunks 02 and 03: tighten (held for the owner)

Not built. Both tightenings rest on a premise the code does not bear out; see "Open questions".

## After

Chunk 01 discloses and changes no price, so the ceilings are as before. The last column is the most a tightened
evidence bound could reach: the same script with every verify call's evidence priced at exactly the bytes the step
sends for that shape (a floor on any true bound, not a bound).

| cell shape | before | after chunk 01 | evidence at bytes sent |
|---|---|---|---|
| 5 stops, 50 run pages | $2.69 | $2.69 | $1.39 |
| 7 stops, 50 run pages | $3.23 | $3.23 | $1.56 |
| 11 stops, 50 run pages | $4.32 | $4.32 | $1.90 |
| 7 stops, 10 small documents | $1.38 | $1.38 | $1.34 |

## Open questions

1. **A repair already sends the evidence its batch sent.** A verify step's repair re-sends the whole evidence the step
   showed its batch (`_repair` sends `before.shown.numbered()`, the step's shown evidence), and a web repair re-sends
   the claim's windows. So the bound on what a repair sends is the bound on what its batch sends, and pricing repairs
   at the evidence they send changes nothing. The slack is in the evidence bound itself: for the 50-page shape it
   prices 581,160 bytes where the step sends 85,816. It counts four bytes a character (240,000 for text the step reads
   60,000 characters of) and a numbered line for every sentence of every document, not only the ones the step reads.
   A true bound on the evidence sent would count the bytes of the widest characters the documents hold within the
   page budget, and the sentences those characters can hold. It applies to every verify call (batches, re-ask and
   repairs alike, since they send the same evidence), and the web windows' bound has the same shape (four bytes a
   character, a line every two characters). Decision wanted: tighten the evidence and window bounds for every call
   that sends them, or something else.
2. **No reply schema bounds a reply, and reasoning bills as output.** The claim steps' schemas set no `maxItems` or
   `maxLength`, so none bounds its reply's size. The calls go on the judge's client, which asks for reasoning (8192
   of its 10240 output tokens; a model taking effort words only, like the prod judge, is held by the 10240 cap
   alone), and reasoning tokens bill as output. So the reply schema's maximum is not a bound on what a call bills.
   It becomes one only if each claim call is sent with a smaller output cap, which the completion port cannot ask
   per call today, and which risks cutting a reasoning judge short. Decision wanted: drop this tightening, send claim
   calls with a smaller output cap (a port change for hosts), or bound the schemas (a definition change that moves
   every criterion's fingerprint, and still leaves reasoning unbounded).
3. **The issue's own figures were not reproduced exactly.** The issue did not state the web budget, the per-document
   share or the judge's output rate; the plan's script states its assumptions.
