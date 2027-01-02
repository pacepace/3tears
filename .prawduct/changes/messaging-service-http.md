---
schema: 1
type: feature
scope: messaging-service-http
date: 2027-01-02
title: The messaging service
---
- **messaging:** `python -m threetears.messaging` (the `service` extra) serves the directory and the messages over HTTP, with one
  stream for each agent. `migrate` and `add-customer` are commands of their own.
- **messaging:** a person signs in by a key of each of their machines (`PersonKeys`), with no other sign-in service.
- **messaging:** the record of who did what is in the service's own database, written with what it is about. One pod at a time ends what
  ran out of time and takes away words and events that are old. All of NATS may be lost while it runs: a pod that
  may have missed a right taken away ends with exit code 75 and has to be started again.
- **messaging:** people list conversations, what is held or paused and why, and agents that wait. What nobody took in 90 days ends and its
  sender is told. No digest of words outlives them.
- **conversations:** `RequestBroker.forget_words`, `end_unread` and `forget_if_unread`. **core:** a replay guard without a NATS quorum
  says it cannot tell, not that a proof was used. **core, nats (security):** it refuses used proofs when a whole NATS cluster restarted
  (`NatsKvBucket.date_begun`). **core, nats:** after such a restart `l2_cas_mutate` stores its rows in L3 again, and removal markers are
  purged again. **epoch:** a follower of an empty change log is healthy. **nats, epoch, core (security):** a change log that came back empty
  after every NATS server restarted is known to be lost, and `TableFollower.needs_restart` says so. Nothing is dropped for it.
- **services/messaging:** its image and an example deployment.

## Consumer note

- Nothing changes for who uses `3tears-messaging` without the `service` extra.
