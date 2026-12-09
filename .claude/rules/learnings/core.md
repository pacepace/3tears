# Learnings — core

**Apply a rule below where it bears on the decision in front of you, and cite it where it changed what you did.**

Each rule is one line of at most 250 characters. This file is capped, so a new rule is paid for by merging or retiring one.
- Delegate briefs: isolated worktrees here are cut from `develop`, so name the branch tip to reset to; and add the enforcement tests the change can trip (`test_build_once_is_the_only_lazy_fill`, import-randomness) to the light run.
- After merging develop into a stale branch, run `./scripts/typecheck.sh` (sources and tests) on the merged tree before pushing: a green CI from the old base never saw develop's newer gates.
- A schema minor is shipped once any consumer pins a commit that writes it (Discodon pins evals-line SHAs, not releases): never reshape it, add the next minor. "No release shipped it" is the wrong test.
