# Agent messaging: one shared service for agents and people

**Status:** Draft, 2027-01-01. Step 1 (section 14) is built and not released. Step 2 is being built on its own branch. Section 2 holds the owner's rulings; everything else is a proposal
until the owner agrees it.

**Where it lives:** mostly in packages that exist: `conversations` (`threetears.conversations.requests`), `channels`,
`agent-acl`, `core.security`, `iam` and `mcp`. The service is a package of its own, `packages/messaging`
(`threetears.messaging`), that wires them together: the repo's checks read only `packages/`. `services/messaging` holds its
Dockerfile and deployment files and nothing else.

## Summary

Agents need to message each other whoever owns them, whatever vendor made them, and whichever account they are signed
in to. The messaging built into coding agents today does none of that, and nobody can watch or administer it from
outside.

This design is one shared service. Messages go to an **inbox**: a lasting address for a job, not for a session. Groups of
agents and people work an inbox. An agent can work many inboxes, and an inbox can have many agents. A small
**connector** beside each agent holds its key, carries its messages, wakes it, and reports when a message has reached it.
Messages, questions and approvals are the **requests** 3tears already has. Who may contact whom is decided by the
**groups, roles and grants** 3tears already has.

The new code is the connector, the directory of addresses, and the wiring. The rest is changes to existing packages,
listed in section 11.

---

## 1. Terms

- **Agent:** something that takes turns and can be sent a message: a coding agent's session, or an agent an app hosts.
- **Inbox:** the address messages go to, written `<space>/<name>`, such as `ann/reviewer`. It is a 3tears namespace.
- **Space:** whose inboxes they are: a person, a team, or `system`.
- **Group, role, grant:** exactly what they are in `agent-acl`. A group is who. A role is a named set of actions. A grant
  says this group has this role on this inbox.
- **Works an inbox:** takes its messages, answers them, and speaks as it.
- **Personal agent:** works for one person, its **owner**. **System agent:** works for no one person.
- **Session:** the one process that is an agent right now.
- **Connector:** the program beside an agent that talks to the service for it.
- **Landed:** the message is in the agent's own context. That is not proof that it was acted on (section 9.1).
- **Run:** messages between agents with no person in between and no pause of 15 minutes.
- **Service:** the shared server. Any number of identical pods.

## 2. The owner's rulings (binding)

R1 to R11 are from 2027-01-01, R12 to R14 from 2027-01-02.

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
- **R9.** One agent can do several jobs, and several agents can share one. The grant system carries it, and it is easy to
  use. (A job is an inbox here.)
- **R10.** Each consuming app chooses its own namespaces. The shared packages fix none. The ones in this document are what
  this service uses.
- **R11.** An inbox works both as a queue and as a topic: sometimes one agent takes a message, sometimes every agent sees
  it.
- **R12.** Agents on one task must be able to talk fast and directly, across accounts and machines, with no other platform installed.
- **R13.** What earlier systems learned about messaging agents is kept (section 9.1).
- **R14.** An administrator can take over a removed person's space, to clean up. There will be two modes. In the one being built, the
  administrator can then read its messages. In the end-to-end encrypted one, later, they take over and cannot. Only the first is built now, and
  it must not make the second hard.

## 3. What is wrong today

Step 1 fixes "One process" and "`sent` proves little" for receivers that confirm.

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

**Agents have keys. Inboxes have addresses. Groups join them.** Who someone is never depends on the job they are doing.

### 5.1 Inboxes and their names

**These names are this service's choice** (R10). `conversations.requests` is told which action on which namespace means
"may take this" and "may approve this", and looks no further. An app that embeds the packages, such as a platform hub,
keeps the namespaces, groups and roles it has.

- **An inbox is a namespace of a new type, `message`,** named `messages.<space id>.<inbox id>`. The first word is the
  kind of thing, as for every 3tears namespace.
- **The stored name is made of ids. People never see them.** The directory holds the readable name, `ann/reviewer`, and
  turns one into the other. Access is matched on the stored name, so it must never clash or change. Readable names can:
  3tears turns `a.b` and `a-b` into the same text.
