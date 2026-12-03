"""agent-acl v012: the tables admit a subtree grant and a group that is a member of a group.

The evaluator has resolved both for some time: :attr:`~threetears.agent.acl.types.ScopeType.SUBTREE` covers a
namespace-name node and everything beneath it, and a ``member_type='group'`` membership nests one group in another,
walked at read to :data:`~threetears.agent.acl.types.MAX_GROUP_MEMBERSHIP_DEPTH`. v001's two CHECKs were written
before either and refused the rows: ``scope_type`` admitted ``namespace``, ``type_customer`` and ``all``, and
``member_type`` admitted ``user`` and ``agent``. A deployment whose own migrations create these tables (the hub)
widened its checks itself; one that takes this package's tables could store neither shape, so a grant on a project
and the work beneath it had to be written one namespace at a time.

Three statements, each DDL alone and each safe to run twice:

- ``role_assignments_scope_type_check`` is replaced with the four scope types. Still a closed set.
- ``group_members_member_type_check`` is replaced with the three member types. Still a closed set. Depth and cycles
  are not the database's to hold: a CHECK reads one row and a cycle is a property of the graph, so the write path
  asks :meth:`~threetears.agent.acl.collections.GroupMemberCollection.membership_would_cycle` first.
- ``role_assignments_subtree_root_check`` is added: a subtree grant names a root, with no surrounding whitespace and
  no leading or trailing separator. :func:`threetears.core.namespaces.namespace_contains` compares exactly and
  cannot raise from inside the evaluator's loop, so a malformed root would be a grant that covers nothing and says
  so nowhere.

No row written through v001's checks can fail any of the three: until this version no row could be a subtree grant
or a group membership. A host that dropped or widened either check itself gets the closed sets back, and the run
stops with a check violation if a stored row is outside them; that host reconciles its rows first.

Forward-only.
"""

from __future__ import annotations

from typing import Final

from threetears.core.data.migrations import add_check_constraint, replace_check_constraint
from threetears.core.data.store import DataStore
from threetears.observe import get_logger

__all__ = ["tables_admit_subtree_grants_and_nested_groups"]

log = get_logger(__name__)

#: every scope a grant may name, as :class:`~threetears.agent.acl.types.ScopeType` spells them (FROZEN)
_SCOPE_TYPES: Final[tuple[str, ...]] = ("namespace", "subtree", "type_customer", "all")

#: every kind of member a group may hold, as :class:`~threetears.agent.acl.types.MemberType` spells them (FROZEN)
_MEMBER_TYPES: Final[tuple[str, ...]] = ("user", "agent", "group")

#: the constraint that refuses a malformed subtree root
_SUBTREE_ROOT_CHECK: Final[str] = "role_assignments_subtree_root_check"

#: a subtree grant's root is present and written as containment compares it (FROZEN)
_SUBTREE_ROOT_EXPRESSION: Final[str] = (
    "scope_type <> 'subtree' OR ("
    "scope_namespace_name IS NOT NULL"
    " AND scope_namespace_name <> ''"
    r" AND scope_namespace_name = btrim(scope_namespace_name, E' \t\n\r')"
    " AND scope_namespace_name NOT LIKE '.%'"
    " AND scope_namespace_name NOT LIKE '%.'"
    ")"
)


def _one_of(column: str, values: tuple[str, ...]) -> str:
    """the expression holding ``column`` to ``values``.

    :param column: the column
    :ptype column: str
    :param values: the values it may take
    :ptype values: tuple[str, ...]
    :return: SQL boolean expression
    :rtype: str
    """
    listed = ", ".join(f"'{value}'" for value in values)
    return f"{column} IN ({listed})"


def _one_of_as_stored(column: str, values: tuple[str, ...]) -> str:
    """:func:`_one_of` as ``pg_get_constraintdef`` answers it, so a second run finds the check in place and leaves it.

    :param column: the column
    :ptype column: str
    :param values: the values it may take
    :ptype values: tuple[str, ...]
    :return: the stored definition
    :rtype: str
    """
    listed = ", ".join(f"'{value}'::character varying" for value in values)
    return f"CHECK ((({column})::text = ANY ((ARRAY[{listed}])::text[])))"


async def tables_admit_subtree_grants_and_nested_groups(store: DataStore) -> None:
    """widen the scope-type and member-type checks and refuse a malformed subtree root (v012).

    :param store: DataStore bound to the platform schema via search_path
    :ptype store: DataStore
    :return: nothing
    :rtype: None
    """
    await replace_check_constraint(
        store,
        table="role_assignments",
        constraint_name="role_assignments_scope_type_check",
        new_expression=_one_of("scope_type", _SCOPE_TYPES),
        engine_normalized_def=_one_of_as_stored("scope_type", _SCOPE_TYPES),
    )
    await replace_check_constraint(
        store,
        table="group_members",
        constraint_name="group_members_member_type_check",
        new_expression=_one_of("member_type", _MEMBER_TYPES),
        engine_normalized_def=_one_of_as_stored("member_type", _MEMBER_TYPES),
    )
    await add_check_constraint(
        store,
        table="role_assignments",
        constraint_name=_SUBTREE_ROOT_CHECK,
        expression=_SUBTREE_ROOT_EXPRESSION,
    )
    log.info("agent_acl v012: the tables admit subtree grants and groups nested in groups")
