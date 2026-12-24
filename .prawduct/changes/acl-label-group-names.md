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
  `v001_create_acl_tables`) and out of v008's swap. v001 builds `groups_platform_name_id` (name) and
  `groups_customer_name_id` (customer_id, name, group_id), not unique, in their place, and v008 replaces those with
  live-only `groups_platform_live_by_name` and `groups_customer_live_by_name` (`LIVE_LABEL_INDEXES`), so
  `get_by_name` and `page_by_customer` read their scope's rows, not every tenant's
  (`test_index_plans.py::test_labelled_groups_by_name`). v001 and v008 are bound to the setting and registered with
  `PackageMigrations.step` under their functions' own names (the `embedding_dim` pattern of agent-memory), so the
  ledger is the same either way: a schema migrated under one setting applies nothing under the other.
- `threetears.agent.acl.l3_tables.register_acl_tables(metadata, *, group_names_unique=True)`: False declares `groups`
  without the two unique indexes and with the two live-only ones.
- `GroupCollection.page_by_customer` orders by `(name, group_id)`; `GroupCollection.get_by_name` raises `LookupError`
  when two live groups of the scope share the name.
- Tests: `packages/agent/acl/tests/unit/test_group_names_as_labels.py` (new);
  `packages/agent/acl/tests/unit/test_collections.py` (the page's order and cursor now carry `group_id`);
  `packages/agent/acl/tests/integration/test_acl_migrations.py` runs on a schema migrated each way, and each under the
  other setting; `test_sqlalchemy_table_parity.py` under both settings.

- The `groups` keyset keys follow the schema, not the setting: only a catalog read registers them
  (`collections.declare_group_keys_from_the_catalog(conn)`, new, the one code path). `register` declares nothing; it
  gives the package an after-run body (`PackageMigrations.after_each_run`, new in core) that ends every run with that
  read, and a process serving without migrating calls it at start-up against its pool. It reads which unique group
  name indexes `pg_indexes` holds and declares from that: both, the name keys
  `(customer_id, name)` and `(name,)`; neither, none beyond `(group_id,)`, so a page past a cursor of a keyset read by
  name alone is refused rather than skip the second of two groups named alike. A setting that differs from the schema
  is said at WARNING; one of the two indexes without the other refuses the run. Why the catalog rather than a refusal
  of the setting: the catalog is the one thing that holds the uniqueness, a run under the other setting changes no
  index, and keys declared from anything else can name keys the table lacks. `register_acl_tables` records its own
  setting and no key (`collections.declare_group_names`, new), after checking the metadata, so a refused call changes
  nothing, and a process whose metadata says the other setting from its schema is refused at its catalog read. Why a
  start-up call rather than the serving path reaching the catalog by itself: `register_acl_tables` builds metadata
  with no database to read, and a keyed read is synchronous where it checks its keys; until the read, the process
  holds no name key, so it is refused, never wrong. Importing `collections` registers
  `(group_id,)` alone. A process declares one setting: a second declaration with the other raises `ValueError` naming
  both, so metadata declared the other way from the schema makes the run refuse. The setting and its keys are recorded together by
  `threetears.interfaces.keyed.register_table_setting` (new), part of `declarations()`, so a test harness that puts
  back each test's declarations puts back both.
  `packages/agent/acl/tests/integration/test_group_label_keys.py` (new) proves the refusal on Postgres, and fails with
  the name keys registered at import; `test_group_names_as_labels.py` proves the refusals, each mutation-checked.

- `register_table_keys` and `restore_declarations` take `register_table_setting`'s lock, so no writer of the keys
  stores over another's (`test_table_setting_concurrency.py`).

## Consumer note
A label deployment resolves a group by `group_id`. A process that serves the acl tables without running the migrations
calls `await declare_group_keys_from_the_catalog(pool)` at start-up, after building its metadata. Until a catalog read
(a migration run's end, or that call) a process holds no name key, and a keyset read of `groups` ordered by name alone
is refused past its first page.
