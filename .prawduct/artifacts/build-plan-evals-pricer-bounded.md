---
artifact: build-plan
version: 2
scope: evals-pricer-bounded
branch: fix/evals-pricer-bounded
base: evals/main
working-branches: []
last_validated: 2026-12-03
# governed_by omitted: `prawduct-hook jurisdiction` ranks no artifact declaring `## Direction` norms for this change.
partition: serial, because it is one chunk in one module and its tests
---

## Goals

**Response taken:** Proceed. This is a defect with a prod repro (Discodon, 2026-12-03): `history_launch_pricer` times
out for any template with no priced run of its own, so `launch_estimate` and `run_launch` both fail. The repro is a
revision-1 template with no runs, in a scope holding hundreds of runs of same-kind sibling templates.

**Root cause:** to name the closest priced run a sibling (or an earlier revision) has, `_priced_runs` makes ONE
`result_groups` count over every unmatched run of every same-kind sibling. Discodon's store answers it by reading each
path out of every matched result's full document, so the statement's cost grows with the scope's history. It passes
Discodon's 4 s statement timeout once the history is large enough.

**Fix:** the answer needs only the CLOSEST priced run. The candidate runs are ordered by fewest differences (read off
each run's own document), with the old tie-break (listing order among as few). Then they are asked about a fixed
small batch at a time, stopping at the first batch that holds a priced run. Each statement names at most the batch
size, and the read stops once the answer is known. The earlier-revisions walk shares the helper and is bounded the same
way.

**Constraints:** the pricing answer (a priced arm's figure and band) is unchanged. Raising the host's statement timeout,
or a store-side index, is not the fix (the first only moves the limit, and every path is read from `data`).

**Ruled (owner, 2026-12-03, relayed by the main session; see Decisions):**
- *Inferred:* the sibling path names only the single closest priced run across all siblings (option B). Before, it named
  each sibling's closest. A per-sibling answer reads at least a batch per sibling, so its reads still grow with how
  many sibling templates the scope holds. Option A (per-sibling, text unchanged) stays a small switch.
- #1317's `reads[5] == reads[50]` cannot hold beside a bounded statement. Its fixture places the priced run behind n
  unpriced closer runs, and every one of those must be read to know the priced run is the closest. It becomes: every
  grouped call names at most the batch size, the reads stop at the first batch holding the closest priced run, and the
  price and basis are equal for 5 and 50 siblings.

**Decisions made mid-build:** batch size 8 (the constant's comment says why). The sibling search runs only when no sibling prices the arm, since only that path names the closest run (review rev-20261203T130306Z-8db7cc7e, W2). Owner ruling 2026-12-03, relayed by the main session: "Yes to your recommendations": option B (the basis names only the single closest priced sibling run), and #1317's contract restated as above. Recording on each run whether it was priced is left as a backlog item.

- The engine names no host (evals host-vocabulary ceiling 0): the batch constant's comment and the tests describe "a store that reads each path out of each result's whole document", not the host that reported it. Pool run of the fixed tree (the default suite): its 3 failures were this wording (fixed) and two that predate the branch (`test_api_growth_requires_a_minor_bump::test_the_workspace_declares_an_honest_version` and `test_changelog_names_consumer_changes::…ledger…`, failing on other trees the same day: release and tag state, not this fix).

**Level:** High. Prod repro and cause are confirmed in code; the owner approved both contract changes on 2026-12-03 (Decisions).

## Build Chunks

### Chunk 01: The closest priced run is read a bounded batch at a time

- **Description:** `_closest_priced` orders the candidate runs by fewest differences and asks `_priced_runs` about them
  a batch at a time, stopping at the first batch that holds a priced run. Both the sibling path and the
  earlier-revisions path use it.
- **Depends on:** none
- **Deliverables:** bounded grouped reads in `packages/evals/src/threetears/evals/ops/lenses.py`, and tests in
  `packages/evals/tests/test_launch_estimate_borrowed.py` (sibling path) and
  `packages/evals/tests/test_variation_model.py` (earlier-revisions path), observed through a counting store.
- **Tests:** each grouped count names at most the batch size; the reads stop at the batch holding the closest priced
  run; the same run is named as before (fewest differences, listing-order tie-break); no priced run anywhere reads
  everything in bounded batches and answers as before; a priced run at the farthest distance is found; the
  earlier-revisions path is bounded the same way.
- **Acceptance criteria:** the chunk's tests pass on the pool; lint and `typecheck.sh evals` are clean.
- **Done when:**
  1. Acceptance criteria met; the chunk's inner-loop run passes
  2. Owner ruling on the two contract changes relayed (2026-12-03, approved); the main session's Critic review run
     and blocking findings resolved
  3. Committed as `fix(evals-pricer-bounded): … (Chunk 01)`
