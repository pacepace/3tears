# Conversation Requests: One System for Approvals, Questions and Messages

**Status:** Ruled -- drafted 2026-11-24 from the owner's rulings of the same day, which §2
records as binding. Requirements and design in one document. A later change to a ruling is
recorded here and carried into the code. Amended the same day (R10, D19-D24): a request's life
after it settles -- changing details, reopening and revising, closing -- listing by addressee, and
an answer's app details (R2's "plus app details", which the first cut left out), found missing when
the first app (an asks table, §8.2) moved onto it.

**Where it lives:** `packages/conversations`, module `threetears.conversations.requests`. It is not
a new package (ruling R1). Small pieces sit in `agent/tools`, `nats`, `langgraph` and
`agent/audit` (§9).

## Summary

An agent stops to ask someone something in three ways today. It pauses a turn until a person
approves a tool call. It asks a question and waits for the answer. It tells someone something and
wants to know the message arrived. Each consumer built these on its own: a hub broker with one
pending row per paused conversation, an app with its own asks table and a yolo switch, an app with
held calls and an exactly-once answer ledger. They differ in shape and agree in substance.

This design makes them **one record**: a *request*, kind `approval`, `question` or `message`,
addressed to people, agents, groups or holders of a right. A library in `conversations` records
it, delivers it once to each addressee, takes answers from those allowed to give them, lets a
pluggable *policy* decide when it is settled, and hands back a *resume directive*. The consumer's
own LangGraph graph resumes with `Command(resume=...)`. The library never runs a tool and never
touches a checkpoint.

The payload uses LangChain's stock human-in-the-loop (HITL) shapes: the `action_requests` /
`review_configs` request and the `approve` / `edit` / `reject` / `respond` decisions. A tool gate is
the stock `HumanInTheLoopMiddleware`. Questions and messages extend around that shape; they do not
replace it.

Each consumer runs the library in its own process, against its own database, through 3tears
collections. The hub runs the same library behind the NATS subjects it already serves.

---

## 1. Terms

- **Request:** one thing asked of one or more addressees. Kind `approval`, `question` or `message`.
- **Addressee:** who the request is for, written as an address: `user:<id>`, `agent:<id>`,
  `group:<id>` (an ACL group) or `right:<action>@<namespace>` (anyone holding that action there).
- **Recipient:** one person or agent the request was delivered to. A `group:` address expands to
  recipients when the request is sent; a `right:` address has no fixed recipients.
- **Answer:** one recipient's reply: decisions for an approval, a value for a question.
- **Policy:** the object that reads the answers so far and says whether the request is settled,
  and how.
- **Resume directive:** what the consumer passes to `Command(resume=...)`, keyed by interrupt id.
- **Held call:** an approval that stores a tool call whole, so the call can run once after
  approval with no paused turn.
- **Yolo:** a per-conversation switch that auto-approves gates the tool lets yolo skip.

## 2. The owner's rulings (binding)

**R1. Where it lives.** The broker becomes a library in `packages/conversations`: the request
collections and their migration, record / resolve / withdraw / expire, reading typed yes/no
answers, and audit. Each consumer runs it in its own process against its own database. The hub
runs the same library and keeps serving it over the existing NATS subjects
(`hub.approval.record`, `hub.approval.resolve`), whose bodies widen. A withdraw subject and an
event subject are added.

