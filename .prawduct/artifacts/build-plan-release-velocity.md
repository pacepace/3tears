---
artifact: build-plan
version: 1
scope: release-velocity
branch: chore/release-velocity
base: develop
working-branches: []
last_validated: 2026-12-18
depends_on:
  - artifact: operational-spec
governed_by:
  - artifact: project-preferences
    dispositions:
      - "lockstep family versions; API growth ships in a MINOR → conforms: the gate still fails wherever a version is chosen (bump PR, after the bump, release.yml); only work PRs between releases are spared (owner 2026-12-18)"
      - "the maintainer sets versions at release; a work PR never picks one (owner 2026-10-19) → conforms: unchanged"
      - "never squash, never force-push, the maintainer merges → conforms: the back-merge PR is opened, never merged, by automation"
      - "no agent attribution → conforms: the back-merge PR body is checked against check-attribution.sh's pattern"
      - "a failure reaches the caller or is recorded (docs/exceptions.md) → conforms: hook failures are a Refusal carrying stderr; lookup errors mean a full run"
partition: "one Opus delegate builds chunks 01-03 in this worktree, committing each; the main session integrates, runs the boundary gate and the Critic. Chunks 04-05 wait for #1558 to merge into develop, then develop merges into this branch"
---

# Build plan: release velocity

## Goals

**Response taken:** Proceed, citing the owner's rulings of 2026-12-18 ("release velocity: four answers", items 1 and
2) and the release audit (develop-to-tag latency up to 13-17 days; 8 of 11 release runs since 11-30 failed the pool
unit gate on a tree byte-identical to a develop commit CI had passed; 9 of 30 sampled red CI runs were the API-growth
gate between releases; the v0.96.6/7 records and back-merge cost 8 red days).

**Product:** a release is tested exactly as strictly as today, or more strictly, with fewer reds and fewer manual
steps:
- R5 (chunk 01): the API-growth gate fails where a version is chosen, including at the tag, where today it is a
  no-op, and stops failing work PRs between releases.
- R4 (chunks 02-03): the bump rolls the release records, and `bump-version verify` refuses inconsistent records.
  After publishing, `release.yml` confirms the GitHub Release exists and opens (never merges) the `main` -> `develop`
  PR.
