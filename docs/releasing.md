# Releasing 3tears

How the family is versioned, how a release is cut, and how an already-tagged version is
republished. The hard rules are in `CLAUDE.md`; this is the reasoning and the procedure behind
them.

## Why the family versions in lockstep

Every `3tears*` package releases at the same version, and every intra-family dependency carries
the bound `>=<major>.<minor>.0,<major>.<minor+1>.0`. Unbounded siblings let pip resolve a mixed
family, and that produces two failure modes, both brutal to diagnose.

**A mixed install that builds clean and breaks at runtime.** pip paired `3tears-object-store`
0.18.0 with an otherwise-0.19.0 family in the hub image. 0.18.0 predates `build_object_key`'s
`path=` parameter. Nothing failed at build time.

**A resolution failure that names the wrong package.** With about 17 published versions across
about 25 mutually-unbounded packages, pip backtracks the cross-product and dies with
`ResolutionImpossible` or `resolution-too-deep` against whatever node it was holding. One real
failure reported `no matching distributions available for your environment: 3tears-agent-tools`.
The actual cause was a stale `protobuf` pin in a consumer's constraints file, three levels away.
That message cost most of a day. It sends you hunting registry access, private indexes, and
extras, none of which were the problem.

Bounding makes a mixed family unresolvable rather than merely unlikely. It also collapses the
search space, so pip blames the package that actually conflicts.

`tests/enforcement/test_intra_family_version_bounds.py` enforces the bounds; when the family
version is bumped, that test names every bound to move. Consumers pin the whole family to one
exact version too -- see the matching warning in `14-eng-ai-bot/CLAUDE.md`.

An intra-family API addition ships in a MINOR bump
(`tests/enforcement/test_api_growth_requires_a_minor_bump.py`).

## Cutting a release