**R2. The record.** One request; kind `approval | question | message`. The payload uses LangChain's
stock HITL request and decision shapes wherever they fit; question and message extend around it,
with `answer_shape` covering `yes_no`, `choose_one`, `text`, `pick` (plus app details) and
`approve_reject` (with optional `edit`), and `details` (the app's own answer, D24). Fields: `to`, `policy`, `allow_agent_approvers`,
`expires_at`, `on_timeout`, `conversation_id`, `interrupt_id`, asker, app `details`. Keyed
`(customer_id, request_id)`. An answers child table and a per-addressee delivery ledger
(delivered, then read; exactly-once claim / sent / release). Groups expand when the request is
sent, and the expansion is recorded.

**R3. Policies are pluggable.** A small policy object in a registry decides settled, approved or
denied from the answers so far. Built in: `any` (the default), `all`, `n_of`. One "no" vetoes an
approval under every policy. For questions, `any` takes the first answer; `all` and `n_of` return
every answer. A new paradigm is a registered class.

**R4. Who may answer.** Approvals: people; agents only when the request sets
`allow_agent_approvers`. An agent never approves its own request. Questions: any addressee, person
or agent. Every answer is checked against the address it fills. The approver's identity is proved
by a verifier: the hub keeps its minted approval assertion and refuses the paused agent's own
per-turn assertion; an in-process consumer plugs in its own session identity.

**R5. Yolo is a 3tears setting.** A per-tool rule (always ask, never ask, ask unless yolo), a
per-conversation switch stored with the conversation, an auto-approval still recorded and audited
as auto-approved by yolo with who turned yolo on, and a request an app marks never skippable.

**R6. Messages** take no answer; delivered and read are recorded where a channel can tell.

**R7. Held calls.** A request flag that stores the call whole. On approval the consumer's own tool
runner runs it at most once, through a callback; the result is posted back to the conversation. It
can be declined only once stale, and it expires. Nothing pauses.

**R8. Audit.** `security.request.created`, `.answered`, `.approved`, `.denied`, `.expired`,
`.withdrawn`, each carrying the kind and whether yolo auto-approved it. The old
`security.exploit.approval.*` names are emitted alongside for one release.
`security.tool.approver.*` stays. The stale `exploit.approve` docstrings are fixed.

**R9. Hard constraint: LangGraph is not bypassed.** Every in-turn pause is LangGraph `interrupt()`,
with the stock `HumanInTheLoopMiddleware` for tool gates. The library never runs a tool, never
touches a checkpoint, never adds graph nodes or channels. It returns a resume directive; the
consumer's graph runs `Command(resume=...)` by interrupt id on its checkpointer
(`ThreeTierCheckpointSaver` in production). Timeouts resolve through the same resolve, driven by
scheduled-jobs. `requires_confirmation` gains an optional rule reference and stays backward
compatible. `render_interrupt_prompt` / `detect_interrupt` learn the request payload, and pending
interrupts are reported with their ids.

**R10. A request lives on after it settles** (owner, 2026-11-24, when samhla's review asks moved
over and the first draft could not hold them). Generic, for every consumer: (1) the app's details
change after recording, under the same CAS guard; (2) an addressee revises and reopens a settled
request, an answerer replacing their answer included; (3) an authorised party marks a request done
or closed with an outcome, kept apart from settling; (4) `addressed_to(customer_id, address,
statuses)` on the store protocol and both stores.

## 3. Design decisions taken here

Each is a consequence of the rulings, or a gap they left that had to be closed to build.

**D1. One row per request, not per conversation.** The hub's table holds one row per paused
conversation and deletes it on resolve, so it has no history and two pauses collide. Here a request
is its own row and keeps its final status. A conversation can hold several open requests, each
bound to its own interrupt id.

**D2. A request carries its HITL payload whole.** `payload` is the stock `HITLRequest`
(`action_requests`, `review_configs`) for an approval, unchanged, so the interrupt value, the record
and the rendered prompt are one object. A question or message adds a `request` block beside it
(§5.2), never inside the stock keys.

**D3. Multi-action approvals are decided per action.** One HITL interrupt can gate several tool
calls; LangChain expects one decision per action, in order. An answer to an approval is a
`decisions` list of that length. The policy settles each action on its own: any `reject` vetoes that
action; enough approvals settle it. The request is settled when every action is. Final status:
`approved` (all approved), `denied` (all rejected) or `partial`.

**D4. `edit` needs a single approver.** Under a policy that counts more than one approval, an edit by
the last approver would run arguments the others never saw. So `edit` is accepted only when the
policy's quorum is one (`any`, or `n_of` with `n=1`); otherwise it is refused as
`edit_needs_single_approver`. `respond` counts as an approval of a question-shaped tool.

**D5. `all` needs countable recipients.** `all` means every recipient. A `right:` address has no
fixed recipient list, so a request under `all` that names a `right:` address is refused at record
time. `n_of` works with any address.

**D6. Resume directives.** For an HITL payload: `{interrupt_id: {"decisions": [...]}}`, exactly what
the stock middleware reads. For a question or message paused with a plain `interrupt(payload)`:
`{interrupt_id: {"request_id", "status", "answers": [...]}}` (`any` gives one answer). Without an
interrupt id (an older consumer) the directive is the bare value, as the hub resolves today.

**D7. A question through the stock middleware.** An "ask the person" tool is gated with
`allowed_decisions=["respond"]`; the answer becomes a `respond` decision whose `message` is the
rendered answer, and the middleware returns it as the tool's result. No custom node is needed.

**D8. Yolo runs through the middleware's own `when` predicate.** `InterruptOnConfig.when` is the
stock hook that decides whether a call interrupts. `interrupt_on_for(tools, ...)` builds the
`interrupt_on` map from each tool's rule; for an `ask_unless_yolo` tool with yolo on and a request
not marked never-skippable, `when` returns `False` and notes the call on a `YoloLedger`. `when` is
synchronous, so the ledger is flushed by the consumer after the turn: `broker.record_auto_approved`
writes each noted call as a request with status `approved`, `auto_approved=True` and `yolo_by`, and
audits it. A gate that the consumer never flushes is still skipped, and the gap is visible in the
ledger.

**D9. Where yolo is stored.** Two nullable columns on `conversations`: `yolo_by TEXT` (the address
that turned it on) and `yolo_since TIMESTAMPTZ`, set together or not at all (a CHECK). Off is both
NULL. One column pair answers both "is it on" and "who turned it on".

**D10. Storage scope.** The request tables are a migration package of their own,
`conversation_requests`, registered with `register_requests(runner, scope=...)`. An app puts it in
its agent schema; the hub puts it in its platform schema. It does not depend on the
`conversations` table: the hub's platform schema has none. `conversation_id` is a plain column.

**D11. A store protocol under the broker.** The broker talks to a `RequestStore` protocol. Two
implementations ship: `CollectionRequestStore` over three `SchemaBackedCollection`s (the production
tier, CAS-fenced on `date_updated`; `get` reloads the row from L3, because every broker decision starts
from it and another process's write may have left this process's L1 copy stale; a save stamps its own `date_updated`, so the store reads the new
version back off the saved entity; the answers table inserts with a plain `INSERT`, so its primary
key refuses an answerer's second answer), and `MemoryRequestStore` (the in-memory tier, for tests
and single-process tools). Every state change is a compare-and-set against the row's version, so two
answerers or two workers race correctly in both.

**D12. Address checks are pluggable too.** `AddressResolver` expands a `group:` address and says
whether an answerer fills an address. `AclAddressResolver` does it with `agent/acl`: group
membership through the ACL membership loader, `right:` through `evaluate_decision`. A consumer
without ACL tables uses `StaticAddressResolver` (fixed groups and rights).

**D13. Answerer identity is a verifier.** `AnswererVerifier.verify(proof, request)` returns an
`Answerer` (kind `user` or `agent`, id, and how it was proved) or refuses. `SessionVerifier` trusts
the caller's in-process session. The hub implements the protocol with its approval assertion
(issuer pinned, 120 s, bound to agent and conversation), which is what refuses the paused agent's
per-turn assertion. The broker also refuses, whatever the verifier says, any agent answering its
own approval.

**D14. Typed yes/no.** `read_yes_no(text)`: a reply of only approve words gives yes, of only deny words
gives no, and anything else gives `None` (unclear; nothing changes and the person is asked again).
Politeness is allowed beside them. Any other word is not: "don't run it" and "yes, if the tests pass"
each hold an approve word and approve nothing. It is used for `yes_no` questions and for a typed
reply to an approval.

**D15. Delivery is a ledger row per recipient.** States: `pending` -> `claimed` ->
`sent` -> `read`; `release` returns `claimed` to `pending`. A claim is a CAS on a `pending` row and
stamps `claimed_by` (the worker), so one sender has a copy at a time. On the built-in stream a receiver may
confirm: its claim lapses at `confirm_by`, any pod may then claim the copy again, and the receiver drops a repeat. That is
at least once on the wire and once to the reader (section 6.2). `reopen_claims_of(dead_workers)` returns a dead worker's unsent
claims to `pending`. A message is settled (`sent`) once recorded; its rows go on to `read` when a
channel reports it.

**D16. Held calls are the consumer's to run.** A held call is an approval with `held=True` whose
`payload` holds the whole call and whose `made_against` holds the value the call would replace.
`approve_held` stamps the request `approved` with a CAS first, then calls the consumer's
`HeldCallRunner.run(request)` exactly once; a second approval finds the stamp and does nothing. No
un-stamp: a run that failed may still have had effects. The runner's result is posted back through
`HeldCallRunner.post_result`. Staleness is read through `HeldCallRunner.is_stale(request)`; a stale
held call may only be declined. It expires at `expires_at`.

**D17. Timeouts.** `expires_at` with `on_timeout` = `deny` (the default for approvals), `expire`
(the default for questions and messages) or `approve` (only when the request is not an approval
needing a person; refused otherwise). Expiry runs the same resolve path, so the consumer gets a
resume directive and audit fires. Scheduled-jobs drives it: `expiry_dispatch(broker)` is the
dispatch callback for kind `conversation_request.expire`, and `broker.expire_due(now)` sweeps every
request past its time (for consumers without scheduled-jobs).

**D18. Audit events.** Built in one place, `requests/audit.py`, sent to an `AuditSink` (the default
publishes with `publish_audit`). `details` keys: `request_id`, `kind`, `auto_approved`, `status`,
`conversation_id`, `tool_names`, `decision`, `decided_by`, `yolo_by`. During the transition, an
approval event is also emitted under the old name (`security.exploit.approval.requested` /
`.approved` / `.denied`), one per gated tool as the hub does.

**D19. Details change; nothing else of the record does.** `details` is the one stored field the
app may change after recording (`broker.update_details(customer_id, request_id, changes, by=)`):
`changes` is merged in, a key set to `None` removed, under the same CAS on `date_updated` as every
other change, retried on a lost race. The broker does not decide who may change them: they are the
app's fields, so the app's own rule applies. A sort or pin order is such a field: it means something
only to the app's list, so it lives in `details`, not in a column of its own. The question's words,
the payload, the addressees and the shape stay as recorded: the payload is what an interrupt
carried, and an answer was given to those words.

**D20. Reopen in place, under a new revision.** Chosen over a new request linked to the old one:
an app's id for a request (an ask's slug, an interrupt) must keep naming it, and a linked chain
would make every reader follow `reopens` to find the live one. So a request carries `revision`
(0 when recorded). `broker.reopen(customer_id, request_id, proof)` puts a settled question back to
`pending` with `revision + 1` and no outcome; every addressee answers again; the policy reads only
the current revision's answers. Answers are still never rewritten: an answer names the revision it
answers, the one-answer-per-answerer key is per revision (`answer_id_for(request, answerer,
revision)`, unchanged for revision 0), and the old answers stay readable as history.
`broker.revise(...)` is an answerer replacing their answer: reopen if settled, then answer. Who answers, what
with and the deadline are checked before the reopen, so a refused, ambiguous or late revision leaves the old answer standing.
Who: an addressee (it fills an address), never the asker; for questions only. A question that came to an inbox is
reopened by the agent that has it, naming its hand-over number (section 6.2): working the inbox is not enough. An approval is
final: its decision may already have run a tool, and a held call ran once. A message takes no
answer to reopen (`not_reopenable` for both). A reopened request resumes nothing when it settles
again (`resume_value` returns `None` for `revision > 0`): its paused turn resumed the first time,
and a second `Command(resume=...)` would replay it. The consumer reads the new outcome instead.

