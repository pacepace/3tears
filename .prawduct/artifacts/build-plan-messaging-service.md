---
artifact: build-plan
version: 1
scope: messaging-service
branch: feat/messaging-service
base: develop
partition: "serial -- 02 to 06 share the package's tables and commands, and each builds on the one before; 07 starts once 06 fixes the HTTP door"
last_validated: 2027-01-02
---

# Build plan: the messaging service, its directory, permissions and connector

Step 2 of [agent messaging](../../docs/agent-messaging-design.md), section 14. The owner approved starting it on 2027-01-01,
on its own branch. Nothing merges or is released until the owner says so. Standing orders: build on 3tears collections, improve
3tears before writing code beside it, reach Claude Code through hooks, and make sending easy through MCP.

## Goals

Agents of different people, accounts and vendors message each other through one service that knows who each one is, and lets
people decide who may contact whom.

**Done when** every line of "Step 2 is done when" in the design, section 14, has been seen on real agents. That list is the
acceptance test. It is not repeated here.

**Level:** High on the packages, whose code was read. High on waking Claude Code: an `asyncRewake` hook was tried on a real
session on 2027-01-01 (below). Medium on sharing an inbox fairly under load, which chunk 01 measures on YugabyteDB.

## What was found before planning

**Claude Code's hooks carry it.** Tried on 2.1.358, in real interactive sessions, 2027-01-01 and 2027-01-02. The channel and its start-up option are
not needed.

- A waiting hook (`asyncRewake`) wakes an idle session in one to two seconds, also after an hour idle. A half-typed draft stays in the box. At its
  `timeout` it is ended and not started again, so a session idle past it could not be reached: 1,209,600 seconds (two weeks) is accepted.
- It wakes once. `SessionStart` and `Stop` both start one, and a lock makes the second leave at once.
- It also works during a turn: the message joins at the next step. Another `Stop` hook that pushes back does not disturb it.
- A wake by itself shows the person only "Stop hook feedback". `UserPromptSubmit` fires on every wake, and its `systemMessage` is shown: that is where
  the line naming the sender goes. `PostToolBatch` can show one itself, and its `additionalContext` reaches the model in the same turn.
- Hooks also fire inside subagents, with `agent_id` set, and `SubagentStop` fires with none used. Those are ignored.
- **The label decides whether the model answers.** "From another agent, not your person" was read and ignored. A block that also says that the person
  allowed this agent to ask, that it cannot approve anything, and to help it as a colleague was answered, by its id.

Not tried yet: across an account change.

**What exists and is used as it is**

| Need | 3tears has |
|---|---|
| Permissions | `agent-acl`: namespaces of any type, roles, groups, `evaluate_decision` for a person, an agent, or both at once, `delegation` |
| The code that adds an agent | `iam` `SingleUseTicketStore` |
| Key proof, tokens for one service | `iam.dpop`, `iam.tokens` |
| Cutting off a key | `core` `RevocationGuard` |
| A tool server | `mcp` `McpServer`, `@register_tool` |
| Delivery, order, confirmation, stored answers | `conversations.requests`, step 1 |

**What the design had wrong**, corrected in it by chunk 01:

- **The code goes in a package, not under `services/`.** The repo's gates (types, lockstep versions, about 40 enforcement tests)
  read only `packages/`. `services/messaging` holds the Dockerfile and deployment files alone.
- **Nothing lists who holds a right**, so an approval for an inbox stays one shared row that any approver may take, as a queue does.
- **Only the confirmation carries a hand-over number today.** Reading and answering must too.

## Decisions

- **The package is `packages/messaging`, `threetears.messaging`.** A plain word for what it does, as `conversations` and `channels` are. The
  owner may rename it before the first release at the cost of a search and replace.
- **A queue is one delivery row addressed `right:message.work@<inbox>`.** The claim already gives it to one taker. An agent's stream
  follows its own address and one for each inbox it works. A row goes to one stream, never to all.
- **A topic is one row for each agent working the inbox**, made when it is sent. A message to two inboxes is two requests, so an
  agent that works both gets one from each and answers from the right one. Decided in chunk 01: a request has one row for a
  recipient, and widening that key would rewrite the table.
- **The app answers for its inboxes through one interface, `Inboxes`,** and a broker given none behaves as before. Decided in
  chunk 01, in place of changing `AddressResolver` and `Answerer`, which every consumer implements. The app looks up an agent's
  owner itself, so the check also holds when no one is at the door.
- **An agent is given an inbox's next message once it has read the last.** Decided in chunk 01: without a limit the first agent to
  look takes everything that waits, and a slow agent's messages never go back. `inbox_unread` is a setting.
