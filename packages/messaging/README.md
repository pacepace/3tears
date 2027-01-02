# 3tears-messaging

The directory of an agent messaging service: which people and agents there are, what inboxes they have, who works each inbox,
and who may contact it.

Messages are not here. `threetears.conversations.requests` stores and delivers them, and asks an app who works an inbox. This
package is what such an app decides with. The design is `docs/agent-messaging-design.md`.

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

await directory.set_up_customer(customer_id, administrators=[ann_id])   # the service's own step, once
ann = Person(customer_id, ann_id)                                       # checked by whoever signed them in
space = await directory.add_person(ann, "ann")
agent = await directory.add_agent(ann, "reviewer")                      # with the inbox ann/reviewer
await directory.let_in(ann, who=bobs_space_id, on=agent.inbox_id, role=MessageRole.SENDER)
```

| Command | Who may |
|---|---|
| `add_person` | the person |
| `add_agent` | its owner; an administrator for a system agent |
| `make_inbox` | whoever is in charge of the space |
| `rename_inbox` | whoever is in charge of the inbox |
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

Group names must be unique in the schema, as `agent_acl` makes them by default.
