# 3tears-conversations

Canonical owner of the per-agent `conversations` table plus its entity and three-tier collection.

## Purpose

Tracks one row per user-facing conversation an agent is engaged in: ownership scope (`agent_id`, `customer_id`, `user_id`), external reference (`channel_type`, `conversation_ref`), lifecycle (`status`, `summary`), timestamps (`date_created`, `date_updated`, `date_last_message`).

This table is owned here because multiple packages key off `conversation_id` (memory, agent-tools context items, workspace bindings) and no single consumer is the natural owner of the shape. Owning the table here lets each downstream package depend on `conversations` without pulling in memory's extraction pipeline.

## Public API

Exports (see `src/threetears/conversations/__init__.py`):

- `Conversation` -- `BaseEntity` subclass for a single row.
- `ConversationsCollection` -- three-tier (`L1` SQLite / `L2` NATS KV / `L3` postgres) collection with the usual `get` / `save` / `subscript` semantics.
- `Conversation.turn_yolo_on` / `turn_yolo_off` / `yolo` -- the conversation's yolo switch (v016).
- `register(runner)` -- agent-scope migration entry point. Contributes the `conversations` table creation to a canonical `threetears.core.data.migrations.MigrationRunner`. No `depends_on` edges; this is the root of the agent-schema dependency graph, so memory / workspace / tools migrations that reference `conversations.id` sort after it.

## Minimal usage

```python
from threetears.conversations import Conversation, ConversationsCollection, register
from threetears.core.data.migrations import MigrationRunner

# 1. register the package's migrations on the runner; run_migrations pins one
#    pooled connection and holds the database-wide DDL lock for the whole run
runner = MigrationRunner()
register(runner)
await store.run_migrations(runner)

# 2. use the collection like any other 3tears collection
collection = ConversationsCollection(registry=registry)
conv = await collection.get(conversation_id)
conv.summary = "follow-up on last week's analysis"
await conv.save()
```

## Conversation requests

`threetears.conversations.requests` is one system for approvals, questions and messages, addressed to
people, agents, ACL groups or holders of a right. `RequestBroker` records a request, delivers it once to
each recipient, takes answers from those allowed to give them, settles it through a pluggable policy
(`any`, `all`, `n_of`, or a registered `RequestPolicy`), and returns the value to resume the consumer's
own graph with (`Command(resume=...)`). A tool gate is the stock LangChain `HumanInTheLoopMiddleware`
(`interrupt_on_for`); a paused turn is
recorded with the interrupt's id, so its answer resumes that turn.

```python
from threetears.conversations.requests import (
    NewRequest, RequestBroker, RequestKind, SessionVerifier, register_requests,
)

register_requests(runner)  # the request tables, in the agent scope by default
broker = RequestBroker(store=store, resolver=my_address_resolver, verifier=SessionVerifier())
request = await broker.record(NewRequest(
    customer_id=..., kind=RequestKind.APPROVAL, asker=..., to=[...], payload=hitl_request, interrupt_id=...,
))
result = await broker.answer(customer_id, request.request_id, answerer, text="yes")
if result.resume is not None:
    await graph.ainvoke(Command(resume=result.resume), config)
```

An agent follows its requests on a stream, from whichever pod it reaches:

```python
from threetears.conversations.requests import DeliverySender, RequestBroker, StreamChannel, stream_app

broker = RequestBroker(..., stores_notices_for=lambda asker: asker.is_agent)  # answers wait for an agent who is away
stream = StreamChannel()
sender = DeliverySender(broker=broker, store=store, routes={"agent": stream}, worker=pod_name)
broker.add_listener(sender)
await registry.start_invalidation_listener(nats)
sender.follow_rows(registry)  # hear of requests recorded in other pods
app.mount("/requests/stream", stream_app(channel=stream, sender=sender, broker=broker, authenticate=check_key))
```

Each message is delivered in its conversation's order and is `sent` once the receiver confirms it
([how](../../docs/conversation-requests-design.md#the-stream-across-pods)).

Several agents can share one address, an inbox, with each message taken by one of them. Say which addresses are inboxes and
who works them with an `Inboxes` of your own, `RequestBroker(..., inboxes=my_inboxes)`
([how](../../docs/conversation-requests-design.md#inboxes-several-agents-work)).

The design and the migration paths for existing brokers and asks tables:
[docs/conversation-requests-design.md](../../docs/conversation-requests-design.md).

## Reference

- Downstream consumers: `threetears.agent.memory`, `threetears.agent.tools` (context items), `threetears.agent.workspace` (bindings)
