---
schema: 1
type: fix
scope: git-store-stale-trailer-takeover
date: 2026-12-22
title: A git-store takeover no longer drops an edit saved at a stale trailer's own number
---
`OpLogTail` (`threetears.core.backends.git.tail`) decided "committed" from the `Op-Seq` number alone and kept the
stale-trailer verdict in memory. With an op-log made again (a memory-only broker restarted, a stream deleted)
behind a history whose newest trailer was `Op-Seq: N`, its first N saved edits reused those numbers; a process
taking the repository over read "trailer N, log head N" as committed, put the folder back as HEAD has it and
replayed nothing, and the sweep committed nothing. A commit outside the folder also cleared the in-memory verdict in
the same process. Each commit under a tail's folder now carries `Op-Seq-Hash: <digest>` (the id and bytes of the
op `Op-Seq` names), and that trailer counts only while the log holds that op at that number. A bare trailer (from
before the digest) is stale when the stream stored the op at its number more than 60 seconds after the commit's
committer time, read from `OpRecord.stored_at`, which `threetears.nats.OpLog.replay` now sets from JetStream's
message timestamp. A log made again reads as stale and is replayed whole; only a purge that kept the numbering past
the named op raises, so a trim must keep the op the newest trailer names. `GitRepo.sweep()` catches that
`OpLogError` per folder, logs it (`git_store.safety_commit.failed`, naming the folder) and goes on to the other
folders and the hand-edit check. To recover, delete the stream: `OpLog.open` makes it again, it reads as a log made
again, and the ops it still held (saved, never committed) are lost. The sweep's hand-edit warning test now runs
`GitRepo.sweep()` itself instead of polling the loop for two seconds, which failed on slow pool hosts.

Tests (`packages/core/tests/backends_git/test_tail.py`):
`::test_a_takeover_keeps_an_edit_saved_at_the_stale_trailers_own_sequence`,
`::test_a_commit_elsewhere_does_not_make_the_stale_trailer_count`,
`::test_a_takeover_does_not_replay_an_op_its_trailer_took`,
`::test_a_trailer_without_a_digest_still_counts_and_takes_one_at_the_next_commit`,
`::test_a_trailer_without_a_digest_ahead_of_the_log_stays_stale_until_a_commit_under_the_folder`,
`::test_a_commit_with_nothing_saved_keeps_the_digest_of_the_op_it_names`,
`::test_a_log_made_again_reads_the_trailer_as_stale_and_never_refuses`,
`::test_ops_logged_after_the_commit_its_bare_trailer_is_on_are_pending_after_a_takeover`,
`::test_a_bare_trailer_counts_only_for_ops_the_log_stored_before_its_commit`,
`::test_a_log_missing_the_op_its_trailer_names_is_refused`,
`::test_one_commit_across_two_pending_folders_needs_one_value_of_each_trailer` and
`::test_a_sweep_goes_on_past_a_folder_whose_op_log_refuses`; live, in
`packages/core/tests/integration/test_git_writer_live.py`:
`::test_an_op_log_made_again_reads_the_trailer_as_stale_and_its_edits_survive_a_takeover`,
`::test_an_op_log_purged_past_the_op_its_trailer_names_is_refused`,
`::test_a_replayed_op_carries_the_time_the_stream_stored_it` and
`::test_ops_a_remade_log_stored_after_a_bare_trailers_commit_survive_a_takeover`; and
`packages/nats/tests/unit/test_oplog.py::test_replay_records_carry_the_time_the_stream_stored_each_op`.

## Consumer note

Nothing to change. A commit gains an `Op-Seq-Hash` line; `Op-Seq` and `committed_seq_from` are unchanged;
`OpRecord` gains `stored_at`, `None` by default. The bare-trailer time rule assumes the broker's clock runs no more
than 60 seconds ahead of the committing process's. An op-log that does not stamp its records keeps the number rule
for a bare trailer, and with it the restart window. Keep the op the newest trailer names in the op-log: a stream
purged up to and including it, numbering kept, now raises where it used to replay: a trim must keep seq N and
above, so `first_seq` is N (#1651). A commit touching the folders of two pending tails at the same number is now
refused like one at different numbers.
