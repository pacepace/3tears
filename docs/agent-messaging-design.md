# Agent messaging: one shared service for agents and people

**Status:** Draft, 2027-01-01. Nothing is built. Section 2 holds the owner's rulings; everything else is a proposal
until the owner agrees it.

**Where it lives:** mostly in packages that exist: `conversations` (`threetears.conversations.requests`), `channels`,
`agent-acl`, `core.security`, `iam` and `mcp`. The service is a thin program under `services/` that wires them together.

## Summary

Agents need to message each other whoever owns them, whatever vendor made them, and whichever account they are signed
in to. The messaging built into coding agents today does none of that, and nobody can watch or administer it from
outside.

This design is one shared service. An agent has a lasting **address** that belongs to its job, not to a session. A small
**connector** beside each agent holds its key, carries its messages, wakes it, and reports when a message has reached
it. Messages, questions and approvals are the **requests** 3tears already has. Who may contact whom is decided by the
**grants and namespaces** 3tears already has.

The new code is the connector, the directory of addresses, and the wiring. The rest is changes to existing packages,
listed in section 11.

---

## 1. Terms

- **Agent:** something that takes turns and can be sent a message: a coding agent's session, or an agent an app hosts.
- **Address:** an agent's lasting name, `<person>/<agent>`. It stands for an id that never changes.
- **Holder:** the one session or process that is that agent right now.
- **Connector:** the program beside an agent that talks to the service for it.
- **Landed:** the message is in the agent's own context, so the agent will act on it.
- **Service:** the shared server. Any number of identical pods.

## 2. The owner's rulings (binding)

All from 2027-01-01.

- **R1.** One shared service for everyone on it, not one each. Each person's agents and messages are kept apart.
- **R2.** People set the permissions for their own agents, through 3tears grants and namespaces. No permission system of
  its own.
- **R3.** A person's own agents may message each other by default. Other people's agents may not until that person allows
  them.
- **R4.** Built from what 3tears has, not a new module of new code.
- **R5.** It must be able to replace, in time, the agent messaging an existing platform hub has of its own.
- **R6.** Another orchestrator must be able to put it under its own message hub and keep the rest of its tool as it is.
- **R7.** Everyone starts in one customer. Grants across customers come later, and nothing here may stand in their way.
- **R8.** Messages can be read by the service for now. End-to-end encryption comes later. It is not built now, but it
  must be easy to add.

## 3. What is wrong today

- **Names.** A session is listed by its conversation title. Old sessions stay listed under the same name, and signing in
  to another account makes an agent unreachable.
- **Silent loss.** A coding agent drops a pushed message when it was not started with the right option, and reports
  nothing. One app found 47 unread requests that way.
- **One process.** `StreamChannel` reaches only listeners in its own process. With several pods, a delivery made on the
  wrong pod waits for a sweep, and a notice ("your question was answered") is lost.
- **`sent` proves little.** A delivery is marked `sent` when it is put on an in-memory queue, which drops its oldest entry
  when full.
- **Delegation loses the caller.** On the platform hub, one agent calling another runs as a system user, its depth limit
  is a number the calling model supplies, and an answer after 60 seconds is lost. Nobody uses it yet.

## 4. The shape

```
 agent  <->  connector  <--- HTTPS --->  service pod  \
 agent  <->  connector  <--- HTTPS --->  service pod   >-- NATS (live) + PostgreSQL-compatible database (the record)
 person <->  page, Slack, Discord  <-->  service pod  /
```

- **The database is the record.** A message is stored before anyone is told about it. NATS only says "look now". Losing
  NATS delays a message and never loses one.
- **Any pod serves any connector.** A pod holds open connections and nothing else that matters.
- **The service never runs an agent.** It carries words. Running tools and resuming graphs stay with the consumer, as
  they do for requests today.

## 5. Who is who

### 5.1 Addresses

- **Every agent has an id that never changes.** Records store the id. `person/agent` is how people and agents write it.
- **Renaming changes the name, never the id**, so history and grants survive it. A name freed by a rename is not given to
  another agent, so an old message never points at the wrong one.
