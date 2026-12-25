---
schema: 1
type: fix
scope: git-store-oplog-trim
date: 2026-12-24
title: A git-store folder's op-log is trimmed to the op its newest trailer names once origin has that commit
closes: [pacepace/3tears#1651]
---
Nothing trimmed a git-store op-log: `OpLog`'s stream config (memory, R3, a dedup window) sets no `max_age`,
`max_msgs` or `max_bytes`, and no caller purged it, so each folder's stream grew in broker memory until a restart.
Since the stale-trailer fix (0.101.0) the committed-through check reads back only the op the newest `Op-Seq` trailer
names and the ops after it, so the ops below are never read again once origin has the commit.

`OpLog.trim(keep_from=N)` is one JetStream purge with `seq=N` (up to, not including, N): `first_seq` becomes N, and
`last_seq`, the append fence and the numbering do not move. `keep_from < 1` is refused, because nats-py sends no
`seq` for 0 and a purge without one empties the stream. It is bounded like `last_seq` (it runs on a live path) and a
broker failure is an `OpLogError`.

`GitRepo._push_locked` reads `origin/<branch>` before the push and, only once origin took it, diffs that against the
pushed HEAD and tells each tail whose folder the diff touches, if it is a `PushedTail` (`pushed(repo)`). A tail that
raises `GitStoreError`, `GitError` or `OpLogError` is logged at WARNING (`git_store.tail.trim_failed`) and the push
still returns `True`. `OpLogTail.pushed` reads the newest trailer under its folder through the same checked `_read`
the committed-through sequence uses, and trims to it only when that read names an op of this log: never for a stale
trailer, one at 0, or none, and never on a log without a `trim(keep_from=)` method. Each such skip is said at DEBUG
(`git_store.tail.trim_skipped`, its `why` naming which, and for a stale trailer why it is stale), so a folder whose
trailer stays stale, its op-log growing as before, can be found in the log
(`test_tail.py::test_a_log_that_cannot_trim_keeps_every_op_and_says_so`, and the stale and no-trailer tests above).

Shape: optional members checked with runtime-checkable protocols, as `FormatVersioned` does for a layout's, rather
than new required members of `PendingTail` and `OpLogLike`, so a product's own tail or log keeps working unchanged:
the public `PushedTail` (`GitRepo` checks it) and a private one in `tail.py` for a log's `trim(keep_from=)`. The hook
is on the tail because only the tail can read which op its trailer names; the trim is on the log because only the log
can drop ops.

Tests: `packages/core/tests/backends_git/test_tail.py`
`::test_a_pushed_commit_trims_the_log_to_the_op_its_trailer_names` (with a takeover by a second `GitRepo` on the
trimmed log), `::test_a_push_that_fails_trims_nothing_and_the_next_one_does`, `::test_a_stale_trailer_trims_nothing`,
`::test_a_folder_with_no_trailer_trims_nothing`, `::test_a_trim_that_fails_is_logged_and_the_commit_and_push_stand`
and `::test_only_the_folders_a_push_carried_a_commit_for_are_trimmed`; `packages/nats/tests/unit/test_oplog.py::TestTrimming`;
live, `packages/nats/tests/integration/test_oplog_round_trip.py::test_a_trim_keeps_the_sequence_named_and_the_numbering`
and `packages/core/tests/integration/test_git_writer_live.py::test_a_pushed_commit_trims_the_op_log_and_the_next_writer_takes_over_from_it`
(two pods on their own clones of one origin and one stream: commit, push, trim, the writer goes away, the next one
replays the saved edit, saves, commits and trims again).

**A takeover that cannot rebuild a tail.** A trim makes one case likely: a process wins the lease on its own clone,
its fetch of origin fails (`_catch_up_with_origin` carries on with the tree as it is), and its newest trailer names
an op the log has trimmed. The replay raised `OpLogError` out of `_takeover`. `WriterRole.claim` released the lease
and re-raised, so `GitRepo.open()` failed and nothing claimed again. A change that found no writer
(`_become_writer`) got the `OpLogError`, and the watch loop logged a failed tick each interval. Other tails already
replayed were left written and marked pending until a later sync. Now `_takeover` catches `OpLogError` or
`GitStoreError` from a tail's replay. `_defer_takeover` puts every tail's folder back as HEAD has it, logs
`git_store.takeover.deferred` at WARNING (`scope`, `origin_fetched`, `replay_from_seq`, `log_first_seq`, `error`) and
raises `TakeoverDeferredError`. `WriterRole.claim` releases the lease and returns `False` (INFO
`git_store.writer.deferred`). The process stays a reader, a forwarded change that finds no writer gets
`NotTheWriterError`, and the next claim tries again. Without NATS `open()` raises `TakeoverDeferredError`, since
that process is always the writer. `OpLog.replay` raises `OpLogTrimmedError` (an `OpLogError`, with `from_seq`,
`first_seq`, `last_seq`) for a start below the stream's first op, so the warning can name both sequences.

Not changed: a clone whose fetch fails while the log still holds its trailer's op (no trim since) replays onto its
HEAD as it always has. Its HEAD may be older than origin's, and nothing in the log says so. Refusing every takeover
whose fetch fails would leave no writer through an origin outage, and that trade belongs to a design decision, not
to this fix.

Tests for the takeover: `packages/core/tests/backends_git/test_tail.py`
`::test_a_takeover_that_cannot_fetch_past_a_trimmed_log_gives_the_lease_back_and_the_next_claim_takes_over` (two
processes over the in-memory NATS double: the lease is given back, nothing is replayed onto the older HEAD, a second
folder already rebuilt is put back, and the watch loop's next claim, with the fetch working, takes over with every
saved edit) and `::test_without_nats_a_takeover_that_cannot_fetch_past_a_trimmed_log_refuses_to_open`.

## Consumer note
Nothing to change. A repository with no origin, or `push="never"` with no explicit push, never trims. Code that
catches `OpLogError` from a replay still catches the refusal (`OpLogTrimmedError` is one). A caller of
`GitRepo.open()` without NATS may catch `TakeoverDeferredError` (a `GitStoreError`) and open again later.
