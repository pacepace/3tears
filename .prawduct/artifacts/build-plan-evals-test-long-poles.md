---
artifact: build-plan
version: 1
scope: evals-test-long-poles
branch: perf/evals-test-long-poles
base: evals/main
working-branches: []
last_validated: 2026-12-09
depends_on:
  - artifact: project-preferences
governed_by:
  - artifact: project-preferences
    dispositions:
      - "tests are contracts (AGENTS.md) → conforms: no assertion, input, case, replicate or tolerance is dropped; a test is made cheaper or cut into pieces the pool can spread, never made to prove less"
      - "leading underscores are a stability contract → conforms: no public API for a test's sake"
      - "delegation and delegate verification (owner 2026-11-22) → conforms: see partition"
      - "inner-loop verification on testament (owner 2026-11-22) → conforms"
      - "no agent attribution (CLAUDE.md) → conforms"
partition: "delegated, 3 delegates in isolated worktrees on Opus (03 render checks, 04 reading and aggregate families, 05 statistical simulations), main session integrates on perf/evals-test-long-poles and runs the heavy run on the pool; the core and enforcement long poles are build-plan-test-long-poles.md on perf/test-long-poles off develop"
---

# Build plan: evals test long poles

## Goals

**Response taken:** Proceed. The owner, 2026-12-09: "Please knock down as many long poles as you can so we get the
total test duration much shorter when distributed to 50+ runners".

**Why it matters:** the testament pool splits the `default` suite by file into hundreds of batches; with 50+ runners
a run ends when its slowest single test ends. Evals holds most of the suite's slowest tests (testament `tests slowest`,
project 3tears, suite default, 2026-12-07..09; medians on loaded runners).

**Product:** every test named below runs in well under a minute on the pool, ideally under 20 s, and proves exactly
what it proves today.

**Levers, in order of preference:** make the engine code cheaper where it is slow for everyone; stop recomputing the
same expensive value across a file's tests; cut a monolithic test into independent pieces the pool can spread (when
each piece does not repeat the same expensive setup); make a fixture cheaper while it still reaches every branch the
assertion needs.

**Never:** fewer cases, replicates, families or looks; looser tolerances or pins; a skip; a new marker that moves a test
out of the `default` suite (`long_simulation` included); a raised timeout; an assertion removed. A seeded simulation's
measured rates stay exactly what they are (same seeds, same draws): a change that moves any pinned rate is stopped and
reported, not re-pinned.

**The statistics certificate:** a change to a file in `stats_certificate.DECIDES` stales the certificate
(`packages/evals/tests/test_stats_certificate.py`); the main session re-certifies once on the integrated head
(`uv run python packages/evals/scripts/certify_stats.py`, on the pool), never a delegate.

**Out of scope:** the core and enforcement long poles (their own plan on develop).

**Decisions made mid-build:** (none yet)

**Level:** Medium.

## Build Chunks

### Chunk 03: render checks (headless Chromium)

`test_presentation_quiet_look.py::test_the_render_check_holds_contrast_type_and_tables_in_both_themes` 150 s;
`test_presentation_host_fit.py::test_the_render_check_fails_a_table_that_fits_by_crushing_its_key_column` 77 s and
`…::test_the_render_check_fails_a_frame_with_no_cue_and_a_first_screen_at_two_measures` 63 s.

### Chunk 04: reading and aggregate family tests

`test_reads_past_fifty_thousand.py::TestTheReadingsReadersAndTheSpendLensesAnswerIt::test_alike_on_both_paths_under_the_allowance[*]`
70-102 s each (regression_watch, frontier, history, comparison_sets); `test_result_reading_fields.py::test_each_family_reads_exactly_its_pinned_attributes[*]`
36-84 s each (aggregates-scaled*, bundle-scaled*); `test_readings_match_results.py` (`test_the_aggregates[*]`, `test_the_bundle[*]`) 40-70 s;
`test_aggregates_both_paths.py::…::test_the_aggregates[scaled]` 70 s; `test_report_forms.py` (`test_the_key_walk_reaches_every_family`
70 s, `test_the_control_cell_issues_only_the_level_it_prints[*]`, `test_a_key_records_a_figure…[r2]`) 36-70 s;
`test_measure_walk_memory.py` (two tests) 40-48 s; `test_writer_calibration_dry.py::test_every_page_is_a_replay…` 70 s.

### Chunk 05: statistical simulations

`test_simulated_looks.py` (about twenty rows at 40-150 s each, the slowest `test_looks_run_past_the_plan_lose_its_guarantee[2]`
150 s); `test_rereadable_bet.py::test_re_reading_as_cases_are_added_separates_under_the_null_at_most_alpha[*]` 50-63 s;
`test_caveat_list.py::test_a_borderline_gate_s_planned_cases_lift_it_four_times_in_five_at_today_s_estimate` 27 s.

**Acceptance (every chunk):** each named test's time on the pool falls by at least half, measured on the pool before
and after; every assertion, case and pinned value unchanged.

## Review

Critic mode: cumulative-final (one review over the three chunks at the boundary).
