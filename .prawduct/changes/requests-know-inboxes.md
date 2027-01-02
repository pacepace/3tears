---
schema: 1
type: feature
scope: requests-know-inboxes
date: 2027-01-01
title: Several agents can work one inbox, and each message is taken by one of them
---
- **conversations:** an app names some `right:` addresses as inboxes with an `Inboxes` of its own
  (`RequestBroker(inboxes=...)`). An agent's stream follows the inboxes it works, read again at each look, and each message
  goes to one agent. A conversation stays with the agent that took it while that one works the inbox.
- **conversations:** what an agent had not read goes back to the inbox when the agent is gone or has left it, and never
  because it is slow (`RequestBroker.give_back`).
- **conversations:** reading and answering name the hand-over number, and an old one is refused.
- **conversations:** a request records the inbox its asker spoke as (`NewRequest(asker_inbox=...)`), and a delivery the
  recipient's tenant.
- **conversations:** questions and messages that expect no answer are counted apart (`DeliverySender(inbox_unread=...,
  inbox_unread_messages=...)`, 1 and 20), so an unread message never holds back a question.
- **conversations:** a message can go to each agent of an inbox (`NewRequest(to_each=True)`).
- **conversations:** a message whose sender may send to the inbox no more fails as it is handed over, and its asker is told
  (`Inboxes.may_send`, a `failed` notice).
- **conversations:** an inbox's request is closed by the agent that has it, not by any that works the inbox.
- **conversations:** audit events for a message taken from an inbox and for one that failed this way; every request event
  names who asked, as which inbox, and whom.
- **conversations:** migration v007 of `conversation_requests`, additive: nullable columns and partial indexes, for an
  inbox's rows and for finding words that are old enough to go.
- **conversations:** a refused or ambiguous `revise` leaves the old answer standing; an inbox's question is reopened only by
  the agent that has it.
- **mcp:** `threetears-mcp channel` confirms what came through an inbox by whose copy it is, and tells it again when it comes
  under a new hand-over number.

## Consumer note

Run the `conversation_requests` migrations (v007). An app that names no inboxes has nothing else to do.

- Upgrade every pod before passing `inboxes`: an older pod does not know who took a message.
- A receiver of your own sends back an event's `to` and `handover` when the event has an `inbox`, and takes one
  with a new `handover` in place of the one it had.
- A `RequestStore` of your own needs `taken_deliveries` and `takers`, `read` on `add_answer` and `notice`
  on `replace_delivery`, each stored with the write or not at all, and `asking` on `ready_deliveries`.
