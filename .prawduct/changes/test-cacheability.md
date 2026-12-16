---
schema: 1
type: chore
scope: test-cacheability
date: 2026-12-03
title: "Test cacheability, phase 0: no process-wide reads, release tags only where read, hypothesis out of the checkout"
---

Tests that read the clock or randomness at import or in a hook no longer make every test in their process
uncacheable. Release tags ship only to the suite whose tests read them, so a new tag no longer resets the cache of
every suite. Hypothesis keeps its example database outside the checkout.
The three timing suites decline caching whole: their verdict measures how quiet the host was, so a result is never
reused.

## Consumer note

None: test configuration only.
