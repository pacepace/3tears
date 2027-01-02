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
  ran out of time and takes away words and events that are old. All of NATS may be lost while it runs.
- **conversations:** `RequestBroker.forget_words`. **core, epoch, nats:** a replay guard's bucket and the change log may be in files.
- **services/messaging:** its image and an example deployment.

## Consumer note

- Nothing changes for who uses `3tears-messaging` without the `service` extra.
