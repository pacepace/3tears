---
schema: 1
type: fix
scope: evals-line-core-fixes
date: 2026-12-18
title: Core and search fixes that existed only on the evals line reach develop
closes: [pacepace/3tears#1559]
---
The second slice of landing the evals line in develop (owner rulings 2026-12-18): the core and search changes that
were built on evals/main and are stable, with nothing from the evals package.

### What lands
- The SearXNG notice and its warning log carry the reason an engine was unresponsive (#1559).
- A live plan test holds a versioned Postgres keyset read to about one version a row per page (#1502, #1509); its
  source fix was already on develop.
- The held-cap tests of the copy follower run at a twentieth of the copy's cap, on records as the writer makes them,
  and a take makes its records' keys off the loop (#1463). `test_copy_follower_reset_from_volume.py` was reconciled
  with develop's parallel edits of 2026-12-17: develop's writer-shaped commit records and frozen garbage-collector
  walk, the evals line's scaled fixture and ratio checks.

- Two test helpers wait with `poll` instead of `select`, which refuses a descriptor past 1023: a test process with many
  files open failed three Redshift driver tests with "filedescriptor out of range in select()".

### Left out
#1555's rebuild fix (`delta_fold.py`): develop's v0.100.0 sizes a rebuild's parts by rows instead.

## Consumer note
A SearXNG search whose engine was unresponsive now says why in its notice and warning log
(`braveapi (access denied)`), and the notice's lead-in changed to "searxng reported engines unresponsive, so this result
set is narrower than the query: ...". A host that matches on the old wording must match on the new one.
