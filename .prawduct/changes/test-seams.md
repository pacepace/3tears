---
schema: 1
type: feature
scope: test-seams
date: 2026-11-29
title: Test seams: a caller can pass the clock and the random draws in
---

Sign-in values (OAuth state nonce, PKCE verifier, session id), the log formatter's timestamp and the circuit breaker
registry's fingerprint key each take a value from the caller, defaulting to today's behaviour. A test that supplies
them reads no clock and draws no randomness, so it can be cached.

## Consumer note

Nothing changes for a caller that passes nothing. The log formatter now stamps the record's own creation time, not
the moment it was formatted.
