---
schema: 1
type: chore
scope: testament-fly
date: 2026-12-23
title: The unit and integration suites may run on the testament pool's rented machines when the queue is long
closes: []
---
`.testament.toml` sets `fly = true` on `default`, `integration` and `integration_yugabyte`. When the pool's own runners would take minutes
to clear their queue, testament starts rented Fly machines, and only suites that carry this tag may use them. The timing suites
(`loop_timing`, `integration_timing`, `integration_yugabyte_timing`) stay on the pool's own quiet runners, and `release` is unchanged.

Rented machines run a suite only in its container, as the pool's own runners do, and the pool's operator caps the spend.

## Consumer note
None: no package changes. The tag is part of a suite's routing, so each suite's first run after this merges is served nothing from the
cache.