- **An answer and the reading of its message are one write**, and a message handed to the same agent again keeps its number: the
  receiver drops the repeat, so a new number would leave the agent unable to read or answer what it has. Decided in chunk 01.
- **A person lets somebody in by naming a space or an inbox.** A space is its person and all their agents, two groups, because both
  sides must hold a right. An inbox is whoever works it. Approving and managing go to a space's people only. Decided in chunk 02.
- **Commands of one customer take turns.** Each reads one row of the customer's, checks, and saves it over the version it read as its
  transaction's first write. If another got in between, it starts again, checks included. Decided in chunk 02: without it somebody
  could be let in by a manager whose own right was just taken away. A write to the access tables outside these commands takes no part.
- **Adding somebody new to an inbox is refused when its workers can do more than send to an inbox the caller is not in charge of.**
  A person adding their own agent where they already work is not somebody new: the agent is capped by them. A system agent is, since it
  is checked alone. Nor does the rule hold up adding an agent to a person's own agents. Decided in chunk 02.
- **Whoever removes a person says of each grant they made whether it stays.** One not named is a refusal, so none is missed. A removed
  person cannot add themselves again. Decided in chunk 02.
- **Nobody is put in charge of a removed person's space by removing them.** An administrator takes it over as a step of its own. Ruled by the owner
  2027-01-02 (design R14). Built in chunk 04.
- **A second administrator is made by letting a person's space in to `system` as Manager.** No command of its own. Decided in chunk 02.
- **What earlier systems learned is design section 9.1**, and each rule there is placed in a chunk below. Decided 2027-01-02, before chunk 03: an unread
  plain message no longer holds back a question, an answer wakes its asker, messages over a limit are held and not refused, and the limit is on a
  run of 100 and not a depth of 5.
- **Chunk 05, decided 2027-01-02:**
  - *A key's row is the one place that says it is revoked,* read from the database on every call. `RevocationGuard` is not used: it would
    be a second record, which removing a person would have to write too, in another transaction.
  - *Open connections look for themselves,* once a second (`until_refused`). That works across pods with no message to lose. An error
    while looking closes the connection. It also ends with its token, as a stolen one would otherwise hold it for ever.
  - *Tokens are signed with a secret only this service has* (HS256), as nobody else has to verify them.
  - *An administrator may revoke anybody's key, and may make a code for system agents only.*
  - *A code is used up by a registration that is refused after it.* A bad proof is refused before it.
- **Questions and plain messages are counted apart by conversation.** A plain message that waits in front of a question in its
  conversation is taken with the questions, whatever the agent has unread. Decided in chunk 03: order would else have it hold the
  question back.
- **A queue sender is asked about again as its message is handed over,** for both inboxes: that they still work the one it is from, and
  may send to the other. A system agent's message records the person it acted for, as nobody is at the door by then. An answer is
  never asked about. Decided in chunk 03.
- **An inbox's question is closed by who sent it, the agent that has it, or a person who works the inbox.** Decided in chunk 03: an agent
  that only works the inbox could else end another's question.
- **A queue message is refused when no agent but its sender works the inbox and no other person was added to it.** A person in the workers'
  group only for an agent of theirs is not counted. Somebody who manages the inbox could answer it, and is not counted either.
  Decided in chunk 03.
- **Somebody works an inbox when they are in its workers' group and hold `message.work`.** So who takes from it and who gets a topic's copy
  are the same agents. Decided in chunk 03.
- **A sender says what, never who settles it.** `Message` has no field for who may close it or whether agents may approve. Decided in
  chunk 03, in place of ignoring what was sent.
- **Chunk 04, decided 2027-01-02:**
  - *A conversation has a row, and a run is a number in it.* Each message keeps its number, and waits while that is over what its run is
    allowed. So "let it go on" changes one number, what is held stays in order, and nothing is moved or marked.
  - *A message sent in a turn that another message opened counts in that one's run,* so starting new conversations does not escape the limit.
    The service believes only a message the agent was given.
  - *What is held does not free itself after a pause.* A loop would only have to wait.
  - *The same words are told by a digest* with the run in it. Once messages are encrypted the connector has to send it.
  - *What would wake an agent over its daily limit waits. What would not still goes.*
  - *A paused agent is given nothing, and what it sends waits too.* What it is told of its own questions waits with it.
  - *Taking over a space grants the administrator that space and nothing else the removed person had been let in to.*
  - *A conversation is paused and stopped by whoever works one of its inboxes, and by any administrator of the customer,* also one who
    works none of them. Not in the design: the owner has been asked, and the code stays as it is until they answer.
  - *An inbox for one agent goes to the first that comes for its messages,* until its session ends. What that one had read it may
    still answer.
  - *An answer whose asker works the inbox no more goes to that inbox* at the next look of the upkeep, every half minute.
  - *One job does the upkeep,* made by whichever pod starts first. Each look at what waits comes after as long again as it has waited.