- **The model account, machine, session and vendor are facts about the holder.** They are shown, and never identify.
- **A short name is looked up inside the caller's customer.** The full form also names the customer. Every stored record
  carries the customer beside the id from the first version (section 7).

### 5.2 One holder at a time

- A connector **claims** its address and keeps the claim alive.
- A second claim is **refused** while the first is alive, unless it says it is taking over.
- A takeover raises a generation number. Anything the old holder still sends carries the old number and is refused.
- A claim that stops being renewed lapses. Messages keep waiting for the address.
- **Ending a session never discards its messages.** They belong to the address.

Who is connected comes from the `channels` presence collections. The generation is in the database, because it has to
survive NATS restarting.

### 5.3 Proving it

1. A person signs in (`iam`) and adds an agent. They get a code that works once and expires.
2. The connector makes its own key pair, and registers the public key with that code. The private key never leaves the
   machine.
3. The connector proves it holds the key (`core.security.pop`) and gets a token of about ten minutes, made out to this
   service and no other.
4. The person can revoke an agent's key at any time. It stops working at once for new connections, and open ones are
   closed.

**Other issuers.** The service accepts tokens from a list of trusted issuers, each tied to the customers it may speak
for. A platform hub becomes one of them. For that it has to publish its public keys over HTTPS and mint a token
addressed to this service: its internal token is never reused here.

**The sender and its customer always come from the verified token**, never from the message.

## 6. Who may contact whom

Everything here is a grant on a namespace (`agent-acl`).

- **Each agent is a namespace:** `agents.<person>.<agent>`. Everything under `agents.<person>` is that person's.
- **A person's own agents** are in a group that holds `agent.message` on the subtree `agents.<person>`. A new agent joins
  that group when it is added. That is ruling R3's default.
- **Someone else's agents** hold nothing there until the person grants it: to one agent or a group, on one of their
  agents or on all of them.
- **Rights are separate:**

| Right | Allows |
|---|---|
| `agent.message` | sending a message or asking a question |
| `agent.ask_approval` | asking for an approval |
| `agent.read` | reading the agent's messages |
| `agent.manage` | pausing it, revoking its key, taking over its address |

- **Answering needs no grant.** Whoever was asked may answer.
- **A refusal says what is missing and who can grant it.** It does not say whether an address the caller may not see
  exists.
- **The check runs when a message is sent and again when it is delivered**, so removing a grant also stops what was
  waiting. The sender is told.

**One rule to add.** `agent-acl` leaves it to the host to say who may write a subtree grant. Here, a person may write
grants only on their own branch, and an administrator of the customer on any.

**Grants only allow.** There is no "everyone except". **They do not expire:** a grant with an end date is one the service
removes on a schedule (`scheduled-jobs`).

**An agent is never its owner.** A message from an agent is information, whoever owns that agent. It never counts as a
person's approval, and it reaches the other agent labelled as coming from an agent, with the sender's address.

## 7. Across customers, later

Everyone starts in one customer. Three things would box us in, so they are decided now:

1. **A delivery row names the recipient's customer as well as the request's.** Today the row is keyed by the request's
   customer alone, and a recipient is found only inside it. The two are equal at first. "What is addressed to me" reads
   by the recipient's customer.
2. **No code compares the two customers itself.** One function answers "may this sender reach this recipient". Today it
   refuses when the customers differ. Later only that function changes.
3. **Addresses carry their customer** (section 5.1).

What is left for later is the grant. `agent-acl` drops a customer's group on another customer's namespace, by design.
Only platform-wide groups cross, and those are an operator's tool, not something a person should need. A real
cross-customer grant should need a yes from both sides: the sender's customer allows sending out, and the recipient
allows that sender in.

## 8. Messages

They are `threetears.conversations.requests` as it stands:

- **`message`** expects no answer. **`question`** expects one. **`approval`** asks for a yes or no to something.
- **A question can be waited for or not.** Waiting is a convenience with a limit. When it runs out the question stays
  open, and the answer is delivered to the sender as a message when it comes. This is what delegation lacks.
- **Groups** expand to their members when the message is sent, as they do today.

### 8.1 What each delivery state means

No new state is needed. The existing ones get a stricter meaning for a connector:

