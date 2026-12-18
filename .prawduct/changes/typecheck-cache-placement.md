---
schema: 1
type: fix
scope: typecheck-cache-placement
date: 2026-12-12
title: typecheck.sh keeps mypy's cache on container disk, one per checkout, seeded from the main checkout
closes:
  - "pacepace/3tears#1472"
---

`scripts/typecheck.sh` keeps mypy's cache outside the checkout, in `${XDG_CACHE_HOME:-$HOME/.cache}/3tears/mypy/<checkout name>-<hash of its resolved path>`, so it no longer sits on a host bind mount.

- **Seeding:** a new checkout's cache is seeded once, by copy. A linked worktree copies the main worktree's cache; any other checkout copies its own legacy `.mypy_cache`. The copy uses sqlite's backup API, skips WAL files and is renamed into place whole.
- **Pruning:** when a new checkout is seeded, caches whose checkout is gone are deleted.
- **Fallback:** when the base cannot be created or written, mypy's own default is used, with a warning.

## Consumer note

Nothing changes for CI, or for anyone who passes `--cache-dir` or sets `MYPY_CACHE_DIR`. Old in-checkout `.mypy_cache` directories are left in place; `docs/dev-workflow.md` gives a command to delete them.
