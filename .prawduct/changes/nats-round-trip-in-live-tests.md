---
schema: 1
type: fix
scope: nats-round-trip-in-live-tests
date: 2026-12-28
title: The NATS live tests wait until the server holds a subscription, not for nats-py's flush
---
`test_an_agent_receives_its_own_call_updates_and_no_other_callers` failed develop's CI at the merge of v0.102.0: a
message published right after the agent subscribed never arrived. nats-py's `flush` writes its `PING` ahead of a `SUB`
still in the pending buffer, so it can return before the server knows the subscription, and a message another
connection publishes in between is dropped. Measured against nats-server 2.14.2: the `PING` went first in 5,320 of
5,320 exchanges and 5 messages were lost.

The five live test files that flushed a raw nats-py connection now use `NatsClient.flush` or `round_trip`, which write
the `SUB` first. The product was never exposed: `NatsClient` has its own ordered round trip.

Carried from #1689 and #1702, the same change to the same file: the NATS version check
(`test_testament_image_services.py`) leaves out a virtual environment under `packages/` (#1697).
