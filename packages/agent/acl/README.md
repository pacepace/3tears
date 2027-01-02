# 3tears-agent-acl

Hierarchical RBAC for the 3tears platform: roles granted to groups on a
namespace tree. Evaluator, cache, canonical Collections and their tables,
loader adapters, the write-path delegation rule, and cache invalidation
by write generation.

## Purpose

Single source of truth for "can actor do action on namespace" decisions
PLUS the persistence layer that feeds them. The same pure-Python
evaluator, canonical Collections, and loader adapters run in every
consuming application, so authorization answers are byte-identical
across processes and one set of unit tests covers every caller.

The Collections and loaders are reusable across
any 3tears app. The package supersedes per-resource ACL code paths
(`namespace_grants`, workspace-specific checks, tool-access fnmatch
lists).

## Model

Read this before building a grant, delegation or permission table of your
own. The cases those are built for are below.

**One grant shape.** A `RoleAssignment` binds a `Role` to a `Group` on a
scope. There is no direct grant to a person and none to an agent. People,
agents and other groups are members of groups (`MemberType.USER`, `AGENT`,
`GROUP`). A grant to one person is a group of one.

**A role is a map of namespace type to actions.** `Role.permissions` is
`{namespace_type: actions}`, and a bucket applies to namespaces of that
type. The `"*"` bucket applies to every type. `catalog`
(`PermissionCatalog`, `validate_permissions`) checks a role against the
actions an app declares, so a role cannot name an action nothing serves.

**Four scopes** (`ScopeType`):

| Scope | Names | Covers |
|---|---|---|
| `NAMESPACE` | `scope_namespace_id` | One namespace |
| `SUBTREE` | `scope_namespace_name` | That namespace-name node and every namespace beneath it |
| `TYPE_CUSTOMER` | `scope_namespace_type`, `scope_customer_id` | Every namespace of one type within one customer |
| `ALL` | nothing | Every namespace. The host restricts who writes one |

**Namespaces are a tree.** A namespace name is dot-segmented
(`projects.atlas.build`), and `threetears.core.namespaces.namespace_contains`
is the one containment rule: a name is beneath a node when it is the node
or starts with the node plus the separator. A `SUBTREE` grant on
`projects.atlas` reaches `projects.atlas.build` and never `projects.atlasx`.
The root is a name and not an id, so the root need not be a row: a grant
on a project covers namespaces created under it later. A namespace that is
evaluated is a row. Comparison is exact. The
`role_assignments_subtree_root_check` constraint refuses a root that is
empty, carries surrounding whitespace, or starts or ends with the
separator, because such a root would cover nothing and say so nowhere. A
`Namespace` built with no `name` is covered by no subtree grant.

**Groups nest.** A `member_type='group'` membership puts a child group in a
parent, and everything the parent is granted reaches the child's members.
Nothing is expanded at write. The chain is walked at read, to
`threetears.agent.acl.types.MAX_GROUP_NESTING_LEVELS`: 3 by default (a
person plus two groups), 2 to 5 by `THREETEARS_ACL_MAX_GROUP_NESTING_LEVELS`.
`GroupMemberCollection.membership_would_cycle` answers whether a new edge
would close a cycle, and a writer asks it before the insert. The database
does not hold that rule: a cycle is a property of the graph, not of a row.

**Ownership is not a grant.** A namespace row names the namespace that owns
it (`Namespace.owner_namespace`). When the calling agent's own namespace
(`build_agent_namespace_name(agent_id)`) is that owner, the agent side holds
every action with no membership or grant read. An `owner_namespace` of
`None` matches nothing.

**A person acting through an agent gets the intersection.** With both
`user_id` and `agent_id` on the `EvaluationContext`, each side is resolved
through its own groups and the effective actions are the two sets in
common. The agent needs grants of its own or ownership: with neither, the
pair holds nothing. The intersection is taken on every evaluation, so
narrowing either side narrows the pair as soon as that side's cached entry
is evicted. `EvaluationResult.limiting_side` names the side that capped the
answer.

**Three customer walls.** A membership row carrying a customer contributes
only on that customer's namespaces. A group contributes only when it is
platform-scoped or shares the namespace's customer. A customer-authored
role contributes nothing against another customer's namespace.

