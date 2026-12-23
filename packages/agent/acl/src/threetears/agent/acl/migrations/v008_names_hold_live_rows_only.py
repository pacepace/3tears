"""agent-acl v008: a group's and a role's name is unique among live rows only.

Append-only L3: a delete of a group or a role marks its row gone in place (v006, ``ROW_STAMPED``), and the row keeps
its name until quiet-time cleanup removes it, so "delete X, create X" was refused by the name's unique index. Pace
2026-11-25: unique names apply to live rows only. Each name index (v001) becomes ``... WHERE <its predicate> AND NOT
gone`` (:func:`~threetears.core.data.migrations.live_unique.make_unique_indexes_live_only`, the shared helper: built
beside, then swapped in under the same name), and a re-create makes a new row with a new id.

Left whole, each for its own reason:

- ``uq_groups_group_id``, ``uq_role_assignments_assignment_id``, ``uq_namespaces_namespace_id``: ids, never reused (and
  foreign keys' targets);
- ``uq_role_assignments_namespace_grant`` / ``uq_role_assignments_all_grant``: a grant's natural key, whose revoked
  (gone) row ``RoleAssignmentCollection.ensure_grant`` revives in place;
- ``uq_namespaces_schema_name_non_workspace``: a namespace is re-created on its deterministic id, which revives its gone
  row in place (``NamespaceCollection.ensure_namespace``), schema and all.

A deployment whose group names are labels (``register(runner, group_names_unique=False)``) has no unique group name
index: v001 left both out and built two that are not unique (``groups_platform_name_id``, ``groups_customer_name_id``).
This swaps the role name indexes alone, and replaces those two with live-only ones (``groups_platform_live_by_name``,
``groups_customer_live_by_name``), each built before the one it replaces is dropped, as v009 replaces v004's: an index
that is not unique holds no rule a gap would break, so it is built under a name of its own rather than swapped in.

A deployment whose own migrations create these tables (the hub) runs no agent_acl migration: it makes its own name
indexes live-only with the same helper in a migration of its own. Idempotent; forward-only.
"""

from __future__ import annotations

from typing import Final

from threetears.agent.acl.migrations.v001_create_acl_tables import GROUP_NAME_INDEXES
from threetears.core.data.migrations.live_unique import make_unique_indexes_live_only
from threetears.core.data.store import DataStore
from threetears.observe import get_logger

__all__ = ["LIVE_LABEL_INDEXES", "names_hold_live_rows_only"]

log = get_logger(__name__)

#: the name indexes v008 makes live-only, as v001 named them (FROZEN)
_LIVE_UNIQUE_INDEXES: Final[tuple[str, ...]] = (
    "uq_groups_platform_name",
    "uq_groups_customer_name",
    "uq_roles_platform_name",
    "uq_roles_customer_name",
)

#: a label deployment's group name indexes as this leaves them, live-only and not unique (FROZEN)
LIVE_LABEL_INDEXES: Final[tuple[str, ...]] = ("groups_platform_live_by_name", "groups_customer_live_by_name")

#: a label deployment's group name indexes, live-only: each new index before the one of v001's it replaces is dropped.
#: Each is safe to run twice. FROZEN
_LIVE_LABEL_INDEXES_DDL: Final[tuple[str, ...]] = (
    "-- purpose: packages/agent/acl/src/threetears/agent/acl/collections.py::GroupCollection.get_by_name\n"
    "-- plan_test: packages/agent/acl/tests/integration/test_index_plans.py::test_labelled_groups_by_name\n"
    "-- reason: a live platform group by its name where names are labels, never through the deleted groups until"
    " cleanup\n"
    "CREATE INDEX IF NOT EXISTS groups_platform_live_by_name ON groups (name)"
    " WHERE customer_id IS NULL AND NOT gone",
    "-- purpose: packages/agent/acl/src/threetears/agent/acl/collections.py::GroupCollection.get_by_name;"
    " packages/agent/acl/src/threetears/agent/acl/collections.py::GroupCollection.page_by_customer\n"
    "-- plan_test: packages/agent/acl/tests/integration/test_index_plans.py::test_labelled_groups_by_name\n"
    "-- reason: a customer's live group by its name, and its pages by name, where names are labels, never through the"
    " deleted groups until cleanup\n"
    "CREATE INDEX IF NOT EXISTS groups_customer_live_by_name ON groups (customer_id, name, group_id)"
    " WHERE customer_id IS NOT NULL AND NOT gone",
    "DROP INDEX IF EXISTS groups_platform_name_id",
    "DROP INDEX IF EXISTS groups_customer_name_id",
)


async def names_hold_live_rows_only(store: DataStore, *, group_names_unique: bool = True) -> None:
    """make the group and role name indexes hold live rows only (v008).

    :param store: DataStore bound to the platform schema via search_path
    :ptype store: DataStore
    :param group_names_unique: whether v001 made a group's name unique; False swaps the role name indexes alone and
        makes the label deployment's group name indexes live-only
    :ptype group_names_unique: bool
    :return: nothing
    :rtype: None
    """
    indexes = tuple(index for index in _LIVE_UNIQUE_INDEXES if group_names_unique or index not in GROUP_NAME_INDEXES)
    changed = await make_unique_indexes_live_only(store, indexes)
    if not group_names_unique:
        for statement in _LIVE_LABEL_INDEXES_DDL:
            await store.execute(statement)
    log.info(
        "agent_acl v008: group and role names are unique among live rows",
        extra={"extra_data": {"changed": changed, "group_names_unique": group_names_unique}},
    )
