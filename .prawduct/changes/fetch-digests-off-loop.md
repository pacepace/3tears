---
schema: 1
type: fix
scope: fetch-digests-off-loop
date: 2026-12-17
title: a fetched body's SHA-256, SHA-1 and content decoding run in the host's workers, not on the event loop
---

Extract's `_Arrival.record` made each decoded body's SHA-256 on the caller's loop, and `StandaloneTransport._read_capped`
made the received bytes' SHA-1 and inflated them chunk by chunk on the loop. Both now run in the host's `PageWorkers`:
the page jobs answer the digest of the body they were handed, other carriers get one `body_sha256` job, and the
transport hands the received chunks to one `received_body` job.

## Consumer note

Pass the pool given to `extract(..., workers=...)` to `StandaloneTransport(..., workers=...)`. A direct caller of
`page_article` or `page_written` unpacks one more value.