**D21. Closed is apart from settled.** `broker.close(customer_id, request_id, proof, note=)`
stamps `closed_by`, `date_closed` and `close_note` and leaves `status` and `outcome` as they were:
"the answer was acted on" is a fact about the app's work, not about the answer. Closing again
replaces the stamp. A pending request may be closed when no paused turn waits on it (a notice, a
review item): it then takes no answer (`closed`) and the expiry sweep skips it. A pending request
with an interrupt id is refused (`paused_turn_waits`): it is answered or withdrawn, so the turn is
not left hanging. Who closes: the asker, an addressee, or anyone filling one of the request's
`closers` (a new `NewRequest` field, any address form, checked through the `AddressResolver` like
any address); anyone else is refused (`not_a_party`). A reopen takes a close back.

**D22. Listing by addressee.** `addressed_to(customer_id, address, statuses)` on the store
protocol and both stores (and `broker.addressed_to`) reads the tenant's requests in those statuses
whose recorded recipients include `address`, oldest first. It matches the recorded expansion, so a
person reached through a group finds the request; a `right:` address finds the requests sent to
that right. `address=None` lists the tenant's requests, for an app's "everyone's" view. The
collection store reads L3 with a JSONB containment on `recipients`, uncached like every scan.

**D23. Audit for the new changes.** `security.request.reopened` and `security.request.closed`,
built like the others; every event's details gain `revision` (a count, a structural key of the
family). A details change is logged, not audited: it is the app's data, not a decision.

