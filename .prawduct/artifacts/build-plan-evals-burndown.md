---
artifact: build-plan
version: 1
scope: evals-burndown
branch: evals/burndown
base: evals/main
working-branches: []
partition: parallel, six delegates on disjoint files (chunks 01-06); the main session integrates on evals/burndown and runs the heavy gates on the pool
last_validated: 2026-12-21
---

# Build plan: the eval backlog burn-down, Waves 1 and 2

## Goals

Fix what hurts Discodon in production (Wave 1) and every place the quick path prints a wrong number or a false exit code
(Wave 2), as offered to and approved by the owner on 2026-12-21 (`owner-rulings.md`, "eval backlog burn-down"). Each
issue's own "Done when" is the acceptance; this plan adds only the partition and the seams. All issues were verified still
open at evals/main a70ca5345 on 2026-12-21.

Out of scope: #1604 (builds on #1587's code, not yet on evals/main), Wave 3 (flakes), Wave 4 (medium truth fixes),
#1485 part 2 (conditional writes across processes), #1223.

Inferred, for the boundary review to show the owner:
- #1446's promotion moves `ClaimRecutRequest` and `ClaimRecutter` to the host-contract tier with no shape change.
  CONFIRMED: the owner's "Yes to all" (2026-12-21) answered the promotion; api/surface.json gains their signatures
  only, as provisional names record none.
- #1485 part 1 rides chunk 04 because it is the same function as #1501 (the disposition returned and matched by arm).
  CONFIRMED by the owner 2026-12-21 ("Yep keep", owner-rulings.md); after review it is `record_arm_disposition` returning
  the disposition it recorded, which `campaign_disposition` replies with.

Decided mid-build (each recorded where it landed):
- `EvalStorage.save_report_sessions` and `ReportWritten.sessions_attempt_id` / `sessions_not_stored` (#1257): the store
  already owns session writes; surface.json lists classes, not methods.
- An arm that had no answer graded exits 1 (owner ruling 2026-12-21, "Yes 1").
- #1499's set-aside wording names no cause; the stop line gives it, and the report page's cost-cap words follow.
- An arm that answered nothing is decided once, in the bundle's comparisons, not per page site (review R-6).

## Seams (one owner each)

- Root `CHANGELOG.md`, `MIGRATIONS.toml`: the integrator only. Delegates return their entry text in the report.
- The durable schema version and any stored-shape change: chunk 03 only, and only if #1257 needs one; any other chunk
  that finds it needs one stops and reports.
- `surface_tiers.json` and `packages/evals/api/surface.json`: chunk 04 only. No other chunk adds or removes a public name;
  one that needs to stops and reports.
- The statistics certificate: recertified once by the integrator if any chunk touched a file it covers.

## Chunks

### Chunk 01: four small Discodon and adopter fixes
#1343 (`providers/model.py` `_post_on`: resend after a TLS read error, and do not record it as provider_refused 502),
#1253 (`providers/pricing.py`: `claude-fable-5-2` at Anthropic's published rates, read from the pricing page),
#1608 (`storage/memory.py` `InMemoryDocumentStore`: by_doc_type without a scan of every document),
#1221 (`run/authoring.py` `update_template`: archiving is not a content edit). Delegate: Sonnet.

### Chunk 02: campaign_export bounds memory by one page (#1328)
`actions/engine.py` campaign_export detail and `ops/campaign_closure.py`: walk the closure's keys, fetch and size one page
at a time under the page ceiling; the manifest's counts stay whole. Delegate: Opus.

### Chunk 03: the report writer keeps a failed write's sessions, and the doc check runs before the build (#1257, #1258)
`ops/report_writer/write.py`; `analysis/report/doc_page/store.py`. Delegate: Sonnet.

### Chunk 04: a campaign arm named from the page; the recorded disposition returned by arm; #1446's promotion
#1501, #1485 part 1 (`analysis/service.py` `record_arm_disposition`, `ops/analysis.py`), #1446 (`surface_tiers.json`).
Delegate: Sonnet.

### Chunk 05: an arm that answered nothing (#1214, #1239, #1240)
`quick/result.py` `exit_code`, `analysis/report/aspect/contrasts.py` `contrast_verdicts`, the page's readings tables.
Delegate: Opus.

### Chunk 06: counts and wording that mislead (#1210, #1213, #1499)
`analysis/report/campaign/scorecard.py` `_rate_count`; `analysis/summary.py` (`EvalSummary.render` for a run that did
not complete, and the cost-cap set-aside's cause). Delegate: Sonnet.

## Done when

Every chunk's issues meet their own "Done when"; on the merged evals/burndown the evals package suite and
`tests/enforcement/` pass on the pool (owner ruling 2026-12-15, evals-only scope), the statistics certificate is current,
and the cumulative Critic passes. Then evals/burndown merges into evals/main and each issue closes with its commit.
