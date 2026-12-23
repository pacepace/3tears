# Owner Rulings

<!-- The owner's own words, each time they decided something about this product, newest first.
     Each entry says where the decision landed; the governing text lives there. A ruling that
     reverses an earlier one is a new entry naming the one it replaces. Plain prose; nothing
     parses this file. -->

**2026-12-23 (a write's USING / FROM tables are reads).** Asked "Should the no-whole-reads gate also judge the
USING/FROM tables of an UPDATE or DELETE as reads, in v0.101.0?": "1 yes". So in 0.101.0 every data relation an
`UPDATE ... FROM` or a `DELETE ... USING` names beside its target is judged as a `SELECT`'s relation is, bounded or
not: one read by no key of its own, no join to a keyed relation and no partition bound is reported; bound rows
(`unnest($1::uuid[]) AS u(id)`) read no table; a whole read of one (a dedup's self-join before a unique index) takes
the exemption or declaration a read takes. Landed in `threetears.enforcement.no_whole_reads.sql` (`_judge_write`,
`_source_reads`), tests in `packages/enforcement/tests/no_whole_reads/test_write_sources.py`; PR #1657.

**2026-12-23 (a table bounded by one story reads whole, in 0.101.0).** Asked in the metallm-deploy session whether
to add the "bounded by one story" category of accepted whole read to the no-whole-reads gate in 0.101.0: "yes, but
why wait to 101.1? Is there a reason we can't do it now?" So the category ships in 0.101.0: a table that holds one
partition's derived rows alone, rebuilt from that partition's source (scriob's world-graph index, one story's rows),
declared in `NoWholeReadsConfig.partition_bounds` with its partition and reason, its every read let through printed
on each run. #1653's two gate fixes (a Python module's DDL replayed in source order, a column's inline `REFERENCES`
a foreign key) ride along in the same release at the owner's ask for fixes in this release. Landed in
`threetears.enforcement.no_whole_reads.partitioned` (applied per relation through `sql.Reader.partitioned`) and
`threetears.enforcement.no_whole_reads.schema`, tests in `packages/enforcement/tests/no_whole_reads/`
(`test_partition_bound.py`, `test_inline_references.py`, `test_migration_order.py`); PR #1657, change
`.prawduct/changes/no-whole-reads-partition-bound.md`.

**2026-12-22 (the unit suite's retry goes back).** Asked whether to restore the retry in #1558 and #1447: "Yes retry
back in both, after confirming it does not in fact hide flaky tests. I think the opposite is true: without the retry,
nothing logs the fact failed once and passed the second time, because models or scripts will just retry themselves or
make some trivial adjustment and find it works, while with the retry flag it's stored in testament history". This
withdraws the 2026-12-21 "no retry of failed tests" ruling, except its `packages/iam` fix. *Confirmed the same day from
testament's history (this session's finding):* `test_real_size_reads_and_writes_name_the_same_rows` failed and passed on
its retry on 2026-12-15, and both attempts are stored, the first with its text, and counted as a flip, which is what the
flaky ranking reads. `test_an_answer_crosses_as_arrow_never_python_objects_a_row` failed on 2026-12-17 in a run with no
retry after it: the failure is stored, no flip is counted, and its next run was of another tree. So a pool failure is
always stored, but without a rerun of the same tree nothing calls it flaky; a rerun off the pool stores nothing.

**2026-12-22 (a pass on a second try does not block; #1379 was correct).** Asked whether a test that only passes on a
second try should block the work (`flaky_policy: block`), the owner: "No, I spoke to the maintainer and he agreed the
previous flake PR was correct. We must never allow models to ship by declaring a red test to be a flake, but that isn't
what the pr did. Blocking on flakes doesn't help, a flake that fails 1/10 of the time will just pass the first try the
second time". So `flaky_policy` stays `warn`, and no agent may clear a red test by calling it a flake: only a recorded
rerun that passes says so. *Reading (this session's, not the owner's words):* the PR meant is #1379 (`--retry-failed`),
so the reason for the 2026-12-21 "no retry of failed tests" ruling below no longer holds. Whether the retry goes back
into #1558 and `evals/main` was put to the owner the same day; until answered, nothing is restored.

**2026-12-13 (#1475 guard; tidy; test-cache sweep).** The owner said "yes to all recs" on three asks. (1) #1475: two
appliers of a claims re-grade on one result are kept apart by a per-result guard held in the store, on the job-lease
machinery, taken by every applying path (the `result_regrade_claims` job, `regrade(apply=True)`, `rejudge_result`): a
second applier anywhere is refused by name before anything is spent, and a crashed holder's guard lapses with its
lease. A new stored record kind (a core schema minor) is accepted for it. Not an in-process lock, which leaves two
processes racing. (2) Remove the five merged local branches the git-tidy advisory lists. (3) Run the janitor's test
check sweep over testament's uncacheable-test causes, with its before-and-after measurement.

*Reading (this session's, not the owner's words), for item (3):* the ask put to the owner was "Should I start the
test-caching cleanup now, or leave it? 20 causes stop testament caching tests, the biggest being the clock read in
`core/ddl/row_epoch.py`. I'd measure before and after." "Yes to all recs" therefore approves phase 1 of test
cacheability now, measured before and after, under the 2026-12-03 and 2026-12-10 rulings below: testament's per-test
pin turned on in `.testament.toml`, the tests made to pass pinned and on the real clock, and no package or product
structure added for the test tool. It lands in `build-plan-test-cacheability-p1.md` on `chore/test-cacheability-p1`
(stacked on #1410), with the `packages/evals` part on `chore/test-cacheability-p1-evals` for the evals line. Items (1)
and (2) are the evals line's, recorded on `evals/main` (ea4371512), and this branch does nothing for them.

**2026-12-10.** On how tests stop reading the live clock and randomness, the owner turned from `threetears.ambient`:
"I have become deeply skeptical of ambient, mainly for the new package it requires. I don't think the maintainer will
accept, and I think he'd be right to not structure packages to satisfy a test tool", then "let's pivot to the new
approach to cacheability". The new approach: testament pins the wall clock and entropy per test
(brookstalley/testament#1470). As testament's owner settled it the same day: off by default, on per suite with
`[suites.<s>.pin]`, applied only when testament runs the suite (never on plain pytest, so laptop and GitHub runs stay on
the real clock and no test may assert the anchor's date); the clock starts at the anchor and keeps running; a test that
needs exact stamps, or must compare with an outside clock, takes a marker the project registers, which freezes the clock
or turns the pin off for that test; no fixture and no published plugin. 3tears' product code and package graph do not change for it. This replaces the
2026-12-03 rulings that created `3tears-ambient` and made `ambient.real_now()` the exception route. Then: "just kill
ambient, it will only confuse people": `feat/ambient` and its working branches were deleted unpushed, and the
uncommitted `uuid-utils` removal with them.

**2026-12-09.** Asked whether to decline caching for the `loop_timing` suite, whose verdict measures the host rather
than the code, the owner said "yes to all". Landed in `.testament.toml` as `uncacheable` on the three exclusive timing
suites (`loop_timing`, and `integration_timing` / `integration_yugabyte_timing`, which run the same `loop_timing`-marked
tests over the integration services), held by `tests/enforcement/test_exclusive_suites_are_loop_timing.py`. The same
answer approved filing testament's per-test clock and entropy pin as a testament issue, in place of a 3tears package.

**2026-12-03.** On the five items left after phase 0 and phase 1 were built: "Yes to all". (1) Open the phase-0 PR
(`chore/test-cacheability`) now. (2) Confirmed: every package that reads through `threetears.ambient` declares
`3tears-ambient` in its dependency floor, and `ambient.real_now()` is the standard's one exception route, for an instant
an outside party compares with its own clock (`build-plan-ambient.md`, `architecture.md` § Direction). (3) The 14
Hypothesis `@given` tests stay declared uncacheable rather than converted to fixed draws (`build-plan-test-cacheability.md`).
(4) iam's timing-equalisation hash keeps its fixed salt (`packages/iam/src/threetears/iam/passwords.py`). (5) Acknowledged:
the maintainer registers `3tears-ambient`'s PyPI trusted publisher before the release that first ships it
(`docs/releasing.md`).

**2026-12-03.** On where the ambient-source owners live: "Yes to ambient". A new zero-dependency family package,
`3tears-ambient` (`threetears.ambient`), owns the wall clock, ids, non-secret randomness and host facts. It is released
in lockstep like every family member; the maintainer registers the new name on PyPI. Lands in the build plan on
`feat/ambient` and that package's README.

**2026-12-03.** On test cacheability, after the testament and prawduct sessions answered: "Yes phase 0 and 1 now, but also
consider how large and sprawling 3tears is ... no hacks, aim for plumbing testability, standards for low level
clock/random/other access through in order to enable caching and simplicity." Scope: phase 0 (process-wide and
import-time reads, a suite of its own for the tests that read release tags, hypothesis) and phase 1 (owners for the clock
and randomness in production code, pinned per test). The bar is a family-wide standard for how code reaches the clock,
randomness and other ambient sources, not per-site patches. Phases 2 and 3 (the tests' own reads; turning on the
`Test caching` switch) wait for a measured rerun. Phase 0 lands in `build-plan-test-cacheability.md` on
`chore/test-cacheability`; phase 1, the family-wide standard, in `build-plan-ambient.md` on `feat/ambient`.

**2026-12-13 (the nearest-vector read).** Shown that the nearest-vector reader this repo already has
(`read_nearest`) refuses a read that pins no column, and asked whether the new store contract should (1) allow an
unpinned read through a statement of the store's own or (2) require a pin and reuse `read_nearest`: "2". Shown then
that the no-whole-reads gate names the Postgres store's `fetch_nearest`, because it passes a `read_nearest` call only
where the table and the pinned columns are written at the call and a store method is handed them at run time, and
asked whether to (1) teach the gate that one shape, the store method refusing at run time a filter that pins no
column and a column whose table declares no vector index, or (2) drop the store contract and leave vector search to
Postgres alone: "1". Landed in `threetears.enforcement.no_whole_reads.walker` (`_store_nearest`, its tests in
`packages/enforcement/tests/no_whole_reads/test_walker_store_nearest.py`) and
`threetears.core.backends.row_filter.nearest_checked`. Plan: `build-plan-filtered-store-contracts.md`.

**2026-12-13 (later).** Replaces the part of the entry below that says the keyed helpers run on BigQuery. Shown that
every keyed helper sends Postgres-only SQL, that none runs on the SQLite store either, and asked whether to (A) port
the keyed helpers to BigQuery and SQLite now or (B) add only the shared optional contracts and leave the keyed helpers
on Postgres, as they are for SQLite: "B". Asked after that for an issue saying the keyed helpers need support on the
other L3s where it applies ("it might not be possible on git l3"): issue 1506. Plan:
`build-plan-filtered-store-contracts.md`.

**2026-12-13 (the v0.96.7 ledger tests).** Shown that three tests of the whole suite fail on this branch and on a
clean checkout of develop alike, because the tag v0.96.7 has no section in `CHANGELOG.md` or
`packages/evals/MIGRATIONS.toml` (`packages/evals/tests/test_api_surface.py`, two tests;
`tests/enforcement/test_changelog_names_consumer_changes.py`, one), and asked whether this branch should add that
section, the owner said: "0.97.0 is sitting on develop, that is what we'll be working with, so I don't know, we
shouldn't be trying to do anything to 0.96.7". Asked then whether to hold the BigQuery store's review on those three
or override the gate for them, the owner said: "override". So the BigQuery branch leaves the three as develop has
them, and its review runs with `--force` for those three alone; any other failing test still blocks.

**2026-12-13 (the v0.96.7 ledger tests, the filtered-store-contracts branch).** Shown that the review of the
branch stacked on the BigQuery one is refused for the same three tests, failing for the same cause, and asked
whether the same override holds for it, the owner said: "yes to the override." So that branch's review runs with
`--force` for those three alone; any other failing test still blocks.

**2026-12-17 (the v0.96.7 ledger tests, the date-and-float-column-types branch).** Shown that the review of the
branch stacked on the filtered-store-contracts one blocks on the same three tests, run again that day and failing
for the same cause on develop, and offered two ways out (1: an override for this branch, which changes no code;
2: the maintainer adds the two missing 0.96.7 sections on develop), the owner said: "1." So that branch's review
runs with `--force` for those three alone; any other failing test still blocks.

**2026-12-13.** On BigQuery as a durable store, shown a store kept outside this repo that held the four basic
operations and about fifteen methods no contract here names: "we have sqlite l3, postgres l3, git l3, this needs to
add in like those, no half way done. SO do this all the way this time." Asked before that whether an application
converted to 3tears keeps BigQuery as a full peer of Postgres (A) or drops it (B): "A". So BigQuery is built here as a
supported L3 beside Postgres and SQLite: it passes the shared contract's schema tier and the collection tier unchanged,
it carries no method outside this repo's contracts, and the keyed helpers run on it. Earlier the same day, on the
operations that store has and this repo's contracts lack, becoming optional contracts every SQL store implements:
"yes". Plan: `build-plan-bigquery-l3.md` (the store), then the keyed helpers and the added contracts on their own
branches.

**2026-12-03** (derived, not newly given). Whether 0.97.0 keeps a copy's read of the old whole-table record
(`legacy_whole_record`), which #1395 left open when it kept develop's contract step. Derived from the owner's
rolling-upgrade ruling of 2026-11-12 (`rolling_upgrade`: a release reads what the release before it writes, during a
roll): a hub older than 0.96.4 still announces a migration as the whole-table record naming no reach, so a 0.97.0 copy
must read it as 0.96.x does. The read stays until 0.98.0: the copy follower's re-read and its rolling_upgrade
declarations (`until="0.98.0"`) in `copy_follower.py`, `copy_checkpoint.py`, `copy_stages.py` and `cache/duckdb.py`, and
the registry's `whole_record` drop. Lands on `merge/main-0.96.5-into-develop`.

**2026-12-02.** On the flaky timing and speed tests (#1374), asked whether to keep waiving them case by case: "No fix
them i am tired of this bleeding. We have to stop the flaky timing tests. So fix the ones causing you issues". So no
more waivers for these: each test keeps the property it proves and measures it in a way a host's load cannot move. On
the off-loop tests' 5 ms loop-hold bound, where the measurement showed the loop really was held: "Fix the code". The
refill and keyed-read bound stays at 5 ms and production is fixed instead of the bound loosened (a long reply decoded in
turns, a returning delete's records let go of off the loop); the settle's own bound, max(20 ms, a record build's half),
is unchanged, its records now made taking turns. Lands on `fix/flaky-timing-tests` (PR #1386).

**2026-11-26** (relayed by the Discodon session). On Discodon's no-spend diagnosis of discodon #3526: "Agreed on all
recommendations". Two package issues are filed. One redesigns the claim extractor's `restates` pointer so it is
verifiable, resolved by the quoted earlier excerpt rather than a list position, and scores the tag against the
claim corpus's 35 `repeat_of` labels. The other covers a planted lie the truth step graded supported. Ruled in the
same answer, host-side: back-announces ("That was X by Y") are not repetition under R4, which counts world claims
only, while D9 grades them for order under R5; the runner's R2 follows the goals doc's definition; and the 6-claim
per-cell web-check cap stays as it is for now.

**2026-11-26.** On the model key pool's cumulative-review asks: "Yes to all recommendations". That covered:
- R-2/R-3: a per-model forbid skips that key for the one call. It never moves or pulls back the pool's shared active
  key; moves and pull-backs are decided on whole-key states only. This amends KP-D2 in
  `docs/model-key-pool-requirements.md`.
- R-6: the persisted formats are confirmed. Money is a Decimal stored as text, open reservations are a map inside the
  account row, and migration v004 creates the two coordination tables. Hearsay is confirmed as the sole outside
  consumer of `BudgetLedger` and `KeyPoolMetrics` (`tests/enforcement/_public_api_consumers.txt`). The fifth inferred
  decision, the store Protocol in generic ledger terms, was not put to the owner. It stands as inferred because it
  is a code surface, not a persisted format: changing it later takes no migration.
- R-7 follow-up: file one issue to confine the 9 pre-existing third-party private reaches in
  `providers/claude_cli.py` and `providers/openai.py` (underscore shape J) to one module per library.
- The git-hygiene advisory: tidy the 369 merged local and 24 merged remote branches, from the dry run's list.

**2026-11-26** (relayed by the Discodon session). On the four eval issues Discodon's triage found package-side
(discodon #3465, #3470, #2755, #3082): "Yes to all recommendations". So each is filed as its own 3tears issue. For
#3465, a name the reply mentions and declines is handled in the package by an opt-in offered/declined mark that
`SetGrader` reads, with no host-side filter. In the same answer: the 954-claim agreement run (discodon #3526) is held
until a no-spend diagnosis of its invented-detail and repetition controls lands, and story-set work leads.

**2026-11-26.** On the three rate-limit follow-ups:
- A rate limit whose wait exceeds a per-pool threshold (default 120 s) counts as exhaustion and moves to the next
  key, holding the old one until its reset: "yes agreed but I don't think this is a real thing". So it is built as a
  cheap guard against provider daily caps, not as a headline feature.
- Pool-side retries of a rate limit (OpenRouter, whose SDK never retries a 429): "sounds good on 2 retries". That is
  2 retries on the same key, honouring `retry-after` up to the threshold, then the error reaches the caller.
- OpenRouter's `weight_exceeds_budget` 402 skips that key for this call only and marks nothing exhausted: "agreed".

**2026-11-26.** On the model key pool, when asked whether a rate-limited key may get one more attempt after the
pool's wait: "let's separate rate limiting from quota exhaustion. Assume all rates are the same. For now, rate limit
means retry. Quota exhaustion means move to next key. Hopefully we can tell the two apart." So a rate limit never
moves the active key and is never a per-key state. It is retried on the same key, as the provider SDK retries it
today, honouring `retry-after`. After those retries it reaches the caller unchanged. Only quota or credit
exhaustion (and revoked or forbidden keys) moves to the next key. This replaces the Q4 ruling above (wait for the
earliest `until`, cap default 0), which no longer has a case, and the rate-limit parts of KP-C2, C3, D3, H4 and K1.
Lands in `docs/model-key-pool-requirements.md` and the build plan.

**2026-11-26.** On the seven security-model rules with no enforcement gate: "yes to all", as proposed. Rules
1, 2, 5 and 7 (session token carries identity only; an admin grants only what they hold at every scope; tool-pod
identity from a verified token; secrets by reference) are ratified Critic-only. Rules 4 and 6 are ratified
in-transition: erasure never deletes audit rows (tracked in #1313), and the SSRF check on every request (tracked in
#1314, retitled to the gap the code names: browser-rendered fetches check only their first URL). Rule 3 (an unowned
namespace matches no caller) was proposed in-transition on the premise that the evaluator had no gate; it has one
(`test_a_null_owner_matches_nothing` in `packages/agent/acl/tests/unit/test_evaluation.py`, with
`tests/enforcement/test_namespace_owner_is_always_carried.py` over construction sites), so it was recorded
steady-state and no tracking issue was filed. Landed in `security-model.md` § Direction. The owner confirmed rule 3 as steady-state, test-enforced ("yes confirm", 2026-11-26).

**2026-11-26.** On the governance advisories report: "Yes to all recommendations." That covered:
- Ratify the strategy artifacts' test-backed candidate norms in bulk, once duplicates are removed. Security-model
  rules with no gate are not ratified; each goes to the owner for its own ruling.
- Ratify the test-fakes rule, with the why "a fake that names no protocol can drift from production and pass
  against an API production lacks".
- Keep the force-push why as ratified on 2026-11-26.
- From `CLAUDE.md` § Conventions, ratify only "uv only, no poetry"; the rest stays descriptive, held by config.
- Do not ratify "consumers pin the whole family to one exact version" here: it binds downstream repos.
- Record and ratify two earlier rulings that lived only in a session's notes (below, at their own dates).
- Migrate the markdown backlog to GitHub Issues in `pacepace/3tears` with the approved batch (MOD-7R2K, MOD-4QW9),
  the cutover landing on #1305's branch.
Landed in the `## Direction` sections of the strategy artifacts, the `project-preferences.md` Enforcement table,
`.prawduct/artifacts/migration-scrub-decisions.md` and `project-state.yaml` `backlog_service_repo`.

**2026-10-28** (recorded 2026-11-26). Pricing is the host's: the engine reports tokens and models, the host injects
prices, and 3tears ships only a swappable dev default. The owner rejected a rate table inside the engine as too
monolithic: "for all we know the consumer has a special deal with OpenAI". Landed in `architecture.md` § Direction.

**2026-10-19** (recorded 2026-11-26). The maintainer sets versions at release; a work PR never pre-picks one. Given
after v0.71.0 shipped without the evals stack that had pre-claimed 0.71.0, forcing a re-version of three stacked PRs.
Landed in `operational-spec.md` § Direction.

**2026-11-22.** On the untracked notes in the `evals/main` worktree's `.prawduct/artifacts/`: "yes to
your recommendations, and move those discodon-*.md files to the discodon repo's docs for its own
agent to sort out", then "yes commit" for the four dated analyses. The design notes and analyses
are committed on `evals/main`; the second opinions and upgrade notes are deleted; the two discodon
notes went to Discodon, whose session deleted them and filed pacepace/discodon#3593. Raw eval data
stays local under `.prawduct/artifacts/blind-read-*/` (`.gitignore`).

**2026-11-22.** "yes push, but we cannot merge PR's." Sessions push work branches and
never merge a PR; the maintainer merges. Landed in `project-preferences.md` § Workflow (PR merge).

**2026-11-22.** "For test execution, everything that can run on testament should run on testament."
Landed in `project-preferences.md` § Workflow (Inner-loop verification, Delegate verification).

**2026-11-22.** "For delegation, yes light testing for delegates, and if several delegates are
running a dedicated integrator subagent should be used to maintain and merge into an integration
branch. Main model can use judgment for when that becomes more efficient than doing integration
itself." Landed in `project-preferences.md` § Workflow (Delegation, Delegate verification).

**2026-11-22.** Write the seven missing strategy-class artifacts properly (not stubs), with
subagents "when efficient and when sequencing makes sense", then push.

**2026-11-22.** On the prawduct health check's repair plan: "yes approved on all." That covered
narrowing `.gitignore` so prawduct's governance state is tracked, scaffolding the core state
(`init-product`), moving the governance anchor into `AGENTS.md`, adding the unloaded-plugin
tripwire hook, filling `project-state.yaml` and `project-preferences.md` from the repo, declaring
testament as the test-evidence command, and configuring the review-notes transport. Landed in
`.gitignore`, `.prawduct/`, `AGENTS.md`, `CLAUDE.md` and `.claude/settings.json`.

**2026-11-22.** On the build plans whose branches were gone: "I believe all shipped, and it's
harmless to be wrong." Every live plan was archived as completed under
`.prawduct/artifacts/archive/`, with the release that carried it where a tag holds it.

**2026-11-22.** On recording the API versioning decision: "Yes to the API versioning policy."
Landed in `project-state.yaml` `design_decisions.api_versioning_approach`: the lockstep family
version, minor-line bounds, and API additions in a minor bump, as `docs/releasing.md` and the two
enforcement tests already hold. No deprecation rule beyond the alpha notice was given; that is
recorded as such, not invented.

**2026-11-22.** "Please also make sure change logs are the modern fragment style." The change
record is `.prawduct/changes/`, one fragment per scope; there is no `.prawduct/change-log.md`.

**2026-11-24.** On the seven unintegrated evals delegate branches (all pushed; worktrees removed,
branches kept):
- Re-root (`evals/bp-x0`, `bp-x1`, `bp-x2`, #1199): "Still wanted, later." Keep the branches as the
  starting point: `bp-x1`'s rewrite script as is, `bp-x0`'s name map regenerated at the cut-over
  base (its 541-name map predates the removal of the unreached exports), `bp-x2` redone.
- S5a-3 (`evals/bp-s5a3`): "Drop S5a-3." Structure work is paused and main has moved past it. If
  S5b returns, it is rebuilt from current main; the pushed branch is reference only.
- B1 (`evals/bp-b1`): "Park it as source." Not merged. When a report needs the people-corrected
  difference, a fresh branch from evals/main takes only the estimator, without the 20/80 floors
  (the 2026-11-16 ruling).
- R1 (`evals/bp-r1`) and M0 (`evals/bp-m0`) were not asked; they follow from earlier rulings and
  are recorded in the evals program plan (`program-big-picture.md`, 2026-11-24).

**2026-11-24.** The extract fix's Critic verify pass may run with `--force`: the worktree had no
session marker, and the suite had run on that exact tree.

**2026-11-24.** On Discodon moving its 3tears pins to tag `discodon-search-extract.1` (1830f1c06: evals/main
cf1fb6585 plus the search extract fix, #1306) now, before a release carries #1306, the owner said: "Yes agreed". That
moves search, interfaces, observe and models from PyPI 0.77.0 to that one git commit and replaces `media-contracts`
with `interfaces`. In the same answer the owner agreed to push the 2026-11-24 rulings onto #1305's branch.

**2026-12-01.** Merging the open-PR batch (#1284, #1170, #1305, #1345, #1347, #1354, #1342, #1323) while develop
awaits the v0.97.0 bump: a PR in that batch may merge with `gh pr merge --merge --admin` when its only failures are
`test_api_growth_requires_a_minor_bump` (the pending version bump) and the same known runner flakes already seen that
day (TransactionTooOldError in test_append_only_writes, test_bytecode_check on GitHub runners, and the loop-timing /
off-loop / stage-speed / claim-cost / publish-cost tests), in code the PR does not change, each failure listed on the
PR before it merges. Any other failure goes back to the owner. The owner was explicit that this is temporary, until
the timing tests are improved (#1374), and that an agent never decides on its own that a timing test can be skipped:
outside this batch, ask every time.

**2026-11-29.** On the four test seams Hearsay reported (sign-in values, the evals engine's clock and ids, the log
formatter's stamp, the breaker registry's fingerprint key), asked whether to file them as issues, the owner said:
"Don't file just fix, using subagents". Plan: `build-plan-test-seams.md`; the evals seams ride the evals line on
`fix/evals-clock-seams`.

**2026-11-29.** On iam's verify side still reading the wall clock (PyJWT takes no clock; the only route past it is a
hand-written expiry check the alg-pinning tests forbid), the owner said: "Yeah leave as is. Optimize but not to the
point of pain or risk". Applies to the test-seams work generally: seam what is cheap and safe, and stop where a seam
would weaken a security check or cost more than it frees. Recorded in `build-plan-test-seams.md` Decisions.

**2026-11-29 (temporary).** The owner: "We're in a bit of a reset and discodon working on evals; for now we can relax
our release criteria and make major breaking changes with less process. No other client is using us right now. So
optimize for velocity over stability (we will need to get stable and restore controls once this work is done)".
Read as, until the owner restores them: breaking changes need no deprecation, shim, MIGRATIONS ceremony beyond what a
generator refuses without, or tier caution; one boundary Critic per branch, warnings fixed only when cheap. Unchanged:
CLAUDE.md's hard rules (no attribution, merge commits only, no force-push, lockstep versions), tests as contracts, and
only the maintainer merges into develop/main. Restoring controls is owed when this work ends.

**2026-11-26.** On the model key pool's open questions (`docs/model-key-pool-requirements.md` §6), the owner chose:
- Q1, where the durable spend and state store lives: "Core primitive (Recommended)", a budget ledger in
  `threetears.core.coordination`.
- Q2, whether the tracker's `cost_usd` also prices cache reads and writes: "Yes, same release (Recommended)", with a
  release note.
- Q4, whether a call waits for the earliest retry-after when every key is only rate-limited: "Per-pool cap, default 0
  (Recommended)".
- Q3 ("spread" policy) was not asked; v1 follows the doc's recommendation and ships no "spread".
On how to build it without governance loaded: "1305 has the prawduct onboarding. Should we switch to that branch,
reload plugins, and build on top of that?" The key pool branch `feat/model-key-pool` stacks on #1305's branch. Landed in
the requirements doc §6.

**2026-11-26 (late evening).** Asked (1) whether Discodon runs the fresh paid story pass that measures the
claim grader fixes (restate baseline 3/12, plant_lie 4/6) and (2) which filed evals issues go next, with the
recommendation #1326, #1331, #1330 and #1332 built in parallel, the owner said: "yes to all. Of those next steps".
The paid pass is Discodon's to run at evals/main 8a92fd132; the four issues build as one batch on evals/next.

**2026-11-26 (night).** Asked (1) whether to push the ruling record, (2) whether to tidy merged branches or file the
advisory-vs-dry-run disagreement on prawduct, and (3) whether to triage the backlog or build #1334 and #1336, the owner
said: "1 yes / 2 yes file on prawduct / 3 yes the follow-ups". The tidy is not run: the dry run finds nothing, so the
disagreement goes upstream as a prawduct bug. #1334 and #1336 build as one batch on evals/next
(evals-main/.prawduct/artifacts/build-plan-evals-two-1126.md).

**2026-11-26 (night, relayed by the Discodon session).** On #1338 (a planted lie reads supported through a case
conflict or a compound claim), the owner said: "Yes to all of your recommendations". As proposed: a case conflict
takes the #1326 re-ask; a conflict that still stands reads unverifiable with evidence_conflict; the web never decides a
case conflict; compound claims go to design first. Item 3 (a lost cell keeps its call ledger) is built with item 1,
because item 1 adds to the budget that item 3 makes visible. Not covered: the next Discodon pin and any paid pass.
Plan: evals-main/.prawduct/artifacts/build-plan-evals-conflict-1338.md.

**2026-11-26 (night).** Asked to approve the prawduct bug report's exact bytes, and to choose between (A) extraction
splits coordinated values and (B) a support must cover every value the claim states, for #1338 item 2 (recommendation:
B, folded into the conflict chunk's verifier identity move; A only if compounds still slip), the owner said: "Yes
approved on prawduct and B". Filed as brookstalley/prawduct#1266. B lands in chunk 02 of
evals-main/.prawduct/artifacts/build-plan-evals-conflict-1338.md; design note design-claims-compound.md.

**2026-11-28.** Asked (1) to approve building discodon-search-extract.3 (evals/main 96bb4db5b merged into
integrate/discodon-search-extract, pool-gated) and Discodon pinning it, (2) to approve the paid pass at the new pin
(about $0.70, plant_lie and hedge_lie under option B), (3) to run or waive Discodon's Stage 5 paid writer check (up to
$3), (4) to fast-forward evals/trust-numbers (#1163) to evals/main once .3 is gated, and (5) to dismiss the
branch-landing and git-tidy advisories, the owner said: "yes all approved". The writer check runs; the order is .3,
pin, paid pass, the owner's human review.

**2026-11-28 (later).** After paid pass 4 (story-set-pass-4-73e56cd86: comparable lie misses 3 to 0, restate 8/12),
asked (1) to close #1338 with option A dropped as not needed, (2) to file the wrong-relation contradiction (a true
claim read unverifiable through a `contradicts` stance taken from another relation) as a verifier regression case,
and (3) to file the restate drop for its own look, the owner said: "Yes to all recommendations".

**2026-12-15 (test speed).** After an investigation of slow gates (CI 6 -> 31 min median, pass rate 3-9%; the
`integration_yugabyte` suite ~47-51k test-s a full run against the unit suite's ~16.7k), the owner said "yes to all
recs": (1) the YugabyteDB suites (`integration_yugabyte`, `integration_yugabyte_timing`) leave the per-merge gate
(`check-all.sh`) and run at the develop/main boundary, nightly, and on branches touching SQL or the database
backends; their per-test cost is then profiled and fixed. (2) The unit suite retries a failure once on another runner
(`[suites.default.retry] failed = 1`), reported as flaky, and the worst flakes are fixed or quarantined, starting with
`test_the_held_cap_counts_only_keys_heard_after_a_wait_began_never_the_backlog_before_it` (21%). (3) Production-size
and Chromium render-check tests move to a suite run at the develop/main boundary, not on every merge into
`evals/main`; done after (1) and (2). Also granted as direction: the gate's pool suites run concurrently rather than
in series, CI's lint/typecheck run as their own job and loop_timing beside the unit suite, main is merged back into
develop promptly after a release tag, and the two always-red CI integration tests are fixed or removed. Not granted:
merging into `develop` or `main`, a release.

**2026-12-15 (testament areas).** After an investigation of testament areas (integration_yugabyte's cost is 78.8%
agent and 0% evals, tier 2 serves no integration suite, and recorded footprints are too broad to select by), asked
(1) whether to add a chunk declaring area inputs from the package dependency graph for the integration suites, the
per-merge gate running them with `--changed-since` against the nearest long-lived branch, the unit suite left to tier
2; (2) whether to file on testament's tracker the coordinator timeouts on `areas check` and `cacheability` and the
unexplained breadth of the footprints. The owner: "1 yes", "2 yes and then send @testament a link". Chunk 07 of
`build-plan-test-speed.md`.

**2026-12-15 (tier-2 footprints).** testament's session traced the footprints' breadth (brookstalley/testament#1603)
to the root conftest's `pytest_collection_finish`, which resolves every loaded package's lazy names outside any test,
so each lazily served submodule joins every test's tier-2 closure. Asked whether to add a chunk narrowing that step,
keeping the guarantee that no import runs under a frozen clock, starting with a measurement of the reruns the breadth
costs. The owner: "1 yes". Chunk 08 of `build-plan-test-speed.md`.

**2026-12-15 (lazy __dir__).** testament's session read its own code: import edges are kept per (project, importer
blob, target) for 14 days and followed from every closure, so any pass resolving every lazy name (the session-wide
one, or a per-test one) puts every lazy submodule in every closure that reaches the package's `__init__`; charging an
edge to one test is unsound. Asked whether to drop `__dir__` from the 15 lazily served package `__init__`s and remove
every lazy-name resolver, at the cost of `dir()` and tab completion no longer listing lazy names, 7 contract probes
deriving the lazy surface from `__all__`/`TYPE_CHECKING` instead of `dir()`, and a lazy name first read under a
running freeze failing in that test rather than being guarded. The owner: "1 yes". Chunk 08 of
`build-plan-test-speed.md`.

**2026-12-15 (test speed to develop).** Asked whether to merge `chore/test-speed` into evals/main and push once the
boundary gate and cumulative review pass, the owner asked whether the branch is specific to evals: "If it's against
develop in general we should open it and propose it for merge independently of evals/main". It is not evals-specific
(CI, the gate scripts, `.testament.toml`, the root conftest, the lazy packages). Its own commits are replayed onto
`chore/test-speed-develop`, cut from develop, and proposed to develop as a pull request, which the owner merges. Where
the evals line differs, develop keeps its own: the held-cap test fix does not apply (develop has no held-cap tests),
and evals' `providers` and `testing` roots are not lazy there. This amends the 2026-12-15 (test speed) ruling's
"not granted: merging into develop" to "proposed to develop for the owner to merge".

**2026-12-15 (test speed to evals/main).** Asked whether `chore/test-speed` should also merge into evals/main, or reach
it only when develop next merges in, the owner: "yes, it should merge into evals/main so that work benefits". It merges
into evals/main once the boundary gate (YugabyteDB included) and the cumulative Critic pass, beside the separate
develop pull request of the replayed commits.

**2026-12-15 (first imports and the loop-stall guard).** The boundary's YugabyteDB run failed two intention tests on
loop stalls from importing `threetears.langgraph.middleware` (and `langchain.agents`, ~1.3 s cold) inside a test's loop
turn: with Chunk 08's resolvers gone, the first test to read a lazy name pays its import, so which test stalls depends
on its batch. Asked to choose between (A) the loop-stall guard counting no time spent running a module's first import,
(B) fixing each test as it surfaces, and (C) restoring the resolver, the owner: "1 A". A second import of a module is a
dict lookup, so excluding first-import time hides no recurring stall.

**2026-12-15 (test speed: PR and merge goals).** The owner set four goals for landing the test-speed work: (1) improve
3tears test performance for all users, starting with develop; (2) evals/main gets the benefits while the evals
mega-PR to develop continues; (3) the develop improvements are not blocked waiting on evals; (4) one PR to develop per
area: one PR for test improvements, and evals/main carries evals-specific test changes but not unrelated ones.

**2026-12-15 (test speed: one lineage).** Replaces the earlier ruling to merge chore/test-speed into evals/main. The
owner approved ("yes that's much improved"): chore/test-speed-develop, cut from develop, is the only test-speed
branch. It gets the remaining fixes, its own boundary gate and Critic, and one PR into develop, merged by the owner
whenever. After its gate it merges into evals/main too, so evals/main and develop carry the same commits. The
evals-only pieces (the evals.providers and evals.testing lazy inits, the evals part of the retry-cap test, their
CHANGELOG wording) go in a small chore/test-speed-evals branch into evals/main. chore/test-speed is retired, not
merged. Changes the develop PR needs are made on the develop branch and merged into evals/main again.

**2026-12-15 (test speed: fold the cacheability PRs; unstack #1461).** Develop has other open test-speed PRs. Asked
(1) whether the test-speed PR lands first on its own (A), folds in #1410 and #1492 (test cacheability phases 0 and 1)
and closes them (B), or waits for them (C), the owner: "path B is better". Asked (2) whether #1461 (core and
enforcement long poles, stacked on the evals mega-PR #1447) moves onto develop as a follow-up so it is not blocked on
evals, the owner: "agreed".

**2026-12-15 (#1461's two parts).** Most of #1461 changes code that exists only on the evals line. Asked (1) whether its
develop part (the private-binding and public-API scan speed-ups and the worker-process testament declines, moved onto
develop as perf/test-long-poles-develop) folds into the test-speed PR or stays a follow-up PR, the owner: "yes A is
cleaner" (fold it in). Asked (2) whether its evals-line part (copy-follower keys off the loop, the held-cap and
100,000-key tests at scale) is carried into evals/main with the evals branch, #1461 closing once both parts land, the
owner: "yes carry into evals/main".

**2026-12-15 (test-speed PR review).** The owner: when the test-speed PR to develop is ready, do not merge it; give
the owner its URL, and the owner gets it reviewed.

**2026-12-15 (test-speed review past develop's release-record reds).** The Critic's verify-resolutions round on
`chore/test-speed-develop` refused to start: the recorded test evidence carries 3 failures (test_api_surface x2,
test_changelog_names_consumer_changes), red on develop itself until main's v0.96.7 records reach it with #1447, and
the gate cannot mark a failure as outside the branch (unit suite 64,705 passed, 0 failed). Asked whether to run the
round with `--force`, the 3 reds recorded as develop's, or hold the PR until #1447 or a records-only PR, the owner:
"1 yes force". Not granted: forcing any later round past reds this branch causes.

**2026-12-16 (testament's caching advice folds into the test-speed PR).** The owner: "there should be a new gh issue from
testament with advice on test caching that we can fold in to the existing test PR". The issue is #1567 (lazy package
roots for `threetears.evals.schema` and `threetears.evals.kernel.host`); the PR is #1558. The wider test-caching sweep
still follows #1558's landing (owner, the same day).

**2026-12-13 (cacheability: testament guide, CPU override)** (of six asks; the other four are the evals line's). The owner
said "yes to all recommendations, but the testament block should at least go in testing.md". (2) testament's
agent-instructions block goes into `docs/testing.md`, the repo's own additions kept (tests run through the scripts,
which hand off to testament; the no-verdict rule), not into `CLAUDE.md`. (3) `effective_cpu_count()` reads a
`THREETEARS_CPUS` override before the cgroup quota, and `.testament.toml`'s `env` sets it, so the cgroup read stops
blocking test caching. This amends the 2026-12-10 ruling's "product code ... do not change for it", for this one
variable.

**2026-12-15 (the testament memo grant).** When the pool runs the testament release carrying #1586, `.testament.toml`
gains `[cache] memo = [".cache/enforcement-scans/**"]`, and the memo class is granted. From then on a testament client
older than 0.113.0 refuses the manifest. Owner: "Yes to both please".

**2026-12-16 (the memo declaration rides #1558).** The enforcement-scan memo declaration reaches develop through #1558,
the test-speed PR, not on its own. Owner: "Yes to all recs".

**2026-12-09 (evening).** On #1463: testament confirmed that a forkserver `ProcessPoolExecutor` cannot be made cacheable (its children are forked by a server over a unix socket), and the supported route is an in-process mode for tests whose subject is not the worker. Owner: "that's fine -- we should just mark tests uncacheable to avoid the noise." So tests that reach the copy's worker process are declared uncacheable, with a why, in place of building an in-process mode for them. One `site` entry in `.testament.toml` naming the worker start function covers every such test (testament's `site` route), so they read `declared` and stop being reported as a cause. CLAUDE.md's "never edit `.testament.toml`" is about getting past a pool that gave no verdict; this declaration is the owner's ask, not a workaround.

**2026-12-21 (no retry of failed tests).** The maintainer refused #1379 on 2026-12-17: a retry that records green hides
a flaky test instead of fixing it. Told that #1558 and #1447 carry the same retry (`[suites.default.retry]
failed = 1`, chunk 03) and asked whether to drop it from both, close #1379 and fix the 25 µs `packages/iam` test, the
owner: "yes to all". This withdraws part (2) of the 2026-12-15 test-speed ruling (the retry; fixing the worst flakes
stands). The same answer covers bringing #1558, #1601 and `evals/main` up to date with develop and pushing them, and
taking #1618 (tagged in discodon-search-extract.34) into `evals/main`. Not granted: merging into `develop` or `main`.
