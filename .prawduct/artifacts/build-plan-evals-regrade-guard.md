---
artifact: build-plan
version: 2
scope: evals-regrade-guard
branch: evals/regrade-guard
base: evals/main
working-branches: []
last_validated: 2026-12-13
depends_on:
  - artifact: api-contract
governed_by:
  - artifact: project-preferences
    dispositions:
      - "a failure reaches the caller or is recorded (docs/exceptions.md) → conforms: a second applier is refused by name (ConflictError); a lost renewal fences the writes"
      - "leading underscores are a stability contract → conforms: the guard is reached through rejudge_result / regrade, its front doors"
      - "lockstep family versions; API growth ships in a MINOR → conforms: no version bump (work PRs never bump)"
      - "subagents run no heavy tests (owner) → conforms: the builder runs changed files' tests only; the main session runs the suite"
partition: "one delegate (Opus) builds chunk 01 in an isolated worktree off this branch; the main session integrates, runs the Critic and the evals suite on the pool"
---

# Build plan: a per-result guard for claims re-grade appliers (#1475)

## Goals

**Response taken:** Proceed, citing the ruling. The owner, 2026-12-13, "yes to all recs" on option A
(`.prawduct/owner-rulings.md`, entry "2026-12-13 (#1475 guard; tidy; test-cache sweep)", commit ea4371512): a
per-result guard held in the store, on the job-lease machinery, taken by every applying path; a second applier
anywhere is refused by name before anything is spent; a crashed holder's guard lapses with its lease; a new stored
record kind (a core schema minor) is accepted.

**The defect (verified in code, not as #1475 first worded it).** `rejudge_result` writes the trace, then the result,
each conditional on what it read. Two appliers on one result can interleave so both writes of the second land on
its trace while the first's result write lands too: A writes the trace; B reads A's trace beside the old result; A
writes the result; B's trace write lands (the trace is unchanged since B read it) and B's result write is refused.
The result then carries A's tallies, the trace B's grades, and A's grade is dropped (`_kept_when_regraded` reads it
as a lost result write's). The `result_regrade_claims` job key stops two jobs only inside one process
(`EvalJobManager._refuse_held`), and `regrade(apply=True)` / `rejudge_result` called directly (Discodon's
`story_sets.regrade_lost`, discodon#4062) take no guard at all.

**Product:** while one applier of a claims re-judge or re-grade holds a result, any other applier of that result, in
any process on a build that knows the guard, is refused by name before it reads, calls or writes anything: "a
re-grade of result X is running (held since T)". A holder that crashes stops renewing, and its guard lapses within
one lease, after which the next applier takes it over. A holder whose renewal is lost (the guard was taken over
after a lapse) writes nothing.

**Where the guard is taken (inference, mine):** inside `rejudge_result`, before its first read (the settle step
included), released when it returns or raises. It is the only path that writes a trace and then a result; every
caller that applies claims goes through it (`regrade(apply=True)` → `rejudge_result`; the `result_regrade_claims`
job → `regrade`; Discodon's direct calls). `regrade`'s own pre-read and its check-dims write are a single
conditional write each and need no guard. `run_remeasure` writes only the result, conditionally, so it cannot cause
the split and is out of scope; so are `judge_second` / `judge_repeat` (result-only writes).

**Inferences recorded for the boundary review (mine, not the owner's):**
- The guard is its own document per result, id derived from the result id (as `eval_trace_doc_id` is), in the
  result's scope: cross-process exclusivity needs one fixed id; a job record's id is fresh per job, so it cannot be
  the guard. Not a `LeasedJobKind` (no job runs under it, nothing settles it on read): it reuses the lease SHAPE
  (`JobLease`: holder, expires_at, epoch) and numbers (`DEFAULT_JOB_LEASE_S`, `JOB_LEASE_RENEWAL_FRACTION`), and the
  store's time (`EvalStorage.store_time`).
- Acquire: a create-only write; on conflict read it with its etag, and take it over with a conditional write only
  when it is released or its lease has lapsed in the store's time, else refuse. The holder id is minted per
  acquisition.
- Renew while held, on the loop, every renewal fraction of the lease, with a conditional write on the guard's etag.
  A renewal that loses (taken over after a lapse) or fails for a whole lease fences the holder.
- Fence: the trace write and the result write each go ahead only while the guard is held and unfenced; a fenced
  holder raises `ConflictError` naming the guard, and stores nothing more (the spend is on the log line, as today).
- Release: a conditional write marking it released (never an unconditional delete, which could delete a
  successor's guard). A released or lapsed guard document is left in the store; the next acquire reuses it.
- A build before this one does not know the guard and does not honour it: the CHANGELOG says so (deploy the
  integration line as one).
- New stored record kind: follow the repo's precedent for adding a core document type, including the core minor and
  its ledger line in `schema/versioning.py` carrying `MINOR_ADDITIVITY_SENTENCE` (an older build never reads the
  guard document). If the precedent says a transient document needs no minor, follow the precedent and say why in
  the commit.

## Chunk 01: the guard, taken by rejudge_result

**Delivers:** the guard document model and doc id; acquire / renew / fence / release as one async context manager
(private to the run layer unless a second production caller needs it); `rejudge_result` takes it before its first
read; its refusal is `ConflictError` with a remedy (wait for it, `job_poll` if it is the action's job, or re-grade
after it ends); docstrings of `rejudge_result`, `regrade` and the `result_regrade_claims` action name the refusal;
CHANGELOG entry (host-visible: a new refusal; builds before it do not honour the guard); versioning ledger line;
regenerated API surface files if public names or documented raises change (`packages/evals/scripts/public_surface.py`
and the surface tests say how).

**Acceptance (tests, behavioural, through `rejudge_result` / `regrade` with the in-memory store):**
1. Two concurrent appliers on one result (the first parked mid-grade on a scripted judge, the second started then):
   the second is refused by name before it makes a call or a write; the first lands; the stored result's tallies and
   the trace's grades are the first's, its replaced grade kept. (The test of #1475's race.)
2. After the holder releases, the next applier acquires and applies.
3. A guard whose lease has lapsed (holder gone, no renewal; drive the store's clock) is taken over; the taker applies.
4. A holder whose guard was taken over after its lapse writes nothing: neither trace nor result moves, and it raises
   `ConflictError` naming the guard.
5. A holder renews: a re-grade that runs longer than one lease is not taken over.
6. A raise inside the guarded work (e.g. a refusal after the guard is taken) releases the guard.
7. `regrade(apply=True)` takes the guard once, through `rejudge_result` (no self-refusal).
Each test names the change that would turn it red. No sleep-based timing: drive the store clock and the renewal
explicitly where the code allows it (a clock seam the storage already takes).

**Done when:** acceptance tests pass on the pool by path; `./scripts/typecheck.sh evals` and `./scripts/lint.sh` clean;
enforcement tests a change can trip pass by path (`tests/enforcement/test_public_api_has_a_caller.py`,
`test_no_silent_swallow.py`, `test_underscore_access.py`, `test_fake_protocol_parity.py`, the api-growth and surface
tests under packages/evals/tests that cover surface.json); main session runs the evals/default suite and
`/prawduct:critic` (chunk, then final on this one-chunk plan).
