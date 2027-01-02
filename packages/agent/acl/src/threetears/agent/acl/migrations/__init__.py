"""
agent-acl package migrations.

:func:`register` wires the package's versioned migrations into a shared
:class:`~threetears.core.data.migrations.runner.MigrationRunner`. agent-acl
owns the five rbac tables the evaluator reads, platform-scoped:
``namespaces``, ``groups``, ``group_members``, ``roles`` and
``role_assignments``.

version history:

- v001 creates the five tables, their keys, and the uniqueness the
  evaluator and the idempotent writers rely on (3tears v0.59.0).
- v002 creates the indexes the evaluator's keyed reads use (3tears v0.95.0).
- v003 creates the indexes the namespace lookups by owner, customer, owner namespace and schema use
  (3tears v0.95.0).
- v004 creates the indexes the access tables' other keyed methods use (3tears v0.95.0).
- v005 adds ``role_assignments.customer_id``, the grant's customer, nullable and unchecked (the expand step;
  ``RoleAssignmentCollection.backfill_customers`` fills the older grants) (3tears v0.95.0).
- v006 makes the five tables ``ROW_STAMPED``: each one's epoch (backfilled a page of keys a statement), gone flag, stored
  restore bucket, ``(epoch_bucket, epoch)`` index and declaration, so a restore of a lost change log reads them a
  bucket at a time and the change-note ring can be retired (3tears v0.95.0).
- v007 keys ``namespaces`` by ``namespace_id`` alone and makes ``row_scope`` a moveable column (its
  ``row_scope_moved_from`` / ``_moved_epoch``), so a rescope is an in-place update a restore hears; adds
  ``idx_namespaces_scope_id`` (row_scope, namespace_id) for the id walk; rebuilds the restore bucket for the new key
  (3tears v0.95.0).
- v008 makes the group and role name indexes hold live rows only (``... AND NOT gone``): a deleted (gone) group or role
  no longer holds its name, so a re-create by the same name makes a new row (3tears v0.95.0).
- v009 replaces v004's ``idx_role_assignments_role`` and ``idx_role_assignments_scope_type`` with the hub's v163
  ``role_assignments_page_by_role_scope_type`` and ``role_assignments_page_by_scope_type`` (range-sharded on
  YugabyteDB), so the indexes 3tears hints to are the ones a hub schema holds (3tears v0.95.0).
- v010 creates the live-only page indexes (``WHERE NOT gone``) of the stamped tables' pages: a group's members,
  every group, every grant, each ordered as its page walks it, so no page reads through gone rows (3tears v0.95.0).
- v011 stores a namespace's owner by id: ``owner_namespace_id`` (backfilled from the owner's name a page of keys at a
  time) and its index, which ``list_owned_by`` reads; v003's index by the owner's name is dropped. ``owner_namespace``
  stays the owner's name, the evaluator's in-process ownership key (3tears v0.95.0).
- v012 widens ``role_assignments.scope_type`` to admit ``subtree`` and ``group_members.member_type`` to admit ``group``,
  the two shapes the evaluator resolves and v001's checks refused, and refuses a malformed subtree root (3tears v0.97.0).
- v013 creates ``role_assignments_live_by_granter``, the live grants one person made.

A deployment whose group names are labels, not identifiers (it tells a group apart by ``group_id``, and two groups of
one scope may share a name), registers with ``group_names_unique=False``: v001 leaves out the two group-name unique
indexes and builds two that are not unique in their place, and v008 makes those live-only instead. Every step keeps
its ledger name, so the option builds only where those two steps have not yet run: a schema keeps the group-name
uniqueness it was built with. The keys a keyset read of ``groups`` may hold follow the schema, not the option: every
run ends by declaring them from the catalog (:func:`register`).

``agent_tools_platform`` ALTERs ``namespaces``; a deployment that runs
both registers it with ``depends_on=("agent_acl",)``.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from threetears.agent.acl.collections import (
    GroupCollection,
    GroupMemberCollection,
    NamespaceCollection,
    RoleAssignmentCollection,
    RoleCollection,
    declare_group_keys_from_the_catalog,
)
from threetears.agent.acl.migrations.v001_create_acl_tables import ACL_TABLES_DDL, create_acl_tables
from threetears.agent.acl.migrations.v002_reader_indexes import create_acl_reader_indexes
from threetears.agent.acl.migrations.v003_namespace_reader_indexes import create_acl_namespace_reader_indexes
from threetears.agent.acl.migrations.v004_keyed_method_indexes import create_acl_keyed_method_indexes
from threetears.agent.acl.migrations.v005_assignment_customer import add_assignment_customer
from threetears.agent.acl.migrations.v006_access_tables_carry_their_epoch import access_tables_carry_their_epoch
from threetears.agent.acl.migrations.v007_namespaces_keyed_by_id import namespaces_keyed_by_id
from threetears.agent.acl.migrations.v008_names_hold_live_rows_only import names_hold_live_rows_only
from threetears.agent.acl.migrations.v009_grant_indexes_take_the_hub_s_shape import grant_indexes_take_the_hub_s_shape
from threetears.agent.acl.migrations.v010_live_pages_read_live_indexes import live_pages_read_live_indexes
from threetears.agent.acl.migrations.v011_owner_namespace_by_id import owner_namespace_by_id
from threetears.agent.acl.migrations.v012_tables_admit_subtree_grants_and_nested_groups import (
    tables_admit_subtree_grants_and_nested_groups,
)
from threetears.agent.acl.migrations.v013_grants_by_who_made_them import grants_by_who_made_them
from threetears.core.data.migrations import MigrationFunc, MigrationRunner, MigrationScope, PackageMigrations
from threetears.core.data.store import DataStore
from threetears.observe import get_logger

log = get_logger(__name__)

PACKAGE_NAME = "agent_acl"


def _group_names(migration: Callable[..., Awaitable[None]], group_names_unique: bool) -> MigrationFunc:
    """``migration`` with the deployment's ``group_names_unique`` bound, as the runner calls a step (the store alone).

    :param migration: v001 or v008, each taking ``group_names_unique`` by keyword
    :ptype migration: Callable[..., Awaitable[None]]
    :param group_names_unique: whether a group's name is unique in its scope
    :ptype group_names_unique: bool
    :return: the body taking only the store, named as ``migration``
    :rtype: MigrationFunc
    """

    async def migrate(store: DataStore) -> None:
        """run the bound migration.

        :param store: DataStore bound to the platform schema
        :ptype store: DataStore
        :return: nothing
        :rtype: None
        """
        await migration(store, group_names_unique=group_names_unique)

    # named as the migration it runs, for a reader of the registered steps as well as the ledger's description
    migrate.__name__ = migration.__name__
    migrate.__qualname__ = migration.__qualname__
    return migrate


class _RunFetch:
    """the run's store, read as :func:`~threetears.agent.acl.collections.declare_group_keys_from_the_catalog` reads a
    pool (``fetch``)."""

    def __init__(self, store: DataStore) -> None:
        self._store = store

    async def fetch(self, query: str, /, *params: Any) -> list[dict[str, Any]]:
        """the statement's rows.

        :param query: the statement
        :ptype query: str
        :param params: its parameters
        :ptype params: Any
        :return: the rows
        :rtype: list[dict[str, Any]]
        """
        return await self._store.query(query, *params)


def _group_keys_from_the_catalog(group_names_unique: bool) -> MigrationFunc:
    """the body every run ends with: declare the ``groups`` keys from the unique group name indexes the schema holds
    (:func:`~threetears.agent.acl.collections.declare_group_keys_from_the_catalog`, the one code path a serving
    process calls at start-up too).

    WHY the catalog and not the setting: a schema keeps the uniqueness its first run built, and a run under the other
    setting applies nothing, so keys declared from the setting would name, on a schema built with labels, keys its
    table lacks, and a keyset read ordered by name alone would skip the second of two groups named alike.

    :param group_names_unique: the setting the migrations were registered with, said beside the schema's when the two
        differ
    :ptype group_names_unique: bool
    :return: the body, taking the run's store
    :rtype: MigrationFunc
    """

    async def declare(store: DataStore) -> None:
        """declare the keys the schema's ``groups`` holds.

        :param store: the run's store, bound to the platform schema
        :ptype store: DataStore
        :return: nothing
        :rtype: None
        :raises RuntimeError: when the schema holds one of the two unique group name indexes and not the other, or
            one that is not unique: it is built with neither setting
        :raises ValueError: when this process already declared ``groups`` with the other setting
        """
        held_unique = await declare_group_keys_from_the_catalog(_RunFetch(store))
        if held_unique != group_names_unique:
            log.warning(
                "agent_acl: the migrations are registered with one group_names_unique and the schema was built with "
                "the other; the schema's applies",
                extra={"extra_data": {"registered": group_names_unique, "schema": held_unique}},
            )

    return declare


def register(runner: MigrationRunner, *, group_names_unique: bool = True) -> PackageMigrations:
    """
    register agent-acl migrations with the given runner.

    ``group_names_unique`` False is for a deployment whose group names are labels: v001 creates no
    ``uq_groups_platform_name`` / ``uq_groups_customer_name`` but two indexes by name that are not unique, and v008
    makes those live-only in place of swapping the group name indexes; every other statement runs as before. v001 and
    v008 are registered under their functions' own names either way, so a schema migrated with either setting keeps
    the ledger it has, and the setting builds only where they have not run.

    The keys a keyset read of ``groups`` may hold follow the schema: every run that leaves this package at its last
    migration ends by reading which unique group name indexes the schema holds and declaring the keys from that
    (:func:`~threetears.agent.acl.collections.declare_group_keys_from_the_catalog`), whatever the setting here. A run under the other
    setting than the schema was built with says so at WARNING. Registering declares nothing: until a run, a keyset
    read by name alone is refused past its first page. Hold a consumer's SQLAlchemy tables to the schema's setting
    (:func:`~threetears.agent.acl.l3_tables.register_acl_tables`): one declared the other way makes the run refuse.

    :param runner: canonical migration runner to register with
    :ptype runner: MigrationRunner
    :param group_names_unique: whether a group's name is unique among its scope's live groups; default True
    :ptype group_names_unique: bool
    :return: populated package registration
    :rtype: PackageMigrations
    """
    pkg = PackageMigrations(name=PACKAGE_NAME, scope=MigrationScope.PLATFORM)
    pkg.step(1, name=create_acl_tables.__name__)(_group_names(create_acl_tables, group_names_unique))
    pkg.version(2)(create_acl_reader_indexes)
    pkg.version(3)(create_acl_namespace_reader_indexes)
    pkg.version(4)(create_acl_keyed_method_indexes)
    pkg.version(5)(add_assignment_customer)
    pkg.version(6)(access_tables_carry_their_epoch)
    pkg.version(7)(namespaces_keyed_by_id)
    pkg.step(8, name=names_hold_live_rows_only.__name__)(_group_names(names_hold_live_rows_only, group_names_unique))
    pkg.version(9)(grant_indexes_take_the_hub_s_shape)
    pkg.version(10)(live_pages_read_live_indexes)
    pkg.version(11)(owner_namespace_by_id)
    pkg.version(12)(tables_admit_subtree_grants_and_nested_groups)
    pkg.version(13)(grants_by_who_made_them)
    # the five access tables are switched on: each carries the write-mark trigger from this run
    pkg.mark_write_generation(
        GroupCollection.schema,
        GroupMemberCollection.schema,
        RoleCollection.schema,
        RoleAssignmentCollection.schema,
        NamespaceCollection.schema,
    )
    # the keys a keyset read of groups may hold follow the schema the run leaves, not the setting
    pkg.after_each_run(_group_keys_from_the_catalog(group_names_unique))
    runner.register(pkg)
    return pkg


__all__ = [
    "ACL_TABLES_DDL",
    "PACKAGE_NAME",
    "create_acl_tables",
    "register",
]