**D24. An answer carries app details** (R2: "`pick` (plus app details)"). An answer may carry
`details`, the app's own part of it (tiles tapped with a note each, boxes drawn), stored whole with
the answer (answers v002 column `details`) and returned in the outcome; the broker checks nothing in
it. A new answer shape, `details`, is for a question whose answer is entirely the app's: the value
and words are optional, the app checks the details itself, and an answer with none of the three is
refused. A typed shape (`yes_no`, `choose_one`, ...) keeps its check on the value, and details ride
along. `pick`'s fixed choice list (2 to 50) cannot name the tiles of a sheet, which is why the app
form exists: the broker cannot check what only the app knows.

## 4. Data model

Three tables in the `conversation_requests` migration package. Every table is partitioned on
`customer_id`. Timestamps are `TIMESTAMPTZ`.

### 4.1 `conversation_requests`

| Column | Type | Notes |
|---|---|---|
| `customer_id` | UUID | partition; PK part 1 |
| `request_id` | UUID | PK part 2; an app may pass its own (keeps ids, §8.2) |
| `kind` | TEXT | `approval` / `question` / `message` |
| `status` | TEXT | `pending`, `approved`, `denied`, `partial`, `answered`, `sent`, `expired`, `withdrawn`, `stopped` |
| `conversation_id` | UUID NULL | where it was asked |
| `interrupt_id` | TEXT NULL | the LangGraph interrupt it resumes |
| `asker` | TEXT | address of who asked (`agent:<id>` or `user:<id>`) |
| `to_addresses` | JSONB | the addresses as given |
| `recipients` | JSONB | the expansion recorded at send: `[{"address", "via"}]` |
| `policy` | TEXT | registered policy name, default `any` |
| `policy_args` | JSONB | e.g. `{"n": 2}` |
| `allow_agent_approvers` | BOOL | default false |
| `never_skippable` | BOOL | yolo may not skip it |
| `answer_shape` | JSONB | §5.3 |
| `payload` | JSONB | stock HITL request, plus the `request` block |
| `details` | JSONB NULL | the app's own fields |
| `held` | BOOL | a held call (§6.6) |
| `made_against` | JSONB NULL | held call: the value it would replace |
| `outcome` | JSONB NULL | the settled result: decisions or answers |
| `auto_approved` | BOOL | approved by yolo |
| `yolo_by` | TEXT NULL | who turned yolo on, when auto-approved |
| `expires_at` | TIMESTAMPTZ NULL | |
| `on_timeout` | TEXT | `deny` / `expire` / `approve` |
| `settled_by` | TEXT NULL | the address whose answer settled it, or `system:timeout` |
| `date_settled` | TIMESTAMPTZ NULL | |
| `date_created`, `date_updated` | TIMESTAMPTZ | `date_updated` is the CAS fence |
| `revision` | INT | v002; 0 when recorded, bumped by each reopen (D20) |
| `closers` | JSONB | v002; who besides the asker and addressees may close it (D21) |
| `closed_by` | TEXT NULL | v002; who closed it, or NULL while not closed |
| `date_closed` | TIMESTAMPTZ NULL | v002 |
| `close_note` | TEXT NULL | v002; what was done about it |

`details` is the one recorded field that changes after recording (D19).

Indexes: `(customer_id, conversation_id, status)` for "open requests here"; `(status, expires_at)`
for the expiry sweep.

### 4.2 `conversation_request_answers`