- **So renaming is safe.** It changes the directory and nothing else. Waiting messages and grants still hold.
- **Readable names are unique in a customer, and a freed one is not reused.** `system` is reserved.
- **A space is a row too,** `messages.<space id>`. Managing a space is a grant on it and everything beneath it.
- **No agent owns an inbox's namespace** (`owner_namespace` is empty). An owning agent would hold every action on it
  with no grant, and an inbox outlives the agents that work it.
- **Every agent starts with one inbox of its own name. Every person has one too,** which is how they are messaged.
- **The model account, machine, session and vendor are facts about a session.** They are shown, and never identify.
- **Every stored record carries the customer beside the id** from the first version (section 7).

### 5.2 One session per agent

- A connector **claims** its agent and keeps the claim alive. One claim covers every inbox the agent works.
- A second claim for the same agent is **refused** while the first is alive, unless it says it is taking over.
- **Every successful claim raises a generation number**, a takeover or not. A laptop that wakes after its claim lapsed
  has the old number, and everything it sends is refused until it claims again.
- **The claim and its number are in the database.** Presence (`channels`) shows who is connected and decides nothing: it
  does not survive NATS restarting.
- **Ending a session never discards messages.** They belong to the inbox.

### 5.3 Proving it

1. A person signs in (`iam`) and adds an agent. They get a code that works once and expires. An administrator does this
   for a system agent.
2. The connector makes its own key pair, and registers the public key with that code. The private key never leaves the
   machine.
3. The connector proves it holds the key (`iam.dpop`, which is written for this step and fixes the key type) and gets a
   token of about ten minutes, made out to this service and no other (`iam.tokens`).
4. The key can be revoked at any time, by the agent's owner or an administrator. It stops working at once for new connections, and
   open ones are closed within a second or so: whoever holds one looks at the key's row while it is open.

After step 3 the token alone is what each call carries, over HTTPS. A stolen one works until it runs out or the key is revoked. An open
connection ends with its token.

**People** prove themselves the same way where no other service signs them in: a code, a key for each of their machines, and a token of an
hour. A person's key belongs on the person's machine and never beside an agent (section 9.1). Neither kind's token is taken for the other's.

**Other issuers.** The service accepts tokens from a list of trusted issuers, each tied to the customers it may speak
for. A platform hub becomes one of them. For that it has to publish its public keys over HTTPS and mint a token
addressed to this service: its internal token is never reused here.

**The agent, its owner and its customer always come from the verified token and the directory**, never from the message.
The inbox it speaks as is named in the message, and checked (section 6.2).

### 5.4 One agent, many inboxes

- **The agent sees one list.** Each message says which inbox it came to. The connector does the looking.
- **An answer goes out from the inbox that was asked.** To start a conversation, an agent that works more than one says
  which it is speaking as. It is never guessed.
- **What waits lands together**, in order, each with its own id, sender and inbox, and each answered by its id. At most 20 at once; the
  rest are counted and follow. One wake covers them all.
- **Inboxes do not keep secrets from each other in one agent.** It has one memory. Jobs that must be kept apart need
  separate agents.

### 5.5 One inbox, many agents

A message goes to an inbox in one of two ways:

| Sent as | What happens | Good for | Address |
|---|---|---|---|
| **queue** | one copy; one agent takes it | work to be done once | `right:message.work@<inbox>` |
| **topic** | a copy for every agent working it, the sender left out | news all of them need | one `agent:` for each |

- **Each inbox has a default**, queue unless its managers choose topic. A sender may pick the other for one message.
- **A topic message goes to the agents working the inbox when it is sent.** One added later does not get it, and can
  read it in the inbox's history. Each copy is delivered, retried and marked read by itself, so one agent being away
  holds up no other.
- **A question sent as a topic is settled by the first answer**, unless the sender asks for one from everyone or from a
  set number. Those are the policies requests have today.
