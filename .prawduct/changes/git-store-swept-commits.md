---
schema: 1
type: feature
scope: git-store-swept-commits
date: 2026-12-22
title: A commit listener can tell the git store's sweep commits from a caller's
---
`CommitResult.swept` (`threetears.core.backends.git.change`) is `True` on a commit `GitRepo`'s sweep made of saved
edits left idle past `safety_idle`, and `False` on every commit a caller asked for (`commit_intent`, a change set,
`commit_files`). scriob meters each user commit from `on_committed`, and the sweep's commit of edits a later intent
would have committed looked the same, so it could neither count it nor narrow its own sweep. A forwarded commit is
always a caller's, so the wire format is unchanged. Test:
`packages/core/tests/backends_git/test_tail.py::test_a_listener_can_tell_the_sweeps_commits_from_an_intents`.

## Consumer note

Nothing changes for a consumer that ignores the field.