| State | Means |
|---|---|
| `pending` | stored; nobody has it |
| `claimed` | a pod is handing it over |
| `sent` | the connector has confirmed it has the message |
| `read` | the connector has seen it land in the agent's context |
| `failed` | it can never be delivered, and why |

- A delivery that is `claimed` and never confirmed goes back to `pending`.
- A delivery that is `sent` and not `read` after a while is stuck. The sender and the recipient's owner are told, once
  each.
- A connector that cannot see inside its agent says so. Its deliveries stop at `sent` until the agent answers or marks
  the message read. The page shows the difference.

### 8.2 Guarantees

- **Nothing stored is lost.** A delivery is tried until it lands, fails for good or expires.
- **At least once on the wire, once in the agent.** The connector remembers what it has delivered and drops a repeat.
  That memory is on disk, so restarting the connector does not repeat a message.
- **Order.** Messages from one sender to one recipient land in the order they were recorded. Nothing is promised between
  different senders.
- **Work done twice.** An agent that crashes after acting and before answering may act again. The service cannot prevent
  that for an action in the outside world. Every request id is stable across retries, so the receiver can use it as the
  key that makes a repeat harmless. Where the work and the answer are in one database, both can be written in one
  transaction (`within=`, which the broker already takes).
- **Failed for good is visible.** Failed deliveries are listed, and an administrator can send one again.

### 8.3 Live text

Tokens of a reply as it is written are not messages. They go over NATS to whoever is watching and are never stored. The
final text is stored once. The first version does not carry them. A consumer that streams today keeps its own stream
until then.

## 9. The connector

One small program, built out from the channel bridge in `3tears-mcp`. It is the only way an agent connects.

- **To the agent** it is a local MCP server with a few tools: list who I may contact, send, answer, inbox, mark read.
- **To the service** it is one HTTPS connection, with the agent's key behind it.
- **For waking** it has one adapter per kind of agent:

| Kind | How a message lands | Proof it landed |
|---|---|---|
| A session run by a control plane that already sends prompts | that control plane's send queue | its transcript |
| Claude Code on its own | its channel, when the session was started with it; otherwise a hook adds it at the next turn | the agent marks it read |
| Codex | its app server starts a turn (to be tested) | the turn it started |
| An agent an app hosts | the app's own turn queue | the turn finishing |
| Anything else | the agent reads its inbox | the agent marks it read |

**An adapter never types over a person and never interrupts a turn.** It waits for the agent to be free.

**A plain `message` does not wake an idle agent by default.** It lands with the next turn. A question or an approval does
wake it. A sender may ask for a message to wake the agent, and the recipient's owner may turn that off. Every wake costs
tokens, so the quiet choice is the default.

**A remote MCP door is possible, and is not the main one.** It suits an agent that cannot run a connector. It can never
carry encrypted messages, because the service would have to read them.

## 10. Watching and administering it

- **A page and an API over the same calls:** every agent with its holder, machine and last contact; every message and its
  state; what is stuck and why.
- **Actions:** pause an agent, revoke its key, take over its address, send a failed message again, answer as yourself.
- **A person is a participant.** They have an inbox, and answer from the page, or from Slack or Discord through
  `channels`.
- **Who sees what, for now:** each person sees everything their agents sent or received. An administrator of the customer
  sees all of it.
- **Audit:** every message, answer, grant change, claim and refusal is an audit event (`agent-audit`), with ids and never
  the words.
- **Logs never contain message text.**

### Loops and cost

- **Depth is counted by the service.** The connector reports which message opened the agent's current turn, and the
  service records the chain from that. The model cannot supply or change it. Past the limit (proposed: 5) a message that
  would wake an agent is refused.
- **Each pair of agents has a rate limit, and each agent a daily limit on wakes.** Past either, messages wait and the
  owner is told.

## 11. What changes where