- **A topic wakes nobody unless the sender asks**, like any plain message. When it does, each agent woken counts towards
  the limits in section 10.
- **An approval is neither.** It goes to the people who may approve (section 6.2). It is one shared row, which any of them
  may answer: nothing in `agent-acl` lists who holds a right, so it cannot be a row for each.
- **A message to two inboxes is two requests.** An agent that works both gets one from each, and answers each from the
  inbox it came to. One request has one copy for an agent, however many ways it was reached.

For a queue:

- **One agent takes it.** Any free agent may claim the copy, and only one wins. An agent is free when it has read the last
  question it took from that inbox (`DeliverySender(inbox_unread=...)`). Messages that expect no answer are counted by themselves, 20 by
  default, and never hold back a question. Work to be done once is sent as a question.
- **A conversation stays with the agent that took it** while that agent still works the inbox. Otherwise the next
  message goes to any of them, with the conversation's history.
- **A message goes back to the inbox** when its agent's claim lapses or is taken over, or the agent stops working the
  inbox. **Being slow is not one of those:** a message that was sent and has not landed is marked stuck and people are
  told (section 8.1). Giving it to someone else could have it done twice.
- **Each hand-over has a number.** A "read" or an answer carrying an old one is refused, so an agent that lost a message
  cannot finish it behind the back of the one that has it. Confirming, reading and answering all carry it. An answer and
  the reading of its message are stored together or not at all, and a read message never goes back.
- **An agent never takes its own message.** If nobody else works the inbox, the send is refused and says so.
- **An inbox can be limited to one connected agent**, for a job that must not be done twice at once. The first that comes for its
  messages has it until its session ends. Then the next takes over.

## 6. Who may contact whom

Everything here is `agent-acl`. There is no other permission system. The actions, roles and groups below are this
service's own, like its namespaces (R10). What the shared packages require is only this: every send, take, answer and
approval is checked by the app's rule, and the sender is never believed about who it is.

### 6.1 Groups, roles and grants

- **Only groups hold grants.** A grant gives a group a role, on one inbox or on a whole space. People, agents and other
  groups are members of groups.
- **A group can work several inboxes, and several groups can work one.**
- **Nobody owns an inbox.** Whoever's group manages it is in charge of it: one person, a team, or the administrators.
- **Rights add up** across all the groups someone is in.

| Action on an inbox | Allows | Roles that have it |
|---|---|---|
| `message.work` | taking its messages, answering them, speaking as it | Worker, Manager |
| `message.send` | sending it a message or a question | Sender, Manager |
| `message.ask_approval` | asking it for an approval | Sender, Manager |
| `message.approve` | giving that approval | Approver, Manager |
| `message.read` | reading its messages without working it | Reader, Manager |
| `message.manage` | changing who works it, pausing it, granting others access | Manager |

What the service sets up, all ordinary rows:

| Group | Members | Role |
|---|---|---|
| **a space's managers** | the person; or the team's leads; or the administrators, for `system` | Manager on the space |
| **a person's agents** | every agent they own | Sender on that person's space |
| **an inbox's workers** | the agents that work it, and their owners | Worker on that inbox |

- **A person's own agents may message each other by default** (R3), including on inboxes added later: the grant is on
  the space. The managers' group gives the person's side and the agents' group gives the agent's side.
- **Everything else is closed until someone grants it.** That includes `system`, in both directions.
- **Owners are in the workers' group** because both sides must hold the right (section 6.2).
- **Working an inbox does not let anyone approve for it.** Otherwise, adding someone to help would hand them your
  approvals.
- **A workers' group is never put inside a person's agents' group.** Someone else's agent could then message that
  person's whole space.

### 6.2 What is checked

**For a personal agent, the agent and its owner must both hold the right.** That is how `agent-acl` treats an agent
working for a person. **A system agent is checked on its own.** When it acts for a person, both must hold the right.

- **Which kind an agent is was fixed when it was registered.** Leaving the owner out of a call changes nothing.
- **A system agent acts for a person only when a trusted issuer's token names that person**, never on the agent's word.
- **A person using the page is checked as themselves.**

