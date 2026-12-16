---
artifact: build-plan
version: 1
scope: evals-claims-web-1554-1553
branch: evals/claims-web-1554-1553
base: evals/main
working-branches: []
last_validated: 2026-12-15
governed_by:
  - artifact: project-preferences
    dispositions:
      - "a failure reaches the caller or is recorded (docs/exceptions.md) → conforms: a re-check's per-cell failures are the web step's own loss, recorded on the cell's re-check; protocol defects and replay misses raise"
      - "leading underscores are a stability contract → conforms: tests reach the selection through WebChecker.check and the runner, the re-check through its action"
      - "lockstep family versions; API growth ships in a MINOR → conforms: no version bump (work PRs never bump)"
      - "a schema minor is shipped once a consumer pins a commit that writes it → conforms: each issue's fields go in a new core minor; nothing shipped is reshaped"
partition: "serial, one builder in the worktree .claude/wt/evals-claims-web-1554-1553 cut at origin/evals/main (a69f48d27); one commit per chunk; the coordinating session integrates and lands"
---

# Build plan: the web budget spread across units (#1554), and an offline re-check of unverifiable claims (#1553)

## Goals

**Response taken:** Proceed, citing #1554 and #1553 (both filed by the Discodon consumer session). Each Ask bullet is
built; the choices the issues leave open are decided below and flagged for the boundary review.

**#1554, the problem.** `WebBudget.max_checked_per_cell` is spent on a cell's nominated claims in claim order
(`kernel/claims/web.py`). Over a per-unit criterion with long cells, later units are under-checked, their doubted claims
read `skipped_cap` and unverifiable, and `<c>_false_per_unit` becomes a positionally biased floor that can differ
between arms by how early each states claims (prod: 21 and 18 nominated claims against a cap of 6).

**#1554, success.** (1) The budget is spread across units, reproducibly. (2) Each cell records, per unit, how many
nominated claims it had and how many were checked. (3) A cell with no units behaves as before. (4) A grade or tally
stored before the change reads as it did.

**#1553, the problem.** A criterion's `unverifiable` verdicts cannot be re-checked after a run with a stronger judge or
a larger web budget: `result_regrade_claims` re-grades under the recorded definition, searches nothing and replaces the
grade; `claim_read_repeat` re-reads stored windows only.

**#1553, success.** (1) An offline action over stored results takes the claims that read `unverifiable` (including
`skipped_cap`), re-searches them under a named judge model and web budget, and writes the outcome as a separate
reading, per arm: moved to supported, moved to contradicted, left unverifiable. (2) It never replaces the run's own
grade. (3) It is priced before it spends and capped like other out-of-run spend. Exposed as `result_regrade_claims` and
`claim_read_repeat` are: an action in the catalogue, starting a job. Tests use the package's scripted judge and search
fakes; nothing is paid.

