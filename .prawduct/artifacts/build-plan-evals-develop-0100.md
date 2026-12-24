---
artifact: build-plan
version: 1
scope: evals-develop-0100
branch: evals/take-core-fixes
base: evals/main
partition: "serial, because it is one merge and four cherry-picks on one branch"
last_validated: 2026-12-21
---

# Build plan: evals/main takes develop v0.100.1, the unit suite's retry removal and #1618

## Goals

**Response taken:** Proceed, citing the owner's ruling of 2026-12-21 (no retry of failed tests) in
`.prawduct/owner-rulings.md`, which also grants this merge and #1618.

**Success:** evals/main holds everything develop released up to v0.100.1, so #1447 merges into develop without a
conflict; the suites that passed on both sides pass on the merged tree.

**Out of scope:** a merge into develop or main, the family version, #1597's work, and the certification script's own
retry (#1576: fixed with that issue's second fix, so the certificate is made once).

**Decisions:**
- develop's row-sized rebuild (v0.100.0) replaces the evals line's fix for #1555, with its tests.
- The held-cap tests take the form #1601 brings to develop, so both lines hold one version.
- The evals ledger's unreleased section and the judge pins are measured from v0.100.1, the last release.

## Chunks

### Chunk 01: the merge, and #1618

- Merge `chore/test-speed-develop` (which holds develop v0.100.1), resolving to the decisions above.
- Cherry-pick #1618's four commits; the evals tool's served-bytes digest is taken over the merged text, and moves for
  #1618 alone.

**Done when:** the unit, release and integration suites pass on the merged tree, lint and typecheck are clean, and the
Critic's review has no blocking finding open.

### Chunk 02: #1601's branch, and the ledger's note for #1618

- Merge `fix/evals-line-core-fixes` (built on evals/main first, corrected for develop in #1601). Its test files stand: a
  reused constant no longer halves the hold-cost test's 100,000 keys, and two helpers wait with `poll`.
- `packages/evals/MIGRATIONS.toml`'s unreleased section says what #1618 changes for a host.

**Done when:** the unit and release suites pass on the merged tree but for the version check, which waits on the
maintainer's bump, and the Critic's review has no blocking finding open.
