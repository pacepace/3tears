---
schema: 1
type: fix
scope: fetch-transport-workers
date: 2026-12-17
title: web_fetch's default transport fingerprints and inflates each received body in its page worker, not on the loop
---

`build_fetch_transport` built its `StandaloneTransport` with no workers, so `web_fetch`'s default transport (and the
scrape page finder's, which uses that tool) ran each received body's SHA-1 and inflate on the caller's event loop.
`build_fetch_transport` takes `workers=`, and `WebFetchTool` passes it the page worker it already gives Extract
(now its `workers=` argument, defaulting to the module's one page worker).
