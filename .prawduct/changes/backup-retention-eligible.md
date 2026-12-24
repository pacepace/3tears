---
schema: 1
type: fix
scope: backup-retention-eligible
date: 2026-12-23
title: Retention judges only the backups the caller names as verified
---
`BackupEngine` and `ClusterBackup` ran GFS retention over every backup listed under the prefix, and a listing cannot
tell a backup that restores from one that does not. After nights whose backups failed restore verification, the next
prune kept the newest backup of each slot, the unverified ones included, and deleted older backups that restore.

- `threetears.backup`: `plan_retention` / `apply_retention` on both engines, and `GfsRetention.select`, take
  `eligible: Collection[str] | None = None` (keyword-only). `None` judges every listed backup, as before. Given, only
  the listed backups whose key is in it are judged; any other holds no slot, pushes no judged backup out, and lands in
  `RetentionDecision.not_judged` (default empty), never in `delete`. A key naming no listed backup is ignored, and an
  empty `eligible` deletes nothing. A `str` or `bytes` `eligible`, or a key that is not a `str`, raises `TypeError`
  before anything is deleted (commit `4fcda998c`).
- `threetears.backup.retention._split_eligible`: a non-empty `eligible` that matches none of the listed backups logs
  `retention eligible matched no listed backup` at WARNING, with the listed and eligible counts and one sample key of
  each. Keys in the wrong form (run ids for object keys, object keys for `str(backup_id)`) otherwise judge nothing on
  every night and the bucket grows without bound, with only INFO lines saying `keep=0 delete=0`.
- Tests: `packages/backup/tests/unit/test_retention.py`, `test_cluster_retention.py`, `test_engine.py`.

## Consumer note
scriob changes at its 0.101.0 relock. In its pushed code (develop `f992ef2`, chore/3tears-0.101 `d88e511`),
`BackupRunner._prune_best_effort` (`server/src/scriob_server/backup/runner.py:120`) calls
`self._engine.apply_retention()` with no argument, and its engine Protocol `BackupCapable` declares
`apply_retention(self)` (line 41). At the relock: widen `BackupCapable` to take `eligible`, pass `eligible=` the object
keys of its `backup_runs` rows whose verification passed, and delete the runs whose verification failed itself with
`BackupEngine.delete_backup(key)`. Its runner prunes before it verifies the new backup (`_prune_best_effort` runs
before `_verify_best_effort`), so the newest backup is always `not_judged` when that prune runs.

14-eng-ai-bot: nothing to change. Nothing on its develop builds `BackupEngine` or `ClusterBackup`.