**A check that an admin hands down only what they hold.** `delegation`
gives the host's write path the check; the package's collections do not
call it. The rule: an admin may write a grant only for actions they
already hold at the scope the grant reaches.

- `held_actions_on(namespaces=, user_id=, agent_id=, cache=)` answers what a
  person holds on every namespace in a list. A person is required: handing
  down is a human act.
- `resolve_held_permissions` wraps it for every namespace of a type in a
  customer, the reach of a `TYPE_CUSTOMER` grant. A customer with no
  namespace of the type yet holds nothing there.
- `enforce_within_held_permissions(permissions, held)` raises
  `PermissionEscalation` with the trail of what the caller does hold. A
  customer-authored role may not carry the `"*"` bucket.
- `resolve_held_beneath(node=, ...)` answers what a person holds on one
  namespace and everything beneath it, what is made there later included:
  the reach of a `SUBTREE` grant. Only a grant of theirs that reaches as far
  counts. A grant on the node's own row does not, nor one on each namespace
  that is there today.
- No rule ships for who may write an `ALL` grant, nor for who besides a
  holder may write a `SUBTREE` one. The host decides.

The check takes no part in evaluation.

**A grant outlives its author.** `granted_by` is a column for who wrote an
assignment (`ensure_group_role_assignment` leaves it null; `grant_within`
takes it), `date_granted` records when, and `managed_by` records
what maintains it (`manual` by default). None of them is read by the
evaluator, and none links a grant to the grant it was handed down from.
Removing or narrowing the admin who wrote a grant changes nothing they
granted. `RoleAssignmentCollection.list_granted_by` lists a person's grants,
for whoever removes that person to keep or take back.

**A grant in a transaction of yours.** `RoleAssignmentCollection.grant_within`
and `revoke_within` give and take back a grant on one namespace, or on it and
everything beneath it, on the connection of a `CallerTransaction`, so a
command that makes a group, its members and its grants leaves all of them or
none. They write; the caller checks first. Evict the shared cache
(`evict_after_rbac_write`) after the transaction commits.

**A built-in role of your application's own.** `ensure_platform_role` ensures
one by name, safe for several processes starting at once.

**Deletes follow the rows.** Deleting a group takes the memberships in it
and its assignments; its own membership in a parent group is a separate
row. Deleting a namespace takes the `NAMESPACE` assignments naming it; a
`SUBTREE` grant names a root by name and stays. Deleting a role is refused
while an assignment names it.

**Writing.** `migrations.register(runner)` creates the tables. A group's
name is unique in its scope unless the deployment's group names are labels:
`register(runner, group_names_unique=False)` builds two group-name
indexes that are not unique in place of the unique ones, a scope may then
hold two groups of one name, and a group is found by its `group_id`
(`get_by_name` refuses a name two share). Each migration run declares the
`groups` keys from the indexes the schema holds; a process that serves
without migrating calls `collections.declare_group_keys_from_the_catalog`
at start-up. Pass the schema's setting to `l3_tables.register_acl_tables`.
`NamespaceCollection.ensure_namespace` gets or creates a namespace.
`RoleAssignmentCollection.ensure_group_role_assignment` writes a
`NAMESPACE` or an `ALL` grant once, safe under a race. A `SUBTREE` or a
`TYPE_CUSTOMER` grant is written with the collection's `create` and
`save_entity`; no unique index holds their natural key, so the writer
reads first. After a write, `evict_after_rbac_write` clears the writer's
own cache.

**Not here.** An assignment has no expiry: a time-boxed grant is a
membership or an assignment the app removes on its own schedule.

## Public API

Exports (see `src/threetears/agent/acl/__init__.py`):

### Evaluation

- `evaluate_decision(ctx, *, cache: AclCache) -> bool` -- fast yes/no
  hot path. The cache is consulted for membership and per-namespace
  contribution layers on every call, falling back to its loaders only
  on cache miss; production hit rate against repeated authz checks
  for the same `(actor, namespace)` is ~100% while the entry is held.
- `evaluate_with_trail(ctx, *, cache) -> EvaluationResult` --
  introspection path returning every
  `(group, assignment, role) -> contributed_actions` chain plus
  `limiting_side` for user×agent intersection queries. Uses the same
  cache layers as `evaluate_decision`; trails are stored alongside
  the action set so successive decision-mode and trail-mode calls
  for the same actor + namespace serve from cache.