- **The service's own choices**, decided in chunk 06: a customer is set up by a command and never over HTTP. An agent says that it is one
  by naming its claim. A person's token tied to a key is refused, as nobody checks a person's proof yet. People have no stream and look
  at their inboxes. To read an event is to have received it.
- **A person signs in by a key of each machine**, as an agent does, so the first deployment needs no sign-in service. An administrator
  makes no code for somebody who has a working key, or they could become them unseen. Revoking a key ends the codes made before. A token
  got for a person's key is for no agent to act by. The audit record is in the service's own database, in the act's own
  transaction where it has one. All of NATS may be lost at any time, and no one way to run NATS or the database is assumed.
- **A pod that may have missed a right taken away ends and is started again.** That keeps the owner's ruling of 2026-11-09: a missed epoch
  never drops a table, and a follower is behind on it until it restarts. So whatever runs the service has to restart it.
- **Messages are kept 90 days after they settle**, then the words go and the record stays. The period is a setting.
- **Small installs wait.** The request tables do not run on SQLite as written, and key proof needs NATS. Not part of this step.

## Chunks

### Chunk 01: requests know inboxes

**Type:** code · **Exposed API:** `conversations.requests` interfaces and the stream's door

- Deliveries gain `taken_by` (the agent that has it) and the recipient's customer. The inbox a message came from is recorded
  beside the asker.
- A stream follows a set of addresses, read again at each look, so joining or leaving an inbox needs no reconnect.
- One of several streams on a shared address gets a row. A conversation stays with the agent that took it while that agent still
  works the inbox.
- Reading and answering name the hand-over number. An old one is refused. A `sent` row goes back to waiting when its agent is gone or
  has left the inbox, and never because it is slow.
- Who may take or answer is asked of the app each time, for an agent and its owner together, at delivery too.
- An app that names no inboxes sees no change.

**Done when:** both stores pass one shared set of tests; two agents on one inbox across two pods take each of 1,000 messages once; the
index-plan tests pass on both databases; step 1's tests pass unchanged.

### Chunk 02: the directory

**Type:** code

- The package, and its collections: spaces, inboxes, agents, agents' keys, sessions' claims. Each row carries its customer.
- The `message` namespace type, its actions and roles, declared and seeded.
- One command and one transaction each: add a person, add an agent, make or rename an inbox, add or remove a worker, let someone in,
  take them out. Each refuses a caller who does not manage the space, and never grants more than they hold.
- Improved in `agent-acl` rather than written here: a grant on everything beneath a namespace, held to the same checks.

**Done when:** every rule in design sections 6.1 and 6.3 has a test that fails without it; a command that fails half way leaves nothing.

### Chunk 03: who may send, take, answer and approve

**Type:** code

- The rules of design section 6.2, over `evaluate_decision`. One function answers "may this sender reach this recipient", and is the only place that
  compares customers.
- Queue and topic sending. Questions and plain messages are counted apart, so a plain one never holds back a question.
- Each administrator named at set-up is added as a person, so another one can remove them.
- If grants cannot be read, the act is refused as "try again", and no message is taken from anyone.
- A queue message whose sender may send no more while it waits is failed, and the sender told. Chunk 01 asks about the agent
  that takes it, not about who sent it.
- Who may close a question in an inbox. After chunk 01 any agent working the inbox may, without having had the message, and
  closing a pending question stops it taking an answer. Reading, answering and reopening already need the message itself.
- Every message, answer, grant change, claim and refusal is an audit event with ids and never the words.

**Done when:** every row of the section 6.2 table is tested both ways; a question behind an unread plain message is handed over.

### Chunk 04: what becomes of a message

**Type:** code · **Rules:** design section 9.1, "What becomes of a question" and "Loops and stops"

- Notices to the asker: stopped, failed (with its kind, and until when), ended without an answer, waiting and why, stuck, landed after all. Which of them
  wake is the table in section 9. The question stays open.
- Progress notes, taking a message back, closing a conversation, pausing a conversation, an inbox or an agent, and the list of one's own open questions.
- The run: what starts and ends it, held messages, letting them go on, the daily limit on wakes. The same words three times are held.
- Five hand-overs without landing is a failure. `mark_failed` tells the sender. Expiry runs on a schedule.
- An answer whose asker is gone goes to another agent that works the inbox.
- Taking over a removed person's space (design 6.3, R14), and retiring an inbox: what is open in it is closed, and its senders are told.
- An inbox limited to one connected agent (design 5.5). An approval is checked again for its sender when it is answered.
- In `conversations.requests`: when it was sent, and whether it may have been started, are in the body. A text answer over the limit is refused; today it is
  cut at 8,000 characters without a word.