1. Bump the version: `./scripts/bump-version.sh minor` for any new public API, `patch` for
   everything else. It moves every lockstep location listed in the root pyproject's
   `[tool.threetears-release]`, moves `## Unreleased` in `CHANGELOG.md` under
   `## vX.Y.Z -- <today>`, and relocks. It refuses a bump from an untagged version, a version
   whose tag exists, and a release with no notes. The logic is `threetears-release`, in
   `threetears.enforcement.release`, the one copy every aibots repo runs too.
   - **The CHANGELOG check on the release PRs:** `scripts/check_changelog.py` (CI, every pull
     request) reads the notes not yet released: `## Unreleased` plus every `## vX.Y.Z -- <date>`
     section whose `vX.Y.Z` tag does not exist yet, so the folded notes still count on the PRs
     into develop and main. Once the tag is pushed that section is released and counts no more.
     A clone with no tags reads `## Unreleased` alone and says so in its refusal.
   - **A release that adds a package:** register that package's pending trusted publisher on
     PyPI first. Nothing checks for it -- `verify-dist-complete.sh` only confirms every member
     built -- and a tag pushed without it publishes the members ahead of the new one, then
     fails, leaving a family that cannot install until the version is republished.
   - **The browser packages (`web/`, `@3tears/web-*`)** move with the bump (`npm-lockstep-files`)
     and publish to npmjs.com from `release.yml`'s `npm-publish`, after PyPI, by npm trusted
     publishing (OIDC, provenance, no secret). The job runs only when the repository variable
     `NPM_PUBLISH` is `true`. A version already published is skipped, so a republish dispatch is
     safe. Each package's `repository.url` must be exactly `https://github.com/pacepace/3tears`,
     or provenance is refused.
   - **A release that adds a web package** (0.95.0 adds `@3tears/web-pwa`): a package's trusted
     publisher is set in its own settings on npmjs.com, so it cannot exist before the package does.
     The first version publishes with a token, once:
     1. On npmjs.com, as a member of the `3tears` organisation, create a granular access token:
        read and write to the `@3tears` scope's packages, a short expiry (a day is enough).
     2. Add it as the repository secret `NPM_TOKEN` (`gh secret set NPM_TOKEN`), and set the
        repository variable `NPM_PUBLISH` to `true` if it is not.
     3. Cut the release as usual; `npm-publish` uses the token while the secret is set.
     4. On npmjs.com, in each new package's settings, add a trusted publisher: GitHub Actions,
        organisation `pacepace`, repository `3tears`, workflow `release.yml`.
     5. Delete the secret (`gh secret delete NPM_TOKEN`) and revoke the token. Later releases
        publish by OIDC with no secret.
   - **The hosts' recorded evals imports** (`packages/evals/tests/fixtures/host_imports/` and `host_test_imports/`):
     any removal of a public `3tears-evals` name re-records each host's lists first, from the host's newest develop, in
     the same change. A list says what its host used when it was recorded, so before the release PR check that each
     still holds, with a checkout of the host:
     ```
     git -C <checkout> fetch origin
     DISCODON_CHECKOUT=<checkout> TESTAMENT=off TESTAMENT_OFF_REASON="host checkout is local" \
       ./scripts/test.sh evals packages/evals/tests/test_host_imports_are_declared.py
     ```
     It fails naming each name a list would gain or lose. Record again with
     `uv run python packages/evals/scripts/record_host_imports.py discodon <checkout> --ref origin/develop`. With no
     `DISCODON_CHECKOUT` the comparison skips, as it does in CI.
   - **`packages/evals/MIGRATIONS.toml`:** in the same PR, rename its `version = "unreleased"`
     section to the version being tagged (keep its `since`). The tag must ship with its section named
     for it: `release_notes.py v<version>` reads it by that name, and the next release starts a new
     `unreleased` section `since` this tag. `packages/evals/tests/test_api_surface.py` fails once the tree
     follows a tag with no section of its own (the next release's records would pile into the last
     one's section), or while the `unreleased` section starts at an older tag. The tree follows the
     newest final release tag (`v<x>.<y>.<z>`) at or below its `pyproject.toml` version wherever that tag
     is, so a branch that cannot reach a release tagged on `main` follows it all the same (step 6). A pre-release
     tag (any suffix) is never followed and gets no section. Only names that a final release shipped are
     recorded: a name added and dropped between two releases needs no entry. 0.70.0 is the package's
     first release, so its section is `since = "v0.69.0"` (a release with no `packages/evals`, which needs
     no section of its own) and records no names.
   - **`packages/evals/tests/test_judge_identity_pins.py`:** in the same PR, roll the released judge
     table forward to the section's `since`: set `RELEASED_AT` to that tag (the previous release) and
     copy `JUDGE_IDENTITIES` as that tag shipped them (`git show <tag>:packages/evals/tests/test_judge_identity_pins.py`)
     into `RELEASED_JUDGE_IDENTITIES`. `test_the_released_pins_are_the_unreleased_sections_baseline`
     fails while `RELEASED_AT` lags the section's `since`, and
     `test_the_released_table_is_the_one_the_release_shipped` fails while the table differs from the
     tag's.
   - **The evals statistics are certified on the files that decide them.** `release.yml` refuses a commit where one of
     those files (`stats_certificate.COUNTED`: the files that decide the numbers, and the luck figure's) is not the one certified, and the pre-push hook refuses the tag. Run
     `uv run python packages/evals/scripts/certify_stats.py` and commit the certificate when one has changed, not before
     every tag (`docs/testing.md`, "Statistical simulations").
2. PR into `develop`.
3. PR `develop` into `main`, with no version bump on that second PR.
4. **The live Claude CLI batch runs in the release workflow.** `release.yml`'s `live-claude-cli` job
   runs `./scripts/test-live-claude-cli.sh` on the tagged commit, and `build` waits for it, so a
   failing batch publishes nothing. Nothing is run by hand. It makes a batch of real structured calls
   through the real CLI, six at a time, that passes only if every one answers in its schema, the same
   shapes on the pool with thinking off on a model that refuses a disabled thinking parameter
   (`claude-sonnet-5-6`), which must answer in their schemas too, and runs
   the session pool's live proofs: a reused pooled CLI shows the next call nothing of the last, and
   one pooled CLI switches between system prompts. Every other test of the subscription route fakes
   the CLI's messages, which is how 0.55.0 shipped with a third of one consumer's structured calls
   failing: no faked sequence contained the real model's first, rejected attempt.

   It needs the repository secret `CLAUDE_CODE_OAUTH_TOKEN`, a subscription token from
   `claude setup-token` (a logged-in `claude` does not stand in for it: 3tears runs the CLI in an
   isolated configuration directory). The Agent SDK bundles its own CLI, so the runner needs only the
   dev install. A missing or expired token fails the job, not skips it; renew the secret with
   `gh secret set CLAUDE_CODE_OAUTH_TOKEN`. The evidence line (commit, clean tree, version, exit,
   pytest's summary) is on the run's summary page.

   To run it before tagging, for instance to check a fix: `CLAUDE_CODE_OAUTH_TOKEN=<token>
   ./scripts/test-live-claude-cli.sh` on a clean checkout of the commit.
5. Tag from `main`.
6. **Merge `main` back into `develop` at once**, right after the tag push: a PR from `main` into
   `develop`, merged with a merge commit like any other. Do not wait for the next release to carry
   it. A release that reached `main` by a hotfix or records PR leaves its records on `main` alone:
   `MIGRATIONS.toml`'s section renamed for the release and the `CHANGELOG.md` section folded for it.
   The checks that read those records follow the newest final release tag wherever it is, not the
   newest one a branch can reach: `packages/evals/tests/test_api_surface.py`'s labelling checks
   (`test_the_main_tag_flow_follows_a_release_tagged_where_develop_cannot_reach_it` says why that is
   deliberate: read by reachability, `develop` would hold its records against the release before
   and fail the moment a release is cut), and
   `tests/enforcement/test_changelog_names_consumer_changes.py`, which refuses a newest tag with no
   `CHANGELOG.md` section. So the moment the tag exists, `develop` and every branch cut from it
   that lacks the release's records goes red, on changes that have nothing to do with it, until
   those records reach `develop` and the branch takes them. The same merge carries anything else
   that landed on `main` alone, such as a hotfix's test fixes, which a branch cut from `develop`
   otherwise fails on in CI.

**The release's unit gate runs on the testament pool.** `release.yml`'s `unit (testament pool)` job
runs `./scripts/ci-unit-pool.sh run` and then `./scripts/ci-unit-pool.sh run loop_timing` on the
tagged commit, as CI does, and `check`, and through it `build`, waits for it. Unlike CI it never
falls back: a failed suite, or one the pool gave no verdict on, fails the job and publishes nothing.
When the pool gave no verdict, re-run the job once the pool answers (`testament status`). The GitHub
shards left the release on 2026-11-30: they had not run green on a GitHub runner since the 0.95 line
began, and v0.95.0's run failed there on loop_timing bounds and a long serial session's stale
transaction, tests that pass on the pool.

Do not cut a release tag on a plain develop-to-main sync that is not meant to ship.

**"Tag from main" means push a tag.** Run `git tag -a vX.Y.Z <commit on main>` then
`git push origin vX.Y.Z`. The tag push is the trigger. It is the only path that creates the
GitHub Release.

**Do not run `gh workflow run release.yml` to cut a release.** That is the republish command
below. It deliberately creates no release. Using it to cut a new one publishes to PyPI while
leaving no tag and no release behind, with every job green. That happened on 2026-08-01 with
0.22.5.

**A green release run does not mean a release exists.** Confirm with
`git ls-remote --tags origin`, and check that `github-release` did not report `skipped`.
`tag-on-main` verifies the ref is on main and creates nothing, whatever its name suggests.

## Republishing an already-tagged version

Use this when a package missed the upload, or a partial publish needs completing. Do not move
the tag. Do not bump the version to carry one artifact.

1. **Land the fix on `main` via a hotfix branch.** A release is cut from `main`, and `develop`
   usually holds unreleased work that must not ship.
2. **Merge it to `develop` before dispatching.** GitHub only offers `workflow_dispatch` for a
   workflow whose file is on the repo's default branch, which here is `develop`. Land it on
   `main` alone and `gh workflow run` returns 422 with the trigger apparently missing. This is a
   hotfix, so it goes to both branches anyway. The ordering is what matters.
   Where both pull requests have the same head commit, let the first one's CI finish before you
   merge it. Closing a pull request cancels its CI, its `check` then fails on that commit, and
   `main` requires `check`. If that has already happened, re-run the CI of the pull request into `main`.
3. Run `gh workflow run release.yml --ref main -f version=X.Y.Z`. The `--ref` decides which
   version of the workflow file runs and which tree is built, so it must carry both the fix and
   the version being published. Do not dispatch against the old tag: that tree predates the fix.
4. Approve the `pypi` environment gate.

`skip-existing` means everything already on PyPI is skipped. The only possible effect is that a
genuinely absent artifact uploads.

This procedure lives in a document rather than only in `release.yml` because v0.18.0 shipped 26
of 27 packages while the instruction that would have prevented it sat in a comment inside the
step it was telling you to delete.
