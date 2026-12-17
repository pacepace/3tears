---
artifact: build-plan
version: 2
scope: test-cacheability
branch: chore/test-cacheability
base: develop
working-branches: []
last_validated: 2026-12-03
depends_on:
  - artifact: architecture
  - artifact: security-model
governed_by:
  - artifact: architecture
    dispositions:
      - "every NATS KV bucket is memory-backed → inapplicable because no chunk opens or declares a bucket"
      - "every package reaches NATS through NatsClient → inapplicable because no chunk adds a NATS call"
      - "kv_key_scope_for is the only L2 key-scope producer → inapplicable because no chunk builds a key scope"
      - "a KV bucket opens only through the reconcile primitive → inapplicable because no chunk opens a bucket"
      - "a KV grant names the bucket its opener creates → inapplicable because no chunk changes a grant"
      - "subject grants equal the subjects code uses → inapplicable because no chunk adds a subject"
      - "every NATS receiver declares its sender posture → inapplicable because no chunk adds a receiver"
      - "no code bypasses epochs or degrades quietly → inapplicable because no epoch path changes; only a test's constant time moves to a fixed offset"
      - "every tier hands back what was written → inapplicable because no chunk changes what a tier stores"
      - "every persisted entity id is a UUIDv7, never a uuid4 → conforms: no production id source changes (pinning ids is testament's per-test pin, brookstalley/testament#1470); the tests' new literal ids are principals and a built-in role, fixed as production's built-in roles are"
      - "a package imports only what its pyproject declares → conforms: no import crosses a package boundary; the encode-splice test's cryptography import is core's own dependency"
      - "pricing is the host's → inapplicable because this plan touches no pricing"
  - artifact: security-model
    dispositions:
      - "a JWS is verified with a pinned algorithm → inapplicable because no verify path changes; the encode-splice test's keys come from fixed seeds and sign test tokens only"
      - "every audit details key is classified → inapplicable because no chunk adds an audit key"
      - "a session token carries identity, never roles → inapplicable because no chunk changes token content"
      - "an admin grants only what they hold at every scope → inapplicable because no chunk touches grants"
      - "an unowned namespace matches no caller → inapplicable because no chunk touches namespace matching"
      - "erasure anonymizes audit rows, never deletes them → inapplicable because no chunk touches erasure"
      - "a tool pod's identity comes from a verified token → inapplicable because no chunk touches pod identity"
      - "the SSRF check runs on every request → inapplicable because no chunk touches fetches"
      - "secrets are referenced, never held by value → conforms: iam's timing-equalization hash gets a fixed salt, which guards no secret (its value is no one's password); every real password hash keeps argon2's random salt"
  - artifact: project-preferences
    dispositions:
      - "tests are contracts; never weaken a test → conforms: tests move where a read happens, never what they assert"
      - "leading underscores are a stability contract → conforms"
      - "a failure reaches the caller or is recorded → conforms"
partition: "serial, main session (Opus): three small chunks sharing .testament.toml and the root conftest; a delegate's brief would be longer than the edit"
---

# Build plan: test cacheability, phase 0

## Goals

**Response taken:** Ask, in one batch. The owner answered on 2026-12-03 (`.prawduct/owner-rulings.md`): "Yes phase 0 and
1 now ... no hacks, aim for plumbing testability". This plan is phase 0. Phase 1 was
an ambient-owner package; the owner dropped it on 2026-12-10, and testament's per-test pin (brookstalley/testament#1470)
replaces it.

**Product:** Remove the causes that block caching for every test in a process, and the one setting that splits the
cache key for every suite. The sources:
- testament's unit-suite cacheability report at b29d875aa (6,715 of 64,446 cacheable);
- its answers of 2026-12-03 (relayed in `.prawduct/.handoff-notes.md`);
- prawduct's `determinism-scan`: 43 import-time sites (P4) and 1 tool-state finding (P6).

