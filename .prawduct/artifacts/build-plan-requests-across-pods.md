---
artifact: build-plan
version: 1
scope: requests-across-pods
branch: feat/requests-across-pods
base: develop
partition: "serial -- 02 and 03 both edit delivery.py and the store, and each builds on 01's columns"
last_validated: 2027-01-01
---

# Build plan: requests delivered from any pod, confirmed, in order

Step 1 of [agent messaging](../../docs/agent-messaging-design.md), section 14. **Nothing is built until the owner has
agreed this plan.**

## Goals

`conversations.requests` delivers reliably only when one process does everything. After this, any number of pods can, and
nothing stored is lost. It is useful to every app on requests, with or without the messaging service.

**Done when**, with two real processes, NATS and a real database:

- a request recorded on pod A reaches an agent connected to pod B in under a second;
- with NATS stopped it still arrives, within the sweep interval;
- a pod or a receiver killed at any point loses nothing, and a receiver that stays up is given each message once;
- an answer given while the asker is away is waiting when it returns;
- two messages in one conversation arrive in the order they were recorded.

**Level:** High on the problem, which was read in the code. Medium on the query cost on YugabyteDB, which chunk 01 measures.

## What I would do differently from the design's first draft

- **Move a nudge between pods, not the message.** The pod that records a request says only "something is waiting for this
  address". The pod holding that agent's stream then runs the sweep it already has (`DeliverySender.sweep(recipient=)`).
  The words never cross NATS, and a lost nudge costs only time.
- **The decision field is not work.** `answer()` already takes `decisions` and `value`. Cut.
- **Splitting the body from the payload waits for encryption.** It is an added column then, as cheap as now, and today
  nothing would use it. What is done now is a test that routing, ordering and audit never read the words, so nothing
  grows a dependence on them.

## How it works after

1. A request and its delivery rows are written together, as today. Then a nudge is published for each recipient.
2. A pod holding a stream for that address claims the next row in order. A pod without one leaves it alone. Today it claims
   and releases, which moves the row to the back of the queue.
3. The row stays `claimed` until the receiver confirms, and then becomes `sent`. Each claim raises the row's hand-over
   number, and a confirmation with an old number is refused.
4. A claim not confirmed in 30 seconds goes back to `pending`, whoever held it. No pod has to be declared dead.
5. When one is confirmed, the next for that address is handed over.

## Chunks

### Chunk 01: records and order

**Type:** code

**Deliverables:** migration v006 in `packages/conversations/src/threetears/conversations/requests/migrations.py`, additive:

- on deliveries: `recipient_customer_id` (filled from `customer_id`), `conversation_id` (filled from the request),
  `handover` (0), `confirm_by` (null);
- a pending index that follows `date_created`, and one for overdue `confirm_by`. The old pending index is dropped after
  the new one is built, as v005 did;
- table `conversation_request_notices`, for chunk 03: one row per request for its asker, with a delivery's states.

Both stores (memory and collection) read pending rows in recorded order, and hold a row back while an earlier one for the
same recipient and conversation is `pending` or `claimed`.

**This fixes a stored format.** Columns are named for what they hold, and nothing is added for later steps except
`recipient_customer_id`, which cannot be filled in reliably afterwards.

**Done when:** both stores pass one shared set of tests; the migration runs over a populated v005 schema, and twice; the
index-plan tests pass on PostgreSQL and YugabyteDB; a released row keeps its place.

### Chunk 02: delivery from any pod, confirmed

**Type:** code · **Exposed API:** the request stream's HTTP door

**Deliverables:**

- `DeliverySender` and `StreamChannel` as in "How it works after". A channel says whether its receiver confirms. One that
  does not (an app's own channel) behaves exactly as today.
- The nudge as a small interface with two forms: NATS, and one process (the default, for an install without NATS). A
  subject in `packages/nats/src/threetears/nats/subjects.py`, one per recipient, subscribed while a stream is open as
  `RoomFanout` does for rooms. It carries no words.
- The stream door: `POST .../received` with the request id and hand-over number. A receiver says it confirms when it opens
  the stream. One that does not say so is marked `sent` on push, as today, because a receiver already installed on
  someone's machine is updated on its own schedule.
- `packages/mcp/src/threetears/mcp/channel.py` confirms after handing a message to its client, and drops a repeat it has
  already handed over.
- A sweep on every open stream's address every 30 seconds, so nothing depends on NATS.

**Done when:** two pods in one test deliver across; a claim lapses and is delivered again; an old confirmation is refused;
NATS stopped and started loses nothing; a full queue drops nothing, because an unconfirmed row comes back.

### Chunk 03: answers that wait for the asker

**Type:** code

**Deliverables:**

- When a request an agent asked is answered, settles, expires or is withdrawn, its notice row is set to `pending` in the
  same transaction as that change, including inside a caller's own (`within=`).
- It is delivered like a request: nudge, claim, confirm, lapse. Its words are built from the request and its answers when it
  is sent, so a second answer before the first was confirmed is carried too and never lost.
- The app says which askers this is for. The default is none, so an app whose own channel carries answers sees no change.

**Done when:** an answer given while the asker is away arrives on its return; a rolled-back caller transaction leaves no
notice; two quick answers both reach the asker; a crash between the answer and the nudge loses nothing.

### Chunk 04: proof, docs, review

**Type:** cumulative-final

**Deliverables:**

- One integration test with two real processes, NATS and a real database. It kills each side at each step of a delivery and
  counts what arrived.
- A test that routing, ordering and audit never read a request's words.
- `docs/conversation-requests-design.md`, the package README, the changelog fragment and a consumer note.

**Done when:** every line under "Goals" has been seen in that test, and `./scripts/check-all.sh --boundary` passes.

## Who is affected

- **An app that uses the stream** gets cross-pod delivery by passing in its NATS client, and stored answers by naming the
  askers. Until it does, nothing changes for it but order.
- **An app that implements `RequestStore` itself** has new methods to write. None is known.
- **The family version** takes a minor bump. The release itself is the owner's call.

## Not in this step

These come with the service in step 2: queues shared by several agents, topics, checking an agent's owner, the directory,
sessions and the connector. This step leaves room for both kinds of mailbox. A topic is one row per agent and works with it
unchanged. A queue is one row several agents may claim, which the claim already settles, and step 2 adds who may.

## Verification

Each chunk runs its own package's tests through `./scripts/test.sh`, and the integration tests through
`./scripts/test-integration.sh`. The full run is once, in chunk 04. An independent review follows each chunk.