**Out of scope (the issue's):** measuring the re-check's accuracy on a known-truth control set is the host's. The
re-check stores each claim's outcome by result and claim position, so a host can join it to its own truth.

**Decisions (mine, flagged for the boundary review):**

1. **Round-robin by unit, each round's unit order drawn from the cell's claims** (#1554 Ask 1). Each unit takes one
   check per round, its own nominated claims in claim order; within a round the units are visited in an order fixed
   by a digest of the cell's claims as listed (segment, offsets, proposition), so when a round cannot reach every unit,
   which units miss is not their place in the output. Chosen over a seeded shuffle of claims: round-robin guarantees
   every unit with a nominated claim one check before any unit takes two (the per-unit reading's population is
   covered as evenly as the budget allows), and the order is a pure function of what the grade stores, so a re-grade
   reproduces it with no seed to record. A cell with one group (no units, or one unit) checks in claim order, as before.
2. **Claims outside every unit form one group of their own** (#1554, "cells with no units"), taking its turn as a unit
   does; a cell whose claims are all outside every unit is that one group, in claim order.
3. **Checks are made in the spread order**, so a cost cap or a hold stopping the step mid-way still leaves the checks
   spread; the grade's web records stay in claim order.
4. **The rule joins the web step's definition** (`web_definition`), so every criterion with a web budget gets a new
   fingerprint: cells checked first-in-order and cells checked spread are two definitions of every claim reading and
   never pool (the claim definitions coordinate), as every other change to the web step. A criterion with no web
   budget keeps its fingerprint.
5. **A finished lost web step continues the spread**: the claims already checked count as each unit's turns taken.
6. **The per-unit record is on the tally** (`ClaimTally.web_units`, each a `ClaimUnitWeb`: unit, nominated, checked,
   one per unit holding a nominated claim that restates nothing, claims outside every unit under `unit` None), counted
   under the cut the result records, as every per-unit count is. Empty (left out) where nothing was nominated, and on a
   tally stored before the field; a re-measure that re-tallies the cell fills it. Core minor 15.35.

## Chunk 01: the web budget spread across units (#1554)

- `packages/evals/src/threetears/evals/kernel/claims/web.py`: the spread order (`web_order`), used by `WebChecker.check`
  (live, and finishing a lost step) and `WebChecker.recheck` (a re-grade over stored checks); records kept in claim
  order; the rule in `web_definition`.
- `packages/evals/src/threetears/evals/kernel/claims/grading.py`: `finish_web` hands the checked claims, not a count.
- `packages/evals/src/threetears/evals/schema/models.py`: `ClaimUnitWeb`, `ClaimTally.web_units`;
  `packages/evals/src/threetears/evals/kernel/claims/readings.py` `claim_tally` fills it;
  `packages/evals/src/threetears/evals/analysis/bundle/evidence.py` reads each entry by its fields (a tally stored
  without it leaves every evidence fingerprint where it was).
- `packages/evals/src/threetears/evals/schema/versioning.py` (core 15.35), `packages/evals/MIGRATIONS.toml`, the schema
  pins, `packages/evals/api/surface.json`, root `CHANGELOG.md`.
- Tests (`packages/evals/tests/test_claims_web.py`): units each get a check before any gets two; a cell with no units
  checks in claim order; the order is the same on a second grading of the same claims; a cap stop leaves the checks
  spread; the tally's per-unit counts; a stored tally with no `web_units` still reads.
  `packages/evals/tests/test_quick_claims.py`: its web-budget test held two units and asserted claim order; its answer
  is now one unit of two sentences, so it still proves a skipped claim is said (its per-answer figure moves with it).
- Critic: mid-build (`chunk`).

## Chunk 02: an offline re-check of unverifiable claims (#1553)

**Decisions (mine, flagged for the boundary review):**

7. **What is re-checked:** every world claim that restates nothing and reads `unverifiable` in the run's stored grade,
   whatever its web state (`skipped_cap`, `lost`, an inconclusive check, or never sent to the web: no web budget, or
   not doubted), except a claim case evidence both supports and contradicts (`evidence_conflict`): the web never
   overrules case evidence, so the re-check does not either. A restatement shares its original's outcome, as in a
   grade; the reading counts originals.
8. **The re-check is its own instrument**, read under the criterion as the run's template declares it today (its
   guidance and repair budget) with the named judge's client and the named `WebBudget`; it never asks the extraction
   or the truth step again and never reads the run's grade's windows. Its web step is `WebChecker.check`, so the
   budget is spread across units as in Chunk 01. The cell's stored grade is read only; nothing on the result or the
   trace is written.
9. **The reading is the job's result, not a new core type** (revised while building, from a new
   `eval_claim_recheck` doc type at 15.36): an action job's record (`EvalActionJob`, a Kept core type every build
   reads) already stores its typed result, and `job_poll` serves it, so the re-check's reading (`ClaimRecheckReading`)
   is stored there beside the grades and never over them, with no new doc type, storage door or export rule. It holds,
   per cell, the result, run and arm, the web step's definition digest, and each claim asked about by its place in the
   grade under its outcome; not the web records' windows, which would make one document grow with the campaign. A host
   measuring the re-check against claims whose truth it knows joins on (result, claim place). No `claim_recheck_get`:
   the action is polled as `claim_read_repeat` and `result_regrade_claims` are.
10. **The reading is per arm**: per variant key, the cells and claims re-checked, moved to supported (the web stated
    it true, which a grade reads `true_ungrounded`), moved to contradicted, and left unverifiable, that last split into
    inconclusive, skipped (the budget or the cap) and lost.
