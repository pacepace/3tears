# 3tears-agent-acl

`threetears.agent.acl` -- hierarchical RBAC: roles granted to groups on a
namespace tree, with the tables, the evaluator, the cache and the
write-path checks.

## Problem

Scattered per-resource authorization code -- one check in `namespace_grants`,
another in workspace checks, another as a tool fnmatch list -- means "can
this actor do this action" gets answered differently depending which code
path asks. An app that builds its own grant table then rebuilds hierarchy,
the person-and-agent cap and cache invalidation, and gets a second answer
that disagrees with the first.

## What it does

One grant shape: a `RoleAssignment` binds a `Role` to a `Group` on a scope.
There is no direct grant to a person or to an agent. People, agents and
other groups are members of groups. A `Role` is a map of namespace type to
actions.

| Scope (`ScopeType`) | Covers |
|---|---|
| `NAMESPACE` | One namespace, by id |
| `SUBTREE` | A namespace-name node and every namespace beneath it |
| `TYPE_CUSTOMER` | Every namespace of one type within one customer |
| `ALL` | Every namespace. The host restricts who writes one |

- **Namespaces are a tree.** Names are dot-segmented (`projects.atlas.build`).
  A `SUBTREE` grant on `projects.atlas` reaches `projects.atlas.build` and
  never `projects.atlasx`. The root is a name, so the root itself need not
  be a row: the grant covers namespaces created under it later.
- **Groups nest.** A group is a member of a group (`MemberType.GROUP`), so
  what the parent is granted reaches the child's members. The chain is
  walked at read: 3 levels by default, 2 to 5 by
  `THREETEARS_ACL_MAX_GROUP_NESTING_LEVELS`.
  `GroupMemberCollection.membership_would_cycle` answers whether a new edge
  closes a cycle; the writer asks it first.
- **Ownership is not a grant.** A namespace names the namespace that owns it
  (`Namespace.owner_namespace`). An agent whose own namespace owns the
  target holds every action on the agent side, with no grant lookup.
- **A person acting through an agent gets the intersection.** With both
  `user_id` and `agent_id` on the `EvaluationContext`, the effective actions
  are the ones both hold. The agent needs grants of its own or ownership;
  with neither, the pair holds nothing. `EvaluationResult.limiting_side`
  names the side that capped the answer.
- **A check that an admin hands down only what they hold.** The host's
  write path calls `resolve_held_permissions`, then
  `enforce_within_held_permissions`, which raises `PermissionEscalation`.
  The package's collections do not call it for you.
- **Every answer explains itself.** `evaluate_with_trail` returns each
  `(group, assignment, role)` chain that contributed. `evaluate_decision` is
  the yes/no hot path over the same cache.

## Design philosophy

- One evaluator answers for every caller, so the answer to "can actor X do
  Y" is identical wherever it is asked and one test suite covers it.
- Hierarchy is resolved at read, never expanded at write. A subtree grant
  is one row and a nested group is one edge.
- The handing-down check runs when a grant is written and takes no part in
  evaluation. It needs a person on the call. `resolve_held_permissions`
  answers for every namespace of a type in a customer; `held_actions_on`
  answers for any list of namespaces. No rule ships for who may write a
  `SUBTREE` or an `ALL` grant: the host decides.
- A grant outlives its author. `granted_by` is a column for who wrote it,
  not a link to a parent grant. Removing or narrowing the author changes
  nothing they granted.
- Deletes follow the rows. Deleting a group takes the memberships in it and
  its assignments. Deleting a namespace takes the `NAMESPACE` assignments
  naming it; a `SUBTREE` grant names a root by name and stays. Deleting a
  role is refused while an assignment names it.
- Not shipped: an expiry on an assignment. A time-boxed grant is a
  membership or an assignment the app removes on its own schedule.

## When to adopt

- Any app with more than one place that asks "is this actor authorized".
- Any app about to add a grant, delegation or permission table of its own.
  Model it as roles, groups and namespaces first.
- Requires `core` and its Postgres or YugabyteDB store. Nothing in
  `AclCache` ages: it is evicted by the access tables' writes
  (`generation_follow.follow_access_tables`), which needs the `follow`
  extra (`3tears-agent-acl[follow]`).

## Composes with

Depends on:

- [`core`](core.md) -- the three-tier collections its tables are built on,
  the migration runner, and `threetears.core.namespaces`
  (`namespace_contains`, the one containment rule).
- [`interfaces`](interfaces.md) -- the sensitive-action vocabulary shared
  with `iam`.
- [`observe`](observe.md) -- logging and tracing.
- [`epoch`](epoch.md) and the client extra of [`nats`](nats.md) -- only
  with the `follow` extra. The base `nats` package arrives through `core`.

Depended on by [`conversations`](conversations.md),
[`channels`](channels.md), [`registry`](registry.md) and the agent packages
[`workspace`](agent-workspace.md), [`memory`](agent-memory.md),
[`knowledge`](agent-knowledge.md), [`identity`](agent-identity.md) and
[`intention`](agent-intention.md).

No code-level relationship, wired by the host:

- [`mcp`](mcp.md) takes an authorizer the host supplies. Backing it with
  `evaluate_decision` is the pattern its docstrings name, not a dependency.
- [`agent-tools`](agent-tools.md) accepts an ACL cache typed as `Any`, so
  it stays authorizer-agnostic.

## Install

```bash
pip install 3tears-agent-acl
```

The model in full, how to write a grant, and a wiring example are in the
package's own README, `packages/agent/acl/README.md`.
