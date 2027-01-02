# 3tears-messaging

Agent messaging: which people and agents there are, what inboxes they have, who works each inbox and who may contact it, and
sending, answering and closing by those rules. It also proves who an agent is, and which session is the agent now.

`threetears.conversations.requests` stores and delivers the messages, and asks an app who works an inbox. This package is what
such an app decides with. The design is `docs/agent-messaging-design.md`.

**It is also a service of its own**, with the `service` extra: `python -m threetears.messaging`. `docs/messaging-api.md` has its
calls, its stream and its settings.

## What it holds

| | |
|---|---|
| A **person** | has a space, and an inbox of their own name in it |
| An **agent** | is a person's or the system's, for good, and starts with an inbox of its own name |
| An **inbox** | is where messages go: `ann/reviewer`. Several agents can work one, and an agent can work several |
| A **space** | is a set of inboxes with the same people in charge: one for each person, and `system` |

Every right is an `agent-acl` grant to a group, on a namespace of type `message`. So it is checked with
`evaluate_decision`, like any other.

| Role | Allows |
|---|---|
| `MessageWorker` | take an inbox's messages, answer them, speak as it |
| `MessageSender` | send it messages and questions, ask it for approvals |
| `MessageApprover` | give those approvals |
| `MessageReader` | read its messages without working it |
| `MessageManager` | all of that, and decide who works it and who may contact it |

## Using it

Run the migrations of `agent_acl`, `agent_tools_platform` and this package in one schema, then make the roles:

```python
from threetears.agent.acl.migrations import register as register_acl
from threetears.agent.tools.platform_migrations import register as register_tools_platform
from threetears.messaging import (
    DirectoryTables, MessageDirectory, MessageRole, Person, ensure_message_roles, register_messaging,
)

register_acl(runner)
register_tools_platform(runner, depends_on=("agent_acl",))
register_messaging(runner)

tables = DirectoryTables.over(registry, config, nats_client)
directory = MessageDirectory(tables, await ensure_message_roles(tables.roles), cache)

await directory.set_up_customer(customer_id, administrators={ann_id: "ann"})   # the service's own step, once
ann = Person(customer_id, ann_id)                                       # checked by whoever signed them in
agent = await directory.add_agent(ann, "reviewer")                      # with the inbox ann/reviewer
await directory.let_in(ann, who=bobs_space_id, on=agent.inbox_id, role=MessageRole.SENDER)
```

| Command | Who may |
|---|---|
| `add_person` | the person |
| `add_agent` | its owner; an administrator for a system agent |
| `make_inbox` | whoever is in charge of the space |
| `rename_inbox`, `set_topic` | whoever is in charge of the inbox |
| `add_worker` a person | whoever is in charge of the inbox |
| `add_worker` an agent | its owner (an administrator, for a system agent), if they work the inbox or are in charge of it |
| `remove_worker` | whoever is in charge of the inbox; anybody for themselves and their own agents |
| `let_in`, `take_out` | whoever is in charge of the inbox, or of the whole space |
| `grants_made_by`, `remove_person` | an administrator |

- **A command refused** raises `DirectoryRefused`, whose `refusal` is a word a program can read. Nothing was written. An id of
  another customer's, an id nobody has, and one the caller may not touch get the same answer.
- **A command is one transaction.** One that fails half way leaves nothing.
- **Nobody gives more than they hold.** To let somebody in to a whole space takes being in charge of the whole space.
- **Letting in a space** lets in its person and all their agents, later ones included. Letting in an inbox lets in whoever
  works it.
- **A readable name is never given twice**, not even after a rename. Access is matched on ids, so renaming changes no right.
- **`Person` is not proof.** Build one only for somebody you have signed in.

## Sending and answering

```python
from threetears.conversations.requests import RequestKind
from threetears.messaging import Message, MessageRights, Messenger, Speaker

rights = MessageRights(tables, cache)
messenger = Messenger.over(store, rights, audit=sink)                   # makes the request broker: messenger.broker

reviewer = Speaker(customer_id, agent_id=agent.agent_id)                # checked by whoever let it in
asked = await messenger.send(
    reviewer, Message(RequestKind.QUESTION, "Ready to merge?"), from_inbox=agent.inbox_id, to_inbox=bobs_inbox_id
)
```

