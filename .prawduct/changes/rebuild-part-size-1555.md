---
schema: 1
type: fix
scope: rebuild-part-size-1555
date: 2026-12-16
title: A rebuild reads a small table on, and cuts only a table that outlasts a reply (#1555)
---

The writer's rebuild of its fulls from L3 cut every state-led table into `streams` x 8 parts past its first page,
whatever its size, so small tables were read in dozens of reads of a few hundred rows and the six streams' read ran no
faster than one stream's. A first page that holds several states is now followed by one reply-sized page: a small
table ends in it and is read whole, and a table that outlasts it is cut as before.

## Consumer note

None: no API, schema or setting changes. A pod's cold-start rebuild of small tables issues fewer L3 statements.
