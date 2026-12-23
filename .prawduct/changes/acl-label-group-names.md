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

- The `groups` keyset keys follow the setting, declared by `register` and `register_acl_tables` from their own
  `group_names_unique` (`collections.declare_group_keys`, new): on, the name keys `(customer_id, name)` and `(name,)`;
  off, none beyond `(group_id,)`, so a page past a cursor of a keyset read by name alone is refused rather than skip the
  second of two groups named alike. Importing `collections` registers `(group_id,)` alone. A process declares one
  setting: a second declaration with the other raises `ValueError` naming both, and `register_acl_tables` on a metadata
  already holding `groups` the other way refuses too. The setting and its keys are recorded together by
  `threetears.interfaces.keyed.register_table_setting` (new), part of `declarations()`, so a test harness that puts
  back each test's declarations puts back both.
  `packages/agent/acl/tests/integration/test_group_label_keys.py` (new) proves the refusal on Postgres, and fails with
  the name keys registered at import; `test_group_names_as_labels.py` proves the refusals, each mutation-checked.

## Consumer note
A label deployment resolves a group by `group_id`. A process that keyset-reads `groups` ordered by name alone must
declare its setting first, through `register` or `register_acl_tables` (both with the default): those name keys are
no longer registered on import, and without them such a read is refused past its first page.