- R1 (chunks 04-05, after #1558): at the tag, the unit gate reuses a passing pool verdict for the identical tree and
  always runs the checks a tag changes.

**Out of scope:** the evals certificate (#1522 and #1576, on the evals line); the release cadence and merge
delegation (owner: "leave these alone"); R6-R8 from the audit.

**Decided (owner, 2026-12-18, "the back-merge PR without a release token"):** there is no `RELEASE_PR_TOKEN`, and the
workflow does not open the back-merge PR. `release.yml` verifies the tag and the Release and names the next command;
the releaser opens the PR with `scripts/release-followup.sh <tag>` from their own checkout, so its CI runs.

**Decisions made mid-build:**
- Chunk 01: the CLI and `bump` find the gate's configuration through a new `[tool.threetears-release] growth-config =
  "<repo-relative .py file>:<name>"`, which 3tears points at `API_GROWTH` in its enforcement test (renamed from
  `_CONFIG`), so the gate stays one reviewed copy. A repository without the key: `growth` exits 1 saying so, and
  `patch` does not consult the gate (other aibots repos unaffected).
- Chunk 01: the plan's `pending_api_growth()` is `ApiGrowthReport.pending`, returned by the new
  `api_growth_report()` with `state`, `baseline` and `findings`; one new function, not two.
- Chunk 01: `release` also requires the source roots to match `HEAD` (no edited or untracked file): the gate reads
  the working tree, so a tag's checkout with uncommitted new API is `between`, not the release.
- Chunk 01: `patch` refuses pending growth, and also any gate finding (a gate that fails cannot vouch for a patch).
- Chunk 02: the records hook is a Python script run with the release tool's own interpreter:
  `<hook> roll|check --version Y --root <tree> [--since vX]`, vX the newest release tag below Y, omitted when the
  clone sees none (3tears' hook then refuses: "fetch the tags"). `check` reports whatever `roll` would refuse or
  change, plus `RELEASED_AT` against the first section's `since`.
- Chunk 02: a first section since vX is renamed whatever its name (`unreleased`, or an untagged version a `minor`
  takes over, as the CHANGELOG notes are); the plan's cases did not cover that take-over.
- Chunk 02: `release.yml`'s `build` checkout gets `fetch-depth: 0`. `verify` now runs `check`, which reads the
  release before from git; on the shallow checkout it would refuse every release. Not in the plan's file list.
- Chunk 02: `judge_table_in` and `PINS_PATH` move from the pins test into `scripts/public_surface.py`, so the hook and
  the test read a released table through one reader.
- Chunk 03 (owner ruling 2026-12-18, replacing the design's token): `release-followup` runs the script with
  `--verify-only` and holds `contents: read` plus `pull-requests: read` (to say whether a back-merge PR is open
  already; read-only, so the enforcement test holds every permission to `read`). The releaser runs the script bare to
  open the PR, or comment on the open one. C3-c/C3-d test that bare run; C3-f asserts no workflow
  line calls `gh pr create` or `gh pr merge`. The workflow enforcement is a new `tests/enforcement/test_release_followup.py`,
  not `test_ci_unit_shards.py`, which #1558 rewrites.
- Chunk 03: per the coordinator, `docs/releasing.md` gains step 6 and the `CLAUDE.md` Releasing paragraph names the
  script now, though #1558 rewrites the same paragraph and adds its own step 6: the merge with #1558 resolves them into
  one. `operational-spec.md`'s release steps wait for chunk 05, with the other `release.yml` job changes.

## Build Chunks

### Chunk 01: R5, the growth gate knows where a version is chosen

- **Description:** `growth.py` derives the state from git alone (`chosen` / `release` / `between`). `release`
  compares against the newest tag below the declared version, which fixes the tag-run no-op. `between` growth is
  listed but does not fail when `fail_between_releases=False` (3tears sets it; the default stays `True`). Add
  `threetears-release growth [--expect release]`; `bump patch` refuses when there is pending growth.
- **Depends on:** none
- **Acceptance criteria:** C1-a..C1-i in "Detailed design" below
- **Done when:**
  1. Acceptance criteria met and the named tests pass on the pool
  2. CLAUDE.md, docs/releasing.md and CHANGELOG updated
  3. Committed

### Chunk 02: R4a, the bump rolls the release records and refuses inconsistent ones

- **Description:** a generic `records-hook` in `threetears-release`, run inside the bump's all-or-nothing
  transaction. 3tears' hook (`packages/evals/scripts/release_records.py`) rolls `MIGRATIONS.toml` and the judge
  pins; `verify` runs its `check`.
- **Depends on:** 01 (both change `packages/enforcement/src/threetears/enforcement/release/bump.py`)
- **Acceptance criteria:** C2-a..C2-e in "Detailed design" below
- **Done when:**
  1. Acceptance criteria met and the named tests pass on the pool
  2. docs/releasing.md, operational-spec.md and CHANGELOG updated
  3. Committed

### Chunk 03: R4b, after publishing, release.yml confirms the Release and opens the back-merge PR

- **Description:** a `release-followup` job runs `scripts/release-followup.sh <tag> --verify-only`: tag on the
  remote, GitHub Release present, then the next command on the summary and as a notice. The releaser runs the script
  bare from their own checkout to open the `main` -> `develop` PR, or comment on the open one, so its CI runs. Nothing
  merges. (Owner ruling 2026-12-18: no `RELEASE_PR_TOKEN`; the design below predates it.)
- **Depends on:** none
- **Acceptance criteria:** C3-a..C3-f in "Detailed design" below
- **Done when:**
  1. Acceptance criteria met and the named tests pass on the pool
  2. A read-only `--dry-run` against v0.98.0 shows the Release found and prints the PR it would open
  3. Committed

### Chunk 04: R1a, CI records a reusable pool verdict (after #1558)

- **Carried from the chunk 01-03 review (rev-20261218T192606Z-0b87a6fc observations), to land in chunk 04's commit:**
  `release-followup.sh` names a network/auth failure of `git ls-remote` as such (not "not a tag on the remote") and
  fails on a non-numeric asset count; test `load_growth_config` with a non-`ApiGrowthConfig` name and a foreign
  `repo_root`, and `rolled_migrations` when the version's section is not first; drop the unchecked `growth` call in
  `test_a_patch_while_the_gate_fails_is_refused`; wrap `bump.py`'s 144-character docstring line. Observation 1 (a
  stray untracked source file at the tag makes the state `between`) is closed by chunk 05's `growth --expect
  release`: no release runs from this branch before chunk 05. Observation 5 (`patch` reads the working tree) is
  accepted: it only errs toward refusing.

- **Description:** see "Detailed design". Waits for #1558 to merge; then develop merges into this branch and
  `./scripts/typecheck.sh` runs on the merged tree.
- **Depends on:** #1558 merged
- **Done when:**
  1. Acceptance criteria met and the named tests pass on the pool
  2. Committed

### Chunk 05: R1b, the release reuses the identical tree's verdict and always runs the tag checks (after #1558)

- **Description:** see "Detailed design".
- **Depends on:** 04
- **Critic mode:** final
- **Done when:**
  1. Acceptance criteria met and the named tests pass on the pool
  2. `./scripts/check-all.sh --boundary` once, then the cumulative Critic
  3. Committed

## Detailed design

The design below was drafted from the audit and read against develop at 461a2a9f7. Its chunk sections are the
acceptance criteria for the chunks above.

### 0. Findings that shape the plan

1. **The API-growth gate does nothing in `release.yml` today.** `growth.py` compares the working tree against the
   *highest* `vX.Y.Z` tag. In the tag run, that tag is the release itself (`current == tag_version`), so the check
   is tree-vs-own-tag and always passes. Today the only real gate is CI on the bump PR and develop, where the newest
   tag is still the previous release. R5 has to fix this, or "stays a hard gate in release.yml" would stay false.
2. **#1558 (`chore/test-speed-develop`, open, CONFLICTING, review required) already builds the hard part of R1.** It
   adds a `release_tags` pytest marker and a pool suite `[suites.release]`, which is the only suite that ships tags.
   Every other suite deselects the marker. It also adds `tests/enforcement/test_release_tag_readers_are_marked.py`,
   a walker that holds every tag-reading test to the marker. Once #1558 lands, the `default` and `loop_timing`
   verdicts do not depend on tags, and "the checks a tag changes" is exactly the `release` suite. **R1 depends on
   #1558.** Without it, the list of tag-dependent tests would be kept by hand and nothing would check that it is
   complete.
3. **#1558 overlaps this work in:** `ci.yml` (new `loop-timing` and `static` jobs; `check` rewritten),
   `scripts/ci-unit-pool.sh` (`run` also runs the `release` suite), `.testament.toml`,
   `tests/enforcement/test_ci_unit_shards.py`, `docs/releasing.md` (a new step 6: back-merge at once),
   `docs/testing.md`, `CLAUDE.md` (the Releasing paragraph), `test_api_growth_requires_a_minor_bump.py`,
   `test_judge_identity_pins.py` and `test_api_surface.py` (marker lines only), and `operational-spec.md`.
   **#1558 does not touch `release.yml`.**
4. **The tag run and the develop head have the same tree** (v0.96.5, v0.97.0, v0.97.1, v0.98.0, all checked). The
   develop head was committed 8-86 min before the tag. CI takes about 33 min, so a lookup at tag time can find the
   push run still running. It has to wait, within a bound.
5. **The certificate check is not on develop.** `scripts/check-stats-certificate.py` and its `release.yml` step (in
   `check`) exist only on `evals/main`. That step stays in `check`, which runs on both paths, so R1 needs nothing
   for it. #1447's merge only has to keep the step in `check`.
6. **An earlier design changes here.** The release gate of 11-30/12-01 is amended by this PR. Its history:
   d17423fa22 (pool, both suites, no fallback; PRs #1350/#1352), 85b9d8fb71 (dispatch waiver; #1376/#1377), and
   7f553fd344 and d613a54217 (the jobs run on their direct prerequisites; a waived dispatch skips `unit`). Its docs:
   `docs/releasing.md` ("The release's unit gate runs on the testament pool"), `docs/testing.md:153` ("Releasing."),
   `.prawduct/artifacts/operational-spec.md:127` (which still says "the unit shards": stale), the module docstrings
   of `tests/enforcement/test_ci_unit_shards.py` and `test_workflow_hardening.py`, and the comments in `release.yml`
   at lines 123-139 and 227-231.

### 1. Sequencing and conflict avoidance

- Cut `chore/release-velocity` from `origin/develop`. Build chunks 1-3 (R5, R4) now. Apart from #1558's one-line
  marker on `test_api_growth…`, they do not touch the files #1558 touches.
- Build chunks 4-5 (R1) **after #1558 merges**: merge `develop` into the branch, then run `./scripts/typecheck.sh`
  over the merged tree (learnings rule). Do not stack on #1558's head: it is conflicting and under review, and
  stacking would tie this PR's review to it.
- One PR (owner preference: one PR per area, large is fine). Open it once chunk 5 is done. If #1558 is still open
  after about a week, ask the owner whether R4+R5 should ship alone (Q10).
- `docs/releasing.md`, `CLAUDE.md` and `operational-spec.md`: edit after #1558 is merged in, on top of its wording
  (its step 6 and its back-merge sentence), so the PR does not rewrite the same paragraphs twice.
- Carry the 12-18 ruling text into develop's `.prawduct/owner-rulings.md` in this PR, so develop's docs can cite it.

### 2. Chunks

Test commands use the scripts on named files (`./scripts/test.sh <file>…`, pool, `--no-fallback` per file). Never
the whole suite, never raw pytest, never `TESTAMENT=off` for unit packages. Each chunk's light run also takes the
enforcement tests it can trip: `test_no_silent_swallow`, `test_public_api_has_a_caller` (new public names need a
production caller), `test_workflow_hardening`, `test_ci_unit_shards`, `test_fake_protocol_parity` (if fakes are
added), `test_api_growth_requires_a_minor_bump` and `test_changelog_names_consumer_changes` (CHANGELOG `## Unreleased`
names every consumer-facing change), plus build_once and import-randomness.

#### Design for chunk 01: R5: the growth gate knows where a version is chosen (`threetears.enforcement.release`)

**Change.** `growth.py` works out the gate's state from git alone. There is no env var, flag or branch name.

| State | How it is recognised | Baseline | Growth on the same minor line |
|---|---|---|---|
| `chosen` | declared version > newest tag (bump PR, develop after the bump, develop->main PR, hotfix) | newest tag | **finding** (as today) |
| `release` | tag `v<declared>` exists and its `^{tree}` equals `HEAD^{tree}` (the tag run; tree, not commit, so a pool-sent synthetic commit matches too) | newest tag **below** the declared version | **finding** (new: fixes §0.1) |
| `between` | declared == newest tag and that tag's tree != `HEAD`'s tree (work PRs after a release) | newest tag | not a finding when `ApiGrowthConfig.fail_between_releases=False`; listed by `pending_api_growth()` |

These checks are unchanged and apply in every state: the anchors, surfaces that cannot be read, "below the latest
release", and "no tag and not the first release". `fail_between_releases` defaults to `True`, so other aibots repos
keep today's behaviour. 3tears sets `False` in its test file, which is reviewed code, not a runtime switch.

Add `threetears-release growth [--expect release]`. It prints the state, the baseline and any growth, and exits 1 on
a finding. With `--expect release` it also exits 1 unless the state is `release`. `bump-version.sh patch` refuses
when `pending_api_growth()` is not empty. This puts the hard gate inside the bump itself, and it is the production
caller of the new name.

**Files.** `packages/enforcement/src/threetears/enforcement/release/{growth,cli,bump,__init__}.py`,
`packages/enforcement/tests/release/{test_growth,test_bump}.py`, `tests/enforcement/test_api_growth_requires_a_minor_bump.py`
(config flag and docstring), `CLAUDE.md` line 17, `docs/releasing.md` step 1, CHANGELOG.

**CLAUDE.md wording.** Today: "An intra-family API addition ships in a MINOR bump (`…test_api_growth…`)." New:
"…ships in a MINOR bump. The gate fails wherever a version is chosen: the version-bump PR, every PR after the bump
until the tag, and `release.yml`. Between releases it does not fail a work PR, and a work PR never picks a version
(owner rulings 2026-10-19, 2026-12-18)."

**Acceptance criteria** (scratch repos via `packages/enforcement/tests/release/scratch_repos.py`):
- C1-a `between`, grown, flag False: no finding. `pending_api_growth` names the added names.
- C1-b `between`, grown, flag True: finding, as today.
- C1-c `chosen` (0.5.1 over v0.5.0), grown: finding.
- C1-d `release` (v0.5.1 tagged on HEAD, v0.5.0 before it), grown since v0.5.0: finding. The same scratch repo run
  against the old baseline logic would pass, and the test's docstring says so (the regression from §0.1).
- C1-e `release`, previous tag on an older minor: no finding.
- C1-f anchor missing, or surface unreadable, in `between`: still a finding.
- C1-g `growth --expect release` exits 1 in `chosen` and in `between`, and 0 in a clean `release`.
- C1-h `bump patch` with pending growth: refused, and no file is touched (the existing all-or-nothing tests hold).
- C1-i a static check in `test_growth.py`: `growth.py` reads no `os.environ`.
- Test with: `./scripts/test.sh packages/enforcement/tests/release/test_growth.py packages/enforcement/tests/release/test_bump.py tests/enforcement/test_api_growth_requires_a_minor_bump.py`.

#### Design for chunk 02: R4a: the bump rolls the release records and refuses inconsistent ones

**Change.** `threetears-release` gets a generic records hook: `[tool.threetears-release] records-hook = "<script>"`
and `records-files = [...]`.
- In a bump from tagged `vX` to `Y`, and in `release` (which releases the declared version), the hook runs
  `roll --since vX --version Y --root <tree>` inside the same all-or-nothing transaction, in the scratch worktree in
  local mode. Its files join `touched`, so the existing staged/uncommitted refusals cover them.
- `verify Y` also runs `check --version Y`, so `release.yml`'s `build` refuses records that do not match.
- A hook that exits non-zero is a `Refusal` that carries its stderr. Catch the specific `CalledProcessError`, never
  broad `except`.

3tears hook: `packages/evals/scripts/release_records.py`, reusing `public_surface.py`'s loaders.
- `MIGRATIONS.toml`:
  - first section `unreleased` with `since = "vX"`: rename it to `Y`;
  - no section since `vX`: insert an empty `[[release]] version="Y" since="vX"`;
  - an `unreleased` section with another `since`, or a `Y` section with another `since`: refuse, naming both.
- `test_judge_identity_pins.py`: set `RELEASED_AT = "vX"` and `RELEASED_JUDGE_IDENTITIES` = `JUDGE_IDENTITIES` read
  from `vX`'s tree, using the reader the test uses (`released_judge_identities`). Edit only those two assignments,
  located by AST line ranges (Q8).
- `check`: reports each of the inconsistencies above, and reports when `RELEASED_AT` is not the first section's
  `since`.

**Files.** `release/{config,bump}.py`, `packages/enforcement/tests/release/test_bump.py` (a stub hook script in the
scratch repo), new `packages/evals/scripts/release_records.py`, new `packages/evals/tests/test_release_records.py`,
root `pyproject.toml`, `docs/releasing.md` step 1 (the two manual bullets become "the bump does this and refuses
when…"), `operational-spec.md` step 2, CHANGELOG.

**Acceptance criteria:**
- C2-a stub hook: `bump minor` calls `roll` with the newest tag and the new version, stages its files, and on a hook
  failure restores everything (no diff, nothing staged).
- C2-b `verify Y` exits 1 when `check` fails, with the hook's message.
- C2-c each MIGRATIONS case above (rename, insert, two refusals) works on fixture copies. A second `roll` changes
  nothing.
- C2-d after `roll` on a scratch repo that has tags, `released_table_disagreement` and `labelling_findings` (the
  test's own validators) return nothing.
- C2-e no config key means no hook call. Other aibots repos are unaffected.
- Test with: `./scripts/test.sh packages/enforcement/tests/release/test_bump.py packages/evals/tests/test_release_records.py packages/evals/tests/test_judge_identity_pins.py packages/evals/tests/test_api_surface.py`.

#### Design for chunk 03: R4b: after publishing, `release.yml` confirms the Release and opens the back-merge PR

**Change.** New job `release-followup`:
- `needs: [pypi-publish, github-release]`;
- `if: !cancelled() && github.event_name == 'push' && needs.pypi-publish.result == 'success'`, so it runs even when
  `github-release` failed or skipped, and goes red then;
- `permissions: {contents: read, pull-requests: write}`.

It runs `scripts/release-followup.sh <tag>`:
1. `git ls-remote --tags origin <tag>` must show the tag.
2. `gh release view <tag>` must exist, with at least one asset.
3. If `gh pr list --base develop --head main --state open` is empty, it runs `gh pr create --base develop --head main
   --title "Merge main (<tag>) into develop"` with a body that names the tag and the run, and carries no
   attribution. Otherwise it comments the tag on the open PR.
4. It never merges. `--dry-run` prints the `gh` calls and makes none.

**Files.** `.github/workflows/release.yml`, new `scripts/release-followup.sh`, new
`tests/test_release_followup_script.py` (fake `gh`/`git` on PATH, the `tests/test_ci_unit_pool_script.py` pattern),
`tests/enforcement/test_ci_unit_shards.py` (release section) or a new `tests/enforcement/test_release_followup.py`,
`docs/releasing.md` step 6, the `CLAUDE.md` Releasing paragraph ("`release.yml` opens the PR `main` -> `develop`;
merge it at once"), CHANGELOG.

**Acceptance criteria:**
- C3-a release missing: exit 1, and the error names the tag and `github-release`.
- C3-b tag not on the remote: exit 1.
- C3-c no open PR: `gh pr create` runs with base `develop`, head `main`, and a body that
  `scripts/check-attribution.sh`'s pattern does not match.
- C3-d an open PR exists: no create.
- C3-e across every case, the recorded `gh` argv never contains `merge`.
- C3-f enforcement: the job's `needs`, `if` and permissions are exactly as above. No workflow line runs
  `gh pr merge`. The job runs only on `push`.
- Test with: `./scripts/test.sh tests/test_release_followup_script.py tests/enforcement/test_ci_unit_shards.py tests/enforcement/test_workflow_hardening.py`.

#### Design for chunk 04: R1a (after #1558): CI records a reusable pool verdict

**Change.** `scripts/unit_verdict.py record` is a new final step of `ci.yml`'s `check`, on `push` only. It reads the
env the verdict step already reads (route, the unit-pool outcome, the loop-timing outcome, its fallback). It writes
`unit-verdict.json`: `{schema, sha, tree, event, ref, run_id, run_attempt, finished_at, unit, loop_timing, route,
pool_options, reusable, why}`, uploaded as artifact `unit-verdict` (14-day retention).
- `reusable` is true only when: the route is `pool`, unit+release == `passed` on the pool, loop_timing == `passed`
  on the pool (not the fallback), and the pool options included `--fresh --no-cache`.
- The pool outcomes come from #1558's job outputs. There is one constant list of the job and output names, which the
  script and the enforcement test share.

**Files.** `.github/workflows/ci.yml` (one step plus one upload in `check`), new `scripts/unit_verdict.py`, new
`tests/test_unit_verdict_script.py`, `tests/enforcement/test_ci_unit_shards.py`.

**Acceptance criteria:**
- C4-a truth table: only pool+passed+passed+fresh/no-cache gives `reusable: true`. These each give false with a
  reason: shards route, unit `unreachable`, timing fallback (success or not), timing `failed`, an empty outcome
  (scope skip), cache-served.
- C4-b `tree` == `git rev-parse HEAD^{tree}` of the checkout.
- C4-c enforcement: the step is in `check`, after the verdict step, `if: github.event_name == 'push'`, and reads the
  same `needs.*` outputs as the verdict step. The artifact upload is `continue-on-error` (a missing record means a
  full run at the tag, never a red CI).
- Test with: `./scripts/test.sh tests/test_unit_verdict_script.py tests/enforcement/test_ci_unit_shards.py tests/enforcement/test_workflow_hardening.py`.

#### Design for chunk 05: R1b (after #1558): the release reuses the identical tree's verdict and always runs the tag checks

**Change in `release.yml`:**
- New job `reuse` (needs `tag-on-main`; `permissions: {contents: read, actions: read}`; checkout `fetch-depth: 0`).
  It runs `scripts/unit_verdict.py find --sha "$GITHUB_SHA" --max-age-hours 72 --wait-minutes 45`, which works as
  follows:
  - List `ci.yml` runs with `event=push`, `branch=develop`, created within the age limit.
  - Keep the runs whose `head_sha^{tree}`, **computed locally**, equals `GITHUB_SHA^{tree}`.
  - If a matching run is in progress, poll it until the wait runs out.
  - Download its `unit-verdict` and require all of: `sha == head_sha`, `tree` equal, `reusable`, run conclusion
    `success`, `check` job `success`, and `finished_at` within the limit.
  - Outputs: `reused=true|false`, `why`, `run_url`. Each "no" goes to the step summary and to a notice.
  - API and parse errors are caught by type (`subprocess.CalledProcessError`, `json.JSONDecodeError`, `KeyError`)
    and become `reused=false` plus a warning: a full run, never a pass.
- `unit`: adds `needs: reuse` and `if: needs.reuse.outputs.reused != 'true' && !(waiver)`. Its body is unchanged
  (pool, both suites, no fallback).
- New job `tag-checks` (needs `tag-on-main`; it has no `if:`, so it runs on every tag push and dispatch, and the
  waiver never touches it). It runs `scripts/release-tag-checks.sh "$VERSION"`:
  - the `release` suite's tests, on this runner: the selection and `-m` read from `.testament.toml`
    `[suites.release]`, so the list lives in one place, the one #1558's walker holds;
  - `threetears-release growth --expect release`;
  - `./scripts/bump-version.sh verify "$VERSION"` (which now also checks the records).
- `check`: `needs: [tag-on-main, reuse, unit, tag-checks]`. Green iff `tag-checks` passed and the unit gate passed
  by (a) a reused verdict, (b) `unit` success, or (c) a waived dispatch (unchanged). The summary states which, with
  the run URL and the verdict's age. Lint, typecheck and (later) the certificate step stay as they are.

**Docs (the 11-30 design, amended).** Rewrite the unit-gate paragraph in `docs/releasing.md`: reuse, its conditions,
what always runs, and how to force a full run (push the tag when no reusable verdict exists; the job says why it ran
in full). Also update `docs/testing.md` "Releasing.", `operational-spec.md` step 5 (and fix "the unit shards"), the
comments in `release.yml`, the docstrings of `test_ci_unit_shards.py` and `test_workflow_hardening.py` ("the
release reads one artifact: a verdict JSON, in a job that publishes nothing"), and CHANGELOG.

**Files.** `.github/workflows/release.yml`, `scripts/unit_verdict.py` (`find`), new `scripts/release-tag-checks.sh`,
`tests/test_unit_verdict_script.py`, new `tests/test_release_tag_checks_script.py`,
`tests/enforcement/test_ci_unit_shards.py`, `tests/enforcement/test_workflow_hardening.py`, and the docs above.

**Acceptance criteria:**
- C5-a `find` with fixtures (a fake `gh`, a scratch git repo): a tree-equal run with a good record gives reused.
  Each of these gives `false` with a reason: tree differs; record `reusable:false`; age > limit; `pull_request`
  event; record `sha` != `head_sha`; artifact missing; `check` job failed; `gh` exits non-zero; malformed JSON.
  An in-progress run that finishes inside the wait is reused. One that does not finish in time gives `false`.
- C5-b the `check` truth table (executed like `_run_verdict`), over reuse x unit x tag-checks x waiver: never green
  when `tag-checks` != success. The waiver only acts on `workflow_dispatch`.
- C5-c enforcement: `tag-checks` has no `if:` and `build` reaches it through `check`. `unit` is skipped only on
  `reused == 'true'` or a waiver. `reuse` is the only job holding `actions: read`. No job that touches `dist/`
  downloads `unit-verdict`.
- C5-d `release-tag-checks.sh` runs exactly `[suites.release].default_selection` and its marker expression, and
  fails when that table is missing, rather than running nothing.
- C5-e the hardening test still holds: no cache, pinned actions, no persisted credentials, nothing writable at the
  top level.
- Test with: `./scripts/test.sh tests/test_unit_verdict_script.py tests/test_release_tag_checks_script.py tests/enforcement/test_ci_unit_shards.py tests/enforcement/test_workflow_hardening.py tests/enforcement/test_release_tag_readers_are_marked.py`.

### 3. Validating the workflow changes safely (never `gh workflow run release.yml`)

1. **Static and executed workflow tests in the repo**, as now: YAML parsed in `test_ci_unit_shards.py`, and each
   gate's `run:` block executed under every env combination (C5-b, C4-a).
2. **Logic in scripts, not YAML.** `unit_verdict.py`, `release-tag-checks.sh` and `release-followup.sh` each get
   fake-`gh` tests. The workflow steps only call them.
3. **Read-only dry runs against real GitHub** (a `gh` read token; nothing published):
   - `scripts/unit_verdict.py find --sha v0.98.0 --dry-run` should report "tree-matched CI run <id> on develop;
     no verdict record (predates recording)". That proves tree matching on four real releases.
   - After the PR merges, `find --sha origin/develop --dry-run` on the next develop push should report "reusable".
   - `scripts/release-followup.sh v0.98.0 --dry-run` should confirm the Release and print the PR it would open.
4. **The first real release** is the integration test. Read the summaries of `reuse` and `check`, then confirm with
   `git ls-remote --tags origin` and `gh release view`, and check that the back-merge PR was opened.
5. Never test by pushing a `v*` tag of any kind: every `v*` tag triggers publishing.

### 4. Risks: how a release could ship less tested than today, and the guard for each

| Risk | Guard |
|---|---|
| A verdict from a different tree is reused | The tree is computed locally from the run's `head_sha`; the record's `sha` must equal it; no tree from the record is trusted (C5-a) |
| A shard run or a fallback run is reused as if it were the pool's | `reusable` requires the pool route plus passed/passed plus `--fresh --no-cache` (C4-a) |
| A forged record from a PR branch | Only `push` runs on `develop` are trusted. Tree equality means the `ci.yml` that wrote the record is the one being released |
| A test that depends on the tag is skipped | #1558's walker holds every tag reader to `release_tags`. `tag-checks` runs the whole `[suites.release]` selection read from the manifest (C5-d). R1 does not ship before #1558 |
| Drift outside the tree (testament client, wall clock, network fixtures) | 72 h age limit. The image and `uv.lock` are in the tree. Past the limit, a full run |
| The lenient growth state reached at release | The state comes from git only (C1-i). The tag run is `release` by construction (`verify` holds version == tag). `growth --expect release` is in `tag-checks`, which cannot be waived |
| A lookup error read as a pass | Every error gives `reused=false`, which means a full run (C5-a) |
| The waiver grows to cover more | Dispatch only, unit only. `tag-checks` has no `if:` (C5-b, C5-c) |
| The records hook writes wrong records | `verify` runs `check` in `build`, and the judge-pin and surface tests run at the tag in `tag-checks` |
| The back-merge PR gets merged by automation | No `merge` in any `gh` call; scoped permissions; enforcement test (C3-e, C3-f) |
| An artifact reaches what is published | Verdict JSON only, read in `reuse`, a job that builds nothing (C5-c) |

### 5. Open questions (recommendation first)

1. **Age limit?** 72 h. The normal bump-to-tag gap was 8-86 min across four releases, and a stale verdict falls
   back to a full run.
2. **Trust `pull_request` runs into `main` too?** No, not in v1. Their tested commit is a moving merge ref. The
   develop push run already covers the same tree.
3. **`tag-checks` on a GitHub runner or on the pool?** A GitHub runner. These tests read git, not wall clock, and
   keeping them off the pool removes the dependency on pool availability, which caused the reds.
4. **Which token opens the back-merge PR?** A PR opened with `GITHUB_TOKEN` triggers no CI, so its required `check`
   never runs, and GitHub Actions also needs the repo setting that allows it to create PRs. Recommendation: a
   fine-grained token or App secret `RELEASE_PR_TOKEN`, scoped to pull-requests:write on this repo. Without it, fall
   back to `GITHUB_TOKEN` plus an annotation: "close and reopen to run CI". The owner has to create the secret.
5. **Between-releases leniency in the other aibots repos?** Opt-in (`fail_between_releases`, default `True`). The
   `release`-state baseline fix applies everywhere, since it is a bug fix.
6. **After the bump lands, does a work PR that adds API fail?** Yes (`chosen`): by then the maintainer has chosen
   the version. The remedy is `bump minor`, which the tool already allows from an untagged version.
7. **Keep `unit_gate_waived_by`?** Yes, unchanged. Revisit after three releases on reuse.
8. **Where should the judge pins live?** Keep them in the test file. The hook edits the two assignments by AST, so
   the test's contract does not move.
9. **Keep lint and typecheck at the tag?** Yes. About a minute, and they need no tag.
10. **If #1558 stalls?** After about a week, ask the owner whether R4+R5 should ship alone and R1 follow as its own
    PR.

Close-out: CHANGELOG `## Unreleased` entries (the API of `3tears-enforcement` grows, so the next release is a
minor), the ruling entry on develop, `./scripts/check-all.sh --boundary` once before the PR into develop, the
Critic after the work (the merge-boundary review), and `./scripts/check-attribution.sh origin/develop..HEAD`
before pushing.
