---
schema: 1
type: fix
scope: nats-header-size
date: 2026-12-26
title: A message whose headers take it past the server's limit is refused, not sent
closes: [pacepace/3tears#1450]
---

A NATS server measures a message's headers and payload together against `max_payload`, and closes the connection over one
that passes it. The client measured the payload alone. So a message within a header block of the limit (42 bytes for a
request) was sent, every subscription and request in flight on that connection was lost, and the caller waited out its
whole timeout. A client that sends such a message is now told at once that it is too large, and the connection stays up.

It covers every send that carries headers: requests, JetStream publishes, change-log appends, and KV writes that expect a
revision or expire. nats-py's own `publish` has the same gap, so `NatsClient` connects with a client whose `publish`
counts the headers first (`HeaderCountingClient`). A live test sends exactly the limit, which the server takes, and one
byte more, which is refused with the connection untouched. Closes #1450.

A request refused for its size now names a `PayloadTooLargeError` as the cause of its `RequestError`, so a caller can tell
it from an unreachable broker. The git store's writer reads that in place of a size check of its own, which ignored the
headers: a change forwarded in that window is a `ForwardTooLargeError`, not "the writer could not be reached".

Carried from #1689, the same change to the same file: the NATS version check (`test_testament_image_services.py`) leaves
out a virtual environment under `packages/`. A pool runner that has run the sidecar suite keeps one there, and the check
failed on every branch that lacked this (#1697).

## Consumer note

A payload within a header block of the server's limit now raises what a larger one always did: `RequestError`,
`PayloadTooLargeError` or `KvValueTooLargeError`. Before, it raised a timeout and dropped the connection. Size a payload a
little under `NatsClient.max_payload`, not to it. The cause of a `RequestError` for a request that is too large is now a
`PayloadTooLargeError`, whose own cause is nats-py's `MaxPayloadError`.

It ships in a minor release, not a patch: the git store in `3tears` reads that cause, so it needs the `3tears-nats` of the
same release. Beside an older one, a change too large to forward reads as an unreachable writer.
