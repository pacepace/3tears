---
schema: 1
type: feature
scope: messaging-connector
date: 2027-01-02
title: The connector: messages in and out of a Claude Code session
---
- **connector (new package, `3tears-connector`):** one command and one code make a folder's Claude Code sessions an agent of the messaging service.
  Hooks bring messages in and wake an idle session; tools send, answer, report, take back and close. `check` ends with a message seen to land.
  `docs/messaging-connector.md`.
- **connector, after its review:** a question that goes back to an inbox is shown and answered again, and so is what a turn refused at the usage
  limit held. After an outage or a laptop's sleep it connects again by itself and says the truth about its state. A full disk is called that.
- **messaging:** `GET /v1/inboxes` and the new `GET /v1/agents` say what each agent is doing. `POST /v1/claim/renew` takes that as `state`, and a
  claim says `expires_in_seconds`. `POST /v1/claim/check` sends an agent one notice about nothing.
- **interfaces:** `fence`, `event_stream` and `mcp_handshake`, moved from `langgraph` and `mcp` so that a small program can have them. Both keep
  their names there.

## Consumer note

- Nothing changes for who does not install it. `3tears-mcp` now depends on `3tears-interfaces`.
