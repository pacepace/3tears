---
schema: 1
type: feature
scope: messaging-key-purposes
date: 2027-01-02
title: A person's key has a purpose, and a program can give each session its agent
---
- **messaging:** a person's key is for `manage` (what a code makes unless it says more: all but answering approvals), `approve`, or `add-agents`
  (one call only). A key makes codes for no more than it may itself. `person-code --may-approve` makes the first one that approves. Migration v002.
- **messaging:** `POST /v1/agents/for-session` adds the agent of a session, or finds it again by name, and makes its code.
- **connector:** `session-code [--direct]`, `join --stdin`, `sign-in <address> -`, `leave`, `code --for`, `contacts` and `cut-off`. A session that runs becomes an agent when its key
  arrives, and is none when it is taken away, with no restart.

## Consumer note

- A key registered before this is a `manage` key: whoever approves with one needs a code made with `--may-approve`.
