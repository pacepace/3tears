---
schema: 1
type: feature
scope: messaging-directory
date: 2027-01-01
title: A directory of people, agents and their inboxes, and who may contact whom
---
- **messaging (new package, `3tears-messaging`):** `MessageDirectory` adds people and agents, makes and renames inboxes, decides
  who works each one, and lets others in and out. Every right is an `agent-acl` grant on a `message` namespace. Each command
  refuses whoever is not in charge, gives no more than its caller holds, and is one transaction.
- **messaging:** `Messenger` sends, answers and closes, each act checked by `MessageRights` over `evaluate_decision`: an agent and
  its owner both, approvals by people only. A message goes to one agent or to each (`set_topic`, or the sender's choice).
- **messaging:** a message whose sender was shut out while it waited fails, and they are told. Grants that cannot be read refuse
  an act as `try_again`.
- **messaging:** every directory command and every refusal is a `messaging.*` audit event, with ids and never the words.
- **agent-acl:** `resolve_held_beneath` answers what a person holds on a namespace and everything beneath it, later ones
  included: the check for a `SUBTREE` grant.
- **agent-acl:** `RoleAssignmentCollection.grant_within` and `revoke_within` write a grant in a caller's transaction.
  `list_granted_by` lists the grants one person made, through a new index (migration v013).
- **agent-acl:** `ensure_platform_role` ensures a built-in role of an application's own.
- **agent-acl, fixed:** two processes ensuring `PlatformBuiltinToolUser` at once no longer stop one of them with a
  `UniqueViolationError`.

## Consumer note

- Run the `agent_acl` migrations (v013: one index on `role_assignments`, nothing rewritten). A deployment whose own migrations
  create the access tables adds `role_assignments_live_by_granter` itself, as `RoleAssignmentCollection.schema` declares it,
  before this version's pods start: on YugabyteDB a read may name it.
- `3tears-messaging` is used by nobody yet. Taking it needs its migrations (`register_messaging`) in the schema `agent_acl`'s
  tables are in.
