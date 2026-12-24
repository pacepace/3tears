---
schema: 1
type: fix
scope: waited-file-scopes-in-worker
date: 2026-12-24
title: A waited-for delta file's states are named in the copy's worker
---
When a file a copy follower's table waited for arrived (a commit too big to list), `_hear_file` heard its keys with no
states found ahead, so `_files_named` found the states they name on the event loop (`heard_scopes_of` over every key).
For a 200,000-key file that one turn held 7.8-11.0 ms of CPU on the pool host brooks-nas, against the 10 ms bar of
`test_a_waited_for_commit_too_big_to_list_hears_its_keys_in_short_turns`, which failed #1663's CI once at 13.6 ms.
A probe timing each step on the loop put 9.5 ms of it in `_hear` and under 0.3 ms anywhere else.

`_look_for` now finds those states in the copy's worker process (`heard_scopes_job`) for a file of `INLINE_KEYS`
keys or more of a table held by file name, as `_named_ahead` does for a keys message, and `_WaitedReach.scopes`
carries them to `_hear`. The test now also checks exactly that the states are not found on the loop and that the
worker job ran, so a regression fails whatever the host's speed.

## Consumer note
Nothing to change. What a table holds is the same; only where the work runs moved.