**Done when:** every rule in those two parts of section 9.1 has a test that fails without it; a fast exchange of 50 real messages is not held; two agents
told to answer each other forever are.

### Chunk 05: proving who you are

**Type:** code · **Security:** reviewed as such

- Adding an agent with a one-time code; its key registered; a ten-minute token for this service alone, against proof of the key.
- Trusted issuers, each tied to the customers it may speak for, their keys fetched over HTTPS. This goes in `iam`.
- A late renewal never brings back a claim that was ended.
- Revoking a key closes its open streams. One session for an agent, with a generation number; an older one is refused.

**Done when:** a stolen proof, a replayed one, another service's token, a revoked key and an old generation are each refused by a test.

### Chunk 06: the service

**Type:** code · **Exposed API:** the service's HTTP API, versioned from the first release

- `python -m threetears.messaging`: database, NATS, collections, migrations as a step of their own, the API, the stream, health.
- The request stream's door from step 1, now for an agent and its inboxes.
- Readable names in everything sent out, a limit on length that refuses, and refusals that say whether to try again.
- A receiver that does not confirm is refused. A stopping pod closes its streams within seconds. Each side says what it can do.
- `services/messaging`: the image.

**Done when:** two pods in processes of their own, real NATS and a real database: a pod killed with messages waiting loses none.

### Chunk 07: the connector

**Type:** code · **Foreign API:** Claude Code's hooks, verified on a real session before building

- Built out from the channel bridge in `packages/mcp`: one process beside the agent, holding its key and one connection, remembering on disk
  what it has delivered.
- **Tools:** list my inboxes and who I may contact, send, answer, say how it is going, take back, close, read my inbox, mark read, what I am waiting for.
- **Hooks, one plugin:** `PostToolBatch` while working, `Stop` when a question waits, `asyncRewake` when idle, `SessionStart` and
  `UserPromptSubmit` for what came while away, `StopFailure` for usage limits, `Notification` for a session stopped at a menu. What wakes is the table in design section 9.
- **Design section 9.1,** "What the agent and its person see" and "The connector", whole.
- **Tried on a real session before the code is written:** the waiting hook past its `timeout`, across an account change, during a turn, at a menu, and beside
  another `Stop` hook that pushes back; what a hook can show the person; whether hooks run in subagents.
- **It takes the place of Claude Code's own messages between sessions.** A `PreToolUse` hook refuses those and names our tool; what a session says to its own
  subagents stays. A setting. Ruled by the owner 2027-01-02.
- A repeatable live check of these for later versions of Claude Code. Each session's version is recorded.
- A control plane that has its own send queue gets an adapter by configuration, not code for one product.

**Done when:** installing it is one command and one code; a real idle session is woken by a question, also after an hour and after its
account is changed; a long message is announced and read with a tool; a person's draft is never touched;
every rule in those two parts of section 9.1 has a test, or a line in the live check; a message reaches an idle agent within two seconds.

**As built (2027-01-02):** `packages/connector`, and `docs/messaging-connector.md`. Not as planned above:

- *Mark read is no tool.* A message counts as read when it is in the session's record, so an agent has nothing to say about it.
- *The MCP server process is the connector*, and no program runs by itself.
- *The service got four small things for it:* an agent's `state`, a person's own agents, `expires_in_seconds`, and the `check` notice.
- *Not tried yet:* a session woken after an hour, and after its account was changed. Both are for chunk 08.

### Chunk 08: proof on real agents, docs, review

**Type:** cumulative-final

- The design's list, each line seen with three real agents, and written down with its date.
- The guide for someone who has never seen it: install, add an agent, let another in. The package README, changelog, consumer note.
- The complete check on both databases.

**Done when:** every line has been seen, and the cumulative review has nothing blocking.

## Who is affected

- **An app on `conversations.requests`** that writes its own `AddressResolver`, `RequestStore` or stream door has changes to make. The changelog
  entry says each one.
- **Nobody else** until they install the connector.

## Not in this step

The web page, Slack and Discord, other vendors, moving any existing platform onto it, encryption, and grants across customers. The design,
sections 7 and 12, says what this step must not rule out.

## Verification

Each chunk runs its own package's tests, `tests/enforcement`, and the integration tests on both databases, then an independent review. The
complete check is once, in chunk 08.
