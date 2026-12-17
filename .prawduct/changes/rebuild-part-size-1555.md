---
schema: 1
type: fix
scope: rebuild-part-size-1555
date: 2026-12-16
title: A rebuild reads a small table whole, and cuts only one that goes on (#1555)
---

The writer's rebuild of its fulls from L3 cut every state-led table into `streams` x 8 parts past its first page,
whatever its size, so small tables were read in dozens of reads of a few hundred rows and the six streams' read ran no
faster than one stream's. A table whose first page holds several states is now read on by one stream until it ends or 50
pages' rows (about 50,000) or 32 MiB are read, or 100 pages are, or one state has given 4 pages' rows: a small table is
read whole, and a table that goes on is cut as before.

## Consumer note

None: no API, schema or setting changes. A pod's cold-start rebuild of small tables issues fewer L3 statements.
