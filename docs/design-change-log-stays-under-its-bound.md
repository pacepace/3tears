# Design: the change log stays under its bound

Status: built in 3tears (nats, epoch, core) and the hub. Every claim is marked FACT (code, a unit test, or a real-NATS
integration test, named) or GUESS (not proven). Code is cited by function name; the hub's and the reports repo's code
is named as theirs.

## 1. Bottom line

1. A reset record replaces its table's older records on the log (NATS rollup); a 4 MiB reserve means a reset always lands.
2. A restore after NATS loses the log writes one small keys-unknown record per changed table, never row keys.
3. No pod reads L3 at a restore: a plain cache drops the table once; a delta-file copy waits for the writer's full.
4. The log is 128 MiB on every new or restored log; anchors stop a rollup from moving the log's start.
5. A log filled by ordinary changes with no reset coming still refuses appends until age frees room; the fill gauge watches it.

## 2. What failed

The reports repo's real-size run 6, local stack, 64 MiB log (FACT, read-only scan of all 47,565 records on the live
log):

| Kind | Records | MiB | Avg bytes | Max bytes |
|---|---:|---:|---:|---:|
| restore, keyed rows | 420 | 37.09 | 92,608 | 261,521 |
| write, key prefixes + delta file (per-state loads) | 9,983 | 16.83 | 1,767 | 32,428 |
| write, keyed rows | 20,509 | 10.40 | 531 | 620 |
| write, keys unknown + notes bracket | 10,043 | 5.30 | 553 | 579 |
| write, keys unknown | 6,562 | 3.14 | 501 | 512 |
| write, reset | 48 | 0.02 | 414 | 455 |

- FACT: the restore after a NATS loss named every row key run 5 wrote: 37.09 MiB, 58% of the log;
  `lsf_projections` alone 26.5 MiB in 151 records.
- FACT: a full 3,734-run load wrote 19.6 MiB at 5.4 KiB a run (run 5); run 6 wrote 3.3 KiB a run. A hub restart's
  gap added 2.6 MiB.
- FACT: the log filled. Every ordinary append was refused; the writer ledger held the epochs and retried them; the
  load froze.
- FACT: all 48 resets (three clears of 16 tables) went on `_all.<table>.e`. Pods read a schema table only under
  `s-<schema>.<table>.e`, so no pod heard any clear, and those resets could free nothing.
- FACT: with the log full, the hub answered committed writes as failed: a pod's export delete failed every minute and
  audit rows were redone against the full log.

## 3. How the log stays under its bound

**Resets replace older records.** A record with `reason="reset"` is published with `Nats-Rollup: sub`. NATS stores it,
then drops every older record on that key (one table, one tenant). Nothing else rolls up: keyed, key-prefix,
keys-unknown and restored records append plainly.
- Safe: every follower already treats a table's records before its reset as void (the registry drops the table, a
  copy forgets the old table and waits for a full past the reset, the writer owes a fresh full). Each dropped record
  was committed and appended before the reset, so the reload after the reset reads its rows.
- Where: `EpochGenerationSource.advance_with_change` and `_append` (epoch `generation.py`); `NatsChangeLog.append(...,
  supersedes=True)` (nats `kv.py`). A log that does not permit rollups answers `KvRollupRefusedError` (server code
  10111); the reset is then appended plainly.
- Proof: FACT `test_a_superseding_append_drops_only_its_own_subjects_older_records` (real NATS);
  `test_a_reset_replaces_its_tables_older_records_and_leaves_other_tables_alone`;
  `test_keyed_and_whole_table_records_that_are_no_reset_never_roll_up`; `test_a_reset_on_a_log_without_rollups_is_appended_plainly`.

**A reserve for resets.** NATS refuses a rollup on a full log like any append (it stores first, purges after). So an
ordinary append is refused once the log holds more than its bound less the reserve. A reset may use the reserve,
lands, and frees its table. The refusal is the full-log refusal, earlier: same error, same count, same held epoch.
- Where: `_refuse_inside_reserve`, `_reset_reserve` (epoch `generation.py`). It reads the log state again before refusing.
- Proof: FACT `test_a_superseding_append_at_the_bound_is_refused_and_frees_nothing` (real NATS);
  `test_an_ordinary_append_is_refused_inside_the_reserve`; `test_a_full_log_still_takes_a_reset_which_leaves_it_room`;
  `test_a_full_log_takes_a_reset_which_frees_its_tables_records` (real NATS).