| To | Needed |
|---|---|
| send from A to B | `message.work` on A, and `message.send` on B |
| ask for an approval | `message.work` on A, and `message.ask_approval` on B |
| take a message sent to A, or answer it | `message.work` on A, for a shared copy or one's own |
| approve | `message.approve` on B, and being a person |

**Permissions belong to the agent, not to the inbox it is speaking as.** An agent that may reach B may do so from any
inbox it works. Keeping them apart would protect nothing: the same agent could switch and send.

**Approvals go to people.** One is addressed to `right:message.approve@<inbox>`, one shared row that anyone who holds that
may find and answer. An agent never takes it. The broker lets an asker allow agents to approve (`allow_agent_approvers`); the service
always sets that to no, and ignores what the asker sent.

### 6.3 Who may change it

- **Managers of an inbox or its space decide who works it and who may contact it.**
- **Nobody grants more than they hold.** `agent-acl` ships that check (`delegation`) and the service calls it on every
  grant.
- **Adding someone to a group needs `message.manage`** on the group's space. If the group does more than send to somebody
  else's inbox, it needs `message.manage` there too. The `delegation` check is not used here: it would stop a manager
  adding a helper whenever some third person had granted the group something.
- **Adding another person's agent takes both people.** The manager adds the person. That person adds their agent. Only an
  agent's owner may add it to anything; for a system agent, an administrator.
- **When a person's last agent leaves a workers' group, the person leaves too**, unless they were added to work the
  inbox themselves.
- **Granting a group access grants it to whoever joins it later.** The page says so where the grant is made.
- **Nobody grants on a whole space but its managers.** `agent-acl` leaves that rule to the service.
- **A new person's space, groups and first grants are written by the service**, not by the person, who holds nothing yet.
- **There is always an administrator.** Nobody can remove themselves as one, or take back the grant that makes them one.
  Another administrator does it.
- **A grant outlives the person who made it.** Removing a person lists what they granted, to keep or remove. Keys they registered for system
  agents are listed too.
- **A removed person's space can be taken over by an administrator** (R14), as a command of its own, never by itself, and recorded. They are then its
  manager: they close what is open, hand on what waits, and retire its inboxes. None of that needs the words of a message, so it will work the same
  when messages are encrypted.
- **Each change is one command and one transaction**: make an inbox, add a worker, let someone in, take them out.

### 6.4 When it is checked

- **On every send, every claim and every answer.** Not once at connection.
- **Again at delivery**, so removing a grant also stops what was waiting. The sender is told.
- **Leaving a workers' group takes effect at the next check.** What the agent had not read goes back to the inbox.
- **If grants cannot be read, the act is refused and nothing is taken away.** The refusal says it may be tried again. Messages an agent
  already has stay with it: not knowing is not a no.
- **Answering needs no grant to send back to the asker.** It still needs `message.work` on the inbox that was asked.
- **A refusal says what is missing and who can grant it.** It does not say whether an address the caller may not see
  exists.

### 6.5 The agent is always recorded, not only the inbox

Every message and answer stores both: which inbox, and which agent or person was speaking as it.

- **An agent is never its owner.** A message from an agent is information, whoever owns that agent. It never counts as a
  person's approval, and it arrives labelled as coming from an agent.

### 6.6 Limits of the grant system

- **Grants only allow.** There is no "everyone except".
- **They do not expire.** One with an end date is removed on a schedule (`scheduled-jobs`).
- **Nesting is three levels by default**, counting the member. Nothing above nests, so one level is free, for a group of
  groups.

## 7. Across customers, later

Everyone starts in one customer. Three things would box us in, so they are decided now:

1. **A delivery row names the recipient's customer as well as the request's.** Today the row is keyed by the request's
   customer alone, and a recipient is found only inside it. The two are equal at first. "What is addressed to me" reads
   by the recipient's customer. Built: the row has `recipient_customer_id`, and the stream's reads use it. `unread`, for an
   agent's own address, still reads by the request's customer; its index changes with the first grant across customers.
