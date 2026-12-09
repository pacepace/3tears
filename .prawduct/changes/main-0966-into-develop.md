---
schema: 1
type: chore
scope: main-0966-into-develop
date: 2026-12-09
title: develop takes main back after v0.96.6
---
Merges `main` into `develop`: the released v0.96.6 and what `main` took after it (the kept-rows
rebuild, the typed cleanup page place, the change-log restore, copy and epoch fixes), so they ship
in 0.97.0. `CHANGELOG.md` gains the v0.96.6 section and main's unreleased entries under
Unreleased; `packages/evals/MIGRATIONS.toml` gains the 0.96.6 section, and the 0.97.0 section,
with the judge pins' baseline, follows v0.96.6. Without it, a tree that follows v0.96.6 fails the
evals release-labelling tests and the changelog-ledger gate: v0.96.6 is tagged and has no section.

The CHANGELOG gate reads only Unreleased and untagged sections, so the public names v0.96.6
released (46 of them, on the consumer ledger) read as unnamed against develop; a commit's
`Changelog-None:` lines say why each asks nothing new of a consumer at 0.97.0.

## Consumer note
Nothing new for a consumer beyond what v0.96.6 and main's unreleased entries already say.
