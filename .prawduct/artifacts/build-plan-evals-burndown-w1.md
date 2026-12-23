---
artifact: build-plan
version: 1
scope: evals-burndown-w1
branch: evals/burndown-w1
base: evals/main
working-branches: []
depends_on:
  - artifact: program-evals-burndown
governed_by:
  - artifact: project-preferences
    dispositions:
      - "delegates do light testing; a dedicated integrator when several run at once -> conforms: Opus integrator, heavy runs once on the merged branch"
      - "everything that can run on testament runs there -> conforms"
      - "a failure reaches the caller or is recorded (docs/exceptions.md) -> conforms: #1590, #1485, #1266 and #1176 each turn a silent loss into an answer or a recorded one"
      - "sessions never merge a PR -> conforms: #1597 is merged by pushing its branch into evals/main, which the owner allows short of develop"
  - artifact: api-contract
    dispositions:
      - "leading underscores are a stability contract -> conforms: no public name exists for a test"
      - "an API addition ships in a minor bump -> conforms: no version is touched here; the maintainer bumps"
      - "one family version, bounded intra-family dependencies -> inapplicable, because no package metadata changes"
      - "a name on a public surface has a src caller -> conforms: each new name is called by the action or launch it serves"
      - "a separately deployed receiver reads a TolerantWireModel -> inapplicable, because no wire model is added"
      - "web packages carry the family version -> inapplicable, because no web package changes"
      - "a runtime __version__ is read from metadata -> inapplicable, because none is touched"
      - "model ids come only from threetears.models.defaults -> conforms: no builder adds a raw id"
partition: "chunks 01-03 serial (integrator); 04-15 delegated in two batches of six, isolated worktrees, disjoint files; one Opus integrator holds evals/burndown-w1; the coordinator reviews and merges into evals/main"
last_validated: 2026-12-22
---

# Build plan: the eval backlog burn-down, waves 0 and 1

## Goals

- **Response taken:** proceed on the owner's request of 2026-12-22 to plan the burn-down of nearly all eval issues with
  subagents, without surprising Discodon. Building waits for the owner's answer to this plan.
- **Product:** first land the finished work sitting on branches, then fix every open issue that does not touch the report
  code Discodon is rewriting. Each issue's own "Done when" is the acceptance; the chunk lines below add only what triage
  found that the issue does not say.
- **Must hold:** no claim or rubric fingerprint moves for a criterion that opts into nothing. No evidence cut or stamp
  moves. No file in Discodon's report-branch diff is edited, except `quick/blind.py`, which Discodon agreed to (chunk 07).
