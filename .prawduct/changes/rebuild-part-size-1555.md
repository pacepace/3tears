---
schema: 1
type: fix
scope: rebuild-part-size-1555
date: 2026-12-16
title: A rebuild cuts a small table into as few parts as its rows warrant (#1555)
---

The writer's rebuild of its fulls from L3 cut every state-led table into `streams` x 8 parts past its first page,
whatever its size, so small tables were read in dozens of reads of a few hundred rows and the six streams' read ran no
faster than one stream's. The first page now estimates the table's rows, and the rest is cut into parts of at least
50,000 rows, at least one a stream and at most `streams` x 8. A big table is cut as before.

## Consumer note

None: no API, schema or setting changes. A pod's cold-start rebuild of small tables issues fewer L3 statements.
