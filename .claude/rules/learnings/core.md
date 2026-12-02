# Learnings — core

**Apply a rule below where it bears on the decision in front of you, and cite it where it changed what you did.**

Each rule is one line of at most 250 characters. This file is capped, so a new rule is paid for by merging or retiring one.
- After merging develop into a stale branch, run `./scripts/typecheck.sh` (sources and tests) on the merged tree before pushing: a green CI from the old base never saw develop's newer gates.
