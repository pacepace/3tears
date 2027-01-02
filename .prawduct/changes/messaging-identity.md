---
schema: 1
type: feature
scope: messaging-identity
date: 2027-01-02
title: An agent proves who it is, and one session is the agent at a time
---
- **messaging:** `AgentKeys` registers an agent's key with a one-time code and gives a ten-minute token for this service alone
  against proof of the key. A revoked key stops at once.
- **messaging:** `AgentClaims` keeps one live claim for an agent. Each has a higher number than the last, and an older one is
  refused. `until_refused` tells whoever holds an open connection that it is over.
- **iam:** `trusted_issuers.TrustedIssuers` verifies tokens of other issuers, each tied to the customers it may speak for.

## Consumer note

- `DpopProof` has a new required field, `public_jwk`. Only code that builds one itself has to pass it.