**Anchors.** If a reset's table holds the log's oldest record, the rollup moves the log's first sequence forward, and
every follower with an older mark would be judged `aged_out`. So the keeper appends an anchor: a keys-unknown record of
`threetears_log_anchor` on `_all`, a key no reset names. The first sequence then moves only by age.
- The log is created open only to the anchor's key; the anchor is written; then the log opens to every key. A writer
  appending in between is refused as "no log" and its epoch is held, never lost. If the opening fails, the keeper's
  next pass opens it.
- The keeper writes an anchor when it declares a log, before any restored record, at its first pass as keeper, and
  every quiet-pass interval. Its `s_min` is X of the keeper's newest mark (of a restore: the lost log's oldest mark),
  so the cleanup floor stays defined. The scrub and the quiet-cleanup feed skip anchors.
- Where: `EpochGenerationSource.start_log` / `begin_restore(anchor_s_min=...)`, `_declare_now`, `_anchor_record`
  (epoch); `NatsChangeLog.declare(..., anchor=...)` (nats); `LogKeeper._anchor`, `_keep_anchored` (core `log_keeper.py`).
- Proof: FACT `test_a_writer_racing_the_restore_cannot_land_before_the_anchor` and
  `test_the_declared_log_s_anchor_is_first_and_a_reset_never_strands_a_follower_from_its_start` (real NATS);
  `test_a_reset_rolling_up_the_oldest_record_leaves_a_quiet_follower_complete`;
  `test_a_second_anchor_is_written_after_a_quiet_pass_interval`; `test_the_scrub_skips_the_anchor_and_a_removed_sequence`.

**Rollups on and the bound raised, after an anchor.** After each lease claim, once its anchor is in, the keeper calls
`EpochGenerationSource.raise_bound(rollups=True)`, which calls `NatsChangeLog.raise_bound`: it raises `max_bytes` to the
declared bound when the live one is lower, never lowers it, and turns `allow_rollup_hdrs` on, every other setting kept.
So a log with rollups on always holds an anchor.
- Where: `LogKeeper._raise_bound`. Proof: FACT `test_the_bound_is_raised_with_rollups_only_after_an_anchor_once_per_lease_claim`;
  `test_raise_bound_never_lowers_a_larger_live_bound`.

**The fill gauge on the keeper's timer.** At each 30 s mark the keeper calls `observe_change_log_fill`: one
`STREAM.INFO` sets `threetears_epoch_changes_fill_ratio` and a WARNING at 75%, with no Prometheus scrape. Metrics only;
alerts live in Grafana. Proof: FACT `test_the_fill_gauge_is_set_by_a_keeper_mark_with_no_scrape`.

**The restore writes one small record per changed table.** After NATS loses the log, the keeper writes, per table
changed since the restore point X: its newest reset since X, its runs deleted since then, and ONE keys-unknown record
marked `restored`, whose notes bracket covers everything written since (no scopes, no file, no row key). Whether a
table changed is read from its scope epochs, one keyed row a bucket, never from its versions. Only the newest reset is
restored, and the table is read from it. The restore's budget is judged on its own bytes. A refused restore labels the
log as continuing the lost one and vouching for nothing (`covered_from` None): every follower of the lost log is
`record_lost`, none is carried over.
- Where: `ChangedTableRecords` and `ChangedTableRecords._probe`, `table_resets` (core `table_restore.py`);
  `RESTORE_BUDGET_RATIO` (core `change_notes.py`); `LogKeeper` restore pass. The old per-version restore and its Arrow
  fold are removed.
- Proof: FACT `test_a_table_with_100k_changed_keys_comes_back_as_one_keys_unknown_record_under_1_kib`;
  `test_the_restore_s_l3_reads_do_not_grow_with_the_versions_or_keys_changed`;
  `test_only_the_newest_reset_since_x_is_restored_and_the_table_is_read_from_it`;
  `test_a_small_restore_into_a_log_already_30_percent_full_is_restored_not_refused`;
  `test_a_refused_restore_labels_the_log_as_over_and_vouching_for_nothing`.

