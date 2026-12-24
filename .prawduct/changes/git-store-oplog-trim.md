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
trailer, one at 0, or none, and never on a log without a `trim(keep_from=)` method.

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

## Consumer note
Nothing to change. A repository with no origin, or `push="never"` with no explicit push, never trims. A writer
whose own clone could not catch up with origin when it took over (a failed fetch) reads an older trailer than the
one the log was trimmed to and now gets `OpLogError` ("purged or trimmed") from the tail's replay, where it used to
replay already-pushed ops onto its older HEAD.
