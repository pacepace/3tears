---
schema: 1
type: feature
scope: requests-across-pods
date: 2027-01-01
title: Conversation requests are delivered from any pod, confirmed by the receiver and in order
---
- **conversations:** the built-in request stream works across pods. Only the pod holding a recipient's stream claims its
  rows, and it hears of a new one from the row message the deliveries collection already sends
  (`DeliverySender.follow_rows(registry)`). An open stream also looks every 30 seconds, so a lost message costs time and
  never a delivery.
- **conversations:** a receiver may confirm. It opens the stream with `X-Confirm-Receipt: yes` and posts each event's
  `delivery_id` and `handover` to `.../received`. A delivery is `sent` only then; one not confirmed in 30 seconds is
  handed over again, by any pod. A receiver that does not ask for this is served as before.
- **conversations:** the stream hands over one message of a conversation at a time, in the order they were recorded.
- **conversations:** `RequestBroker(stores_notices_for=...)` names the askers whose answers are stored for them: the notice
  is a message recorded in the answer's own transaction, so an asker who was away finds it on return.
- **conversations:** a key following the stream is given its own tenant's deliveries only. An address known in two tenants
  was given both.
- **conversations:** a notice's `answer` carries a value given without words, which was an empty string.
- **conversations:** migration v006 of `conversation_requests` adds `conversation_id`, `handover` and `confirm_by` to the
  deliveries, and an index over waiting rows. Rows written before it, or by a pod not yet upgraded, name no conversation and
  are delivered without waiting for each other, as before.
- **core:** with the NATS connection down, a collection that has a durable tier reads it at once and leaves its L2
  deletes with the client, which sends them on its reconnect. Before, every L2 call waited out its timeouts, up to 15
  seconds for one row, so work the database could carry stopped. A collection whose store is L2 waits as before.
- **mcp:** `threetears-mcp channel` confirms each delivery once its client has it, and drops a repeat.

## Consumer note

Run the `conversation_requests` migrations (v006, additive). Nothing else is required.

- A delivery a pod claimed before the upgrade and never finished stays claimed, as before; it does not hold back the
  messages after it. `broker.reopen_claims_of(workers)` gives such claims back.
- To deliver across pods, call `sender.follow_rows(registry)` with the registry that holds the deliveries collection, after
  its invalidation listener starts.
- To keep answers for askers who are away, pass `stores_notices_for` to the broker. Those askers then get the stored message
  in place of the live notice.
- An app's own channel is called exactly as before. Opening a stream no longer moves rows for recipients connected
  elsewhere: they stay `pending`, untouched.
- A `RequestStore` of your own needs `ready_deliveries`, `besides` on `pending_deliveries`, and `notice` on `replace` and
  `add_answer`.