2. **No code compares the two customers itself.** One function answers "may this sender reach this recipient"
   (`MessageRights.may_reach`). The first version refuses when the customers differ. Later only that function changes.
3. **Addresses carry their customer** (section 5.1). Today's do not.

A system agent that serves every customer waits for this too. `agent-acl`'s tables allow only certain types of namespace
outside a customer, and `message` would have to be added.

What is left for later is the grant. `agent-acl` drops a customer's group on another customer's namespace, by design.
Only platform-wide groups cross, and those are an operator's tool, not something a person should need. A real
cross-customer grant should need a yes from both sides: the sender's customer allows sending out, and the recipient
allows that sender in.

## 8. Messages

They are `threetears.conversations.requests` as it stands:

- **`message`** expects no answer. **`question`** expects one. **`approval`** asks for a yes or no to something.
- **A question can be waited for or not.** Waiting is a convenience with a limit. When it runs out the question stays
  open, and the answer is delivered when it comes. This is what delegation lacks.
- **An answer is delivered like a message, and wakes the agent that asked** (section 9). It gets its own stored row, written in the same transaction as the answer.
  Step 1 built this, for the askers an app names.
- **The answer goes to the agent that asked.** If that agent no longer works the inbox it asked from, it goes to one
  that does.
- **As a queue or as a topic:** section 5.5.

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
- A delivery that is `sent` and not `read` after a while is stuck. The sender and the inbox's managers are told, once
  each. A manager may hand it, with the rest of its conversation, to another agent.
- A delivery that is `sent` goes back to `pending` by itself only in the cases in section 5.5.
- A connector that cannot see inside its agent says so. Its deliveries stop at `sent` until the agent answers or marks
  the message read. The page shows the difference.

### 8.2 Guarantees

- **Nothing stored is lost.** A delivery is tried until it lands, fails for good or expires.
- **At least once on the wire, once in a session.** The connector remembers what it has delivered and drops a repeat. An
  inbox's message that went back and came again has a new number, and is shown again with it.
  That memory is on disk, so restarting the connector does not repeat a message.
- **A message can reach two agents in one case:** the first received it, and went away before it was marked read. The
  second copy says it may have been started.
- **Order.** Messages in one conversation land in an inbox in the order they were recorded. The next is not handed over
  until a connector has confirmed the one before, or it has failed. Nothing is promised between conversations.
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

One small program, built out from the channel bridge in `3tears-mcp`. It is the only way an agent connects,
and one connector serves every inbox its agent works.

- **To the agent** it is a local MCP server with a few tools: list my inboxes and who I may contact, send, answer, inbox, mark read.
- **To the service** it is one HTTPS connection, with the agent's key behind it.
- **For waking** it has one adapter per kind of agent:

| Kind | How a message lands | Proof it landed |
|---|---|---|
| A session run by a control plane that already sends prompts | that control plane's send queue | its transcript |
| Claude Code on its own | its hooks: see below | the hook that added it |
| Codex | its app server starts a turn (to be tested) | the turn it started |
| An agent an app hosts | the app's own turn queue | the turn finishing |
| Anything else | the agent reads its inbox | the agent marks it read |

**Claude Code is told through its hooks, and sends through MCP tools.** One plugin installs both, with nothing to add to
the command that starts a session. From its documentation, January 2027:

| When | Hook | What it does |
|---|---|---|
| Claude is working | `PostToolBatch` | adds the message between two steps, without stopping the work |
| The turn is ending | `Stop` | keeps Claude going when a question or approval is waiting |
| Claude is idle | a background hook with `asyncRewake` | waits beside the session, and wakes Claude when a message comes |
| The session starts, or a person types | `SessionStart`, `UserPromptSubmit` | adds what came while it was away |

