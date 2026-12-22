---
schema: 1
type: fix
scope: git-store-stale-trailer-takeover
date: 2026-12-22
title: A git-store takeover no longer drops an edit saved at a stale trailer's own number
---
`OpLogTail` (`threetears.core.backends.git.tail`) decided "committed" from the `Op-Seq` number alone and kept the
stale-trailer verdict in memory. With an op-log made again behind a history whose newest trailer was `Op-Seq: 1`,
the first saved edit was op 1 as well; a process taking the repository over read "trailer 1, log head 1" as
committed, put the folder back as HEAD has it and replayed nothing, and the sweep committed nothing. A commit
outside the folder cleared the in-memory verdict in the same process too. Each commit under a tail's folder now
carries `Op-Seq-Hash: <digest>` (the id and bytes of the op `Op-Seq` names), and the trailer counts only while the
log holds that op at that number. A trailer without the digest keeps the old number check, its stale verdict tied to
the trailer's commit rather than HEAD. Tests:
`packages/core/tests/backends_git/test_tail.py::test_a_takeover_keeps_an_edit_saved_at_the_stale_trailers_own_sequence`,
`::test_a_commit_elsewhere_does_not_make_the_stale_trailer_count`,
`::test_a_takeover_does_not_replay_an_op_its_trailer_took`,
`::test_a_trailer_without_a_digest_still_counts_and_takes_one_at_the_next_commit`,
`::test_a_trailer_without_a_digest_ahead_of_the_log_stays_stale_until_a_commit_under_the_folder`,
`::test_a_commit_with_nothing_saved_keeps_the_digest_of_the_op_it_names` and
`::test_a_log_missing_the_op_its_trailer_names_is_refused`.

## Consumer note

Nothing to change. A commit gains an `Op-Seq-Hash` line; `Op-Seq` and `committed_seq_from` are unchanged. A trailer
written before this release still counts by number until the first commit under its folder that takes a saved op,
so a restart in that window can still lose an edit saved at a stale number. Keep the op the newest trailer names in
the op-log: a stream trimmed up to and including it now raises where it used to replay.
A commit touching the folders of two pending tails at the same number is now refused like one at different numbers.