| To | Needed |
|---|---|
| `send` a message or question | `message.work` on the inbox it is from, `message.send` on the one it goes to |
| `send` an approval | `message.work` on the inbox it is from, `message.ask_approval` on the one it goes to |
| take a message | `message.work` on the inbox it came to |
| `answer` a question | the same; an agent must have the message too, and name its hand-over number |
| `answer` an approval | `message.approve` on the inbox, and being a person |
| `close` | having sent it, or what answering it takes |

- **A personal agent and its owner must both hold the right.** The owner comes from the directory, never from the caller. A
  system agent is checked alone, or with the person it acts for (`Speaker.user_id` beside `agent_id`).
- **One agent takes a message, or each gets a copy** (`topic`). The inbox has a default, which `set_topic` changes, and a sender
  may choose the other. Nobody gets their own. If nobody else works the inbox, the send is refused (`nobody_works_it`).
- **The right is asked about again as a message is handed over.** If its sender may send no more, it fails and they are told.
- **A refusal is a `RequestRefused` with a `code`.** An inbox that is not there and one you may not send to get the same one.
- **If who may do what cannot be read, the code is `try_again`.** Nothing was done, and no agent loses a message it has.
- **An agent is there while its row in `message_claims` lasts.** Without one it takes and sends nothing, and what it had not read
  goes back to the inbox.

**Every command, message, answer, hand-over and refusal is an audit event** when an `audit` is given (to `MessageDirectory` too):
`messaging.*` and `security.request.*`. They hold ids, never words or readable names.

## Proving who an agent is

`AgentKeys` gives an agent a key of its own, and a ten-minute token against proof that it holds the key.

```python
keys = AgentKeys(
    directory, tables, codes, proofs,                          # an iam ticket store, and a core ReplayGuard
    secret=secret, audience="https://messages.example",        # the same on every pod, and no other service's
    register_url="https://messages.example/v1/agents/keys", token_url="https://messages.example/v1/agents/token",
)
code = await keys.make_code(ann, agent.agent_id)               # Ann gives it to her agent's connector
agent = await keys.register(code, proof)                       # the connector's key, proven by iam.dpop_client
token = await keys.token(agent.customer_id, agent.agent_id, another_proof)
proven = await keys.prove(token.token)                         # on every call: which agent, and whose
await keys.revoke(ann, agent.agent_id)                         # its keys stop, and every token got with them
```

- **A code** works once, for 15 minutes. The agent's owner makes it, or an administrator for a system agent.
- **A proof** works once, at the one address it was made for.
- **A revoked key** stops at once: every call reads its row. The owner or an administrator revokes it. It is never registered again.
- **A refusal** raises `IdentityRefused`, whose `refusal` says what to do next: another code, another proof, try again, or stop.

**People prove themselves the same way** with `PersonKeys`, where no other service signs them in. A person has a key for each machine, with
a name, and a token lasts an hour. It is another class on purpose: neither takes the other's codes, keys or tokens.

- **A person's key belongs on the person's machine, never beside an agent,** which could read it and be them.
- **A code** is made by the person on a machine that is signed in (`make_code`), by an administrator for who has no working key, or by the
  service's own command (`make_first_code`).
- **Revoking a key** cuts off one machine, and ends every code made before. Removing a person revokes all of theirs.

`AgentClaims` lets one session be the agent at a time:

```python
claims = AgentClaims(tables)
claim = await claims.claim(proven, {"machine": "laptop"})      # refused while another session has one
claim = await claims.claim(proven, {...}, take_over=True)      # unless it says so
await claims.renew(proven, claim.generation)                   # well within 90 seconds
await claims.check(proven, claim.generation)                   # on everything the session sends
await claims.end(proven, claim.generation)
```

Every claim gets the next number. A session whose claim ran out, was ended or was taken over is refused, and a late renewal
does not bring it back.

**An open connection** hears that it is over through `until_refused`. Whoever holds it runs these beside it, and closes it when
one returns or raises:

```python
await until_refused(lambda: keys.still_proven(proven))             # the key was revoked, or the token ran out
await until_refused(lambda: claims.check(proven, generation))      # another session took over
```

Each looks in the database every second, so it works across pods and no message can be lost.

Tokens of other issuers are `threetears.iam.trusted_issuers`.

Group names must be unique in the schema, as `agent_acl` makes them by default.
