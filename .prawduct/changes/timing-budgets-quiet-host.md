---
schema: 1
type: fix
scope: timing-budgets-quiet-host
date: 2026-12-13
title: Speed budgets and speed ratios run on a quiet host, and the timing guard holds them there
closes: [pacepace/3tears#1488]
---

A unit test that asserted a speed ratio on two sub-millisecond medians (#1488) failed on a loaded runner with no
defect, and a scan found a dozen such speed budgets and ratios outside the `loop_timing` suite, which runs them apart
on a quiet host. They are marked `loop_timing` now, with their assertions kept. Where an integration test also checked
correctness, it is split: the correctness assertions stay in the unmarked test, which GitHub CI runs, and only the
bound moves to a marked sibling. `tests/speed_budgets.py` reads each test's source, and the timing guard fails an
unmarked test that asserts a measured time under a multiple of another or under a sub-second budget; seconds-scale
hang caps, lower bounds and poll-loop deadlines stay allowed (owner ruling, 2026-12-13). Known limits are listed in
its docstring, and two more are filed.

## Consumer note

None: tests and test tooling only.