- **Ruled 2026-12-23:** the wave merges into evals/main and #1447 is brought up to it; nothing here merges into develop. #1485 part 2 raises `ConflictError` where a write was silently lost.
- **Level:** High for chunks 04 to 14, each of which has an issue with a stated end. Medium for chunk 15 (#1522): exact
  floats differ between machines, so its first step is a short design note, reviewed before it is built.

## Seams

- Written only by the integrator: root `CHANGELOG.md`, `packages/evals/MIGRATIONS.toml`, `api/surface.json`,
  `surface_tiers.json`, generated surface docs, `schema/versioning.py`, `llms.txt`. Delegates return the text.
- Stored fields come from chunks 03 (#1604), 04 (#1411), 07 (#1233, #1235), 09 (#1392) and 10 (#1215). Chunk 03's is core minor 15.41,
  which Discodon takes with wave 0. The later chunks share the next core minor and the next durable minor: a minor a
  consumer has pinned is never reshaped.
- `run/launch.py` and `run/resume.py` belong to chunk 04. Chunk 05 makes one named edit in each: the refusal of a
  dimension named like a measure, and the reader of "edited since".
- `kernel/storage.py`: chunk 06 adds the conditional campaign save, chunk 07 the blind-read page. Neither edits the
  other's methods.
- `analysis/summary.py`: chunk 05 in batch A, then chunk 10 in batch B.

## Chunks

### Chunk 01: evals/main takes #1447's head and #1597
Fast-forward to 888066a37 (develop v0.101.0). Merge `evals/claims-nominate-1587`; the only conflicts are the rulings file
and the certificate. Closes #1587 and #1603. Discodon already pins this code. Builder: integrator (Opus).

### Chunk 02: the reviewed test-speed branch lands
Merge `origin/perf/evals-test-long-poles` (07ad6623f): reviewed, measured on the pool, never opened as a pull request. It
splits the tests that run out of memory on the smallest pool host. Closes #1534, #1536 and #1495 once the pool shows it.
Builder: integrator.

### Chunk 03: the certificate can be trusted, then one certification covers everything
#1576 (`packages/evals/scripts/certify_stats.py`: an assertion failure that passes on retry is refused; what is hashed is
what was sent). #1561 (each coin drawn from its own seed; the exact check in place of the count bound). #1604
(`GradedClaim.web_cut`). Chunks 01-03 then go to evals/main on their own, ahead of the rest,
and Discodon is told: it merges evals/main into its report branch and certifies once for both (agreed 2026-12-22; until
then `test_the_certificate_is_current` is red on evals/main, by that agreement; it
expects to be ready 2026-12-23 and asks before going first). Delegate: Opus.

### Chunk 04: an estimate says what the launch will do
#1621, #1620, #1615 (three sites, the single-run resume included), #1622, #1617, #1413, then #1411. A parity test over
every `LaunchArguments` field, so the next one cannot be dropped. Files: `ops/lenses.py`, `run/launch.py`,
`run/resume.py`, `run/jobs.py`, `ops/schedules.py`, `schema/web_search.py`. Delegate: Opus. Batch A.

### Chunk 05: definitions, seeds and resets
#1627 first (one shared "edited" helper, read from the run's own digest), then #1223 (a template no run has used may
still be edited; presentation fields, `goal_check_names` and `stratum_names`, stay editable in place on any template,
since a host's boot seed fills them), #1359, #1358, #1299, #1176. Files: `run/definition_drift.py`, `run/definition_seed.py`,
`run/definition_digests.py`, `run/authoring.py`, `run/rejudge.py`, `analysis/judge_profiles.py`. Delegate: Opus. Batch A.

### Chunk 06: two processes writing one campaign keep both writes
#1485 part 2: conditional saves and a bounded re-read around the eight writers, each safe to run twice. Files:
`kernel/campaign_writes.py`, `kernel/storage.py`, `analysis/campaigns.py`, `analysis/service.py`, `run/curation.py`.
Delegate: Opus. Batch A.

### Chunk 07: blind reads keep what was paid for
#1590 and #1573 (`quick/blind.py` included: Discodon agreed 2026-12-22; on a conflict keep both edits), #1484, #1234, #1233, #1235. `blind_reads_list`
becomes paged; the storage call `query_blind_reads(scope_id)` keeps returning every read, because Discodon's label page
reads it. Seeds stay byte-identical. Files: `ops/blind_reads.py`, `ops/claim_reads.py`, `run/blind_review.py`,
`run/ratings.py`, `schema/blind_read.py`, `actions/blind_reads.py`, `testing/recorded_web_search.py`. Delegate: Opus. Batch A.

### Chunk 08: declarations that refuse the right things
#1302, #1551, #1298, #1290, #1316 (opt-in only). #1501 moved to wave 3b on 2026-12-22: Discodon's branch now rewrites how a
level is displayed (`kernel/host/kinds.py`), so read it again after that merges, with #1438. Files: `kernel/declaration.py`,
`kernel/host/measures.py`, `schema/reference.py`, `kernel/entity_extraction.py`, `kernel/set_grade.py`. Delegate: Sonnet. Batch A.

### Chunk 09: jobs, leases and the run loop
#1516, #1636, #1267, #1274, #1633, #1613 (in a new test file), #1392, and #1272's docstring. Files:
`kernel/job_leases.py`, `run/guarded_regrade.py`, `ops/jobs.py`, `actions/render.py`, `run/runner.py`,
`schema/schedule.py`, `ops/schedule_bars.py`, `docs/serving.md`. Delegate: Opus. Batch B.

### Chunk 10: the quick path's silent mistakes
#1216, #1215, #1230, #1266, #1277, #1281, #1229, and #1224 recorded. Files: `quick/contract.py`, `quick/one_call.py`,
`quick/graders.py`, `quick/result.py`, `analysis/summary.py`, `onramp/`. Delegate: Opus. Batch B.

### Chunk 11: recordings survive an upgrade
#1227, #1222. Files: `testing/recorded_completions.py`, `quick/tools.py`, `quick/cli.py`,
`scripts/record_host_imports.py`. Delegate: Sonnet. Batch B.

### Chunk 12: one owner for the billed claim call
#1575, #1500, #1483. Prompts and all three step definitions byte-identical, pinned before the change. Files:
`kernel/claims/`. Delegate: Opus. Batch B.

### Chunk 13: small statistics and harness fixes
#1184, #1367, #1389, #1390, #1255, #1256, #1574, #1273, #932, #1200. Files: `analysis/bar_proposals.py`,
`analysis/lenses/history.py`, `analysis/contention.py`, `ops/regressions.py`, `ops/report_writer/writer_kind.py`,
`actions/catalogue.py`, `actions/params.py`, docs. Delegate: Sonnet. Batch B.

### Chunk 14: the render checks stop drawing pictures nobody reads
#1541, #1532, #1531, #1494, #1535's remainder: `docs/eval-report-kit/scripts/check.py` writes a picture only for a failing
render or on request, and a render that raises names itself. Test files in Discodon's diff are left alone.
Delegate: Sonnet. Batch A.

### Chunk 15: a tag is held to the files its claims are counted over
Built under the owner's ruling of 2026-12-23, which replaced the scope below: the tag check reads `COUNTED`, or `DECIDES`
where a commit names no `COUNTED`. #1522's behaviour fingerprint is not built and stays open; whether the engine and
product claims re-certify when a file on their path changes (ruled 2026-12-18) is with the owner again. As first planned:
#1522. A design note first: which platform or rounding makes a stored output comparable, and what a tag check can read
with no checkout. The owner ruled on 2026-12-18 that the 22 engine drain and cut claims re-certify when a file on their path
changes, since their counts differed on every run; #1561 (chunk 03) may remove that cause, so read them again first. Then build. Files: `packages/evals/tests/stats_certificate.py`, `packages/evals/scripts/certify_stats.py`,
`scripts/check-stats-certificate.py`. Delegate: Opus. Batch B, after chunk 03.

## What Discodon will see

Sent to Discodon before the wave merges, and again with the final wording.

| Chunk | Change |
|---|---|
| 04 | An estimate refuses a metered ceiling the launch would refuse. Estimates given a case count read notices and the largest call at that count. A resumed run's kind sees the run's real mode |
| 05 | Re-grade, second judge and judge repeat work again after a reset. Editing a measured template in place is refused once a run has used it. A measure and a rubric dimension may not share a name |
| 06 | A campaign write that keeps losing raises `ConflictError` |
| 07 | `blind_reads_list` returns a page and a cursor. Closed reads say which ratings are missing |
| 08 | A primary reading that could never decide is refused. A measure with no family is refused at startup |
| 09 | `job_poll` lists why a report was refused |
| 03, 04, 07, 09, 10 | New optional stored fields |
| None | Fingerprints, evidence cut, stamps |

Discodon answered on 2026-12-22, from a grep of its code and tests: no objection to any row, with the two limits now in
chunks 05 and 07. It checks the measure-name refusal for real when it moves its pin.

## Owed at tagging

When v0.101.0 is tagged without this work, move its notes in `packages/evals/MIGRATIONS.toml` (core minors from 15.39, durable
minors from 17.22) out of the 0.101.0 section into a new `unreleased` one. That file refuses such a section until the tag
exists. The CHANGELOG already has them under Unreleased.

## Done when

Every issue meets its own "Done when", or is reported back with why not. On the merged branch: the whole unit suite once
(chunk 01 brings develop), `tests/enforcement/`, typecheck and lint pass on the pool. The cumulative Critic has no
blocking finding. Discodon has answered the change list. Then the branch merges into evals/main, each issue closes with
its commit, and the delegates' worktrees are reaped.
