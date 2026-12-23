---
schema: 1
type: fix
scope: nats-user-jwt-ttl-env-rename
date: 2026-12-23
title: The NATS user JWT TTL is THREETEARS_NATS_USER_JWT_TTL_SECONDS, read by the client and the responder alike
---

`NATS_USER_JWT_TTL_ENV` still named `FOURTEENAIBOTS_NATS_USER_JWT_TTL_SECONDS`, a leftover of the old prefix, and the
generic `AuthCalloutResponder` never read it: its default was the 86,400 constant, so a consumer that wanted the minted
TTL and the client's renewal cadence to agree had to pass the value itself, and scriob rolled its own setting for it.

The variable is now `THREETEARS_NATS_USER_JWT_TTL_SECONDS`, and only that name is read (owner ruling, 2026-12-23: the
rename is done whole, with no fallback). A responder given no TTL mints what `nats_user_jwt_ttl_seconds()` reads, the
same reading the client's `renew_credential` uses by default; an explicit TTL still wins. An unusable value, an
unknown TTL to the client, refuses the responder's construction with a `ValueError` naming the variable.

The responder also owns the floor its consumers copied (scriob's `config.py`, 14-eng-ai-bot's
`MINIMUM_SAFE_NATS_USER_JWT_TTL_SECONDS`): it takes `longest_request_seconds` (default `SYNC_REPLY_BUDGET_SECONDS`, the
client's own) and refuses at construction any TTL `unsafe_renewal_reason` names, given or read from the environment.
The client could only log that every cycle and run on. Three live tests minted TTLs the floor refuses; they now tell
the responder their longest request, or mint a TTL above it.

Tests: `packages/nats/tests/unit/test_auth_callout_responder.py` (one value reaches the minted `exp` and the
client's renewal cadence; unset mints the default; a given TTL wins; an unusable value is refused) and
`packages/nats/tests/unit/test_credential_renewal.py` (the exported name, and the old name no longer read); the floor's
boundary (210 s refused and 211 s accepted at a 120 s longest request, the environment judged alike, the default
accepted, a given TTL of 0 or -1 refused naming it) in `TestTheResponderRefusesATtlNoRenewalCanCarry`.

## Consumer note

Breaking: set `THREETEARS_NATS_USER_JWT_TTL_SECONDS` in place of the old name. 14-eng-ai-bot moves its
docker-compose setting and its hub responder's reading in the same release window, with two smaller sites that name
the old variable: `tests/unit/hub/security/test_auth_callout_responder.py:61` hardcodes it, and a comment at
`src/aibots/hub/app.py:2676` names it. 14-eng-ai-bot-agents reads the exported constant and needs no change. The
responder now refuses any TTL of 90 s or less, so scriob's short-TTL integration tests are rewritten to the shortest
accepted TTL with a small `longest_request_seconds`. The CHANGELOG names the sites.