- `evaluate_file_access(*, namespace, user_id, agent_id, path,
  direction, cache) -> bool` -- workspace path-glob gate; same cache
  semantics.
- `authorize(*, namespace_collection, namespace_name, action,
  user_id, agent_id, cache) -> EvaluationResult` -- canonical
  authorization primitive every app's resource-typed wrapper
  is built on. Looks up the namespace by name, runs
  `evaluate_with_trail` through the cache, raises generic
  `AccessDenied` on deny / `NamespaceNotFound` on missing row.
- `authorize_with_trail` -- variant returning `(result, ns_entity)`
  for wrappers needing the entity.
- `AccessDenied` / `NamespaceNotFound` -- generic + namespace-miss
  exception classes; per-resource wrappers subclass `AccessDenied`
  to carry typed catching at endpoint code (e.g.
  `MemoryAccessDenied` in `agent-memory`).
- `AclCache` -- in-process cache, layered
  (`actor -> [GroupMembership]`, `group_id -> the grants the group holds`,
  `(group_id, namespace_id) -> action_set + trails`, `(group_id,
  namespace_type, customer_id) -> action_set + trails`). Nothing in it ages: it is evicted row by row from the
  access tables' row broadcasts and follows their write generations
  (`generation_follow.follow_access_tables`), and serves what it holds
  only while those watches run. The `ActorMembershipEntry`
  carries the full memberships tuple so the evaluator's
  cross-customer + member-type filter runs against cached state.

### Persistence

- `GroupCollection`, `GroupMemberCollection`, `RoleCollection`,
  `RoleAssignmentCollection`, `NamespaceCollection` -- three-tier
  `SchemaBackedCollection` subclasses fronting the canonical RBAC
  tables (`groups`, `group_members`, `roles`, `role_assignments`,
  `namespaces`). Schemas use canonical RBAC names with no
  deploy-specific schema prefix; the prefix is set on the L3 pool's
  `search_path`, not in the schema name on the Collection.
- `NamespaceCollection`'s keyed lookups, each through an index:
  `get_by_agent_id` / `get_by_owner_and_customer` (one row by its
  owner), `list_ids_by_agent_and_type` (the ids of one agent's
  namespaces of a type, both partitions: the workspaces it owns),
  `find_by_type_and_customer` / `list_ids_by_customer_and_type` (a
  customer's namespaces of a type), `list_owned_by`,
  `list_ids_under_name`, `page_ids`.
- `GroupEntity`, `GroupMemberEntity`, `RoleEntity`,
  `RoleAssignmentEntity`, `NamespaceEntity` -- `BaseEntity`
  subclasses. Three collections key on two columns: `(row_scope,
  group_id)` for groups, `(row_scope, assignment_id)` for
  role_assignments, `(group_id, id)` for group_members. Roles key on
  `role_id` and namespaces on `namespace_id` alone; a namespace's
  `row_scope` is an ordinary column.
- The tables are created by this package's own migrations
  (`threetears.agent.acl.migrations.register(runner)`).
- `CollectionMembershipLoader`, `CollectionGrantLoader` -- concrete
  loader adapters satisfying the `MembershipLoader` /
  `GrantLoader` Protocols, wired against the canonical Collections.

### Invalidation

- `generation_follow.follow_access_tables(registry, cache, reader)` --
  binds an `AclCache` to the access tables' row broadcasts and follows
  their write generations; the only invalidation there is.
  `generation_follow.follow_caller_access_cache(registry, cache, reader)`
  does the same for a `CallerAccessCache`. Both return an
  `AccessTableFollowing` whose `stop()` undoes the bind and the follow.
- **`threetears.agent.acl.generation_follow` needs the `follow` extra:**
  install `3tears-agent-acl[follow]`, which brings `3tears-epoch` and the
  NATS client. The watches are `threetears.epoch.TableFollower`, the
  family's follower for any table; the plain install does not include it,
  and importing the module without it raises `ModuleNotFoundError`.
- `evict_after_rbac_write(cache, member_actors=..., group_ids=...)` --
  what a helper that writes an rbac row evicts from its own cache at once.

### Answers shared per access shape

A person's access is a function of their direct membership rows alone (roles go to groups, never
people), so an answer derived once for a set of groups serves everyone with it.