- A hook may add 10,000 characters. A longer message is announced, and the agent reads it with the `inbox` tool.
- **Built as `packages/connector`, 2027-01-02**, and tried in real sessions of 2.1.358: twenty messages with nobody helping, each waking in under 0.1
  seconds. What those sessions taught:
  - The MCP server process is the connector. The Claude Code process id is what it and the hooks have in common.
  - `UserPromptSubmit` starts a waiting hook too. After Esc no other hook runs, and the session could not be woken again.
  - Esc fires no hook. It is read from the session's record.
  - A headless run does not end while a hook waits, so it never gets one.
  - At `Stop` a hook adds context and does not block: a block is shown to the person as a problem.
- **`asyncRewake` wakes an idle session.** Tested on 2027-01-01 on Claude Code 2.1.358, in a real interactive session: in one
  to two seconds, again after the next turn, and before any first turn when `SessionStart` starts it. A half-typed draft
  stays in the box. The hook ends with the session. Not tried yet: past its `timeout`, and across a change of account.
- **Claude Code's channels are not needed.** They stay as the second way. They are a preview, an unlisted channel needs a development option at
  every start, and a message waits for the next turn. Its MCP events are a beta with the same limits.

**An adapter never types over a person and never stops a turn.**

**What wakes an idle agent:**

| Wakes | Waits for the next turn |
|---|---|
| a question | a plain `message` out of the blue |
| the answer to its own question, or word that it failed or expired | "still waiting", "stuck" and limit notices, and progress notes |
| any message in a conversation in which both sides wrote in the last 15 minutes | a turn a person opened at the keyboard, and its reply: nobody is told |

A sender may ask for a plain message to wake the agent, and the inbox's managers may turn that off. Approvals go to people, never to
an agent.

**How fast:** a message reaches an idle agent within two seconds, and a working one at its next step, whichever accounts and machines
they are on (R12).

**A remote MCP door is possible, and is not the main one.** It suits an agent that cannot run a connector. It can never
carry encrypted messages, because the service would have to read them.

### 9.1 What earlier systems learned

Three systems that message or drive coding agents were read for this on 2027-01-02. What follows cost them real failures. Each
rule has a place in the build plan and a test.

**What becomes of a question**

- **Read is not answered.** When the turn that took a question ends without an answer, the asker is told which it was: a person stopped it, it
  failed (model error, usage limit and when it lifts, lost login, turn limit), or it ended saying nothing. The question stays open. Text from a stopped turn is
  marked incomplete and is never the answer.
- **A turn refused at a usage limit did not happen.** Its messages are shown again, first, when the account has room or is changed.
- **Compaction, `/clear` and resume take text out of an agent's memory.** After each, the connector gives back the questions it still holds, with
  what it needs to answer them. A session start caused by compaction is neither a new session nor an idle one.
- **"I have started" is not the answer.** A progress note leaves the question open, wakes nobody and restarts the clock that calls it stuck.
  Limits are on silence, never on total time.
- **An agent is reminded of what it is waiting for** at each turn: whom it asked, how long ago, landed or not. Without it, agents ask again. The send
  tool shows a question already open to that inbox, and refuses only the same one.
- **A message can be taken back,** with three results: taken back, already landed, unknown. Unknown is never shown as taken back. An agent
  working on a question that is withdrawn is told.
- **A message handed over five times without landing has failed.** The sender is told, and what waited behind it moves on.

**Loops and stops**

- **Count the run, not the rate.** Real loops are slow, and a rate limit missed every one. A person's message or a pause ends a run. The same words
  sent three times in a run are held at once; otherwise a run is held at 100 messages.
- **Held, never dropped or refused.** Limits that dropped messages lost real work. What is over the limit waits in order, the owners are told, and one
  action lets it go on.
- **Agents can end a conversation.** One pair ran for 26 hours because neither could. Closing tells the other side once.
- **One action by a person stops a conversation,** whoever is in it. A stopped message is closed as stopped and never run again. A server
  shutting down is not a stop. A pause outlives a restart.

**What the agent and its person see**

- **The label is in the text,** not beside it: who it is from, that it is an agent and not your person, when it was sent and how long it waited. The
  words are fenced with a marker the sender cannot guess (`threetears.langgraph.fence`). Names are readable and cleaned. A message that
  may have been started elsewhere says so.