**Hub: resets on the key pods read.** A truncate (`clear-l3.sh`) and an upgrade's resets key each table's record by
`TENANT_BY_SCHEMA`, the broker's rule for the same table. A table a hub class declares keeps its declaration, so
platform tables stay on `_all`. Where: `table_resets.space_table_tenancy`, `data_upgrade.py`. Proof: FACT
`test_an_emptied_table_no_class_declares_is_reset_on_its_schemas_key`;
`test_a_platform_table_a_class_declares_with_no_tenant_is_still_reset_on_all`.

**Hub: a committed write answers success while its epoch is held.** The audit writer, its redo, the export record's
delete and the deferred delete answer a write as done when it committed and the ledger holds its epoch. A commit that
did not land still fails. Where: `write_backstop.advance_held`. Proof: FACT
`test_it_is_written_once_parks_nothing_and_its_epoch_lands_when_room_returns`;
`test_a_deferred_delete_while_the_log_is_full_answers_deferred_and_its_epoch_lands_later`.

## 4. What each reader does after NATS loses the log

| Reader | What it does with a restored record | L3 at the restore |
|---|---|---|
| Keeper | writes the anchor first, then per changed table: newest reset, deleted runs, one `restored` keys-unknown record; labels the log | one keyed probe a bucket a table; no version reads |
| Plain cache (registry, no derived copy) | drops the table once (`collection_whole_table_drops_total{why="restored"}`); rows are read by key when next asked | none |
| Delta-file copy | keeps serving; falls behind as `restored`; asks the writer once; reloads from its full at or past the record (`FullWait(inclusive=True)`) | none (reads the writer's files) |
| Writer | publishes a full at or past the record (see "The rule the writer relies on") | once, by key, only unfolded keys; none when nothing is unfolded |
| Edge: copy of a table not in delta files | pages the bracket as before (dropping it would read the table whole) | the bracket's keys, by index |
| Edge: delta-file copy not started from the volume | reads the notes from its own point, not the bracket | its own changes since its point |
| Older reader without the `restored` field | reads it as a keys-unknown record with a bracket and pages it, as before | the bracket's keys, by index |

Where: `CollectionRegistry._restore_unpaged`, `_apply_restored`, `restored_epoch` (core `registry.py`);
`CopyFollower._recovery_wait` (core `copy_follower.py`); `EpochChange.restored`, `_restored_form` (core
`epoch_change.py`). Proof: FACT `test_a_copy_hearing_a_restored_record_reads_nothing_from_l3_and_reloads_from_the_full_at_or_past_it`;
`test_a_copy_of_a_table_not_in_delta_files_still_pages_a_restored_records_bracket`;
`test_a_delta_file_copy_not_started_from_the_volume_reads_a_restored_record_from_its_own_point`;
`test_a_reader_built_before_the_field_reads_a_restored_record_as_keys_unknown_with_its_bracket`;
`test_a_copy_hearing_an_unmarked_keys_unknown_bracket_still_pages_it`.

## 5. The rule the writer relies on, and its guard

**The rule.** A delta-file table's rows are written only by its writer's commits, or by paths that announce a reset
(truncate, data upgrade). The writer saves its delta file before it commits. So every committed row of the writer has a
file on the volume, heard by the fold or not. FACT (decision 11; `_leftover_delta_files`, core `delta_fold.py`).

**What the writer does.** In its quiet pass (after each burst, each quiet interval, and at a copy's ask) a table that
is not busy and whose newest epoch is past its full has its records past the full walked: one keyed log read, that
table only. A `restored` record owes a recovery by key from the delta files the full does not cover, which stamps the
full at the table's newest epoch, so the copy's wait ends. The recovery walks again after its generation read, so a
record landing after the first walk is seen. A quiet table whose full belongs to a lost log is recovered the same way.
- Where: `DeltaFolds._restored_past`, `_held_past`, `_walk_from`, `quiet_round`, `_quiet_entry` (core `delta_fold.py`).
- Proof: FACT `test_a_restored_record_after_the_writer_recovered_moves_its_full_past_it_with_no_row_read`;
  `test_a_restored_record_before_the_writer_recovered_is_covered_by_its_one_recovery`;
  `test_many_tables_restored_at_once_each_recover_once_by_key_with_no_row_read`;
  `test_a_quiet_tables_full_of_a_lost_log_is_recovered_by_key_when_a_copy_asks_while_the_writer_runs`.

**The guard.** A record naming no file that no restore wrote breaks the rule. Beside a `restored` record it holds the
recovery back: said at WARNING, counted in `delta_fold_restored_held_total{table}`. The full is never moved past such a
record; that table stays stale and loud, never missing. Proof: FACT
`test_a_record_naming_no_file_that_no_restore_wrote_never_moves_the_full_past_it`;
`test_a_record_naming_no_file_landing_after_the_pass_s_walk_holds_the_recovery_back`.

**The notes floor.** A copy behind on a table pages its change notes from the restore's margin M (10 min) before its
point, not 60 s: a row is stamped when written, and its record may land up to 4m55s after commit. Where:
`CollectionRegistry.resolve_behind_from_notes`. Proof: FACT
`test_a_row_stamped_before_the_copys_point_and_committed_after_it_is_caught_up_from_its_notes`.

## 6. Numbers and limits

| Number | Value | Why |
|---|---|---|
| Log bound | 128 MiB, hub `EPOCH_CHANGE_LOG_MAX_BYTES` | Worst day on run 6's rate: restore 1 + two full backfills 24.1 + hub audit peak 9 + restart gap 2.6 = 36.7 MiB, 29% of 128. At run 5's rate 52.0 MiB, 41%: under the 75% warning (FACT, measured inputs; GUESS: election night's live loads are not measured). 3tears' own default stays 64 MiB. Runbook: the hub's `docs/runbook-platform-dashboard.md`, "The epoch change log", step 3. |
| Reset reserve | 4 MiB, or 1/16 of a smaller log | A reset is at most 455 bytes, so it holds thousands; the rest covers appends in flight from writers that read an older fill (records are at most 256 KiB). GUESS on the in-flight count. |
| Restore budget | 0.25 of the log, on the restore's own bytes | One record a table needs under 1% of 128 MiB; the rest is left for writes landing meanwhile. Writes that landed meanwhile no longer refuse it. |
| Keeper marks | every 30 s | The keeper's existing mark cadence; the fill gauge rides it. |
| Anchor interval | one quiet-pass interval: retention / 4, 6 h at 24 h | `quiet_pass_interval`; the oldest anchor is then at most one interval older than the retention, so a live mark is past it. 4 records a day, ~500 bytes; no L3. |
| Margin M | 10 min, `row_epoch.restore_floor` | A transaction may run 5 min (`MAX_TRANSACTION_AGE_MS`) and its record land up to 4m55s after commit, plus clock skew. |

## 7. The proof to run

In the reports repo, on the shipped commits, quiet machine:
1. NATS restarted over a full L3, so the keeper restores.
2. A full load from the warehouse to 3,734 runs.
3. `scripts/clear-l3.sh --yes`, then a second full load.

Pass, all of:
- zero refused appends;
- the restore's share of the log under 2 MiB;
- the fill under 25% of 128 MiB at every minute;
- pods read 0 rows from L3 at the restore (`collection_whole_table_drops_total{why="restored"}` per plain cache; no
  `no_epoch` key reads on copies);
- after the clear, the lsf keys hold only their resets;
- every report answers equal to the warehouse.

Run it once more at 64 MiB: the fill must stay under 50%. A failure is reported with its numbers against this run.

## 8. Rejected, and why

| Form | Why rejected |
|---|---|
| Restored record naming the changed states, every pod paging the bracket | Moved the 37 MiB off the log into bracket-sized L3 reads on every pod. |
| Each follower paging from the highest `s_min` it applied | A broadcast moves a mark with no stamp, so most followers would never learn one and would fall behind. |
| Restoring from the keeper's newest mark instead of its oldest | Hub followers move a quiet table's mark only every 6 h, so they would go `record_lost`. |
| One whole-table record per state | Every pod would reload whole states: a full load per NATS loss. |

## 9. Owner's standing items

- Dev (256 MiB) and prod (512 MiB) were set by hand. The keeper never lowers them. They come down toward 128 MiB only
  after each site's fill gauge over real loads proves it, per site, on the owner's word.
- Nothing outside the writer's process refuses a foreign fileless write to a delta-file table. The writer's guard
  makes such a write loud and stale, never missing.
