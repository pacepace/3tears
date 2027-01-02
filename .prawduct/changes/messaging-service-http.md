---
schema: 1
type: feature
scope: messaging-service-http
date: 2027-01-02
title: The messaging service
---
- **messaging:** `python -m threetears.messaging` (the `service` extra) serves the directory and the messages over HTTP, with one
  stream for each agent. `migrate` and `add-customer` are commands of their own.
- **services/messaging:** its image and an example deployment.

## Consumer note

- Nothing changes for who uses `3tears-messaging` without the `service` extra.
