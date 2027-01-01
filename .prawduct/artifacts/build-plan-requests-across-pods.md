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

Step 1 of [agent messaging](../../docs/agent-messaging-design.md), section 14. The owner approved building it on
2027-01-01: NATS for live delivery, the database for storage, built on 3tears collections. Improve 3tears before writing
code beside it. Nothing merges or is released until the owner says so.

## Goals

`conversations.requests` delivers reliably only when one process does everything. After this, any number of pods can, and
nothing stored is lost. It is useful to every app on requests, with or without the messaging service.

**Done when**, with two real processes, NATS and a real database:

- a request recorded on pod A reaches an agent connected to pod B in under a second;
- with NATS stopped it still arrives, within the sweep interval;
- a pod or a receiver killed at any point loses nothing, and a receiver that stays up is given each message once;
- an answer given while the asker is away is waiting when it returns;
- two messages in one conversation arrive in the order they were recorded.

**Level:** High on the problem, which was read in the code. The query cost on YugabyteDB is held by two tests
there: a look reads the partial index, and takes two statements however long a conversation is.

## What 3tears already gives

- **Storage.** Requests, answers and deliveries are three collections: a read by key is answered from memory, a write goes
  to the database first.
- **The wake-up.** Every write of a collection row already tells every pod which row changed, over NATS, and a delivery's
  key names its recipient. `CollectionRegistry.register_derived_cache` hears it. So there is no new subject and no new
  message: a pod holding that recipient's stream looks in the database. The words never cross NATS.
- **Not used: `StandingRows`.** It keeps a set of rows in memory on every pod. It needs each row stamped with its write's
  epoch and a change-log keeper in every install, on a table written four times a message, to save one small indexed read.
  The sweep covers a missed message instead.

## What is cut from the design's first draft

- **The decision field.** `answer()` already takes `decisions` and `value`.
- **Splitting the body from the payload.** It waits for encryption and costs the same then. A test that routing, ordering
  and audit never read the words keeps it possible.
- **`recipient_customer_id`.** Added later, an empty value means "the request's own customer", which is true of every row
  written until then. Nothing is lost by waiting.

## How it works after

1. A request and its delivery rows are written together, as today, and the collection tells every pod.
2. A pod holding a stream for that recipient claims the next row in order. A pod without one leaves it alone. Today it
   claims and releases, which moves the row to the back of the queue.
3. The row stays `claimed` until the receiver confirms, and then becomes `sent`. Each claim raises the row's hand-over
   number, and a confirmation with an old number is refused.
4. A claim not confirmed in 30 seconds may be claimed again by any pod. No pod has to be declared dead.
5. When one is confirmed, the next in that conversation is handed over.

Only the built-in stream works this way. An app's own channel keeps today's path, listing and index, unchanged.

## Chunks

### Chunk 01: records and order

**Type:** code

**Deliverables:**

- Migration v006, additive, on deliveries: `conversation_id`, `handover` (0), `confirm_by` (null), and a partial index over
  waiting rows by recipient and recorded time. Rows already there are left without a conversation, and go out in recorded
  order without waiting for each other, as they did. Filling them was planned and dropped: pods not yet upgraded go on
  writing such rows during the deploy, so the code has to deliver them anyway, and filling them is a join over the table.
- Both stores (memory and collection) gain `ready_deliveries`: one recipient's rows that may be handed over now, in
  recorded order, holding a row back while an earlier one in the same conversation waits or is out.
- The broker claims with a confirmation time, takes over a lapsed claim, and records a confirmation.

**Done when:** both stores pass one shared set of tests; the migration runs over a populated v005 schema, and twice; the
index-plan test passes on PostgreSQL and YugabyteDB; a released row keeps its place.

### Chunk 02: delivery from any pod, confirmed

**Type:** code · **Exposed API:** the request stream's HTTP door

**Deliverables:**

- `DeliverySender` and `StreamChannel` as in "How it works after". Each open stream looks when it opens, when a row for it
  changes, and every 30 seconds.
- The deliveries collection tells its listeners a changed row's `status`, so a pod does not look for its own claim.
- The stream door: `POST .../received` with the event's `delivery_id` and hand-over number. A receiver says it confirms when it opens
  the stream. One that does not say so is marked `sent` on push, as today, because a receiver already installed on
  someone's machine is updated on its own schedule.
- `packages/mcp/src/threetears/mcp/channel.py` confirms after handing a message to its client, and drops a repeat it has
  already handed over.

**Done when:** two pods in one test deliver across; a claim lapses and is delivered again; an old confirmation is refused;
NATS stopped and started loses nothing; a full queue drops nothing, because an unconfirmed row comes back.

### Chunk 03: answers that wait for the asker

**Type:** code

**Deliverables:**

- When a request an agent asked is answered, settles or runs out, what the asker is told is recorded as an ordinary
  message to it, in the same transaction as that change, including inside a caller's own (`within=`). No table of its own:
  it is claimed, ordered, confirmed and read exactly as any other message.
- Each answer is its own message, so two quick answers are two messages and neither is lost.
- The app says which askers this is for. The default is none, so an app whose own channel carries answers sees no change.

**Done when:** an answer given while the asker is away arrives on its return; a rolled-back caller transaction leaves no
notice; two quick answers both reach the asker; a crash right after the answer is stored loses nothing.

### Chunk 04: proof, docs, review

**Type:** cumulative-final

**Deliverables:**

- One integration test with two real processes, NATS and a real database. It kills the pod that recorded, the pod
  holding the stream and the receiver before it confirms, cuts NATS and brings it back, and counts what arrived.
- A test that routing, ordering and audit never read a request's words.
- `docs/conversation-requests-design.md`, the package README, the changelog fragment and a consumer note.

**Done when:** every line under "Goals" has been seen in that test, and `./scripts/check-all.sh --boundary` passes.

## Who is affected

- **An app that uses the stream** gets ordered, confirmed delivery at once, cross-pod delivery by handing the sender its
  collection registry, and stored answers by naming the askers.
- **An app that implements `RequestStore` itself** has new methods to write. None is known.
- **The family version** takes a minor bump. The release itself is the owner's call.

## Not in this step

These come with the service in step 2: queues shared by several agents, topics, checking an agent's owner, the directory,
sessions and the connector. This step leaves room for both kinds of inbox. A topic is one row per agent and works with it
unchanged. A queue is one row several agents may claim, which the claim already settles, and step 2 adds who may.

## Verification

Each chunk runs its own package's tests through `./scripts/test.sh`, and the integration tests through
`./scripts/test-integration.sh`. The full run is once, in chunk 04. An independent review follows each chunk.
