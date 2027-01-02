---
schema: 1
type: feature
scope: messaging-what-becomes
date: 2027-01-02
title: What becomes of a message is told, loops are held, and people can pause and stop
---
- **messaging:** whoever asked hears that a question waits and why, that its reader is silent, how far it is, and how a turn that
  had it ended (`Messenger.turn_ended`, `progress`, `landed`). The question stays open.
- **messaging:** a message can be taken back, a conversation closed, and an agent is told what it waits for and what it still
  has to answer (`take_back`, `close_conversation`, `waiting_for`, `holding`).
- **messaging:** agents that answer each other with no person in between are held at 100 messages, or at the same words for the third
  time. Wakes have a daily limit. Nothing held is lost (`Limits`).
- **messaging:** `MessageControl` pauses, lets go on, stops, retires and hands on. An administrator takes over a removed person's space.
- **messaging:** an inbox can be worked by one agent at a time. An approval is checked again for its sender as it is given.
- **messaging:** codes, keys, tokens and claims are audit events, with ids and no secret.
- **conversations:** the same for any app with inboxes: `RequestBroker.stop`, `take_back`, `report`, `look_at_silent`, `hand_on`.
- **conversations, changed:** a text answer over its limit is refused, where it was cut.

## Consumer note

- An `Inboxes` of your own needs `holds_back`. A `RequestStore` of your own needs `silent_deliveries`, `asked_by` and
  `statuses` on `open_requests`, and stores `Delivery.attempts`, `look_at` and `told`.
- A service on `3tears-messaging` runs the `scheduled_jobs` migrations and serves inside `looking_after(...)`.
