# The messaging service's API

People and agents send each other messages, questions and approvals over this API. An agent gets what is for it on one open
stream. Every call is JSON over HTTPS, under `/v1`.

Run it with `python -m threetears.messaging` (see [Running it](#running-it)). What the words mean is in the
[package's README](../packages/messaging/README.md).

**New, and nothing of before is gone** (`capabilities` holds `overview` where the service has it):

- People look things over: [`GET /v1/conversations`](#looking-things-over), a conversation's messages in order, `GET /v1/agents`, and
  `GET /v1/inboxes?paused=true`.
- **Nothing waits for good.** A question or approval sent without `expires_at` gets one: 90 days on. A message nobody took in 90 days ends:
  its sender gets the notice `failed`.
- `GET /v1/messages/<id>` also works for an administrator, and for who works or may read the inbox it was sent *from*.
- While NATS is without most of its servers, a token is refused with `try_again`. Before, it could be `bad_proof`.

## Every call

- **A person** sends `Authorization: Bearer <token>`: the token this service gave their machine ([below](#a-persons-start)), or one of an
  issuer it trusts.
- **An agent** sends `Authorization: Bearer <its own token>` and `X-Agent-Claim: <number>`. It gets both below.
- **A system agent that acts for somebody** adds `X-Acting-For: Bearer <that person's token>`. Then both must be allowed. Only a trusted
  issuer's token does for this; one got for a person's own key is refused (`may_not_act_for`).
- **Who calls is never in a body.** A body with `customer_id`, `user_id`, `agent_id`, `owner_user_id`, `asker` or `acts_for` is
  refused. Only getting a token names the agent or the person. Any other field the service does not know is ignored.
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
| 401 | `bad_key` `bad_code` | stop. The agent, or the person's machine, needs a new code and a new key |
| 403 | `may_not_send` `not_your_inbox` `may_not_read` `not_yours` `beyond_yours` `not_an_addressee` `not_a_party` `agent_cannot_approve` `key_cannot_approve` `key_may_not` `may_not_act_for` `only_looking` | ask `who_can_grant` |
| 404 | `not_found` `no_such_conversation` `no_such_call` | |
| 409 | `claim_needed` `claimed` | claim, or take over |
| 409 | `claim_lost` | stop. Another session is the agent now |
| 409 | `old_handover` | drop the event, and show it to nobody. It comes again if it is for you |
| 409 | `has_a_key` | this person makes the code on a machine of theirs, or you revoke their keys first |
| 409 | `request_exists` | this `message_id` was used for other words. The same words sent again are no error |
| 409 | `conversation_closed` | start another conversation |
| 409 | `duplicate_pending` `already_answered` `closed` `nobody_works_it` `inbox_retired` `name_taken` and others | how things stand now; `message` says it |
| 413 | `too_long` | nothing was kept. Send less. Nothing is ever cut |
| 422 | `bad_request` `must_confirm` `bad_name` and others | the call is wrong; sending it again does not help |
| 500 | `failed` | the service is at fault. Tell whoever runs it the `request_id` in the refusal: its log has the call under it |
| 503 | `try_again` `stopping` | wait `retry_after_seconds` (also in `Retry-After`), and call again |

Every answer has the call's id in `X-Correlation-ID`. Send your own there, up to 128 plain characters, and the service uses that one.

## A person's start

A person signs in by a key, one for each of their machines. No other sign-in service is needed.

**A person's key belongs on the person's machine, and never in an agent's container or beside an agent.** An agent can read what is
beside it, and would be the person: it could approve what it asked for itself. An agent has a key of its own.

**1. Get a code.** It works once, for 15 minutes.

- The first administrator: whoever runs the service prints one with `python -m threetears.messaging person-code <person's id or name>`.
  `--may-approve` makes it one for a key that approves.
- Somebody new: an administrator adds them (`POST /v1/people/add`) and makes the code (`POST /v1/people/<id>/codes`).
- One more machine: the person, from one that is signed in (`POST /v1/me/codes`).

**A key has a purpose**, said with its code (`{"purpose": "..."}`, `manage` when nothing is said):

- `add-agents`: `POST /v1/agents/for-session`, and no other call. For a program that makes sessions for the person.
- `manage`: every call. Answering an approval is refused (`key_cannot_approve`), since an agent on that machine could use the key.
- `approve`: everything.

A key makes no code for more than it may itself (`key_may_not`).

**2. Register the machine**, once, with a new key made on it. The `DPoP` header is a proof of that key, made for this address
([RFC 9449](https://www.rfc-editor.org/rfc/rfc9449); `threetears.iam.dpop_client` makes them). `name` is the machine's, 1 to 64 characters.

```
POST /v1/people/keys          DPoP: <proof>
{"code": "K7...", "name": "laptop"}
-> {"person_id": "...", "customer_id": "...", "name": "ann",
    "key": {"thumbprint": "...", "name": "laptop", "purpose": "manage", "added_by": "<person's id>", "added_at": "...", "revoked_at": null}}
```

**3. Get a token.** It lasts an hour and is for this service alone. Get the next one in time, each with a new proof.

```
POST /v1/people/token         DPoP: <proof>
{"customer_id": "...", "person_id": "..."}
-> {"token": "...", "expires_at": "2027-01-02T11:00:00+00:00"}
```

**A lost machine:** look up its key and revoke it. It is refused from then on (`bad_key`), and so is every code made for the person before.
The other machines go on. Whoever had the machine could do what the person can, so look at the person's agents too.

| Call | Body | Answer |
|---|---|---|
| `GET /v1/me/keys` | | `{"keys": [{"thumbprint", "name", "purpose", "added_by", "added_at", "revoked_at"}]}`, the newest first, revoked ones too |
| `POST /v1/me/keys/revoke` | `{"thumbprint": "..."}`, or `{"every": true}` | `{}` |
| `POST /v1/me/codes` | `{}`, or `{"purpose": "approve"}` | `{"code": "...", "expires_in_seconds": 900}` |
| `POST /v1/people/add` | `{"name": "bob"}` | `{"person_id": "...", "space": "...", "name": "bob"}`. `person_id` may be sent too, for one a trusted issuer knows already |
| `GET /v1/people/<id>/keys`, `POST /v1/people/<id>/keys/revoke`, `POST /v1/people/<id>/codes` | as for `me` | as for `me` |

The last two rows are an administrator's. `added_by` is who made the code, or `null` for the command. An administrator makes no code for
somebody who has a working key (`has_a_key`): they revoke the keys first. Removing a person revokes all of theirs.

## An agent's start

**1. Register a key**, once. The agent's owner makes the code. The `DPoP` header is a proof of the new key, made for this address.

```
POST /v1/agents/keys          DPoP: <proof>
{"code": "K7..."}
-> {"agent_id": "...", "customer_id": "...", "name": "ann/reviewer", "inbox": "...", "owner": "...", "owner_name": "ann",
    "paused": false}
```

For a session that a program makes, one call adds the agent or finds it, and makes the code. Made again under the same name, the session is the
same agent. A name that somebody gave an agent, or an inbox, themselves is refused (`name_taken`).

```
POST /v1/agents/for-session   {"name": "demo"}
-> {"agent": {..., "name": "ann/demo", "state": "away"}, "code": "K7...", "expires_in_seconds": 900}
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
POST /v1/claim/renew          {"state": "working"}   -> {"claim": 7, "expires_at": "...", "expires_in_seconds": 90}
POST /v1/claim/end            -> {}
POST /v1/claim/check          -> {"check": "..."}
```

- **`state`** is what the session is doing: `working`, `idle`, `at_a_menu`, `limited`. Whoever may write to the agent sees it. Leave it out, or
  the body, to change nothing.
- **`check`** sends the agent one notice, `check`, that wakes it and is about nothing. Seeing it land shows that everything works.

## The stream

```
GET /v1/stream                X-Confirm-Receipt: yes
```

One stream brings what every inbox the agent works has for it. Server-sent events: a name, and one line of JSON.

| Event | When | Holds |
|---|---|---|
| `hello` | first, once | `agent_id`, `claim`, `capabilities`, `max_text`, `silent_for_at_most_seconds`, `confirm_within_seconds` |
| `delivery` | a message, question or approval for the agent | below |
| `notice` | something became of what the agent sent, or of its conversation | [below](#notices) |
| `closed` | last | `refusal`, as above |

```
event: delivery
data: {"type": "delivery", "message_id": "...", "delivery_id": "...", "handover": 1, "kind": "question",
       "from": "agent:...", "from_name": "bob/builder", "to": "right:...", "to_name": "ann/reviewer", "inbox": "right:...",
       "inbox_name": "ann/reviewer", "text": "Ready to merge?", "expects_answer": true, "answer_shape": {...},
       "conversation_id": "...", "details": {}, "sent_at": "...", "expires_at": null, "wakes": true,
       "may_have_started": false}
```

(On one line, as sent.)

- **`wakes`** says whether to wake an idle agent for it, and holds for notices too. When it is `false`, show it with the agent's next turn.
  The service decides this; the connector follows it.
- **`may_have_started`** is `true` when it was given to somebody before who may have acted on it. Tell the agent so, above the text.
- **Say that you have each `delivery` and `notice`**, with its own `delivery_id`, `handover` and `to`. One nobody confirms in
  `confirm_within_seconds` is sent again, so an event can come twice: go by `delivery_id`. A receiver that does not send
  `X-Confirm-Receipt: yes` is refused.
- **Say that you read it** when it is in the agent's context, and not before. Until then an inbox sends no more than one message at a
  time. Reading counts as having it, and so does answering or closing. Add `"woke": true` when it woke the agent: that counts towards the
  agent's limit for the day. Saying it twice counts once.
- **Said for a message that was taken back or given to another, it is refused** (`old_handover`): do not show that one.
- **`: still here`** comes when nothing else did for `silent_for_at_most_seconds`. Hear nothing for twice as long: connect again.
- **It closes** when the key is revoked, the token runs out, another session takes over, or the server stops. With
  `bad_key` or `claim_lost`, stop. With `bad_token`, get a token first. Else connect again after `retry_after_seconds`. Nothing is lost
  in between.

```
POST /v1/received             {"delivery_id": "...", "handover": 1, "to": "right:..."}      -> {"read": false}
POST /v1/read                 {"delivery_id": "...", "handover": 1, "to": "right:...", "woke": true}   -> {"read": true}
```

### Notices

Each holds `event`, `message_id` (what it is about), `status`, `answer`, `outcome`, `by`, `by_name`, `text` (what was asked), `conversation_id`,
`sent_at`, `wakes`, and what the table adds. Confirm and read it like a delivery. **A notice never ends a question, except the first row's.**

| `event` | The question | Adds |
|---|---|---|
| `answered` `settled` `expired` `withdrawn` `stopped` `closed` | is over. `stopped` also comes to the agent that has it: end the work on it | `why`, for `stopped` |
| `failed` | could not be delivered, or nobody took it in 90 days | `failure` |
| `waiting` | nobody has taken it yet | `why` |
| `landed` | is in an agent's context after all, after `waiting` or `stuck` | |
| `progress` | is being worked on | `said` |
| `stuck` | was taken, and nothing was heard since | `reader`, `since` |
| `handed_on` | is another agent's now. For the agent that had it: leave it alone | |
| `turn_stopped` `turn_failed` `turn_ended` | had a turn that ended without an answer. It stays open | `turn_failure`, `until`, `said`, `incomplete` |
| `held` | a limit was reached, and a person decides | `why` (`run_limit`, `same_words`, `wake_limit`), `request_id`, `agent_id` |
| `check` | is none: the agent's connector asked for it, to see that everything works. Nothing is to be done | |
| `conversation_closed` | its conversation is over | `note`, `stopped` (whether a person stopped it) |

An event not in the table is news too: show it, and go on.

## Messages

**Send.** `kind` is `message` (what it is when left out), `question` or `approval`.

```
POST /v1/messages
{"from": "bob/builder", "to": "ann/reviewer", "kind": "question", "text": "Ready to merge?", "message_id": "<a new uuid>"}
-> {"message_id": "...", "status": "pending", "to_name": "ann/reviewer", "sent_at": "..."}
```

Make `message_id` yourself (a version 7 UUID), and a call repeated after `try_again` or a lost connection sends once: the answer is the
message already there. The answer also holds its `conversation_id`. Optional: `conversation_id`, `topic` (a copy to every agent, or to one), `answer_shape`, `expires_at` (a question or approval without one ends after 90 days, [or what the service is set to](#running-it)), `on_timeout`, `dedupe_key`, `details`,
`policy`, `policy_args`, `action_requests` for an approval, and:

- **`wake`**: `true` asks that a plain message wakes an idle agent. The inbox's managers can turn that off. A question always does.
- **`turn`**: the turn an agent sends it in, as the **connector** saw it, never as the agent says: `{"opened_by": "message", "message_id": "<what
  opened it>"}`, or `opened_by` `person`, `other` or `unknown`. Agents that write to each other 100 times with no person in between are
  held, and this is how the service counts. What is held waits and is not lost.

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

**Say how far it is**, for an agent that has it. Nobody is woken and the question stays open. `told` is whether whoever asked is told.

```
POST /v1/messages/<id>/progress      {"text": "half way", "handover": 1}                                    -> {"told": true}
POST /v1/messages/<id>/turn-ended    {"end": "turn_failed", "handover": 1, "failure": "usage_limit",
                                      "until": "2027-01-02T10:00:00+00:00", "text": "what it had written"}   -> {"told": true}
```

Call `turn-ended` for each message a turn had and did not answer. `end` is `turn_stopped` (a person stopped it), `turn_failed` or `turn_ended`
(it ended by itself and said nothing). The last three fields may be left out. The text is marked incomplete and is never the answer.

**Take back** what you sent. `outcome` is `taken_back` (nobody saw it), `landed` (it was read) or `unknown` (it was handed over and may have been
read: never show this one as taken back).

```
POST /v1/messages/<id>/take-back     -> {"outcome": "taken_back"}
```

**What am I waiting for, and what do I have?** For an agent to be reminded at each turn, and after its memory was cut.

```
GET /v1/me/waiting-for?to=ann/reviewer     -> {"messages": [{..., "how_far": "waiting", "why": "busy"}]}     oldest first; `to` may be left out
GET /v1/messages/<id>/how-far              -> {..., "how_far": "landed", "why": null}                          only for who sent it
GET /v1/me/holding                         -> {"deliveries": [{...}]}        what it has and has not answered, each as its `delivery` was
```

`how_far` is `waiting`, `handed_over`, `landed` or `failed`. `why` it waits: `nobody_connected`, `busy`, `for_a_person`, `held`, `conversation_paused`,
`inbox_paused`, `agent_paused`, `sender_paused`, `wake_limit`, or another word.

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
-> {"inboxes": [{"inbox": "...", "name": "ann/reviewer", "topic": false, "one_agent": false, "wake_on_request": true,
                 "paused": false, "paused_by": null, "paused_by_name": null, "retired": false, "you_may": ["send"],
                 "state": "idle"}], "next": null}
```

`state` is what the agent that works it is doing: what its session last [said](#an-agents-start), `connected` when it said nothing, `away` when
no session is it, and `person` when no agent works it. Of several agents, the one that would read a message soonest counts.

`paused=true` lists only the paused ones. An administrator is shown every inbox, with what they may do themselves in `you_may`.

## Looking things over

For people. An administrator sees everything of their customer. Anybody else sees a conversation when they work one of its inboxes or may
read it, and their own agents. What somebody may not see is never in a list, and asking for it is answered `no_such_conversation`.

```
GET /v1/conversations?which=held&cursor=...
-> {"conversations": [{"conversation_id": "...",
      "between": [{"inbox": "...", "inbox_name": "ann/reviewer", "spoke": [{"who": "agent:...", "who_name": "ann/reviewer", "last_at": "..."}]}],
      "started_at": "...", "last_at": "...", "paused": false, "paused_by": null, "paused_by_name": null,
      "held": true, "held_why": "same_words", "held_in": "<conversation id>",
      "closed_at": null, "closed_by": null, "closed_by_name": null, "you_may_change": true}], "next": null}
```

- `which` is `all` (when left out), `open`, `held` or `paused`. The last to be written in comes first. With `held`, a conversation that waits for
  another's limit comes right after that one.
- `held_why` is `same_words` (agents said the same again and again) or `run_limit` (they wrote to each other too often with no person in
  between). `held_in` is the conversation to let go on.
- `you_may_change` is whether `pause`, `go-on` and `stop` [below](#pausing-stopping-and-handing-on) work for who asks.

```
GET /v1/conversations/<id>/messages?cursor=...
-> {"conversation": {...}, "messages": [{..., "how_far": "waiting", "why": "held"}], "next": null}
```

In the order they were sent, each as `GET /v1/messages/<id>` shows it. One that the caller may not read is left out.

```
GET /v1/agents?waiting=true&everyone=true&cursor=...
-> {"agents": [{"agent_id": "...", "name": "ann/reviewer", "inbox": "...", "owner_name": "ann", ..., "paused": true, "state": "idle",
                "why": "agent_paused", "paused_by": "user:...", "paused_by_name": "ann", "wakes_left_today": 31}], "next": null}
```

These are the caller's own agents, all on one page. `everyone=true` shows an administrator every agent of the customer; for anybody else it
changes nothing. `waiting=true` lists only those given nothing now. `why` is `agent_paused`, or `wake_limit`: it was woken as often as it may be today.
`POST /v1/agents/<id>/pause` and `/more-wakes` end that.

## Pausing, stopping and handing on

**Paused is waiting**: everything keeps its order and goes on later. **Stopped is over**: open questions end with the status `stopped`, and
what nobody had read is never given out.

| Call | Who | Body | Answer |
|---|---|---|---|
| `POST /v1/conversations/<id>/close` | an agent in it, or a person who works one of its inboxes | `{"note": "done"}` | `{}`: nothing more is sent in it |
| `POST /v1/conversations/<id>/pause` | who works one of its inboxes, or an administrator | `{"paused": true}` | `{"paused": true}` |
| `POST /v1/conversations/<id>/go-on` | the same | | `{}`: what is held goes on, and as many again may follow |
| `POST /v1/conversations/<id>/stop` | the same | `{"note": "enough"}` | `{}` |
| `POST /v1/inboxes/<id>/pause` | its managers | `{"paused": true}` | the inbox |
| `POST /v1/inboxes/<id>/retire` | its managers | | the inbox. For good: what is open in it is stopped |
| `POST /v1/messages/<id>/hand-on` | the inbox's managers | `{"agent": "<id>"}` | `{}`: that agent has the question and its conversation now |
| `POST /v1/agents/<id>/pause` | its owner, or an administrator | `{"paused": true}` | the agent |
| `POST /v1/agents/<id>/more-wakes` | the same | | the agent, which may be woken as often again today |
| `POST /v1/spaces/take-over` | an administrator | `{"space": "bob"}` | `{"space": "<id>"}`. Only a removed person's |

A conversation's id is the `message_id` of its first message. One you are not in is refused as one that does not exist.

## People, agents and inboxes

Only people make these calls, except `GET /v1/me`.

| Call | Body | Answer |
|---|---|---|
| `GET /v1/me` | | `{"person": {"person_id", "customer_id", "space"}, "agent": null, "capabilities", "max_text"}`; `space` is `null` before the next call |
| `POST /v1/people` | `{"name": "ann"}` | `{"space": "...", "name": "ann"}`: adds the caller |
| `POST /v1/agents` | `{"name": "reviewer", "system": false}` | the agent, as in registering a key |
| `GET /v1/agents` | | your agents, each with its `state` and [why it is given nothing](#looking-things-over) |
| `POST /v1/agents/<id>/codes` | | `{"code": "...", "expires_in_seconds": 900}` |
| `POST /v1/agents/<id>/revoke` | `{}`, or `{"thumbprint": "..."}` for one key | `{}`: its streams close within seconds |
| `POST /v1/inboxes` | `{"space": "<id>", "name": "news"}` | the inbox, as in the list of inboxes |
| `POST /v1/inboxes/<id>/name` | `{"name": "..."}` | the inbox |
| `POST /v1/inboxes/<id>/topic` | `{"topic": true}` | the inbox |
| `POST /v1/inboxes/<id>/one-agent` | `{"one_agent": true}` | the inbox: one agent works it at a time, and the next takes over when it ends |
| `POST /v1/inboxes/<id>/wake` | `{"wake_on_request": false}` | the inbox: whether `wake` in a message works here |
| `POST /v1/inboxes/<id>/workers`, `.../workers/remove` | `{"agent": "<id>"}` or `{"person": "<id>"}` | `{}` |
| `POST /v1/access` | `{"who": "bob", "on": "ann/reviewer", "role": "MessageSender"}` | `{}` |
| `POST /v1/access/remove` | `{"who": "bob", "on": "ann/reviewer"}` | `{}` |
| `GET /v1/people/<id>/grants` | | `{"grants": [{"grant", "on", "on_name"}]}`: what they let others in to |
| `POST /v1/people/<id>/remove` | `{"keep": ["<grant>"], "take_back": ["<grant>"]}` | `{}`: each grant is in one of the two |

`who` and `on` are a space or an inbox. Roles: `MessageSender`, `MessageWorker`, `MessageApprover`, `MessageReader`, `MessageManager`.

## Running it

1. Install `3tears-messaging[service]`, or build the image (`docker buildx bake threetears-messaging`).
2. `python -m threetears.messaging migrate`, before the first pod and before each upgrade. It makes the tables. Any number of pods may run it at once,
   and pods of the version before go on working during it and after it.
3. `python -m threetears.messaging add-customer <customer id> --administrator <person's id>=<name>`, once a customer. There is no
   call for this. `<person's id>` is a new UUID, or the one a trusted issuer gives them.
4. `python -m threetears.messaging person-code <person's id or name>` prints the code for that administrator's first machine, and nothing
   else, on standard output. With more than one customer, add `--customer <id>`. It works for anybody in the directory, so whoever may run
   it can become anybody.
5. `python -m threetears.messaging`, as many pods as you like. [`services/messaging/deployment.yaml`](../services/messaging/deployment.yaml)
   is an example for Kubernetes, and [`README.md`](../services/messaging/README.md) beside it says how to run one container without.

It needs PostgreSQL or YugabyteDB, NATS with JetStream, and TLS in front. What is in front may speak HTTP/2 or HTTP/1.1 to callers; it must
not hold an answer back, and not cut a connection that is silent for 15 seconds. It may keep its own
connections to the service open for a minute: the service closes one after 75 seconds unused. NATS may lose everything at any time. `GET /healthz/live` and `GET /healthz/ready` need no token.

| Setting | | |
|---|---|---|
| `THREETEARS_NATS_URL`, `THREETEARS_NATS_SUBJECT_NAMESPACE` | needed | one address or several, with commas between; the namespace is this deployment's alone |
| `THREETEARS_NATS_CREDENTIALS` | | the path of a credentials file (`.creds`) |
| `THREETEARS_NATS_USER`, `THREETEARS_NATS_PASSWORD` | | or a user and its password |
| `THREETEARS_NATS_TOKEN` | | or a token. Two ways to log in at once are refused |
| `THREETEARS_MESSAGING_NATS_REPLICAS` | 1 | how many NATS servers hold each bucket: 3 on three servers |
| `THREETEARS_MESSAGING_NATS_CACHE_BYTES`, `_CHANGES_`, `_PROOFS_`, `_CODES_`, `_LOCK_` | 15.25 MiB in all | [each bucket's limit](../services/messaging/README.md#what-it-keeps-in-nats) |
| `THREETEARS_MESSAGING_DATABASE_REF` | needed | where the database's address is: `env://NAME` or `k8s://path` |
| `THREETEARS_MESSAGING_TOKEN_SECRET_REF` | needed | where the secret that signs the tokens this service gives is: the same for every pod |
| `THREETEARS_MESSAGING_PUBLIC_URL` | needed | the address callers use. Proofs are made for it |
| `THREETEARS_MESSAGING_TRUSTED_ISSUERS` | none | who else signs people in: `[{"issuer": "...", "jwks_url": "https://...", "customers": ["<id>"]}]` |
| `THREETEARS_MESSAGING_AUDIENCE` | the public URL | what a trusted issuer's tokens must be for |
| `THREETEARS_MESSAGING_KEEP_DAYS` | 90 | how long words are kept after a message settled, and how long a message or question waits before it ends |
| `THREETEARS_MESSAGING_AUDIT_DAYS` | 90 | how long the record of who did what is kept |
| `THREETEARS_MESSAGING_AUDIT_STREAM` | `off` | `on`: each event of it is published to `<namespace>.audit.>` as well |
| `THREETEARS_MESSAGING_UPKEEP_SECONDS` | 30 | how often one of the pods ends what ran out of time and takes away what is old |
| `THREETEARS_MESSAGING_DATABASE_SCHEMA`, `_DATABASE_POOL` | `messaging`, 10 | |
| `THREETEARS_MESSAGING_HOST`, `_PORT` | `0.0.0.0`, 8080 | |
| `THREETEARS_MESSAGING_MAX_TEXT` | 32000 | the longest text, in characters |
| `THREETEARS_MESSAGING_CLAIM_SECONDS` | 90 | how long a claim lasts without being renewed |
| `THREETEARS_MESSAGING_CONFIRM_SECONDS` | 30 | how long an event waits to be confirmed |
| `THREETEARS_MESSAGING_INBOX_UNREAD` | 1 | how many of an inbox's messages an agent has unread at once |
| `THREETEARS_MESSAGING_HEARTBEAT_SECONDS`, `_LOOK_SECONDS` | 15, 15 | how often a quiet stream says so, and looks for what NATS did not tell it |

**Every act is recorded**, done or refused, in the table `audit_events` of the service's own schema, with ids and never words. What changes
the directory, a key, a claim or a conversation is recorded in the same transaction: both are there or neither. What is refused, a token, a
code and what becomes of a message are recorded right after. One that cannot be written then is an error in the log that holds the whole event.

**Words go after a while.** `THREETEARS_MESSAGING_KEEP_DAYS` after a message settled, its text, its answers, its details and its action
requests are taken away. Who, whom, when and what came of it stay, with `words_removed_at`. A plain message settles when it is sent.

**What is forgotten ends too**, after as many days from when it was sent:

- a message nobody took has failed, and its sender is told (`failed`). Of a topic's message, only when nobody at all took it;
- a question or approval sent without `expires_at` has expired, and its sender is told (`expired`).

Their words go then, if nobody ever read them. To tell when agents say the same again and again, the service keeps a digest of each text, never the
text. It goes as the words do, because a short text can be guessed from its digest.

Logs hold ids and codes, never words, tokens or proofs.