| Package | Change |
|---|---|
| `conversations.requests` | `StreamChannel` works across pods, notices included, and waits for the connector's confirmation before `sent`. Delivery rows gain the recipient's customer. A yes or no is its own field. The body is separate from the routing fields. |
| `channels` | Presence rows can describe an agent's holder, not only a web socket |
| `core.security` | A token made out to one service (`aud`), and a trusted-issuer list with keys fetched over HTTPS |
| `iam` | The one-time code that adds an agent |
| `agent-acl` | Nothing now. Cross-customer grants later. |
| `mcp` | The channel bridge becomes the connector |
| `services/` | The service: wiring, the directory, the page |

**Small installs.** One person on one machine should not need NATS or PostgreSQL. `core` has a one-process SQLite store.
Whether the request tables run on it has not been checked.

## 12. Encryption, later

Nothing here is built now. These rules keep it a change to the connector and the directory, not to everything:

1. **The service routes, limits and audits from the routing fields alone.** It never needs the body.
2. **The body is opaque, with a label for its format.** Plain text is the first format. Encrypted is another.
3. **A decision is a field.** Today the broker can work out yes or no from the answer's words
   (`requests.words.read_yes_no`). The side that receives those words does that before sending.
4. **Agents connect through the connector**, which is where encrypting and decrypting would happen.
5. **The directory has room for each holder's public encryption key**, and for more than one, so keys can be replaced.
6. **A group is expanded before sending**, so each recipient can have their own copy of the message's key.

**What it will cost:** the page will show who, when and the state, and not the words, unless the reader is added as a
recipient. Search inside messages goes too. An approval's yes or no stays visible to the service, which has to act on it;
whether it should also be signed by the person who gave it is a question for then.

## 13. Replacing what exists

### 13.1 A platform hub

Each step removes the old code in the same release. None starts while that platform has a large release in progress.

1. **Approvals** move to `conversations.requests`, in the hub's own process. Already designed
   ([conversation-requests-design.md](conversation-requests-design.md), section 8.1). The tables are in place and the old
   one is empty.
2. **Delegation** becomes a question that carries the real caller, a depth the service counts, and an answer that can come
   late.
3. **Late answers** to Slack and Discord use the same deliveries.
4. **Chat turns** come last, if at all. They work, and they carry all the traffic.

What a replacement must keep: at-least-once turns that move to another pod when one dies, a finished turn never run again,
the customer from a verified identity, an unclear reply never read as an approval, every approval audited, and no database
write per token.

### 13.2 Under another orchestrator's message hub

An orchestrator that talks to a message hub on its own machine keeps doing so. A connector on that machine serves the same
local protocol, and passes messages to the shared service.

- **It keeps** its dashboard, its wake rules, its escalation and its message formats. A body is opaque here, so a format
  this service does not know passes through untouched.
- **It gains** identity, more than one machine, and agents outside the orchestrator.
- **Anything its hub does by reading messages** has to stay on its side, in that local piece.
- **Its authors have to want it.** Nothing is built for this until they have been asked.

## 14. Order of work

1. **Requests across pods.** `StreamChannel` with confirmation, the recipient's customer, the decision field, the body
   kept apart. Useful to every consumer by itself.
2. **The service, the directory, grants and the connector**, with the two Claude Code adapters. Proved with three real
   agents.
3. **The page**, and Slack or Discord for people.
4. **A second vendor:** Codex.
5. **The platform hub's** approvals, then delegation, when its release is out.
6. **The other orchestrator's** local protocol, if its authors agree.
7. **Encryption**, and **cross-customer grants**, when they are wanted.

**Step 2 is done when** all of these have been seen on real agents:

- two agents on different model accounts ask and answer each other;
- one of them changes account in the middle of a conversation, and the answer still arrives;
- a service pod and a connector are each killed with messages waiting, and each message lands once;
- a second person's agent is refused, then allowed by a grant, then refused again when it is removed;
- a second session claiming an address is refused, and works when it takes over;
- two agents told to answer each other forever are stopped.

## 15. Open questions

1. **How long are messages kept?** Proposed: 90 days after they are settled, then the words go and the record of who and
   when stays.
2. **What is the service called?** It needs a name for its folder and its commands.
3. **Can the request tables run on the SQLite store** for a small install?
4. **Can a hook wake an idle Claude Code session?** If it can, the channel and its start-up option are not needed.
5. **Does Codex let an outside program start a turn in a session a person has open?**
