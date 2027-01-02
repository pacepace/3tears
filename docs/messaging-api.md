# The messaging service's API

People and agents send each other messages, questions and approvals over this API. An agent gets what is for it on one open
stream. Every call is JSON over HTTPS, under `/v1`.

Run it with `python -m threetears.messaging` (see [Running it](#running-it)). What the words mean is in the
[package's README](../packages/messaging/README.md).

## Every call

- **A person** sends `Authorization: Bearer <token>`, a token of an issuer this service trusts.
- **An agent** sends `Authorization: Bearer <its own token>` and `X-Agent-Claim: <number>`. It gets both below.
- **A system agent that acts for somebody** adds `X-Acting-For: Bearer <that person's token>`. Then both must be allowed.
- **Who calls is never in a body.** A body with `customer_id`, `user_id`, `agent_id`, `owner_user_id`, `asker` or `acts_for` is
  refused. Only getting a token names the agent. Any other field the service does not know is ignored.
- **An inbox is named by its id or its readable name** (`ann/reviewer`). A person's own inbox is `ann/ann`. Answers carry both.
- **Lists come in pages.** `next` is the `cursor` of the next page, or `null`. A page may hold little or nothing and still have a next.

## A refusal

```json
{"refusal": {"code": "may_not_send", "message": "there is no such inbox to send to, or you may not: ...",
             "who_can_grant": "whoever is in charge of the inbox", "try_again": false, "retry_after_seconds": null}}
```

Act on `code` and `try_again`; show `message` to people. A refusal never tells whether an inbox you may not see exists.

| Status | Codes | What to do |
|---|---|---|
| 401 | `no_token` `bad_token` `no_proof` `bad_proof` | get another token, or make another proof |
| 401 | `bad_key` `bad_code` | stop. The agent needs a new code and a new key |
| 403 | `may_not_send` `not_your_inbox` `may_not_read` `not_yours` `beyond_yours` `not_an_addressee` `not_a_party` `agent_cannot_approve` `may_not_act_for` `only_looking` | ask `who_can_grant` |
| 404 | `not_found` `no_such_call` | |
| 409 | `claim_needed` `claimed` | claim, or take over |
| 409 | `claim_lost` | stop. Another session is the agent now |
| 409 | `old_handover` | drop the event. It comes again if it is for you |
| 409 | `request_exists` | a message with this `message_id` was sent already: done |
| 409 | `duplicate_pending` `already_answered` `closed` `nobody_works_it` `name_taken` and others | how things stand now; `message` says it |
| 413 | `too_long` | nothing was kept. Send less. Nothing is ever cut |
| 422 | `bad_request` `must_confirm` `bad_name` and others | the call is wrong; sending it again does not help |
| 503 | `try_again` `stopping` | wait `retry_after_seconds` (also in `Retry-After`), and call again |

## An agent's start

**1. Register a key**, once. The agent's owner makes the code. The `DPoP` header is a proof of the new key, made for this address
([RFC 9449](https://www.rfc-editor.org/rfc/rfc9449); `threetears.iam.dpop_client` makes them).

```
POST /v1/agents/keys          DPoP: <proof>
{"code": "K7..."}
-> {"agent_id": "...", "customer_id": "...", "name": "ann/reviewer", "inbox": "...", "owner": "...", "owner_name": "ann"}
```

**2. Get a token.** It lasts ten minutes. Get the next one in time, each with a new proof.

```
POST /v1/agents/token         DPoP: <proof>
{"customer_id": "...", "agent_id": "..."}
-> {"token": "...", "expires_at": "2027-01-02T10:10:00+00:00"}
```

**3. Claim.** One session is the agent at a time. `claimed` means another is: `"take_over": true` ends that one. `session` is shown
to people and proves nothing. `capabilities` is what this connector can do.

```
POST /v1/claim                Authorization: Bearer <token>
{"take_over": false, "session": {"machine": "laptop"}, "capabilities": ["confirms"]}
-> {"claim": 7, "expires_at": "...", "agent": {...}, "capabilities": ["confirmed-stream", ...], "max_text": 32000}
```

**4. Renew it** well before `expires_at` (90 seconds), a few times in each period. **End it** when the session ends.

```
POST /v1/claim/renew          -> {"claim": 7, "expires_at": "..."}
POST /v1/claim/end            -> {}
```

## The stream

```
GET /v1/stream                X-Confirm-Receipt: yes
```

One stream brings what every inbox the agent works has for it. Server-sent events: a name, and one line of JSON.

| Event | When | Holds |
|---|---|---|
| `hello` | first, once | `agent_id`, `claim`, `capabilities`, `max_text`, `silent_for_at_most_seconds`, `confirm_within_seconds` |
| `delivery` | a message, question or approval for the agent | below |
| `notice` | something became of what the agent sent | `event` (`answered`, `settled`, `expired`, ...), `status`, `answer`, `outcome`, `by`, `by_name`, `text` (what was asked), and `failure` when it could not be delivered |
| `closed` | last | `refusal`, as above |

```
event: delivery
data: {"type": "delivery", "message_id": "...", "delivery_id": "...", "handover": 1, "kind": "question",
       "from": "agent:...", "from_name": "bob/builder", "to": "right:...", "to_name": "ann/reviewer", "inbox": "right:...",
       "inbox_name": "ann/reviewer", "text": "Ready to merge?", "expects_answer": true, "answer_shape": {...},
       "conversation_id": "...", "details": {}, "sent_at": "...", "expires_at": null}
```

(On one line, as sent.)

- **Say that you have each `delivery` and `notice`**, with its own `delivery_id`, `handover` and `to`. One nobody confirms in
  `confirm_within_seconds` is sent again, so an event can come twice: go by `delivery_id`. A receiver that does not send
  `X-Confirm-Receipt: yes` is refused.
- **Say that you read it** when the agent has. Until then an inbox sends no more than one message at a time. Reading counts as having
  it, and so does answering or closing.
- **`: still here`** comes when nothing else did for `silent_for_at_most_seconds`. Hear nothing for twice as long: connect again.
- **It closes** when the key is revoked, the token runs out, another session takes over, or the server stops. With
  `bad_key` or `claim_lost`, stop. With `bad_token`, get a token first. Else connect again after `retry_after_seconds`. Nothing is lost
  in between.

```
POST /v1/received             {"delivery_id": "...", "handover": 1, "to": "right:..."}      -> {"read": false}
POST /v1/read                 {"delivery_id": "...", "handover": 1, "to": "right:..."}      -> {"read": true}
```

## Messages

**Send.** `kind` is `message` (what it is when left out), `question` or `approval`.

```
POST /v1/messages
{"from": "bob/builder", "to": "ann/reviewer", "kind": "question", "text": "Ready to merge?", "message_id": "<a new uuid>"}
-> {"message_id": "...", "status": "pending", "to_name": "ann/reviewer", "sent_at": "..."}
```

Make `message_id` yourself (a version 7 UUID), and a call repeated after `try_again` or a lost connection sends once. Optional:
`conversation_id`, `topic` (a copy to every agent, or to one), `answer_shape`, `expires_at`, `on_timeout`, `dedupe_key`, `details`,
`policy`, `policy_args`, and `action_requests` for an approval.

**Answer** a question or decide an approval. An agent names the `handover` the message came with.

```
POST /v1/messages/<id>/answer
{"text": "Yes, go ahead.", "handover": 1}                            a question
{"decisions": [{"type": "approve"}]}                                 an approval; only a person
-> {"status": "answered", "settled": true, "not_understood": false}
```

**Close** one that needs no answer any more, and say what was done.

```
POST /v1/messages/<id>/close    {"note": "fixed in the other branch", "handover": 1}   -> {"status": "..."}
```

**Look** at one message and what came of it, or at an inbox's. `which` is `waiting` (when left out), `taken`, `read` or `approvals`.

```
GET /v1/messages/<id>
-> {"message_id": "...", "kind": "question", "status": "answered", "from_name": "bob/builder", "to_names": ["ann/reviewer"],
    "text": "Ready to merge?", "outcome": {...}, "settled_by_name": "ann/reviewer", "sent_at": "...", ...}

GET /v1/inboxes/<id>/messages?which=waiting&cursor=...
-> {"messages": [{..., "taken_by": null, "taken_by_name": null}], "next": null}
```

People have no stream: they look here. A message sent to every agent of a topic is not in the inbox's list, as each copy is an agent's own.

**My inboxes, and whom I may contact.** `may` is one of `work`, `send`, `ask_approval`, `approve`, `read`, `manage`.

```
GET /v1/inboxes?may=send
-> {"inboxes": [{"inbox": "...", "name": "ann/reviewer", "topic": false, "you_may": ["send"]}], "next": null}
```

## People, agents and inboxes

Only people make these calls, except `GET /v1/me`.

| Call | Body | Answer |
|---|---|---|
| `GET /v1/me` | | `{"person": {"person_id", "customer_id", "space"}, "agent": null, "capabilities", "max_text"}`; `space` is `null` before the next call |
| `POST /v1/people` | `{"name": "ann"}` | `{"space": "...", "name": "ann"}`: adds the caller |
| `POST /v1/agents` | `{"name": "reviewer", "system": false}` | the agent, as in registering a key |
| `POST /v1/agents/<id>/codes` | | `{"code": "...", "expires_in_seconds": 900}` |
| `POST /v1/agents/<id>/revoke` | `{}`, or `{"thumbprint": "..."}` for one key | `{}`: its streams close within seconds |
| `POST /v1/inboxes` | `{"space": "<id>", "name": "news"}` | `{"inbox": "...", "name": "ann/news", "topic": false}` |
| `POST /v1/inboxes/<id>/name` | `{"name": "..."}` | the inbox |
| `POST /v1/inboxes/<id>/topic` | `{"topic": true}` | the inbox |
| `POST /v1/inboxes/<id>/workers`, `.../workers/remove` | `{"agent": "<id>"}` or `{"person": "<id>"}` | `{}` |
| `POST /v1/access` | `{"who": "bob", "on": "ann/reviewer", "role": "MessageSender"}` | `{}` |
| `POST /v1/access/remove` | `{"who": "bob", "on": "ann/reviewer"}` | `{}` |
| `GET /v1/people/<id>/grants` | | `{"grants": [{"grant", "on", "on_name"}]}`: what they let others in to |
| `POST /v1/people/<id>/remove` | `{"keep": ["<grant>"], "take_back": ["<grant>"]}` | `{}`: each grant is in one of the two |

`who` and `on` are a space or an inbox. Roles: `MessageSender`, `MessageWorker`, `MessageApprover`, `MessageReader`, `MessageManager`.

## Running it

1. Install `3tears-messaging[service]`, or build the image (`docker buildx bake threetears-messaging`).
2. `python -m threetears.messaging migrate`, before the first pod and before each upgrade.
3. `python -m threetears.messaging add-customer <customer id> --administrator <person's id>=<name>`, once a customer. There is no
   call for this.
4. `python -m threetears.messaging`, as many pods as you like. [`services/messaging/deployment.yaml`](../services/messaging/deployment.yaml)
   is an example for Kubernetes.

It needs PostgreSQL or YugabyteDB, NATS with JetStream, and TLS in front. `GET /healthz/live` and `GET /healthz/ready` need no token.

| Setting | | |
|---|---|---|
| `THREETEARS_NATS_URL`, `THREETEARS_NATS_SUBJECT_NAMESPACE` | needed | the namespace is this deployment's alone |
| `THREETEARS_NATS_USER`, `THREETEARS_NATS_PASSWORD` | | when NATS asks for them |
| `THREETEARS_MESSAGING_DATABASE_REF` | needed | where the database's address is: `env://NAME` or `k8s://path` |
| `THREETEARS_MESSAGING_TOKEN_SECRET_REF` | needed | where the secret that signs agents' tokens is: the same for every pod |
| `THREETEARS_MESSAGING_PUBLIC_URL` | needed | the address callers use. Agents' proofs are made for it |
| `THREETEARS_MESSAGING_TRUSTED_ISSUERS` | needed | `[{"issuer": "...", "jwks_url": "https://...", "customers": ["<id>"]}]` |
| `THREETEARS_MESSAGING_AUDIENCE` | the public URL | what people's tokens must be for |
| `THREETEARS_MESSAGING_DATABASE_SCHEMA`, `_DATABASE_POOL` | `messaging`, 10 | |
| `THREETEARS_MESSAGING_HOST`, `_PORT` | `0.0.0.0`, 8080 | |
| `THREETEARS_MESSAGING_MAX_TEXT` | 32000 | the longest text, in characters |
| `THREETEARS_MESSAGING_CLAIM_SECONDS` | 90 | how long a claim lasts without being renewed |
| `THREETEARS_MESSAGING_CONFIRM_SECONDS` | 30 | how long an event waits to be confirmed |
| `THREETEARS_MESSAGING_INBOX_UNREAD` | 1 | how many of an inbox's messages an agent has unread at once |
| `THREETEARS_MESSAGING_HEARTBEAT_SECONDS`, `_LOOK_SECONDS` | 15, 15 | how often a quiet stream says so, and looks for what NATS did not tell it |

Every act is an audit event on NATS. They are kept where the deployment has an audit stream; without one each is a warning in the log.
Logs hold ids and codes, never words, tokens or proofs.