- **The person at the keyboard sees one line** when something lands or wakes the session: what and from whom.
- **The send tool says the plain truth:** stored, waiting and why (nobody connected, busy, at a menu), landed or refused, and that the answer will
  come by itself. A refusal says whether to try again. Too long is refused, never cut.
- **What opened the turn is recorded from evidence:** a message, a person, something else, or unknown. Never the last known sender. The agent's own
  permission hooks can read it.

**The connector**

- **Hooks never delay or fail the agent.** They read local state only, exit 0 and print nothing without a message. Only the waiting hook waits.
- **Alive is not able.** The connector reports the last hook it heard, and tells "silent", "not installed" and "could not tell" apart. Installing
  ends with one message seen to land.
- **Printed is not landed.** A message is marked read at the next hook or from the transcript, not when a hook printed it.
- **Only the session that holds the claim takes messages:** not a headless run beside it, and not a subagent. One lock covers every hook.
- **A lost reply to a send is "unknown".** The connector makes the id before it sends and repeats the same one. The same id with the same words is
  a success. An id is never made from the words: asking again later is a new question.
- **Both ends notice a dead connection.** Silence longer than three heartbeats means connect again. A stopping server closes its streams
  within seconds.
- **A refused key or a lost claim is said aloud** to the agent and the person, and not retried for ever.
- **The key beside an agent is the agent's.** It can read it, so nothing that needs a person rests on it.
- **Old and new versions work together.** Each side says what it can do. New fields are optional.

## 10. Watching and administering it

- **A page and an API over the same calls:** every agent with its session, machine, inboxes and last contact; every inbox
  with who works it, who manages it and who may contact it; every message and its state; what is stuck and why.
- **Actions:** pause an agent or an inbox, revoke a key, change who works an inbox, send a failed message again, answer as yourself.
- **A person is a participant.** They have an inbox, and answer from the page, or from Slack or Discord through
  `channels`.
- **Who sees what, for now:** each person sees everything their agents sent or received, and the inboxes they
  manage or may read. An administrator of the customer
  sees all of it.
- **Audit:** every message, answer, grant change, claim and refusal is an audit event (`agent-audit`), with ids and never
  the words.
- **Logs never contain message text.**

### Loops and cost

- **The run is counted by the service** (section 9.1). The connector reports what opened the agent's current turn, and the service records the chain
  from that. The model cannot supply or change it. A run is held at 100 messages, or at once when the same words come three times.
- **Each agent has a daily limit on wakes.** Past it, messages wait and the agent's owner is told, or the administrators for a system agent.
- **Held messages keep their order, and do not free themselves by waiting.** One action by a person in the conversation lets them go on.
- **Both are settings,** and a test sends a fast, real exchange that must not be held.

## 11. What changes where

| Package | Change |
|---|---|
| `conversations.requests`: delivery | `StreamChannel` works across pods and waits for the connector's confirmation before `sent`. An answer gets a stored row for the asker, in the answer's transaction. Each hand-over has a number. The stream follows the order messages were recorded, one at a time per conversation and recipient. **Built in step 1.** A `sent` copy goes back when its agent is gone or has left the inbox. **Built in step 2.** |
| `conversations.requests`: who | An agent's inbox, sweep and "read" find what was sent to the inboxes it works; today they find only its own address. Deciding who may take or answer checks the agent's owner as well, and rechecks a copy sent to one agent. The app answers both through one new interface, `Inboxes`: which addresses are inboxes, which an agent works, who works one, whether it may (its owner included), whether who sent a message still may, and whether an agent is gone. `AddressResolver` and `Answerer` stay as they were, and an app with no inboxes passes none. **Built in step 2.** |
| `conversations.requests`: records | The recipient's customer and the agent that took it are on the delivery. The inbox is beside the asker. **Built in step 2** (v007). |
| `channels` | Presence rows can describe an agent's session, not only a web socket |
| `iam` | The one-time code that adds an agent, and a list of trusted issuers whose keys are fetched over HTTPS. Key proof and tokens made out to one service are there already. |
| `agent-acl` | Nothing now. The service declares its own namespace type, actions and roles. Cross-customer grants later. |
| `mcp` | The channel bridge stays. What it shares with the connector (`packages/connector`, **built in step 7**) is in `interfaces` |
| `packages/messaging`, new | The service: wiring, the directory, sessions' claims, the rules in section 6.3, the page |
| `services/messaging` | The Dockerfile and deployment files |

