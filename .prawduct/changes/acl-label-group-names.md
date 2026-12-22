---
schema: 1
type: feature
scope: acl-label-group-names
date: 2026-12-22
title: agent-acl's migrations run where group names are labels
---
A deployment whose group names are labels (scriob: a group is its `group_id`; `name` is a non-unique human label, and
its own groups carry a separate unique handle) could not run agent-acl's migrations: v001 makes a group's name unique
in its scope, and v008 swaps those indexes to live-only.

- `threetears.agent.acl.migrations.register(runner, *, group_names_unique=True)`: False leaves
  `uq_groups_platform_name` and `uq_groups_customer_name` out of v001 (`GROUP_NAME_INDEXES`, new in
  `v001_create_acl_tables`) and out of v008's swap. v001 and v008 are bound to the setting and registered with
  `PackageMigrations.step` under their functions' own names (the `embedding_dim` pattern of agent-memory), so the
  ledger is the same either way: a schema migrated under one setting applies nothing under the other.
- `threetears.agent.acl.l3_tables.register_acl_tables(metadata, *, group_names_unique=True)`: False declares `groups`
  without the two indexes.
- `GroupCollection.page_by_customer` orders by `(name, group_id)`; `GroupCollection.get_by_name` raises `LookupError`
  when two live groups of the scope share the name.
- Tests: `packages/agent/acl/tests/unit/test_group_names_as_labels.py` (new);
  `packages/agent/acl/tests/unit/test_collections.py` (the page's order and cursor now carry `group_id`);
  `packages/agent/acl/tests/integration/test_acl_migrations.py` runs on a schema migrated each way, and each under the
  other setting; `test_sqlalchemy_table_parity.py` under both settings.

- The `groups` keyset keys follow the setting: off, `group_names_are_labels()` (new, `collections`) withdraws
  `(customer_id, name)` and `(name,)` through `threetears.interfaces.keyed.withdraw_table_keys` (new); `(group_id,)`
  stays and holds every read ending in `group_id`, so no name-plus-id key is registered. Its integration test (a
  read by name alone refused, one ending in `group_id` reading both) is not yet green under the test suite's
  declaration-isolation plugin and is not in this branch yet.

## Consumer note
Nothing to change; the default keeps the uniqueness. A label deployment resolves a group by `group_id`; a serving
process of one that calls neither `register` nor `register_acl_tables` calls `group_names_are_labels()` at start.
