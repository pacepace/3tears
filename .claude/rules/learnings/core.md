# Learnings — core

**Apply a rule below where it bears on the decision in front of you, and cite it where it changed what you did.**

Each rule is one line of at most 250 characters. This file is capped, so a new rule is paid for by merging or retiring one.
- Delegate briefs: worktrees are cut from `develop`, so name the tip to reset to; add the enforcement tests a change can trip to the light run (build_once, import-randomness, and `test_public_api_has_a_caller` when a public name loses a caller).
- After merging develop into a stale branch, run `./scripts/typecheck.sh` (sources and tests) on the merged tree before pushing: a green CI from the old base never saw develop's newer gates.
- A schema minor is shipped once any consumer pins a commit that writes it (Discodon pins evals-line SHAs, not releases): never reshape it, add the next minor. "No release shipped it" is the wrong test.
- Before re-certifying statistics (~25 min), run `test_stats_certificate.py` (30 s): only a changed file its claims are counted over makes the certificate stale, for a build, a tag and a consumer pin alike (`check-stats-certificate.py`).
- Before a paid writer run, size `--budget-usd` from the writer model's per-turn ceiling (Opus: ~$1.5-1.8/turn on host campaigns, so >= $4; prod runs $10), never the harness's Sonnet default; the cap must be >= 15x budget for 6 cases.
- An evals-only branch into `evals/main` runs `packages/evals` tests plus `tests/enforcement/` (nothing imports evals); develop/main merges, Discodon tags/pins and any change outside evals run the whole suite (ruling 2026-12-15).
