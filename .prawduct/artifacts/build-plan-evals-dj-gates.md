---
artifact: build-plan
version: 1
scope: evals-dj-gates
branch: evals/dj-gates
depends_on: []
partition: "01 then 02 serial in this worktree (both edit ops/schedules.py, ops/regressions.py, analysis/lenses/history.py); 03 in parallel by one Opus builder in its own worktree off this branch (analysis/bar_proposals.py, kernel/host/bars.py only), merged here by the main session; 04 after the owner rules the window reading"
last_validated: 2026-12-02
---

## Goals

The owner's go (owner-rulings.md, 2026-12-02, relayed by the Discodon session): standing, gating evals for a host's
behaviours, where a bar on a judged dimension or a measure gates a scheduled run. Today a scheduled run never reads a
bar, the schedule watch cannot follow one rubric dimension, a composite judged alert is withheld while any one
dimension's judge is uncalibrated, `bars_propose` proposes nothing on a judged dimension, and four filed defects make
the watch unreliable.

Success: (01) the four defects are fixed with a test each; (02) a schedule can watch one rubric dimension, tiered by
that dimension's own judges only; (03) `bars_propose` proposes a bar on each judged dimension with an interval;
(04) a completed scheduled slot's bar verdicts reach the host's sink, the schedule declaring which outcomes fail it.

Out of scope: pairwise judging (#1295), the claim grader's live rungs (#1287 R), catalogue actions for schedules (an
open owner question), anything host-specific: Discodon is the first consumer, and nothing here names it.

Inferred (for the boundary review to show the owner): a per-dimension history measure is named by the dimension's own
name (the name a template declares and a judged `Bar.measure` already uses), not a new prefix.

## Requirements Confidence

**Level:** High for 01 to 03 (filed issues with repro and acceptance; owner go). High for 04 since the owner's window ruling (2026-12-02). Measured 2026-12-02 by simulating the engine's own `proportion_interval`, `bar_seed` and
`interval_clears`: under today's case-clustered interval no pooled window of the same 10 cases resolves +/-15 points
(half-width 0.16 to 0.23 at 1 to 20 runs; power to catch a 15-point drop at most 12%). Read conditional on the frozen
cases, 14 runs give about 80% power at a false-alarm rate under 5%. Put to the owner through Discodon: read on these
frozen cases (window 14, recommended) or grow the suite.

## Chunks

### Chunk 01: E4, the watch's four defects
Refs: #1362, #1366, #1356, #1363. Files: ops/schedules.py, ops/regressions.py, analysis/lenses/history.py,
analysis/stats.py (certified: recertify at the boundary, once).
Acceptance: each issue's own acceptance, each with a test that is red before the fix.
Critic mode: chunk

### Chunk 02: E2, a rubric dimension as a history measure and a watched measure
Files: analysis/lenses/history.py, ops/regressions.py, ops/lenses.py, schema/schedule.py (watch declaration checks),
docs.
Acceptance: `scope_history(metric=<a dimension the subject's results were scored on>)` returns its series;
a schedule watch may name it; the alert fires only when that dimension's judges are calibrated on both runs, never
gated on other dimensions; a name that is neither a history measure, a host measure nor a dimension scored in the
scope is refused with its remedy. The composite keeps its every-dimension rule.
Critic mode: chunk

### Chunk 03: E3, bars proposed on judged dimensions
Files: analysis/bar_proposals.py, kernel/host/bars.py, their tests, docs.
Acceptance: each judged dimension of the baseline cell with a mean and an interval gets a proposal (`Bar.judged`),
seeded by `bar_seed` on its interval, vacuity read against its scale (1-5, or pass/fail as 0-1); one with no
interval is in `not_proposed` with why; host measures unchanged.
Critic mode: chunk

### Chunk 04: E1, bar verdicts on scheduled runs
Owner ruling 2026-12-02 ("Yes to all recommendations"): a scheduled bar is read on the schedule's frozen cases,
pooled over its recent completed runs; 14 runs at k=1, per-deploy runs at k=3 (about 5 runs); suites stay at 10
cases; the per-dimension watch stays the fast per-deploy catch.
Files: schema/schedule.py (durable minor, as `thresholds` was: c0c087f3a), ops/schedules.py, a new ops module for the
window read if schedules.py would pass ~1,500 lines, analysis/bar_proposals.py (window seeding), the ops/MCP surface,
docs/adopting-a-host.md, CHANGELOG, api/surface.json, docs/reference.md.
Design:
- `ScheduleDeclaration.bars: ScheduleBars` with `fail_on` (`missed`, `undecided-bar`; empty reads no bar) and
  `window: int | None` (completed runs pooled, >= 2; None = ceil(14 / launch.k_runs)). Refused where written: an
  unknown token; fail_on naming no bar the template's behaviour is held to (registered for it).
- Read on every completed slot, after the boundary decision. The window: the schedule's own completed slots since its
  latest boundary (a boundary slot starts it), newest `window` of them, this one included; per arm (variant_key).
- The frozen-case reading: the window's results read as independent draws (each its own case), so the interval is
  the existing certified one with no case clustering: Wilson on a rate, the mean interval on a value. Faulted results,
  classifier failures as misses and contended latency are treated as the assembly treats them, and bars are resolved
  and adjudicated by the bundle's own `bar_adjudications` rules, so a schedule and a campaign read one bar alike.
- A window short of its size: every bar `undecided`, saying "n of W runs since <start>".
- A judged bar whose window's judges are not calibrated is not delivered as missed or undecided: it is reported
  `unchecked` with why, as the watch does.
- Delivery: one ScheduleOutcome `bars` per slot carrying each verdict named in fail_on: bar (behaviour, measure,
  threshold, direction, margin), arm, value, interval, n, outcome, reason, the window's run ids and size. Cleared
  verdicts are not delivered.
- Seeding: a bar meant to gate a schedule is proposed from the schedule's own window on the same frozen reading
  (`bar_seed` on its interval). A campaign-seeded bar (case-clustered interval, half-width 0.16 to 0.23 on 10 cases)
  sits so low that a 15-point drop is caught about a third of the time; window-seeded, about 80% at 14 runs.
Acceptance: each design line above has a test; a seeded simulation over the reading pins, at p0 = 0.8 on 10 frozen
cases with spread case rates, power >= 0.75 to catch a 15-point drop at the default window with a window-seeded bar,
and false alarms <= 5% on an unchanged behaviour, at k=1 (14 runs) and k=3 (5 runs).
Critic mode: cumulative