11. **The search port is the host's, built per job** (`EvalHost.web_search: WebSearchFactory | None = None`,
    `WebSearchFactory = Callable[[], WebSearch]`, revised at the consumer's request from a port instance): a port
    freezes its backend settings and declared rate, which the consumer hot-reloads, so one built at boot would price
    every later re-check at the boot rate. The re-check calls the factory once per job, before pricing; that one port
    prices the worst case and makes every search, so a job never mixes rates. No factory: refused by name before
    anything is read or spent.
12. **Priced and capped as out-of-run spend:** the caller names `max_recheck_cost_usd`, refused above the host's
    out-of-run cap where one is enforced; every cell's worst case (`WebChecker.price_ceiling` at the budget, its
    checks no more than the cell's re-checkable claims, each search at the port's price) is summed and refused past
    the cap before any call. Each call is then admitted at its own prompt and each search at its price against the
    cap and the cell's worst case (`cost_cap`, `hold_exceeded`: the claims left read skipped). Calls and searches
    are ledgered in the out-of-run ledger under `judge` (the run's own judge model) or `second_judge` (another), a
    search as a row whose `model` is the port's identity and whose new `provider_unit` is `query` (core 15.36), as a
    run's own ledger counts a search.

13. **Flat parameters**: the catalogue takes no nested model, so the web budget is five `recheck_*` parameters, built
    into a `WebBudget` (refused by name when no criterion could declare it).
14. **The jobs conformance kit holds the action to a happy path** (every engine spend action has one): a graded copy of
    the sample's run, as `claim_read_repeat`'s, re-checked on the host's own port. A host running the kit with no
    `EvalHost.web_search` gets the case back not applicable (`HappyPathNotApplicable`; `check` returns the reason,
    which a test reports as a skip), so a host that has not wired the feature is not failed for it; a host that has
    is held to it in full. The kits had no skip mechanism (they import no test runner, and reader_conformance passes
    over an absent optional capability by not running its check), so the reason is returned rather than raised.
15. **The reading is untracked JSON** (Critic R-8, rev-20261215T231832Z-edfa107a): `ClaimRecheckReading` has no
    caller outside its module, so the public-API gate keeps it unexported and the surface snapshot does not hold it.
    The CHANGELOG names the fields a host reads. Exporting it waits for a production reader of an action job's result.
16. **One job, sized from the plan** (Critic R-4): cells are re-checked one after another; the job's wall clock is
    180 s per claim it can check, at least the default hour, so a campaign is not stopped at an hour. Concurrency
    across cells and keeping each cell as it finishes (a new stored document) are left out to keep the change
    focused; a job stopped early keeps no reading, which the CHANGELOG says.
17. **Searches priced on the port's own ceiling**: no action holds a run's rate table (`result_regrade_claims` does not
    either), so a port priced only by a rate is refused as unpriced.


- `packages/evals/src/threetears/evals/kernel/claims/recheck.py` (new): the re-checkable claims, a cell's worst case,
  one cell's re-check, and how each outcome reads.
- `packages/evals/src/threetears/evals/ops/claim_rechecks.py` (new): `claim_recheck` (the job) and the reading's models.
- `packages/evals/src/threetears/evals/actions/claim_reads.py`: the `claim_recheck` action and its happy path.
- `packages/evals/src/threetears/evals/schema/out_of_run_spend.py` (`provider_unit`),
  `packages/evals/src/threetears/evals/schema/versioning.py` (15.36),
  `packages/evals/src/threetears/evals/kernel/out_of_run.py` (`admit_search`, `ledger_search`),
  `packages/evals/src/threetears/evals/kernel/host/eval_host.py` (`web_search`).
- `packages/evals/src/threetears/evals/analysis/out_of_run_spend.py`: the report counts searches apart from calls.
- Pins, the surface snapshot and generated docs, `MIGRATIONS.toml`, `CHANGELOG.md`; the conformance host's search port.
- Tests (`packages/evals/tests/test_claim_recheck.py`, scripted judge and search, nothing paid): only unverifiable
  claims are searched, a claim case evidence decided never; the reading per arm; the runs' results and traces as
  before; refused with no port, an unpriced port, past the cap, or a cap above the host's; each call and search
  ledgered under its purpose; a budget reaching fewer claims leaves the rest skipped; a search's row carries no tokens.
- Critic: cumulative, over both chunks.

## Verification

Evals package tests plus `tests/enforcement/` (owner ruling 2026-12-15, "test scope for evals/main"), `lint.sh`,
`typecheck.sh`, and `test_stats_certificate.py` at the end.