- `AccessShape.of(rows)` -- a person's shape: sorted `(group_id, membership customer_id)`.
- `ShapeActors(inner_loader)` -- the membership loader the `AclCache` reads through; `actor_for(shape)`
  returns an actor whose memberships are the shape, so an answer derived as that actor is right for
  everyone with the shape. A shape it no longer holds is refused (`LookupError`), never read as empty.
- `access_shapes.access_footprint(cache, shape=, agent_ids=)` -- the groups (through nesting), roles and
  agents an answer for a shape can reach: what a change must name to make the answer stale.
- `AccessShapeAnswers(registry, config, table_name=..., acl_cache=..., actors=..., dependencies=...)`
  -- one answer per `(kind, customer, shape)` in L1 and L2, derived once across replicas (in-process
  gate and cross-pod build lock). `answer(kind=, customer_id=, shape=, context=, agent_ids=, compute=)`
  reads L1, then L2, then derives; `compute(actor_id)` evaluates as the shape's actor.
- `ShapeDependencies(registry, tables)` -- what the answers are checked against on every read: each
  table's generation as applied here, and the generation of the last change reaching each group,
  role and agent. A change drops only the answers whose footprint it reaches, on every tier and
  every replica that hears it. Followed with
  `generation_follow.follow_access_shape_answers(registry, dependencies, reader)`. Answers are served
  and kept only while the tables are followed and the `AclCache` is followed too (`AclCache.followed`):
  a scratch access cache drops nothing it holds.
- `generation_follow.follow_caller_memberships(registry, cache, reader)` -- a `CallerAccessCache` of
  each person's own shape, dropped only by a `group_members` row naming them.

### Value types & protocols

- Value types: `Group`, `GroupMembership`, `Role`, `RoleAssignment`,
  `Namespace`, `EvaluationContext`, `EvaluationResult`, `Trail`.
- Enums: `ActorType`, `MemberType`, `ScopeType`, `LimitingSide`.
- I/O protocols: `GrantLoader`, `MembershipLoader` -- callers may
  implement these against any persistence layer; the canonical
  `Collection*Loader` adapters above are the reference impls.

## Consuming the package from a 3tears app

Each app constructs the canonical Collections against its own L3
pool (direct asyncpg in a server-style deployment, NATS-proxied L3 in
each agent pod) and wires the canonical loader adapters + cache.
Deployment-specific admin query shapes (dynamic `list_by_filter` /
per-cardinality counts / multi-table discovery JOINs) live on
consuming-app subclasses.

```python
from threetears.agent.acl import (
    AclCache,
    CollectionGrantLoader,
    CollectionMembershipLoader,
    EvaluationContext,
    GroupCollection,
    GroupMemberCollection,
    NamespaceCollection,
    RoleAssignmentCollection,
    RoleCollection,
    evaluate_decision,
)

# 1. construct Collections against your registry / L3 pool
group_collection = GroupCollection(registry=registry, config=core_config)
group_member_collection = GroupMemberCollection(registry=registry, config=core_config)
role_collection = RoleCollection(registry=registry, config=core_config)
role_assignment_collection = RoleAssignmentCollection(registry=registry, config=core_config)
namespace_collection = NamespaceCollection(registry=registry, config=core_config)

# 2. wire the canonical loaders
membership_loader = CollectionMembershipLoader(collection=group_member_collection)
grant_loader = CollectionGrantLoader(
    assignment_collection=role_assignment_collection,
    role_collection=role_collection,
    group_collection=group_collection,
)

# 3. build the cache
cache = AclCache(
    membership_loader=membership_loader,
    grant_loader=grant_loader,
)

# 4. evaluate
ctx = EvaluationContext(
    namespace=target_namespace,
    action="read",
    user_id=user_id,
    agent_id=agent_id,
)
allowed = await evaluate_decision(ctx, cache=cache)
```

A cache built this way holds what it reads until it is told otherwise.
Bind it to the access tables with
`generation_follow.follow_access_tables` so a write evicts what it
changed.
