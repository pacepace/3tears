---
schema: 1
type: change
scope: no-legacy-whole-record
date: 2026-12-17
title: 0.98.0 contract step - the older writers' whole-table record is refused and its rolling_upgrade reads are deleted
---

The five `rolling_upgrade` whole reads marked `until="0.98.0"` are deleted (duckdb `apply_staged`, copy_checkpoint
`_batches_rolling_upgrade`, copy_follower `_stage` and `_stage_legacy_whole_record`, copy_stages `apply_staged`). The
registry refuses a whole-table record naming no reach and the copy refuses a partition no key leads, each counted and
logged at ERROR. The checkpoint's reshape to a part per scope reads under `schema_change`.

## Consumer note

No 0.97.x writer records either refused shape. Replays reading `whole_record` or `legacy_whole_record` read
`collection_epoch_whole_records_refused_total` and `copy_follower_unkeyed_partition_refused_total` instead.