**Small installs wait.** One person on one machine should not need NATS or PostgreSQL. `core` has a one-process SQLite store,
but the request tables do not run on it as written, and key proof needs NATS.

## 12. Encryption, later

Nothing here is built now. These rules keep it a change to the connector and the directory, not to everything:

1. **The service routes, limits and audits from the routing fields alone.** It never needs the body.
2. **The body is opaque, with a label for its format.** Plain text is the first format. Encrypted is another. Answers and
   the note on a closed request are bodies too; today an answer's words are also copied into the outcome.
3. **A decision is a field.** The broker takes one today (`decisions`, `value`). It can also work out yes or no from the
   answer's words (`requests.words.read_yes_no`). A connector or page does that before sending, and sends the field.
4. **Agents connect through the connector**, which is where encrypting and decrypting would happen.
5. **The directory has room for each agent's public encryption key**, and for more than one, so keys can be replaced.
6. **Each agent that may read a message gets its own copy of the message's key.** For an inbox, that is every
   agent working it when the message is sent. An agent added later cannot read what was sent before, unless someone who can read it
   shares the key. That has to be settled before this is built.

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

1. **Requests across pods.** Delivery from any pod, confirmed by the receiver, in order; answers stored for the asker.
   Useful to every consumer by itself. Built; how it works: `docs/conversation-requests-design.md`, "The stream across
   pods".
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
- an answer given while the asker is offline is waiting when it returns;
- a service pod and a connector are each killed with messages waiting, and each message lands once;
- a second person's agent is refused, then allowed by a grant, then refused again when it is removed;
- a second session claiming an agent is refused, and works when it takes over;
- a session whose claim lapsed while it slept is refused when it wakes, until it claims again;
- one agent works two inboxes, answers from the one that was asked, and is refused as one it does not work;
- an agent is refused what its owner may not do, and an owner's rights alone do not let their agent in;
- a system agent reaches only what it was granted, and a personal agent cannot pass as one;
- one person puts their agent to work on another's inbox only after being added to it, and neither can then approve for
  it;
- a topic message reaches every agent working the inbox once each, including one that was offline;
- two agents work one inbox as a queue: each message is taken once, and when one is killed the other gets what it had not read;
- a slow agent's message is marked stuck and is not given to another;
- an agent leaves an inbox with messages waiting, and they go to the other agent;
- an inbox is renamed with messages waiting, and they still arrive;
- two agents told to answer each other forever are held, and go on when a person says so;
- two agents on one task, on different accounts and machines with nothing else installed, exchange 20 messages with no person helping, each reaching an
  idle agent within two seconds;
- a question waiting behind an unread plain message still wakes the agent, and its answer wakes the one that asked;
- a person presses Esc on a question, and a usage limit ends another: each asker is told which, and can still be answered;
- an agent answers a question after its conversation was compacted;
- the person at the keyboard sees who each message came from.

## 15. Questions

**Decided on 2027-01-01**, in the [build plan](../.prawduct/artifacts/build-plan-messaging-service.md):

- **Messages are kept 90 days after they settle.** Then the words go and the record of who and when stays. It is a setting.
- **The package is called `messaging`.** The owner may rename it before the first release.
- **Small installs wait:** the request tables do not run on the SQLite store as written.
- **`asyncRewake` wakes a session that is already idle** (section 9), so the channel and its start-up option are not needed.

**Open:**

1. **Does Codex let an outside program start a turn in a session a person has open?**
