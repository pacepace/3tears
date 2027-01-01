---
schema: 1
type: chore
scope: nightly-skips-tested
date: 2026-12-31
title: The YugabyteDB nightly does not run a tested commit again
---

`yugabyte-nightly.yml` no longer runs the YugabyteDB suites over a commit both suites already gave a verdict, on an
earlier night or on its merge into `develop`. It reports that verdict instead, a red one as red, and names the run. A
merge run that was cancelled, or that the pool gave no verdict, does not count, so the nightly still covers its commit.
Re-running a night by hand always runs the suites. Before, a branch that had not moved was run whole again every night,
holding the pool's quiet runners for nothing new.

## Consumer note

none: only this repo's CI changes.