**Architecture:**
- **Release tags.** `[git] tags` joins the environment key of every suite, so each release tag starts every suite's
  cache over, and two machines with different tags share nothing. Only the tests that read this checkout's release
  tags get them, in a suite of their own; no other suite ships tags (testament guide, "A suite with its own tags").
- **Import-time reads.** A read at import or in a hook moves into the fixture or test that needs it.
  - Moving the read out of process scope is the fix here; pinning it inside a test is testament's per-test pin
    (brookstalley/testament#1470).
  - *Inferred:* the src-side import-time reads named by the report are lazy-initialisation fixes. One example is the
    argon2 dummy hash at import of `threetears.iam.passwords`.
- **Hypothesis.** Its example database moves out of the checkout (P6). Testament warns that hypothesis seeds
  `random` per example, so `@given` tests likely stay uncacheable either way. Measure one on the pool before
  converting anything.

**Out of scope:**
- pinning the clock and randomness inside a test (testament's per-test pin, brookstalley/testament#1470);
- the 62 P3 sites (fakes and helpers reading the clock), which phase 2 checks against that pin (a patch the recorder can't see stays, a time-machine one moves off it);
- the loop-stall guard's thread clock, a testament recorder fix.

**Decisions made mid-build:**
- 01: `release_tags` is registered in `pyproject.toml`'s `markers`, beside every other marker, not in the root conftest (match the product's choice).
- 01: CI folds the release suite into `ci-unit-pool.sh run`'s one outcome (failed if either failed; `unreachable` sends CI to the shards, which run both), so `ci.yml` and `release.yml` gain no step (simplest form that keeps both gates whole).
- 01: `test.sh` runs the release suite after the unit suite only where the selection holds a marked file (the shared mark reader, `--release-tags`); beside `--area` it says the suite did not run, since the suite has no areas.
- 01: the release suite declares its two git reader sites `uncacheable`: reading this checkout's tags is those tests' subject (test-determinism, "Declaring a test uncacheable on purpose").
- 01: the guard computes the readers (functions reaching `public_surface._git`, or `release_tags` called with this checkout's root) rather than listing them; it errs wide, so a test that stubs git out still counts.
- 01: origin/develop merged in (c5e588068): at the plan's base two release-suite tests failed on the v0.96.5 tag, whose MIGRATIONS.toml section develop already carries (no pre-existing exception; the fix was upstream).
- 02: the scan at this HEAD reports 12 `test-clock-import` sites, not 43 (the scan's count moved since the plan); all 12 are fixed.
- 02: argon2's dummy hash keeps being built at import, with a fixed salt, rather than lazily: lazy would make each process's first equalized login pay an extra hash, a timing tell on the path the hash exists to hide (the plan's lazy fix was inferred; "do it right" settled it).
- 02: the OpenTelemetry read is the SDK's own import side effect (`opentelemetry.sdk._logs` mints `service.instance.id` from `os.urandom`), reached at collection only by `test_otel_internals.py`'s top-level import of the confinement module; that import moves into a function-scoped fixture, and `src` is unchanged (serving code bans function-level imports).
- 02: an id that is an identity (a principal, a built-in role) becomes a literal; one that must differ per run (a schema in a shared database) or per seed (300 folders) is drawn in the test or fixture that uses it.
- 02: two more import-time draws in files this chunk touched are fixed the same way: the encode-splice test's keypairs come from fixed seeds and its bodies (seeded draws at parametrize time) are built in the test; the bundle key-order shuffle becomes a hash-keyed permutation, drawing from no generator.
- 03: hypothesis's whole storage directory (examples, the constants cache) moves out of the checkout through `HYPOTHESIS_STORAGE_DIRECTORY`, set in the root conftest to the user's cache directory: it covers every run (pool, shards, local) where a suite `env` or test.sh would not, and the temp directory would cost a `random` draw at import (`tempfile.gettempdir`).
- 03: measured on the pool (`tests/test_hypothesis_profile.py::test_a_property_test_runs_under_it`, two runs): uncacheable as `clock` at hypothesis `core.py` `StateForActualGivenExecution.__init__` (`time.time`, unconditional in 6.168.5) before the move, and as that plus a `file` read of its storage after. No setting removes either, so the 14 `@given` tests are declared, not converted: the root conftest marks every Hypothesis test `uncacheable` with why (now `declared` on the pool). Converting them to fixed splitmix64 draws would give up generation and shrinking for 14 items; that is the owner's call.
- 03: before: `determinism-scan` 12 `test-clock-import` + 1 tool-state (87 `test-clock-fake`, phase 2); testament's unit suite 6,715 of 64,446 cacheable at b29d875aa. After: the scan reports 0 `test-clock-import` and 0 tool-state (87 `test-clock-fake` unchanged); the unit suite's after count waits on the boundary run.
- 03 (review): the changelog check is a third tag reader the guard now computes (`check_changelog.version_tags`, root-taking), and its real-CHANGELOG test joins the release suite; the suite also declares the check's git read and `scan_cache.tree_id` (a tag's tree) uncacheable, the tests' subject as for the other two sites.
- 03 (review): the bundle key-order shuffle is keyed on each object's own keys, not on a count of earlier calls, so a test's order no longer depends on which tests ran before it in the process.
- 03 (second review): test.sh's exit is defined once, in `docs/testing.md` ("test.sh's verdict over the suites it ran"), and computed by one function from each suite's status and what the run sent it. Two fix rounds on the same three fold sites each traded one masking case for another (a no-verdict read as 5, a judged failure turned green), so the missing definition was the defect.
- 03 (second review): a run that collected nothing in every suite stays 5 even when each suite's own expectation would forgive it (a `-k` matching nothing over marked files); node ids are judged at test granularity by the shared mark reader, so a node naming an unmarked test in a marked file asks nothing of the release suite. An `--area` run sends the release suite the marked files in the areas it names. With no writable user cache directory, hypothesis keeps its default (the checkout, git-ignored) rather than erroring at import or warning on every property test.
- 03 (final review): test.sh's verdict is pytest's own rule over the run's suites, taken as one session: a failure wins, then no verdict (2), then 5 only when every suite collected nothing, else 0. It replaces the per-suite "expected to collect" inference of the two lines above (and the mark reader's test-level `--release-tag-paths`), deleted: after one round that inference was wrong in four new ways, and the union rule is the one pytest already applies to a session.
- 03 (final review): Hypothesis keeps no example database (`database=None` in the profile the root conftest loads), replacing the move of its storage directory to the user's cache (deleted): no saved examples means no run replays what an earlier one found (P6), in the checkout, in HOME or across worktrees. A failing example worth keeping is pinned with `@example`. The 14 `@given` tests stay declared uncacheable, for Hypothesis's own clock read. Hypothesis still writes its constants cache and Unicode table under the git-ignored `.hypothesis/` in the checkout; both derive from the source, not from earlier runs' results, so neither can change an outcome.
- 03 (final review): the guard's relative-import resolution is deleted, since no walked module imports relatively and the branch had no test; a walked module that starts to fails the walk by name.
- Boundary measurement (main session 2026-12-03): the full unit run at tree 80dbc6784 (recorded as evidence: 64,469
  passed, 0 failed) gives, by `testament cacheability --offline`, 11,151 of 64,517 cacheable and 19 declared. The
  baseline at b29d875aa was 6,715 of 64,446. The largest remaining cause is the loop-stall guard's thread CPU clock
  (process scope, frees 10,822 alone), a testament recorder fix that ships after testament v0.88.0. The rest is evals
  (out of scope: the evals line's follow-up, #1408) and phase 2's long tail.

**Level:** High. Each cause is named with its site, and testament's guide gives the tags syntax.

## Build Chunks

### Chunk 01: Release tags ship only to the tests that read them

- **Description:** find the tests that read THIS checkout's release tags. Candidates:
  - `tests/enforcement/test_api_growth_requires_a_minor_bump.py`, `test_public_api_has_a_caller.py` and
    `test_web_packages_follow_the_family_version.py`;
  - `packages/evals/tests/test_api_tiers.py` and `test_api_surface.py`, through `public_surface.py`;
  - `packages/enforcement/tests/release/*` only where they read the real repo, not a scratch one.

  Then:
  - mark them (a `release_tags` marker registered in the root conftest);
  - add a `release` suite with `[suites.release.git] tags = ["v[0-9]*"]`;
  - drop the project-level `[git]`;
  - deselect the marker from every other suite's command.
- **Depends on:** none
- **Deliverables:**
  - the marker and the suite;
  - `scripts/test.sh` and `scripts/ci-unit-pool.sh` run the release suite where they run the default suite;
  - CI runs it;
  - `docs/testing.md` names it;
  - a guard test (the shape of `test_integration_suite_selection.py`) fails when a test that reads a tag lacks the
    marker.
- **Tests:** the guard test; it must trip on a test reading a tag without the marker (a scratch case confirmed once)
- **Acceptance criteria:** the default suite's run ships no tags; the release suite passes on the pool; every tag
  reader carries the marker
- **Done when:**
  1. Acceptance criteria met; the chunk's inner-loop run passes
  2. Committed as `chore(test-cacheability): … (Chunk 01)`

### Chunk 02: Nothing reads the clock or randomness at import or in a hook

- **Description:** move to the test or fixture that needs it each of:
  - every `determinism-scan` `test-clock-import` site;
  - the process-scope causes the report names: OpenTelemetry's `ServiceInstanceIdResourceDetector` reached from a
    hook (find which plugin or conftest builds a Resource at configure); argon2's hash at import of
    `threetears.iam.passwords`; `test_bundle_key_order._shuffled` at import; `test_epoch_scopes` and
    `test_caller_on_the_context` at import.

  A src-side site becomes lazy, computed on first use.
- **Depends on:** none
- **Deliverables:** those sites moved
- **Tests:** none new. Each moved site's own tests still pass, and lazy src initialisation keeps its existing tests.
- **Acceptance criteria:** `determinism-scan` reports zero `test-clock-import`; the touched tests pass on the pool
- **Done when:**
  1. Acceptance criteria met; the chunk's inner-loop run passes
  2. Committed as `chore(test-cacheability): … (Chunk 02)`

### Chunk 03: Hypothesis replays no earlier run's examples, and its cacheability is known

- **Description:**
  - point hypothesis' example database outside the checkout (a settings profile loaded in the root conftest, or
    `HYPOTHESIS_STORAGE_DIRECTORY` in the testament env and test.sh);
  - run one `@given` test on the pool and read its cache note;
  - if entropy shows, record it in Decisions, then either convert the property tests to splitmix64 draws over fixed
    cases (testament's `tests/draws.py` pattern, every seed a literal) or declare them `uncacheable` with a why.
- **Depends on:** none
- **Type:** cumulative-final
- **Deliverables:** the database moved; the measured result and its disposition
- **Acceptance criteria:**
  - `determinism-scan` reports no tool-state finding;
  - every `@given` test is cacheable or declared;
  - a full unit run on the pool, read with `testament cacheability --offline`, shows none of the causes named in 02
    and no tags in the default suite's key;
  - the before and after counts are recorded in Decisions.
- **Done when:**
  1. Acceptance criteria met; the declared suite runs once and is recorded (the boundary run)
  2. Committed as `chore(test-cacheability): … (Chunk 03)`, then `/prawduct:critic cumulative` run and blocking
     findings resolved

## Governance Checkpoints

A short plan: chunk 03's cumulative review is every chunk's review. The PR follows when the owner asks.