PK `(customer_id, request_id, answer_id)`. Columns: `answerer` (address), `answerer_kind`
(`user`/`agent`), `fills` (the address it was accepted under), `proved_by` (verifier tag),
`decisions` JSONB NULL (approval), `value` JSONB NULL (question), `text` TEXT NULL (the typed
words, kept whole), `date_created`, `revision` (v002: the revision it answers), `details` JSONB NULL
(v002: the app's own part of the answer, D24). One recipient
answers each revision of a request once; a second answer from the same answerer to the same
revision is refused (`already_answered`). Answers are never rewritten: a reopen bumps the revision
and the answerer answers again (D20).

### 4.3 `conversation_request_deliveries`

PK `(customer_id, request_id, recipient)`. Columns: `status` (`pending`, `claimed`, `sent`,
`read`, `failed`), `claimed_by` TEXT NULL (worker id), `channel` TEXT NULL, `date_claimed`,
`date_sent`, `date_read`, `failure` TEXT NULL, `date_created`, `date_updated` (CAS fence),
`conversation_id` UUID NULL (the request's, so a recipient's rows are ordered without reading each request), `handover`
INTEGER (how many times it was claimed for a receiver that confirms) and `confirm_by` TIMESTAMPTZ NULL (when such a
claim lapses). A partial index holds the `pending` and `claimed` rows by recipient in recorded order. v007 adds
`taken_by` TEXT NULL (the agent that has an inbox's message) and `recipient_customer_id` UUID NULL (the recipient's
tenant; the request's where it is NULL), `needs_answer` BOOLEAN NULL (whether the request expects one; a row that does not
say is taken to), `attempts` INTEGER NULL (how often it was handed over without being read), `look_at` TIMESTAMPTZ NULL
(when silence about it is next looked at), `told` TEXT NULL (what its asker was last told of it), and the indexes
those need. On requests it adds
`asker_inbox` TEXT NULL (the inbox the asker spoke as).
`right:` recipients get one row per address, since the holders are not enumerable; the channel
that serves it decides who sees it.

## 5. Shapes

### 5.1 Addresses

`user:<uuid>`, `agent:<uuid>`, `group:<uuid>`, `right:<action>@<namespace name>`. Parsed by
`Address.parse`; anything else is refused when recorded. The default for a tool gate is
`right:tool.approve@<the tool's namespace>`, the hub's rule today.

### 5.2 Payload

An approval's payload is the stock `HITLRequest`:

```json
{"action_requests": [{"name": "send_mail", "args": {"to": "..."}, "description": "..."}],
 "review_configs": [{"action_name": "send_mail", "allowed_decisions": ["approve", "reject"]}],
 "request": {"request_id": "...", "kind": "approval", "to": ["right:tool.approve@tools.mail.1"]}}
```

A question or message carries an empty `action_requests` and the `request` block:

```json
{"action_requests": [], "review_configs": [],
 "request": {"request_id": "...", "kind": "question", "text": "Which sheet next?",
             "answer_shape": {"type": "choose_one", "choices": ["A", "B"]}, "to": ["user:..."]}}
```

Stock code that reads `action_requests` sees nothing to approve; `render_interrupt_prompt` reads
the `request` block and renders the question.

### 5.3 Answer shapes

`{"type": ...}` plus its fields: `approve_reject` (`allowed_decisions`, default approve/reject;
`edit`/`respond` when the review config allows them), `yes_no`, `choose_one` (`choices`, 2 to
50), `text` (`max_length`), `pick` (`options`, `min`, `max`), and `details` for an app's own
extension (tile sheets, boxed areas). The broker checks an answer against its shape before it is
stored. The `details` *type* is a question answered entirely in the app's own form, carried in the
answer's `details` and checked by the app (D24); any answer may carry such details beside its value.

## 6. Flows

### 6.1 Record

1. The consumer pauses (the stock middleware calls `interrupt(hitl_request)`), or decides to ask
   or tell without pausing.
2. It calls `broker.record(NewRequest(...))` with the payload, addresses, policy and expiry. In a
   graph it records after the turn ends paused, with the interrupt id from
   `detect_interrupts(graph, config)`; the hub records when the agent calls `hub.approval.record`.
3. The broker checks the addresses and policy (D5), expands `group:` addresses into recipients and
   records the expansion, writes the request and one delivery row per recipient, and audits
   `security.request.created` (plus the legacy `.requested` for approvals).
4. If yolo applies (D8) the request is written already `approved`, `auto_approved=True`.

### 6.2 Deliver

A channel worker calls `broker.claim_delivery(request, recipient, worker)`; only one wins. It
sends, then `mark_sent` or, on failure, `release_delivery`. A worker sweep calls
`reopen_claims_of(dead_workers)`. A channel that can see reads calls `mark_read`.

The broker announces each step to its listeners (`requests.delivery.RequestEvent`: `recorded` with
its delivery rows, `answered`, `settled`, `withdrawn`, `expired`); a listener that raises is
contained. `DeliverySender` is that worker as a listener: on `recorded` it claims each pending row,
sends it through the channel routed for the recipient (by exact address, then by address kind), and
records `mark_sent(channel=...)`; nobody there or a failed send releases the row for
`DeliverySender.sweep` (it reads `RequestStore.pending_deliveries`), and a channel's
`DeliveryRefused` marks it failed. A channel may also take a message and hold it for its recipient to
read later (a chat agent reads other agents' notes at the start of its next turn): its send returns
true, the row stays `sent`, and `broker.unread(customer, recipient)` (`RequestStore.unread_deliveries`)
is that recipient's inbox, each row with its request; `mark_read` takes one out. A request settled before its row went is not sent. An agent
that asked gets a `Notice` through its own channel when its request is answered or settles. That
notice is live only, unless the app names the asker in `RequestBroker(stores_notices_for=...)`: what it is
told is then a message recorded in the answer's own transaction, delivered as any other, so an asker who was
away finds it on return. A channel is a class with `name`, `send` and `notify`, registered by name with `register_channel`
like a policy. The built-in `StreamChannel` pushes to an agent that follows its own event stream:
`requests.stream.stream_app` is its HTTP door (server-sent events; `POST .../received` confirms one,
`POST .../read` calls `mark_read`), behind the app's own key check. A Claude Code
session follows the stream through `threetears-mcp channel` (3tears-mcp's stdio channel bridge),
which turns each event into one `notifications/claude/channel`.

#### The stream across pods

Any number of pods may serve the stream. What holds then:

- **The pod holding the recipient's stream delivers.** It alone claims that recipient's rows. A pod without the
  stream leaves them `pending` and where they are in line.
- **It is told by the collection.** Every write of a delivery row already tells every pod which row changed, and its key
  names the recipient. `sender.follow_rows(registry)` has the stream look when one of its rows changes. The message
  carries the row's key and status, never words. An open stream also looks as it opens and every 30 seconds, so a lost
  message, or NATS being down altogether, costs time and never a delivery.
- **The receiver confirms.** One that opens the stream with `X-Confirm-Receipt: yes` gets a `delivery_id` and a
  `handover` number with each event, and posts both to `.../received`. The row is `claimed` until then, and `sent` after. A
  claim not confirmed in 30 seconds may be taken by any pod, under the next hand-over number, and a confirmation
  with an old number is refused (409). A receiver may so be given a message twice: it drops the repeat and confirms it
  (for an inbox's message, see below what a repeat is).
  One that does not ask to confirm has each row marked `sent` as it is pushed.
- **A conversation goes in order, one at a time.** The next message of a conversation waits until the one before it is
  sent or has failed. A claim that waits for no confirmation, such as one left by a pod that died before it ran this
  version, holds nothing back. Messages of different conversations, or of none, do not wait for each other. Order is by the time the
  recording pod stamped, so two pods' clocks decide between messages recorded at nearly the same moment.
- **A key gets its own tenant's deliveries.** An address known in two tenants has two streams, one for each.
- **A delivery nobody confirms is logged** each time it is handed over again, at WARNING, with the request, the recipient
  and the count. It is found again at the stream's next look, so it may wait up to 30 seconds past its lapse.
- **A stored notice has no audit event of its own.** The answer, settlement or expiry it tells of has one.
- **An app's own channel is not changed by any of this.** It is sent to, released and swept as above.

#### Inboxes several agents work

An inbox is a `right:` address that the app says is one. Each message sent to it goes to one of the agents working it.
An app turns this on with `RequestBroker(inboxes=...)`, an `Inboxes` of its own. Without it, nothing below applies.

- **The app is asked each time**, never once at connection: which inboxes an agent works, whether it may take and answer
  there (its owner included), and whether it is gone. It is asked at each look, at each hand-over, and at each read and
  answer. An answer it cannot give must be an error, never a "no": a "no" takes the agent's messages away.
- **An agent's stream follows its inboxes too.** They are read again at each look, so joining or leaving one needs no
  reconnect. A stream must have proved its tenant (`follow(customer_id=...)`, which `stream_app` does).
- **One agent takes a message, on one of its streams.** The row's `taken_by` names it. It is never given a message it sent.
- **An agent is given an inbox's next question once it has read the last**, so the next goes to an agent that is free.
  `DeliverySender(inbox_unread=...)` lets it have more. A receiver that never says it has read gets no more. The
  number is a target: two streams of one agent that look at the same moment may each take one.
- **Messages that expect no answer are counted apart**, 20 by default (`inbox_unread_messages`), and never hold back a
  question: an idle agent is not woken by one, and may leave it unread for long. One that waits in front of a question in its
  conversation is taken with the questions, whatever the agent has unread, so the order holds.
- **A conversation stays with the agent that last had a message of it**, while that one is there and works the inbox.
- **What an agent had not read goes back when it is gone or has left the inbox**, in order. The next of the inbox's agents to
  look gives it back; an app that wants it at once calls `broker.give_back(customer_id, inbox)`. A slow agent keeps what it has.
- **Confirming, reading and answering name the copy and its hand-over number.** An event from an inbox carries `inbox`, `to`
  and `handover`. The confirmation and the read send back `to` and `handover`, and `broker.answer` takes `handover`. An
  old number is refused, so an agent that lost a message cannot finish it.
- **An answer and the reading of its message are one write**, in the caller's transaction when there is one, with the
  asker's notice. If the message went back meanwhile, nothing is stored. If the answer is refused or rolled back, the
  message is unread as before, and goes back if its agent goes. A read message never goes back.
- **A message handed to the same agent again keeps its number.** Its confirmation was lost, and it drops the repeat, so the
  number it has must still do.
- **A message that went back and came again has a new number, and is not a repeat**, even for the agent that had it. A
  receiver takes it in place of the one it had: a repeat is the same `delivery_id`, `to` and `handover`.
- **A copy sent to one agent because it works an inbox** is checked as it is handed over, and fails if the agent has left.
- **An inbox's request is closed by its asker, by the agent that has it, or by a person who works the inbox.** An agent names its
  hand-over number (`broker.close(handover=...)`), as it does to answer. Working the inbox is not enough.
- **A message can go to every agent instead** (`NewRequest(to_each=True)`): each agent that works the inbox when it is
  recorded gets a copy of its own, the sender left out (`Inboxes.agents_of`).
- **Whoever sent a waiting message must still be allowed to** (`Inboxes.may_send`), asked as it is handed over. If not, the
  copy fails and its asker is told in the same write, by a notice with `event` `failed` and the reason in `failure`. The
  request stays open. An answer is never asked about: it needs no right to go back.
- **Taking a message from an inbox, and one failing this way, are audit events**: `security.request.taken` and `.failed`.
- **An agent may ask as an inbox it works** (`NewRequest(asker_inbox=...)`). A stored notice goes to the agent, or to the
  inbox once the agent works it no more.

#### What becomes of a question short of its answer

- **The question stays open, and its asker is told.** The agent that has it, or its connector, calls
  `broker.report(...)`: `progress`, or how the turn that had it ended (`turn_stopped`, `turn_failed`, `turn_ended`). The same end said
  twice is told once.
- **Silence is looked at on a schedule** (`broker.look_at_silent`), with `waiting_after` and `stuck_after` on the broker. The asker
  hears once for each reason that it waits, and once that its reader is stuck. If it is read after that, they hear that it landed.
  A notice whose reader works the inbox no more goes to the inbox.
- **A message handed over `max_handovers` times without being read has failed.** Its asker is told, and the next one moves on.
- **The app can hold a message back** (`Inboxes.holds_back`): it waits in its place, and `broker.nudge` has the streams look again.
- **`broker.stop` ends a request because somebody in charge says so.** `broker.take_back` is its asker's, and answers `taken_back`, `landed`
  or `unknown`. `broker.hand_on` gives it to another agent of the inbox, under a new number.
- **Each delivered body says** whether it `wakes` an idle agent, when it was sent (`sent_at`), and whether its work
  `may_have_started`, as it was handed over before.

### 6.3 Answer and resolve

1. A reply arrives: a button press, a structured decision, or typed words.
2. The consumer proves the answerer (`AnswererVerifier`) and calls
   `broker.answer(request_id, answerer, decisions=... | value=... | text=...)`. Typed words go
   through `read_yes_no`; ambiguous words change nothing and say so.
3. The broker checks: the request is pending and unexpired; the answerer fills an address
   (`AddressResolver`); for an approval the answerer is a person, or an agent with
   `allow_agent_approvers`, and never the asker; the answer fits the shape; the answerer has not
   answered already.
4. The answer is stored, `security.request.answered` fires, and the policy reads every answer.
5. If settled, the request is CAS-stamped with its final status and outcome; the approval events
   fire; the result carries the resume directive.
6. The consumer runs `graph.ainvoke(Command(resume=directive), config)` on its own graph.

### 6.4 Resume

The library's part ends at the directive. `create_agent` with the stock middleware and any
checkpointer resumes from it, runs the approved tool, and the history reloads from the
checkpointer. The integration test holds this end to end.

### 6.5 Message

`kind="message"`, no answer shape. Recorded `sent` at once (nothing to settle); deliveries go
`pending` -> `sent` -> `read`. `broker.answer` on a message is refused (`no_answer_expected`).

### 6.6 Held call

1. Record with `held=True`, the whole call in `payload.action_requests[0]`, and `made_against`.
   Nothing pauses; the turn ends normally and tells the person the call is waiting.
2. On an approving answer, the broker stamps the request `approved` (CAS), then calls
   `runner.run(request)` once, then `runner.post_result(request, result)`.
3. Once the call is stale (the value it would replace has changed since it was held, read through
   `runner.is_stale`), it may only be declined: an approval is refused (`stale_call`). A fresh held
   call may be approved or declined, or left to expire.
4. A runner exception after the stamp is reported, never retried.

### 6.7 Yolo

`set_yolo(conversation, by)` / `clear_yolo(conversation)` on `Conversation`. The rule on a tool:
`ConfirmationRule(ask="always" | "never" | "unless_yolo", to=..., policy=..., never_skippable=...)`.
`requires_confirmation=True` with no rule means `always`, as today.

### 6.8 Timeout

Scheduled-jobs fires `conversation_request.expire` at `expires_at`; the callback calls
`broker.expire(customer_id, request_id)`, which applies `on_timeout` through the resolve path:
`deny` gives a `denied` approval and a reject directive, `expire` an `expired` request and a
directive with status `expired`, `approve` an approved non-approval request.

### 6.9 Withdraw

The asker (or the consumer on its behalf) calls `broker.withdraw`. A pending request becomes
`withdrawn`; its unsent deliveries are released; `security.request.withdrawn` fires. The NATS
subject `hub.request.withdraw` carries it for the hub.

## 7. NATS

- `hub.approval.record` and `hub.approval.resolve` keep their names. Their bodies widen to
  `RequestRecordBody` / `RequestResolveBody` (tolerant readers: every old field still reads, new
  ones are optional). The resolve reply adds `request_id` and `status` values from §4.1.
- `hub.request.withdraw` (new, point): the asking agent withdraws its own request.
- `hub.request.events` (new, fan-out): the hub publishes `RequestEventBody` on every state change
  so channels can update a card.
- Permissions, added with the first consumer site: the agent pod publishes `withdraw`; the hub
  subscribes to it and publishes `events`; the channel adapter subscribes to `events`.

## 8. Migration paths

### 8.1 A hub-style broker (one row per paused conversation)

1. Register `register_requests(runner, scope=MigrationScope.PLATFORM)`.
2. A one-off data migration copies each `approval_pending` row to one request: `request_id` new,
   `kind='approval'`, `status='pending'`, `asker=agent:<agent_id>`, `to` =
   `right:tool.approve@<each tool namespace>`, `payload.action_requests` from `tool_names`,
   `interrupt_id` as stored (NULL today), `payload.request.prompt` from `prompt`. Deliveries are
   not created: the pause was already shown.
3. The record responder calls `broker.record`; resolve calls `broker.answer` with the typed reply
   or requested decisions; the verifier is the approval assertion. The reply status maps:
   settled -> `resume`, no pending request -> `not_pending`, ambiguous -> `ambiguous`, refused
   answerer -> `unauthorized`.
4. `approval_pending` stays readable for one release, then drops.

### 8.2 An app with its own asks table (samhla-style)

Each ask becomes a request with the **same id**: a slug id maps to `uuid5(NAMESPACE_URL,
"ask:<slug>")`, and the slug stays in `details.ask_id`. `kind` maps `yes_no` -> question/`yes_no`,
`choose_one` -> question/`choose_one`, `text` -> question/`text`, `pick_tiles` ->
question/`pick` with the sheet in `details`, `mark_areas` -> question with
`answer_shape.details`. Statuses: `open` -> `pending`, `answered` -> `answered`, `done` -> closed
(D21) with the outcome as `close_note`, whatever the status (an ask can be done while still open).
The app's own fields (title, the sheet, the order and pin) are `details`, changed through
`update_details` (D19). The in-person rule (only the reviewer, never an agent for them) is
`to=user:<reviewer>`: an agent never fills a person's address. Reopen and "answer again" are
`reopen` / `revise` in place, so the ask keeps its id (D20); "anyone in the tenant may mark it
done" is a `closers` address the app's resolver fills for the tenant (D21). The /review list is
`addressed_to(tenant, user:<reviewer>, statuses)` (D22). The
`conversations.yolo` boolean maps to `yolo_by=user:<owner>`, `yolo_since=now()`. `confirm()` stays the
app's own `interrupt` (no graph change), records its pause as an approval, notes a yolo skip on a
`YoloLedger` and writes it after the turn with `record_auto_approved`; `ask_owner` stays an
`interrupt` with a question payload.

### 8.3 metallm-style project asks and held calls

`project_asks` rows map to questions: `to_kind`/`to_id` -> `agent:`/`user:` address, `question` ->
`request.text`, `answer_message_id` -> `details.answer_message_id`, `claimed_by`/`date_sent` ->
the delivery row's `claimed_by`/`date_sent` (one row per addressee, which is what the ledger
generalises). `reopen_unsent_answers_of` -> `reopen_claims_of`. Held calls in `turn_ledger` map to
`held=True` approvals: `proposal.call` -> `payload.action_requests[0]`, `made_against` ->
`made_against`, `expires_at` -> `expires_at`, `decision` -> status (`approve` -> `approved`,
`reject` -> `denied`, `withdrawn`, `expired`; `replaced` -> `withdrawn` with
`details.replaced_by`). `apply_held` is the app's `HeldCallRunner.run`. The target key and the
"one open call per target" rule stay app logic over `details.target`.

## 9. The small pieces outside `conversations`

- **interfaces:** `threetears.interfaces.confirmation` holds `AskMode` and `ConfirmationRule`, pure
  data. A tool package declares a rule without taking the broker's dependencies, and the broker reads
  it without taking the tool package's.
- **agent/tools:** `TearsTool.confirmation: ConfirmationRule | None = None`. `requires_confirmation`
  is unchanged; a tool with a rule is gated by the rule. The LangChain adapter carries the rule as it
  carries the flag. `confirmation_rule_for(tool)` (in `conversations.requests`) reads both.
- **nats:** `hub_request_withdraw` and `hub_request_events` subjects; the `exploit.approve`
  docstrings corrected to `tool.approve`. Their grants come with the first consumer that publishes or
  subscribes: the grant gate refuses a grant with no site in code.
- **langgraph:** `detect_interrupts(graph, config) -> list[PendingInterrupt]` (each with its `id`
  and `value`); `detect_interrupt` keeps its contract for its existing callers. The prompt renderer
  reads the `request` block (question text, choices, yes/no, message text).
- **agent/audit:** `request_id` is a safe key; the `security.request` family's structural keys are
  declared.

## 10. Open questions

1. **`detect_interrupt`'s return.** The ruling says it returns every pending interrupt with its id.
   Changing its return type breaks every caller (the SDK's `ainvoke` path compares to
   `NO_INTERRUPT`). Built as a new `detect_interrupts`; switching the old name is a breaking change
   for the owner to schedule.
2. **Old event names.** Emitted alongside for one release. Which release drops them?
3. **`right:` under `all`.** Refused (D5). Should a consumer be able to pass an explicit recipient
   list for a right, resolved by its own directory?
4. **Yolo flush.** The `when` predicate is synchronous, so auto-approvals are written after the
   turn (D8). If the owner wants them written before the tool runs, the consumer needs an async
   point before the tool node: a stock `wrap_tool_call` middleware would do, but that is a
   middleware beside the stock one.
5. **Public names with no caller yet.** The repo's gate (`test_public_api_has_a_caller`) wants a
   caller in this repository, or a named outside caller in `_public_api_consumers.txt`, for each new
   public name. No consumer has adopted the library yet, so 27 entry points are flagged until the
   first consumer lands and its caller is recorded. Internal-only names were made private.
6. **Hub data migration (8.1 step 2)** is a consumer migration and lives in the hub, not here.
7. **Grants for the new subjects** (agent publishes `hub.request.withdraw`; a channel adapter
   subscribes `hub.request.events`) are added with the first consumer site, as the grant gate
   requires.
8. **Who may withdraw.** Only the asker. Should an owner (a person) be able to withdraw an agent's
   request on its behalf, e.g. to cancel a stuck held call?
