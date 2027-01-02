"""three-tier collections for the canonical rbac tables.

every 3tears app shares the five rbac tables: ``groups``,
``group_members``, ``roles``, ``role_assignments``, and
``namespaces``. the schemas are universal (column shapes, constraints,
partition discriminators) so the Collections live here and
deploying apps subclass them only when admin-specific query shapes
need to ride alongside the canonical CRUD + evaluator-loader paths.

scope of the canonical Collections (kept generic; nothing app-specific
leaks in):

- table-level CRUD via :class:`SchemaBackedCollection` and the
  declarative :class:`TableSchema`
- evaluator-loader query methods that the canonical
  :class:`threetears.agent.acl.MembershipLoader` and
  :class:`threetears.agent.acl.GrantLoader` Protocols call into
  (``load_for_user`` / ``load_for_agent`` / ``load_for_groups`` /
  ``get_many``)
- bulk fetch by id list (every app needs this for the introspection /
  audit / grant-resolver paths)
- a small set of universally-useful list / find queries

scope explicitly out of bounds for the canonical classes (lives on
deploying-app subclasses):

- admin-endpoint dynamic ``list_by_filter`` shapes
- per-cardinality counts driving deploy-specific audit envelopes
- discovery JOINs that span an app-specific multi-table query

table names use the canonical RBAC vocabulary (``groups`` etc.)
without any deploy-specific schema prefix; the prefix (``platform.``
in the 3tears hub deployment) is applied at the L3 pool's
``search_path``, not in the schema name on the Collection.
"""

from __future__ import annotations

import json as _json
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any, ClassVar, Final, Protocol
from uuid import UUID, uuid7

from threetears.agent.acl.entities import (
    GroupEntity,
    GroupMemberEntity,
    ImpersonationGateEntity,
    NamespaceEntity,
    RoleAssignmentEntity,
    RoleEntity,
    row_scope_for_customer,
)
from threetears.agent.acl.evaluator import evaluate_decision
from threetears.agent.acl.types import (
    MAX_GROUP_MEMBERSHIP_DEPTH,
    EvaluationContext,
    GroupMembership,
    MemberType,
    Role,
    RoleAssignment,
    ScopeType,
    decode_role_permissions,
)
from threetears.agent.acl.rail_paging import GRANTS_OF_GROUP_ORDER, RAIL_PAGE
from threetears.agent.acl.types import Namespace as AclNamespace
from threetears.core import keyed as k
from threetears.core.collections import DeleteCascade, DeleteRestrict
from threetears.core.collections.delete_cascade import CascadedRows
from threetears.core.collections.caller_transaction import CallerTransaction
from threetears.core.collections.generation import WRITE_GENERATION
from threetears.core.collections.scan_cache import ScanCacheKey
from threetears.core.collections.schema_backed import (
    BOOL_TYPE,
    DATETIMETZ_TYPE,
    ENUM_TYPE,
    INT_TYPE,
    JSONB_TYPE,
    STRING_TYPE,
    UUID_TYPE,
    Column,
    Index,
    SchemaBackedCollection,
    TableSchema,
    UniqueConstraint,
)
from threetears.core.ddl.row_epoch import ROW_STAMPED
from threetears.core.exceptions import GenerationUnavailableError
from threetears.core.keyed import (
    AnyOf,
    Fragment,
    KeyPage,
    Pin,
    Selected,
    Sort,
    counts_by,
    holds_any,
    keyset_page,
    keyset_rows,
    read_by,
    read_row,
    update_keyed,
)
from threetears.core.namespaces import NAMESPACE_NAME_SEPARATOR, namespace_contains
from threetears.core.tenancy import no_tenant, tenant_column
from threetears.core.utils.serialization_retry import retry_serialization_conflicts
from threetears.interfaces.keyed.keys import TableKey, declared_columns, register_table_keys, register_table_setting
from threetears.observe import get_logger
from threetears.core.eviction import Declared, Policy

log = get_logger(__name__)

#: the tenancy of the access machinery (groups, group_members, roles, role_assignments, namespaces): every pod's
#: access evaluator reads their rows CROSS-CUSTOMER by id, so a follower must see every customer's changes, and
#: their records go on the change log's ``_all``. Keyed by customer, a pod of one customer would never evict
#: another customer's group or role it holds, and decide access on a stale row.
_ACCESS_MACHINERY_TENANCY: Final = no_tenant(
    "read cross-customer by id by every pod's access evaluator, so every follower reads every customer's changes"
)


#: the order a concurrent ensure's winner is read in: the earliest grant, then its key. The natural-key indexes leave
#: at most one row matching (they span both scopes), so the order only makes the answer one row on every read
_GRANT_WINNER_ORDER: Final[tuple[k.Sort, ...]] = (k.Sort("date_granted"), k.Sort("assignment_id"))

#: the tries of an ensure's insert before a YugabyteDB conflict is raised, and the wait before the second (doubled
#: each time). Every hub replica ensures the same manifest at once at deploy; on YugabyteDB a racing insert
#: can meet the winner's commit with SerializationError ("query layer retry isn't possible, READ COMMITTED transaction
#: was aborted and some data was already sent to the user", kConflict on the natural-key index), which YugabyteDB asks
#: the client to retry: about one race in three of twelve ensures on the integration YugabyteDB
#: (test_role_assignment_ensure_race, 2026-11-21). A namespace's racing inserts also DEADLOCK: one statement writes the
#: row and each of its index entries to their own tablets at once, every entry the same for both racers (the row's
#: key is its ybctid), so each racer can take some first and wait on the other for the rest; YugabyteDB aborts one
#: ("aborted to break a deadlock cycle", 40P01): 113 deadlocks and 6 conflicts in 23,280 rounds of eight racing
#: ensures, six rounds at once (2026-11-26). The winner has committed, so the insert tried again is absorbed and
#: answers it: one more is almost always enough; the waits (5 ms .. 40 ms) only space them. PostgreSQL never raises it
#: here: one run.
_ENSURE_ATTEMPTS: Final[int] = 5
_ENSURE_FIRST_WAIT: Final[float] = 0.005


#: rows a listing's page keeps unless its caller asks for fewer
LISTING_PAGE: Final[int] = 200

#: rows a group delete's cascade read takes a statement, its members a page at a time: under the rail's cap (it was
#: 1,000, so each statement asked 1,001 and the proxy cut it)
_CASCADE_PAGE: Final[int] = RAIL_PAGE


def _every_column(table: str) -> tuple[str, ...]:
    """the columns a read of every column of the stamped access table ``table`` names, as :func:`read_by` reads them
    when given none: its declared ones, never its gone flag or restore bucket (``keys.declared_columns``).

    :param table: the table
    :ptype table: str
    :return: the columns
    :rtype: tuple[str, ...]
    :raises RuntimeError: when ``table`` is not a registered stamped table
    """
    columns = declared_columns(table)
    if columns is None:
        raise RuntimeError(f"{table} is not a registered stamped table: its columns are not declared")
    return columns


#: the character just past the separator: the exclusive end of the range of names beneath a node
_PAST_SEPARATOR: Final[str] = chr(ord(NAMESPACE_NAME_SEPARATOR) + 1)

__all__ = [
    "LISTING_PAGE",
    "CustomerBackfillPage",
    "EntityPage",
    "GroupCascade",
    "GroupCollection",
    "GroupMemberCollection",
    "ImpersonationGateCollection",
    "ImpersonationGateStatus",
    "NamespaceCollection",
    "NamespaceRescope",
    "NamespaceRescopeNotAdvanced",
    "NamespaceRescopeRefused",
    "RoleAssignmentCollection",
    "GROUP_NAME_INDEXES",
    "RoleCollection",
    "declare_group_keys_from_the_catalog",
    "declare_group_names",
]


#: a tool provider's node: its namespace type, and the one partition every node is written in
_PROVIDER_NODE_TYPE: Final[str] = "tool_provider"
_PROVIDER_NODE_SCOPE: Final[str] = "platform"

#: the partitions :meth:`NamespaceCollection.page_ids` walks, in order
_PAGED_SCOPES: Final[tuple[str, ...]] = ("platform", "customer")


def _coerce_uuid(raw: Any) -> UUID | None:
    """coerce a database cell value to a :class:`UUID` (or ``None``).

    asyncpg returns ``UUID`` columns as native :class:`UUID` instances
    on a direct asyncpg pool; the agent-side
    :class:`NatsProxyL3Backend` pool round-trips rows through JSON
    which collapses UUIDs to their string representation. Collections
    whose method return types carry UUID fields (e.g.
    :class:`GroupMembership.member_id`) must normalize both shapes so
    callers get a stable Python type regardless of which pool answered
    the query. ``None`` passes through; any other type is passed to
    :class:`UUID`'s constructor via ``str()`` conversion.

    :param raw: value pulled directly from a row dictionary
    :ptype raw: Any
    :return: UUID instance, or ``None`` when the input is ``None``
    :rtype: UUID | None
    """
    result: UUID | None = None
    if raw is not None:
        if isinstance(raw, UUID):
            result = raw
        else:
            result = UUID(str(raw))
    return result


# ---------------------------------------------------------------------------
# GroupCollection
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class EntityPage[EntityT]:
    """one page of a listing: its entities in the listing's order, and the cursor of the page after it.

    :param entities: the page's entities
    :ptype entities: list[EntityT]
    :param next_cursor: what the next page is asked with; None on the last page
    :ptype next_cursor: str | None
    """

    entities: list[EntityT]
    next_cursor: str | None


@dataclass(frozen=True)
class GroupCascade:
    """the rows deleting a group cascades away in the database, read before the delete.

    :ivar group_id: the group deleted
    :ivar members: its ``group_members`` rows: ``member_type``, ``member_id``, ``id``
    :ivar assignments: its ``role_assignments`` rows: ``row_scope``, ``assignment_id``
    """

    group_id: UUID
    members: tuple[dict[str, Any], ...]
    assignments: tuple[dict[str, Any], ...]


#: the name keys a schema built with group names unique gives ``groups`` (v001_create_acl_tables:
#: ``uq_groups_customer_name`` (customer_id, name) WHERE customer_id IS NOT NULL, ``uq_groups_platform_name`` (name)
#: WHERE customer_id IS NULL; both among live rows only since v008, AND NOT gone, which every keyset read of a stamped
#: table adds): a keyset read by name within one customer, or across platform groups, reads every row. ``(group_id,)``,
#: v001's ``UNIQUE (group_id)``, is every schema's and is registered below on import
_GROUP_NAME_KEYS: Final[tuple[TableKey, ...]] = (
    TableKey(("customer_id", "name"), not_null=("customer_id",)),
    TableKey(("name",), null=("customer_id",)),
)
register_table_keys("groups", (TableKey(("group_id",)),))


#: the indexes making a group's name unique in its scope, which a deployment whose group names are labels leaves out.
#: FROZEN: v001_create_acl_tables creates them and v008 makes them live-only, by these names
GROUP_NAME_INDEXES: Final[tuple[str, ...]] = ("uq_groups_platform_name", "uq_groups_customer_name")

#: the setting ``groups`` is declared with (``register_table_setting``)
_GROUP_NAMES_SETTING: Final[str] = "group_names_unique"

#: the group name indexes the schema's ``groups`` holds, by name (``pg_indexes``: PostgreSQL's and YugabyteDB's; the
#: name is compared as text, for YugabyteDB)
_GROUP_NAME_INDEXES_SQL: Final[str] = (
    "SELECT indexname, indexdef FROM pg_indexes"
    " WHERE schemaname = current_schema() AND tablename = 'groups' AND indexname::text = ANY($1::text[])"
)


class _CatalogReader(Protocol):
    """what the catalog is read through: an asyncpg pool or connection, or a collection's ``l3_pool``."""

    async def fetch(self, query: str, /, *params: Any) -> Any:
        """run a SELECT and return its rows."""
        ...


def declare_group_names(group_names_unique: bool) -> None:
    """record how this process expects ``groups`` to hold its names, registering no key: the keys come only from the
    catalog (:func:`declare_group_keys_from_the_catalog`), so a setting given wrongly here can never let through a
    keyset read the table's indexes do not hold. :func:`~threetears.agent.acl.l3_tables.register_acl_tables` calls it
    with its own setting. A process declares one setting, and a second declaration with the other refuses: metadata
    declared one way, met by a catalog read of a schema built the other way, is refused, never served.

    :param group_names_unique: whether the deployment's group names are unique per scope
    :ptype group_names_unique: bool
    :return: nothing
    :rtype: None
    :raises ValueError: when this process already declared ``groups`` with the other setting
    """
    register_table_setting("groups", _GROUP_NAMES_SETTING, group_names_unique)


async def declare_group_keys_from_the_catalog(conn: _CatalogReader) -> bool:
    """read which unique group name indexes the schema's ``groups`` holds, and declare this process's ``groups`` from
    them, with the keys that follow: the name keys where it holds both (names unique), none beyond ``(group_id,)``
    where it holds neither (names are labels), so a keyset read by name alone is refused past its first page rather
    than skip a same-named group.

    Every migration run :func:`~threetears.agent.acl.migrations.register` set up ends with it. A process that serves
    the acl tables without running the migrations calls it at start-up against its pool: until a catalog read, it
    holds no name key. A declaration this process already made the other way (:func:`declare_group_names`, as
    :func:`~threetears.agent.acl.l3_tables.register_acl_tables` makes it) refuses the read, naming both.

    :param conn: the pool or connection, its search path on the platform schema
    :ptype conn: _CatalogReader
    :return: whether the schema's group names are unique
    :rtype: bool
    :raises RuntimeError: when the schema holds one of the two unique group name indexes and not the other, or one by
        that name that is not unique: it was built with neither setting
    :raises ValueError: when this process already declared ``groups`` with the other setting
    """
    rows = list(await conn.fetch(_GROUP_NAME_INDEXES_SQL, list(GROUP_NAME_INDEXES)))
    unique = {str(row["indexname"]) for row in rows if str(row["indexdef"]).startswith("CREATE UNIQUE INDEX ")}
    if (unique and unique != set(GROUP_NAME_INDEXES)) or len(unique) != len(rows):
        held = sorted(str(row["indexname"]) for row in rows)
        raise RuntimeError(
            f"groups holds {held} of the unique group name indexes {list(GROUP_NAME_INDEXES)} (unique: "
            f"{sorted(unique)}): a schema built with group names unique holds both, unique, and one built with "
            "labels holds neither"
        )
    names_unique = bool(unique)
    try:
        register_table_setting("groups", _GROUP_NAMES_SETTING, names_unique, _GROUP_NAME_KEYS if names_unique else ())
    except ValueError as exc:
        raise ValueError(
            f"the schema's catalog says groups has group_names_unique={names_unique}, and this process declared "
            f"the other: {exc}"
        ) from exc
    return names_unique


class GroupCollection(SchemaBackedCollection[GroupEntity]):
    """three-tier collection for ``groups`` rows.

    groups use hard-delete. cascading FKs on ``group_members`` and
    ``role_assignments`` (``ON DELETE CASCADE``) clean up member +
    assignment rows in the same transaction. the database moves no write
    generation for them, so :meth:`delete` reads the rows the cascade is
    about to remove and announces them afterwards through those tables'
    collections (:meth:`read_cascade`, :meth:`announce_cascade`). CRUD comes from the
    declarative :class:`TableSchema`; the evaluator-loader / introspection
    helpers (``page_by_customer`` / ``page_all`` / ``get_many`` /
    ``get_by_name``) stay on the canonical class because every
    rbac-consuming app needs them.

    a group is addressable two ways, and both are exact: by ``group_id``,
    and by ``name`` within its scope. the platform DDL makes ``name``
    unique per customer, and unique across platform-scoped rows, so
    :meth:`get_by_name` returns at most one row. a deployment whose group
    names are labels migrates with ``register(runner,
    group_names_unique=False)``: no such index, ``group_id`` the one handle,
    and :meth:`get_by_name` refuses a name two live groups share.

    this class previously carried a nullable ``managed_key`` column and a
    ``get_by_managed_key``, on the stated grounds that ``name`` was "a
    non-unique human label" and so unusable as a handle. that was never
    true: the uniqueness indexes have existed since the platform's first
    migration, and they are exactly the uniqueness ``managed_key``
    re-declared. the duplicate handle cost more than it bought -- its name
    read as something an operator had to mint, and a customer-scoped key
    resolved relative to the ASKER, so it could not express "that specific
    customer's group" at all. removed in groups-task-01; ``name`` and
    ``group_id`` are the handles.

    WARNING for deploying apps that author their own ``groups`` DDL: the
    ``name``-is-unique premise above holds for the PLATFORM DDL, not
    necessarily for yours. an app that deliberately made ``name``
    non-unique (so admins can type "Editors" twice) and hung privilege
    derivation on the removed handle must NOT follow this note into
    :meth:`get_by_name` -- resolving a privilege tier through a mutable,
    non-unique label is a privilege-escalation shape. keep an app-owned
    immutable handle column and resolve through that instead; one
    consumer already does.
    """

    tenancy = _ACCESS_MACHINERY_TENANCY

    # the access tables carry write generations (epoch-task-06): every write advances the table's
    # generation, so a pod following it notices a missed row broadcast, and the caches derived from
    # it (``AclCache``) are evicted row by row.
    # so its schema declares ``write_generation=WRITE_GENERATION``, which this class reads (one declaration)
    primary_key_column: tuple[str, ...] = ("row_scope", "group_id")
    partition_exempt_methods = frozenset(
        {
            "page_by_customer",
            "page_all",
            "get_many",
            "get_by_name",
            "delete_from_store",
            "save_entity",
            "create",
            "find_by_id",
            # rationale: a group's cascade spans both partitions of its members and its
            # assignments; the group is the key, and the rows are read only to be announced
            "read_cascade",
            "announce_cascade",
            # rationale: the same cascade's rows, read by the group across both partitions for the delete to mark gone
            "delete_cascaded",
            # rationale: deletes by its full primary key, which carries the partition
            "delete",
        }
    )
    # v0.8.0 hygiene enrichment: date_created/date_updated carry the
    # platform DDL's ``DEFAULT NOW()`` server default (test fixture in
    # ``packages/agent/workspace/tests/integration/test_cross_agent_workspace.py``
    # at line 152-159 is the canonical reference). Note: this table
    # is platform-managed -- the DDL lives outside 3tears and 3tears
    # has no migration for it; ``row_scope`` is a 3tears-side
    # partition column that the platform DDL does NOT carry. v0.8.0
    # cannot reconcile that divergence without a platform-side
    # change. Documented for future cleanup.
    # v0.8.0 shard 04.6: bare-``id`` PK column renamed to
    # ``group_id`` to standardize on ``<entity>_id`` across all entity
    # tables. The rename happens at the platform DDL side (outside
    # 3tears); the schema declaration here reflects the post-rename
    # column.
    schema = TableSchema(
        name="groups",
        write_generation=WRITE_GENERATION,
        # one row a key, carrying its last write's epoch (append-only L3, decision 3): a restore of a lost change log
        # reads its rows stamped since X a bucket at a time, and a delete marks a row gone in place, so the restore
        # hears it. Stamped, not versioned: a group is renamed and described in place, a key at a time. agent_acl v006 stamps it
        row_epoch=ROW_STAMPED,
        primary_key=("row_scope", "group_id"),
        columns=[
            Column("row_scope", STRING_TYPE, partition=True, server_default="'customer'"),
            Column("group_id", UUID_TYPE),
            Column("customer_id", UUID_TYPE, nullable=True, immutable=True),
            # unique per scope: the platform DDL owns a partial unique index
            # per customer and another across platform-scoped rows, which is
            # what makes get_by_name an exact lookup rather than a search
            # (a label, not unique, under group_names_unique=False).
            Column("name", STRING_TYPE),
            Column("description", STRING_TYPE, nullable=True),
            Column(
                "date_created",
                DATETIMETZ_TYPE,
                immutable=True,
                server_default="now()",
            ),
            Column("date_updated", DATETIMETZ_TYPE, server_default="now()"),
        ],
        cas_column="date_updated",
        # agent_acl v010: every live group by id, a page at a time, never through the gone ones until cleanup
        indexes=(
            Index(
                "groups_live_by_id",
                "group_id",
                where="NOT gone",
                asc="group_id",
                purpose="packages/agent/acl/src/threetears/agent/acl/collections.py::GroupCollection.page_all",
                plan_test="packages/agent/acl/tests/integration/test_index_plans.py::test_groups_live_page",
            ),
        ),
        l1_eviction=Declared(Policy.EVICTABLE, "rows cached on a read by key; a miss reads L2/L3 and refills"),
    )

    @property
    def table_name(self) -> str:
        """return database table name.

        :return: ``"groups"``
        :rtype: str
        """
        return "groups"

    @property
    def entity_class(self) -> type[GroupEntity]:
        """return entity class for this collection.

        :return: :class:`GroupEntity`
        :rtype: type[GroupEntity]
        """
        return GroupEntity

    def create(self, data: dict[str, Any]) -> GroupEntity:
        """construct new group entity, auto-deriving ``row_scope``.

        every group row carries ``customer_id`` (nullable; platform-
        scoped groups have ``customer_id IS NULL``); the partition
        column ``row_scope`` is the defensive discriminator
        (``platform`` / ``customer``) and the database CHECK constraint
        pins ``row_scope='platform' <-> customer_id IS NULL`` at the
        row level. this override sets row_scope from customer_id so
        callers keep their pre-partition shape.

        :param data: row payload; may omit ``row_scope`` (override
            sets it) or include it (override leaves explicit values
            untouched)
        :ptype data: dict[str, Any]
        :return: newly constructed (not-yet-persisted) group entity
        :rtype: GroupEntity
        """
        if "row_scope" not in data:
            data = {
                **data,
                "row_scope": row_scope_for_customer(data.get("customer_id")),
            }
        return super().create(data)

    async def delete_cascaded(self, entity_ids: Sequence[Any], *, conn: Any = None) -> list[CascadedRows]:
        """the memberships and grants a group delete reaches (:meth:`read_cascade`), for the framework's delete to take.

        A group is stamped (``ROW_STAMPED``): its delete marks it gone in place, an ``UPDATE`` the database's ``ON
        DELETE CASCADE`` from ``group_members`` and ``role_assignments`` never fires on. So the framework's delete marks
        these rows gone itself, children before the group in one transaction (``_mark_gone_after_cascades``: every
        child's stamp at most its parent's, and never a group gone with its grants still granting, nor grants gone under
        a live group), refuses first when a child table has no collection here to announce it through, and announces
        each row once the transaction commits, naming what it reaches (a membership its member, a grant its group).

        :param entity_ids: the groups about to be deleted, each ``(row_scope, group_id)``
        :ptype entity_ids: Sequence[Any]
        :param conn: the caller's connection when the delete joins its transaction: read on it; None for L3
        :ptype conn: Any
        :return: the memberships and the grants, an entry each when any
        :rtype: list[CascadedRows]
        """
        found: list[CascadedRows] = []
        place = self.primary_key_columns.index("group_id")
        for entity_id in entity_ids:
            cascade = await self.read_cascade(UUID(f"{self.normalize_pk(entity_id)[place]}"), conn=conn)
            if cascade.members:
                found.append(
                    CascadedRows(
                        GroupMemberCollection.schema.name,
                        tuple((cascade.group_id, row["id"]) for row in cascade.members),
                        rows=tuple(
                            {
                                "group_id": cascade.group_id,
                                "id": row["id"],
                                "member_type": row["member_type"],
                                "member_id": row["member_id"],
                            }
                            for row in cascade.members
                        ),
                        action="CASCADE",
                        column="group_id",
                    )
                )
            if cascade.assignments:
                found.append(
                    CascadedRows(
                        RoleAssignmentCollection.schema.name,
                        tuple((row["row_scope"], row["assignment_id"]) for row in cascade.assignments),
                        rows=tuple(
                            {
                                "row_scope": row["row_scope"],
                                "assignment_id": row["assignment_id"],
                                "group_id": cascade.group_id,
                            }
                            for row in cascade.assignments
                        ),
                        action="CASCADE",
                        column="group_id",
                    )
                )
        return found

    async def read_cascade(self, group_id: UUID, *, conn: Any = None) -> GroupCascade:
        """the memberships and assignments deleting ``group_id`` will cascade away, read before the delete.

        :param group_id: the group about to be deleted
        :ptype group_id: UUID
        :param conn: the caller's connection when the delete joins its transaction, so rows it wrote before the
            delete are found; None for the collection's L3
        :ptype conn: Any
        :return: the rows, by key; empty without an L3 pool
        :rtype: GroupCascade
        """
        members: list[Any] = []
        assignments: list[Any] = []
        pool = self.l3_pool if conn is None else conn
        if pool is not None:
            # cache-bypass: the rows a cascade is about to remove, the group's own key range a page at a time
            # (group_members' key is (group_id, id)): every one is announced, so every one is read
            members = await keyset_rows(
                pool,
                "group_members",
                columns=("member_type", "member_id", "id"),
                by={"group_id": group_id},
                order=[Sort("id", "uuid")],
                page=_CASCADE_PAGE,
            )
            # cache-bypass: the same cascade's assignments, by group across both partitions, a page at a time through
            # idx_role_assignments_group_scope (group_id, scope_type), the grant id the tiebreak
            assignments = [
                {"row_scope": row["row_scope"], "assignment_id": row["assignment_id"]}
                for row in await keyset_rows(
                    pool,
                    "role_assignments",
                    columns=("row_scope", "assignment_id", "scope_type"),
                    by={"group_id": group_id},
                    order=(Sort("scope_type"), Sort("assignment_id", "uuid")),
                    page=_CASCADE_PAGE,
                )
            ]
        return GroupCascade(
            group_id=group_id,
            members=tuple(dict(row) for row in members),
            assignments=tuple(dict(row) for row in assignments),
        )

    async def announce_cascade(self, cascade: GroupCascade) -> None:
        """evict the rows a group delete cascaded away, each table in one advance, naming what each reaches.

        Through the registry's ``group_members`` and ``role_assignments`` collections: a membership
        row names its member, an assignment row its group, so a cache derived from those tables
        evicts exactly what they reached, and a pod following them hears the change. :meth:`delete` no longer calls
        it: the framework's delete marks the cascade gone and announces it (:meth:`delete_cascaded`); this announces a
        cascade again, for a caller that must.

        :param cascade: what :meth:`read_cascade` read before the delete
        :ptype cascade: GroupCascade
        :return: nothing
        :rtype: None
        :raises GenerationUnavailableError: when a table's write generation could not be advanced;
            every row was still evicted and broadcast
        """
        registry = self.registry
        members = None if registry is None else registry.get_collection(GroupMemberCollection.schema.name)
        assignments = None if registry is None else registry.get_collection(RoleAssignmentCollection.schema.name)
        first_failure: GenerationUnavailableError | None = None
        if cascade.members and members is not None:
            try:
                await members.invalidate_cache_many(
                    [(cascade.group_id, row["id"]) for row in cascade.members],
                    rows=[
                        {"member_type": row["member_type"], "member_id": row["member_id"]} for row in cascade.members
                    ],
                )
            except GenerationUnavailableError as exc:
                # every row was still evicted and broadcast; the assignments are announced all the
                # same, and the first failure raised after
                first_failure = exc
        if cascade.assignments and assignments is not None:
            try:
                await assignments.invalidate_cache_many(
                    [(row["row_scope"], row["assignment_id"]) for row in cascade.assignments],
                    rows=[{"group_id": cascade.group_id} for _ in cascade.assignments],
                )
            except GenerationUnavailableError as exc:
                first_failure = first_failure or exc
        if first_failure is not None:
            raise first_failure

    async def find_by_id(
        self,
        group_id: UUID,
    ) -> GroupEntity | None:
        """resolve group by ``group_id`` alone via the ``UNIQUE (group_id)`` constraint.

        every endpoint that takes ``{group_id}`` in the URL knows the
        row's id but not the partition column ``row_scope``. uniqueness
        is preserved by the table-level ``UNIQUE (group_id)`` constraint
        (v0.8.0 shard 04.6 renamed from bare ``id``) so a single-column
        fetch is unambiguous.

        :param group_id: group UUID
        :ptype group_id: UUID
        :return: group entity or ``None`` when no row exists
        :rtype: GroupEntity | None
        """
        read_ticket = self.scan_ticket()  # before the first await
        result: GroupEntity | None = None
        if self.l3_pool is not None:
            # both row scopes and the id: the whole primary key, two point reads
            row = await read_row(
                self.l3_pool,
                "groups",
                by={"row_scope": AnyOf(("platform", "customer"), cast=None), "group_id": group_id},
                records=True,
            )
            if row is not None:
                data = self._coerce_row(dict(row))
                self.write_to_cache_sync(data, read_since=read_ticket)
                result = self.entity_class(data, is_new=False, collection=self)
        return result

    async def get_by_name(
        self,
        name: str,
        customer_id: UUID | None,
    ) -> GroupEntity | None:
        """resolve the group named ``name`` within ``customer_id``'s scope.

        ``name`` is unique per scope -- the platform DDL owns a partial
        unique index per customer and another across platform-scoped
        rows -- so this returns at most one row. the resolved row is
        promoted into L1/L2 caches. a deployment whose group names are
        labels (``register(runner, group_names_unique=False)``) has
        neither unique index but one by name that is not unique per scope
        (``groups_platform_live_by_name``, ``groups_customer_live_by_name``),
        and a scope may hold two live groups of one name: such a name is
        refused rather than answered with whichever row the database read
        first. resolve such a group by ``group_id``.

        the ``customer_id`` predicate uses ``IS NOT DISTINCT FROM`` so a
        ``None`` scope matches the platform partition's NULL exactly
        (mirrors :meth:`get_by_owner_and_customer`).

        :param name: the group name to resolve
        :ptype name: str
        :param customer_id: owning customer UUID, or ``None`` for a
            platform-scoped group
        :ptype customer_id: UUID | None
        :return: group entity or ``None`` when no group matches
        :rtype: GroupEntity | None
        :raises LookupError: when more than one live group of the scope is named ``name`` (names are labels)
        """
        read_ticket = self.scan_ticket()  # before the first await
        result: GroupEntity | None = None
        if self.l3_pool is not None:
            # each scope's own index by name: a platform name, or a customer's name. Every row the name names, not the
            # first: where names are labels the index is not unique and the scope may hold two
            rows = (
                await read_by(self.l3_pool, "groups", by={"name": name, "customer_id": None}, records=True)
                if customer_id is None
                else await read_by(self.l3_pool, "groups", by={"customer_id": customer_id, "name": name}, records=True)
            )
            if len(rows) > 1:
                scope = "the platform" if customer_id is None else f"customer {customer_id}"
                raise LookupError(
                    f"{len(rows)} live groups of {scope} are named {name!r}: a group's name is a label here, so "
                    "resolve the group by its group_id"
                )
            if rows:
                data = self._coerce_row(dict(rows[0]))
                self.write_to_cache_sync(data, read_since=read_ticket)
                result = self.entity_class(data, is_new=False, collection=self)
        return result

    async def page_by_customer(
        self,
        customer_id: UUID,
        *,
        limit: int = LISTING_PAGE,
        cursor: str | None = None,
    ) -> EntityPage[GroupEntity]:
        """one page of the groups ``customer_id`` owns, by name, through ``uq_groups_customer_name``; two of one name
        (names as labels, ``register(runner, group_names_unique=False)``, read through
        ``groups_customer_live_by_name``) by ``group_id``, so a page's end never falls between them and skips the
        second.

        rows are promoted into L1/L2 caches for subsequent ``get(id)`` lookups.

        :param customer_id: owning customer UUID
        :ptype customer_id: UUID
        :param limit: groups a page keeps
        :ptype limit: int
        :param cursor: the previous page's ``next_cursor``; the first page when None
        :ptype cursor: str | None
        :return: the page; empty without an L3 pool
        :rtype: EntityPage[GroupEntity]
        """
        read_ticket = self.scan_ticket()  # before the first await
        page = EntityPage[GroupEntity]([], None)
        if self.l3_pool is not None:
            answered = await k.keyset_page(
                self.l3_pool,
                "groups",
                columns=tuple(column.name for column in self.schema.columns),
                by={"row_scope": "customer", "customer_id": customer_id},
                order=[k.Sort("name"), k.Sort("group_id", cast="uuid")],
                limit=limit,
                cursor=cursor,
            )
            page = EntityPage(self._promoted(answered.rows, read_ticket), answered.next_cursor)
        return page

    async def page_all(
        self,
        *,
        limit: int = LISTING_PAGE,
        cursor: str | None = None,
    ) -> EntityPage[GroupEntity]:
        """one page of every group, platform and customer, by id through ``uq_groups_group_id``: a platform admin's
        listing.

        :param limit: groups a page keeps
        :ptype limit: int
        :param cursor: the previous page's ``next_cursor``; the first page when None
        :ptype cursor: str | None
        :return: the page; empty without an L3 pool
        :rtype: EntityPage[GroupEntity]
        """
        read_ticket = self.scan_ticket()  # before the first await
        page = EntityPage[GroupEntity]([], None)
        if self.l3_pool is not None:
            answered = await k.keyset_page(
                self.l3_pool,
                "groups",
                columns=tuple(column.name for column in self.schema.columns),
                by={},
                order=[k.Sort("group_id", cast="uuid")],
                limit=limit,
                cursor=cursor,
            )
            page = EntityPage(self._promoted(answered.rows, read_ticket), answered.next_cursor)
        return page

    def _promoted(self, rows: Sequence[dict[str, Any]], read_ticket: Any) -> list[GroupEntity]:
        """a page's rows as entities, each promoted into L1/L2 under the read's ticket.

        :param rows: the rows
        :ptype rows: Sequence[dict[str, Any]]
        :param read_ticket: the ticket taken before the read
        :ptype read_ticket: Any
        :return: the entities
        :rtype: list[GroupEntity]
        """
        result: list[GroupEntity] = []
        for row in rows:
            data = self._coerce_row(dict(row))
            self.write_to_cache_sync(data, read_since=read_ticket)
            result.append(self.entity_class(data, is_new=False, collection=self))
        return result

    async def get_many(
        self,
        group_ids: Sequence[UUID],
    ) -> list[GroupEntity]:
        """fetch every group row whose id is in ``group_ids``.

        used by the introspection / grant-loader paths that need a
        bulk group lookup keyed by the assignment rows' ``group_id``.
        row order is database-determined (no ``ORDER BY`` clause)
        since the evaluator consumes the result as an unordered map;
        callers that need a specific order should sort the returned
        list themselves.

        empty input short-circuits without a SQL round-trip and
        returns an empty list. promotes resolved rows into L1/L2
        caches.

        :param group_ids: sequence of group UUIDs to resolve
        :ptype group_ids: Sequence[UUID]
        :return: list of group entities (subset of ``group_ids`` that
            exist in L3); order is database-determined
        :rtype: list[GroupEntity]
        """
        read_ticket = self.scan_ticket()  # before the first await
        result: list[GroupEntity] = []
        if self.l3_pool is not None and len(group_ids) > 0:
            # both row scopes and the ids: whole primary keys, a page at a time under the rail's cap
            rows = await keyset_rows(
                self.l3_pool,
                "groups",
                columns=_every_column("groups"),
                by={
                    "row_scope": AnyOf(("platform", "customer"), cast=None),
                    "group_id": AnyOf(list(group_ids), cast="uuid"),
                },
                order=(Sort("group_id", "uuid"), Sort("row_scope")),
                page=RAIL_PAGE,
            )
            for row in rows:
                data = self._coerce_row(dict(row))
                # the NATS proxy pool round-trips UUID columns through
                # JSON which collapses them to strings; the schema's
                # _coerce_row handles UUID columns it knows about, but
                # belt-and-suspenders for the two pk-adjacent columns.
                if "group_id" in data:
                    data["group_id"] = _coerce_uuid(data["group_id"])
                if "customer_id" in data:
                    data["customer_id"] = _coerce_uuid(data["customer_id"])
                self.write_to_cache_sync(data, read_since=read_ticket)
                result.append(
                    self.entity_class(data, is_new=False, collection=self),
                )
        return result


# ---------------------------------------------------------------------------
# GroupMemberCollection
# ---------------------------------------------------------------------------


class GroupMemberCollection(SchemaBackedCollection[GroupMemberEntity]):
    """three-tier collection for ``group_members`` rows.

    CRUD comes from the declarative :class:`TableSchema`;
    evaluator-loader queries (``load_for_user`` / ``load_for_agent`` /
    ``page_by_group`` / ``find_by_group_and_id``) stay on the canonical
    class.
    """

    tenancy = _ACCESS_MACHINERY_TENANCY

    # the access tables carry write generations (epoch-task-06): every write advances the table's
    # generation, so a pod following it notices a missed row broadcast, and the caches derived from
    # it (``AclCache``) are evicted row by row.
    # so its schema declares ``write_generation=WRITE_GENERATION``, which this class reads (one declaration)
    primary_key_column: tuple[str, ...] = ("group_id", "id")
    partition_exempt_methods = frozenset(
        {
            "load_for_user",
            "load_for_agent",
            # rationale: the evaluator's parent walk reads every row naming a level of child
            # groups as a MEMBER; the parents those rows name are the answer, not a key
            "load_for_groups",
            # rationale: a set of groups' members, each group its own partition, read in one statement by the
            # partition column itself (group_id = ANY)
            "members_of_groups",
            "delete_from_store",
            "save_entity",
        }
    )
    # v0.8.0 hygiene enrichment: ``date_added`` server default matches
    # the table DDL. The FK to ``groups`` and the ``member_type`` CHECK
    # live in the DDL too: this package's migrations (v001, v012), or the
    # host's own where the host creates the table.
    schema = TableSchema(
        name="group_members",
        write_generation=WRITE_GENERATION,
        # one row a key, carrying its last write's epoch (append-only L3, decision 3): a restore of a lost change log
        # reads its rows stamped since X a bucket at a time, and a delete marks a row gone in place, so the restore
        # hears it. Stamped, not versioned: a membership is added and removed, never rewritten: one version a key either way, and versioning
        # needs a scope its writer takes a turn at (ScopeEpochs), which no access write has. agent_acl v006 stamps it
        row_epoch=ROW_STAMPED,
        primary_key=("group_id", "id"),
        # a row's key names the group and the row, not the member whose cached group set it changes, so its record
        # carries the member too, live and restored (a table carrying an epoch names them here, not on its class)
        invalidation_columns=("member_type", "member_id"),
        columns=[
            Column("id", UUID_TYPE),
            Column("group_id", UUID_TYPE, partition=True),
            Column("member_type", STRING_TYPE, immutable=True),
            Column("member_id", UUID_TYPE, immutable=True),
            Column("customer_id", UUID_TYPE, nullable=True, immutable=True),
            Column(
                "date_added",
                DATETIMETZ_TYPE,
                immutable=True,
                server_default="now()",
            ),
        ],
        # agent_acl v010: a group's live members a page at a time, never through the gone ones until cleanup
        indexes=(
            Index(
                "group_members_live_by_group",
                "group_id",
                "id",
                where="NOT gone",
                asc="id",
                purpose=(
                    "packages/agent/acl/src/threetears/agent/acl/collections.py::GroupMemberCollection.page_by_group",
                    "packages/agent/acl/src/threetears/agent/acl/collections.py::GroupCollection.read_cascade",
                ),
                plan_test="packages/agent/acl/tests/integration/test_index_plans.py::test_group_members_live_page",
            ),
        ),
        l1_eviction=Declared(Policy.EVICTABLE, "rows cached on a read by key; a miss reads L2/L3 and refills"),
    )

    @property
    def table_name(self) -> str:
        """return database table name.

        :return: ``"group_members"``
        :rtype: str
        """
        return "group_members"

    @property
    def entity_class(self) -> type[GroupMemberEntity]:
        """return entity class for this collection.

        :return: :class:`GroupMemberEntity`
        :rtype: type[GroupMemberEntity]
        """
        return GroupMemberEntity

    async def _load_naming(self, member_type: str, member_ids: Sequence[UUID]) -> list[GroupMembership]:
        """every membership naming one of ``member_ids`` as a ``member_type`` member, through
        ``idx_group_members_reverse`` (member_type, member_id): the one read behind the four loaders.

        :param member_type: ``user``, ``agent`` or ``group``
        :ptype member_type: str
        :param member_ids: the members
        :ptype member_ids: Sequence[UUID]
        :return: their memberships; empty without an L3 pool or members
        :rtype: list[GroupMembership]
        """
        result: list[GroupMembership] = []
        if self.l3_pool is not None and len(member_ids) > 0:
            # a page at a time under the rail's cap, through idx_group_members_reverse (member_type, member_id), the
            # row's key the tiebreak: a level of the parent walk can name more memberships than one answer holds
            rows = await keyset_rows(
                self.l3_pool,
                "group_members",
                columns=("group_id", "member_type", "member_id", "customer_id", "id"),
                by={"member_type": member_type, "member_id": AnyOf(list(member_ids), cast="uuid")},
                order=(Sort("member_id", "uuid"), Sort("group_id", "uuid"), Sort("id", "uuid")),
                page=RAIL_PAGE,
            )
            result = [
                GroupMembership(
                    group_id=_coerce_uuid(row["group_id"]),  # type: ignore[arg-type]
                    member_type=MemberType(row["member_type"]),
                    member_id=_coerce_uuid(row["member_id"]),  # type: ignore[arg-type]
                    customer_id=_coerce_uuid(row["customer_id"]),
                )
                for row in rows
            ]
        return result

    async def load_for_user(
        self,
        user_id: UUID,
    ) -> list[GroupMembership]:
        """resolve ``user_id`` to its :class:`GroupMembership` rows.

        returns the protocol-shape :class:`GroupMembership` dataclass
        instances (NOT :class:`GroupMemberEntity`) because the unified
        evaluator's :class:`MembershipLoader` Protocol speaks in the
        ACL types. rows are NOT promoted into L1/L2 because the ACL
        flow does not re-read by primary key; the evaluator consumes
        the membership list, not per-row entities.

        empty result is an empty list (never ``None``).

        :param user_id: user UUID to resolve
        :ptype user_id: UUID
        :return: list of memberships naming ``user_id`` as a user
            member
        :rtype: list[GroupMembership]
        """
        return await self._load_naming("user", [user_id])

    async def load_for_agent(
        self,
        agent_id: UUID,
    ) -> list[GroupMembership]:
        """resolve ``agent_id`` to its :class:`GroupMembership` rows.

        symmetric counterpart of :meth:`load_for_user` for the agent
        side of an intersection evaluation.

        :param agent_id: agent UUID to resolve
        :ptype agent_id: UUID
        :return: list of memberships naming ``agent_id`` as an agent
            member
        :rtype: list[GroupMembership]
        """
        return await self._load_naming("agent", [agent_id])

    async def load_for_group(
        self,
        group_id: UUID,
    ) -> list[GroupMembership]:
        """resolve ``group_id`` to the memberships naming it as a GROUP member.

        each returned row's own ``group_id`` is a PARENT group the child
        belongs to -- the edges the evaluator's depth-capped walk
        follows.

        :param group_id: child group UUID to resolve
        :ptype group_id: UUID
        :return: list of memberships naming ``group_id`` as a group
            member
        :rtype: list[GroupMembership]
        """
        return await self._load_naming("group", [group_id])

    async def load_for_groups(
        self,
        group_ids: Sequence[UUID],
    ) -> list[GroupMembership]:
        """resolve every one of ``group_ids`` to the memberships naming it as a GROUP member.

        :meth:`load_for_group` over a whole level of the evaluator's walk in one read, so a
        level of fifty groups costs one round trip rather than fifty. empty input
        short-circuits without a SQL round trip.

        :param group_ids: child group UUIDs to resolve
        :ptype group_ids: Sequence[UUID]
        :return: memberships naming any of ``group_ids`` as a group member
        :rtype: list[GroupMembership]
        """
        return await self._load_naming("group", list(group_ids))

    async def members_of_groups(self, group_ids: Sequence[UUID]) -> list[GroupMembership]:
        """every membership any of ``group_ids`` holds, of every member type, in one read through
        ``idx_group_members_group_id`` (group_id).

        the downward counterpart of :meth:`load_for_groups`: the members a whole level of groups holds (a reverse
        access query's walk down from the granting groups, a dry run's fan-out of one group). empty input reads
        nothing.

        :param group_ids: the groups
        :ptype group_ids: Sequence[UUID]
        :return: their memberships, in no promised order
        :rtype: list[GroupMembership]
        """
        result: list[GroupMembership] = []
        if self.l3_pool is not None and len(group_ids) > 0:
            # a page at a time under the rail's cap, in the key's order (group_members_live_by_group)
            rows = await keyset_rows(
                self.l3_pool,
                "group_members",
                columns=("group_id", "member_type", "member_id", "customer_id", "id"),
                by={"group_id": AnyOf(list(group_ids), cast="uuid")},
                order=(Sort("group_id", "uuid"), Sort("id", "uuid")),
                page=RAIL_PAGE,
            )
            result = [
                GroupMembership(
                    group_id=_coerce_uuid(row["group_id"]),  # type: ignore[arg-type]
                    member_type=MemberType(row["member_type"]),
                    member_id=_coerce_uuid(row["member_id"]),  # type: ignore[arg-type]
                    customer_id=_coerce_uuid(row["customer_id"]),
                )
                for row in rows
            ]
        return result

    async def membership_would_cycle(
        self,
        *,
        group_id: UUID,
        member_group_id: UUID,
    ) -> bool:
        """true when adding ``member_group_id`` into ``group_id`` closes a cycle.

        a group inside itself is refused outright; beyond that, the
        check asks whether ``member_group_id`` already sits above
        ``group_id``, walking group edges UPWARD (the parents of its
        parents) out to :data:`MAX_GROUP_MEMBERSHIP_DEPTH` hops: the same
        question as whether ``group_id`` is reachable downward from
        ``member_group_id``, asked by the members' key.
        cheap by construction: the cap bounds the walk, and writers are
        expected to call this BEFORE inserting a ``member_type='group'``
        row -- an admin surface that skips it can still write a cycle,
        which resolution then tolerates (the read-time walk is
        depth-capped so a cycle cannot loop it), but the row is
        nonsense and this is the guard that keeps it out.

        :param group_id: parent group receiving the new member
        :ptype group_id: UUID
        :param member_group_id: child group being added as a member
        :ptype member_group_id: UUID
        :return: whether the insert would create a membership cycle
        :rtype: bool
        """
        cycles = group_id == member_group_id
        if not cycles and self.l3_pool is not None:
            # walked UP from the parent, by the memberships naming each level (idx_group_members_reverse): the
            # parent lies below the candidate exactly when the candidate lies above the parent, at the same hop
            # count, and a walk up reads each level by its members' key where a walk down reads whole groups
            frontier: set[UUID] = {group_id}
            for _ in range(MAX_GROUP_MEMBERSHIP_DEPTH):
                if not frontier:
                    break
                parents = {row.group_id for row in await self._load_naming("group", list(frontier))}
                if member_group_id in parents:
                    cycles = True
                    break
                frontier = parents
        return cycles

    async def page_by_group(
        self,
        group_id: UUID,
        *,
        limit: int = LISTING_PAGE,
        cursor: str | None = None,
    ) -> EntityPage[GroupMemberEntity]:
        """one page of ``group_id``'s memberships, in the key's order (``id``, a uuid7: the order they were added).

        rows are promoted into L1/L2 caches so subsequent ``get(id)`` calls hit L1.

        :param group_id: owning group UUID
        :ptype group_id: UUID
        :param limit: memberships a page keeps
        :ptype limit: int
        :param cursor: the previous page's ``next_cursor``; the first page when None
        :ptype cursor: str | None
        :return: the page; empty without an L3 pool
        :rtype: EntityPage[GroupMemberEntity]
        """
        read_ticket = self.scan_ticket()  # before the first await
        page = EntityPage[GroupMemberEntity]([], None)
        if self.l3_pool is not None:
            answered = await k.keyset_page(
                self.l3_pool,
                "group_members",
                columns=tuple(column.name for column in self.schema.columns),
                by={"group_id": group_id},
                order=[k.Sort("id", cast="uuid")],
                limit=limit,
                cursor=cursor,
            )
            entities: list[GroupMemberEntity] = []
            for row in answered.rows:
                data = self._coerce_row(dict(row))
                self.write_to_cache_sync(data, read_since=read_ticket)
                entities.append(self.entity_class(data, is_new=False, collection=self))
            page = EntityPage(entities, answered.next_cursor)
        return page

    async def count_by_group(self, group_id: UUID) -> int:
        """how many memberships ``group_id`` holds (its direct members, users and groups alike), counted through
        ``idx_group_members_group_id``.

        :param group_id: the group
        :ptype group_id: UUID
        :return: the count, zero when none or without an L3 pool
        :rtype: int
        """
        result = 0
        if self.l3_pool is not None:
            counted = await counts_by(
                self.l3_pool, "group_members", column="group_id", values=AnyOf([group_id], cast="uuid")
            )
            result = sum(counted.values())
        return result

    async def find_live_membership(
        self,
        group_id: UUID,
        member_type: str,
        member_id: UUID,
    ) -> GroupMemberEntity | None:
        """the oldest live membership of ``member_id`` (a ``member_type`` member) in ``group_id``; ``None`` when none.

        ``group_members`` holds no unique key over ``(group, member)``, so a caller adding a membership idempotently
        (unless one is live) needs the live row it would otherwise duplicate, and the same one every time where two
        were added: the oldest by ``date_added``, its ``id`` breaking a tie. The member's live memberships are read
        through ``idx_group_members_reverse`` (member_type, member_id) a page at a time, as the loaders read them, and
        this group's kept: never the group's whole membership. The one found is fetched through the collection, so the
        tiers answer it.

        :param group_id: the group
        :ptype group_id: UUID
        :param member_type: ``user``, ``agent`` or ``group``
        :ptype member_type: str
        :param member_id: the member
        :ptype member_id: UUID
        :return: the membership, or ``None`` when the member holds no live one in the group (or there is no L3 pool)
        :rtype: GroupMemberEntity | None
        """
        result: GroupMemberEntity | None = None
        if self.l3_pool is not None:
            rows = await keyset_rows(
                self.l3_pool,
                "group_members",
                columns=("group_id", "member_id", "id", "date_added"),
                by={"member_type": member_type, "member_id": member_id},
                order=(Sort("member_id", "uuid"), Sort("group_id", "uuid"), Sort("id", "uuid")),
                page=RAIL_PAGE,
            )
            # the member's live memberships, every group's: this group's are kept here, the read bounded by one
            # member's memberships as the loaders' is
            here = [row for row in rows if _coerce_uuid(row["group_id"]) == group_id]
            if here:
                oldest = min(here, key=lambda row: (row["date_added"], _coerce_uuid(row["id"])))
                result = await self.get((group_id, _coerce_uuid(oldest["id"])))
        return result

    async def find_by_group_and_id(
        self,
        group_id: UUID,
        member_row_id: UUID,
    ) -> GroupMemberEntity | None:
        """fetch a membership by PK and assert it belongs to ``group_id``.

        used where the URL carries ``(group_id, member_row_id)`` and
        the caller wants to fail closed (404) when the membership row
        exists but lives in a different group. the method is a
        :meth:`BaseCollection.get` followed by an in-Python
        ``group_id`` predicate check so the three-tier cache path
        (L1 -> L2 -> L3) answers the fetch.

        :param group_id: expected owning group UUID
        :ptype group_id: UUID
        :param member_row_id: ``group_members.id`` UUID
        :ptype member_row_id: UUID
        :return: membership entity, or ``None`` when the row is absent
            OR exists but belongs to a different group
        :rtype: GroupMemberEntity | None
        """
        entity = await self.get((group_id, member_row_id))
        result: GroupMemberEntity | None = None
        if entity is not None:
            data = entity.to_dict()
            if data.get("group_id") == group_id:
                result = entity
        return result


# ---------------------------------------------------------------------------
# RoleCollection
# ---------------------------------------------------------------------------


class RoleCollection(SchemaBackedCollection[RoleEntity]):
    """three-tier collection for ``roles`` rows.

    a role's delete marks it gone (``ROW_STAMPED``), an ``UPDATE`` the
    ``role_assignments.role_id`` FK's ``ON DELETE RESTRICT`` never sees, so
    the guard is declared (:attr:`delete_restricts`) and 3tears refuses the
    delete of a role any live grant still names.
    CRUD comes from the declarative :class:`TableSchema`;
    evaluator-loader queries (``find_platform_by_name`` /
    ``get_many``) stay on the canonical class.
    """

    tenancy = _ACCESS_MACHINERY_TENANCY

    # v0.8.0 hygiene enrichment: ``is_builtin`` server default + date
    # defaults match the platform DDL (test fixture lines 177-185).
    # Platform-managed table -- 3tears has no migration; the name
    # uniqueness constraints live in the platform DDL. Those are now
    # ownership-partitioned rather than global: unique across
    # ``customer_id IS NULL`` rows, and unique per ``(customer_id,
    # name)``, so two customers may both author a "Field Manager".
    # v0.8.0 shard 04.6: bare-``id`` PK renamed to ``role_id`` to
    # standardize on ``<entity>_id`` across all entity tables.
    # the access tables carry write generations (epoch-task-06): every write advances the table's
    # generation, so a pod following it notices a missed row broadcast, and the caches derived from
    # it (``AclCache``) are evicted row by row.
    # so its schema declares ``write_generation=WRITE_GENERATION``, which this class reads (one declaration)
    primary_key_column: str = "role_id"
    # role_assignments.role_id is ON DELETE RESTRICT (v001): a role a live grant names is never marked gone
    delete_restricts: ClassVar[tuple[DeleteRestrict, ...]] = (
        DeleteRestrict("role_assignments", "role_id", "RESTRICT", parent_column="role_id"),
    )
    schema = TableSchema(
        name="roles",
        write_generation=WRITE_GENERATION,
        # one row a key, carrying its last write's epoch (append-only L3, decision 3): a restore of a lost change log
        # reads its rows stamped since X a bucket at a time, and a delete marks a row gone in place, so the restore
        # hears it. Stamped, not versioned: a role is edited in place (its permissions), a key at a time. agent_acl v006 stamps it
        row_epoch=ROW_STAMPED,
        primary_key="role_id",
        columns=[
            Column("role_id", UUID_TYPE),
            Column("name", STRING_TYPE),
            Column("description", STRING_TYPE),
            Column("permissions", JSONB_TYPE),
            # owning customer for a customer-authored role; NULL for
            # platform-owned rows (every built-in, plus any role a
            # platform admin authors). immutable: re-owning a role
            # would silently move every assignment that references it,
            # so the write path creates a new role instead.
            Column("customer_id", UUID_TYPE, nullable=True, immutable=True),
            Column(
                "is_builtin",
                BOOL_TYPE,
                immutable=True,
                server_default="false",
            ),
            Column(
                "date_created",
                DATETIMETZ_TYPE,
                immutable=True,
                server_default="now()",
            ),
            Column("date_updated", DATETIMETZ_TYPE, server_default="now()"),
        ],
        cas_column="date_updated",
        l1_eviction=Declared(Policy.EVICTABLE, "rows cached on a read by key; a miss reads L2/L3 and refills"),
    )

    @property
    def table_name(self) -> str:
        """return database table name.

        :return: ``"roles"``
        :rtype: str
        """
        return "roles"

    @property
    def entity_class(self) -> type[RoleEntity]:
        """return entity class for this collection.

        :return: :class:`RoleEntity`
        :rtype: type[RoleEntity]
        """
        return RoleEntity

    async def find_platform_by_name(self, name: str) -> RoleEntity | None:
        """the platform-owned role named ``name`` (every built-in is one), through ``uq_roles_platform_name``.

        A built-in role is found by its name, never by listing the catalog and matching. The row is promoted into
        L1/L2 caches.

        :param name: the role's name
        :ptype name: str
        :return: the role, or ``None`` when no platform role has that name
        :rtype: RoleEntity | None
        """
        read_ticket = self.scan_ticket()  # before the first await
        result: RoleEntity | None = None
        if self.l3_pool is not None:
            row = await read_row(self.l3_pool, "roles", by={"name": name, "customer_id": None}, records=True)
            if row is not None:
                data = self._coerce_row(dict(row))
                self.write_to_cache_sync(data, read_since=read_ticket)
                result = self.entity_class(data, is_new=False, collection=self)
        return result

    async def get_many(
        self,
        role_ids: Sequence[UUID],
    ) -> list[Role]:
        """resolve ``role_ids`` to :class:`Role` rows.

        returns the protocol-shape :class:`Role` dataclass instances
        (NOT :class:`RoleEntity`) because the unified evaluator's
        :class:`GrantLoader` Protocol speaks in the ACL types.

        empty input short-circuits without a SQL round-trip and
        returns an empty list. order is database-determined; the
        evaluator consumes the result as an unordered collection.

        :param role_ids: sequence of role UUIDs to resolve
        :ptype role_ids: Sequence[UUID]
        :return: list of :class:`Role` instances (subset of
            ``role_ids`` that exist in L3)
        :rtype: list[Role]
        """
        result: list[Role] = []
        if self.l3_pool is not None and len(role_ids) > 0:
            # a page at a time under the rail's cap, in the key's order
            rows = await keyset_rows(
                self.l3_pool,
                "roles",
                columns=("role_id", "name", "permissions", "is_builtin", "customer_id"),
                by={"role_id": AnyOf(list(role_ids), cast="uuid")},
                order=(Sort("role_id", "uuid"),),
                page=RAIL_PAGE,
            )
            result = [
                Role(
                    id=_coerce_uuid(row["role_id"]),  # type: ignore[arg-type]
                    name=row["name"],
                    permissions=decode_role_permissions(row["permissions"]),
                    is_built_in=bool(row["is_builtin"]),
                    customer_id=_coerce_uuid(row["customer_id"]),
                )
                for row in rows
            ]
        return result


# ---------------------------------------------------------------------------
# a grant's customer (acl v005)
# ---------------------------------------------------------------------------

#: the scope types whose grant names no customer: every namespace, or a node of the name space
_CUSTOMERLESS_SCOPES: Final[frozenset[str]] = frozenset({"all", "subtree"})

_UNSET: Final[object] = object()


def _assignment_customer(data: dict[str, Any]) -> UUID | None:
    """the customer a grant's row records in ``customer_id``, from its scope (acl v005).

    ``all`` and ``subtree`` name no customer (None); ``type_customer`` is its ``scope_customer_id``; a ``namespace``
    grant's is its namespace's, which only the writer holds, so ``data`` must name it (None for a platform namespace).
    A ``customer_id`` given for the other shapes must agree with the scope.

    :param data: the row's payload: ``scope_type``, ``scope_customer_id``, and ``customer_id`` where given
    :ptype data: dict[str, Any]
    :return: the grant's customer, or None
    :rtype: UUID | None
    :raises ValueError: when a namespace grant names no ``customer_id``, or a given one contradicts the scope
    """
    scope_type = data.get("scope_type")
    given: Any = data.get("customer_id", _UNSET)
    derived: UUID | None
    if scope_type in _CUSTOMERLESS_SCOPES:
        derived = None
    elif scope_type == "type_customer":
        derived = data.get("scope_customer_id")
    elif scope_type == "namespace":
        if given is _UNSET:
            raise ValueError(
                "a namespace grant records its namespace's customer: pass customer_id (None for a platform namespace)"
            )
        derived = given
    else:
        raise ValueError(f"unknown scope_type {scope_type!r}")
    if given is not _UNSET and given != derived:
        raise ValueError(f"customer_id {given} contradicts a {scope_type} grant's customer {derived}")
    return derived


@dataclass(frozen=True)
class CustomerBackfillPage:
    """one page of :meth:`RoleAssignmentCollection.backfill_customers`.

    :ivar read: the grants the page read
    :ivar written: the grants whose ``customer_id`` it set, each ``(row_scope, assignment_id, group_id)``
    :ivar next_cursor: where the next page starts; None when the page was the last
    """

    read: int
    written: tuple[tuple[str, UUID, UUID], ...]
    next_cursor: str | None


#: the grants' walk for the backfill: every grant by its unique id (``uq_role_assignments_assignment_id``)
_BACKFILL_ORDER: Final[tuple[Sort, ...]] = (Sort("assignment_id", cast="uuid"),)


@dataclass(frozen=True)
class _CustomerBackfillPlan:
    """one page of grants read for the customer backfill, and the writes it needs.

    :ivar read: the grants the page read
    :ivar changes: per customer to record, the grants (``row_scope``, ``assignment_id``, ``group_id``) holding another
    :ivar next_cursor: where the next page starts; None when the page was the last
    """

    read: int
    changes: dict[UUID | None, list[tuple[str, UUID, UUID]]]
    next_cursor: str | None


async def _customer_backfill_plan(conn: Any, *, limit: int, cursor: str | None) -> _CustomerBackfillPlan:
    """read one page of grants in key order from ``cursor`` and the customer each should record.

    Each grant whose recorded customer differs from its scope's (:func:`_assignment_customer`; a namespace grant's
    namespace read by key) is in the plan, grouped by the customer it should record. A grant whose namespace is gone
    keeps what it holds (the namespace's delete cascades it away).

    :param conn: anything with an asyncpg-shaped ``fetch`` (an L3 pool, a connection)
    :ptype conn: Any
    :param limit: the grants the page reads
    :ptype limit: int
    :param cursor: the previous page's ``next_cursor``; the first page when None
    :ptype cursor: str | None
    :return: the page's reads and the writes it needs
    :rtype: _CustomerBackfillPlan
    """
    page = await keyset_page(
        conn,
        "role_assignments",
        columns=(
            "row_scope",
            "assignment_id",
            "group_id",
            "scope_type",
            "scope_namespace_id",
            "scope_customer_id",
            "customer_id",
        ),
        by={},
        order=_BACKFILL_ORDER,
        limit=limit,
        cursor=cursor,
    )
    namespace_ids = sorted(
        {row["scope_namespace_id"] for row in page.rows if row["scope_type"] == "namespace"}, key=str
    )
    namespace_customer: dict[UUID, UUID | None] = {}
    if namespace_ids:
        found = await k.read_keyed(
            conn,
            "namespaces",
            keys=k.KeyBatch(("namespace_id",), [list(namespace_ids)], casts=("uuid",)),
            columns=("namespace_id", "customer_id"),
        )
        namespace_customer = {row["namespace_id"]: row["customer_id"] for row in found}
    changes: dict[UUID | None, list[tuple[str, UUID, UUID]]] = {}
    for row in page.rows:
        if row["scope_type"] == "namespace":
            if row["scope_namespace_id"] not in namespace_customer:
                continue
            customer = namespace_customer[row["scope_namespace_id"]]
        else:
            customer = _assignment_customer(
                {"scope_type": row["scope_type"], "scope_customer_id": row["scope_customer_id"]}
            )
        if row["customer_id"] != customer:
            changes.setdefault(customer, []).append((row["row_scope"], row["assignment_id"], row["group_id"]))
    return _CustomerBackfillPlan(read=len(page.rows), changes=changes, next_cursor=page.next_cursor)


# ---------------------------------------------------------------------------
# RoleAssignmentCollection
# ---------------------------------------------------------------------------


class RoleAssignmentCollection(SchemaBackedCollection[RoleAssignmentEntity]):
    """three-tier collection for ``role_assignments`` rows.

    CRUD comes from the declarative :class:`TableSchema`;
    evaluator-loader queries (``load_for_groups`` /
    ``ensure_group_role_assignment`` / ``delete_by_group_and_scope``)
    stay on the canonical class. apps that need admin-specific filter /
    listing shapes (``list_by_filter`` / ``list_by_namespace`` /
    ``count_by_*``) subclass and add their own methods.
    """

    tenancy = _ACCESS_MACHINERY_TENANCY

    # the access tables carry write generations (epoch-task-06): every write advances the table's
    # generation, so a pod following it notices a missed row broadcast, and the caches derived from
    # it (``AclCache``) are evicted row by row.
    # so its schema declares ``write_generation=WRITE_GENERATION``, which this class reads (one declaration)
    primary_key_column: tuple[str, ...] = ("row_scope", "assignment_id")
    partition_exempt_methods = frozenset(
        {
            "load_for_groups",
            # a group's, a role's, a namespace's or a scope's assignments sit in both partitions (a platform 'all'
            # grant beside a customer's), so each keyed read names both; its own index keys it
            "list_by_group",
            "count_by_group",
            "list_by_role",
            "count_by_role",
            "list_scoped_to_namespace",
            "list_of_type_customer",
            "list_by_scope_type",
            "backfill_customers",
            "ensure_group_role_assignment",
            # the grant a lost ensure race left, read in either partition (the natural-key index spans both)
            "grant_winner",
            "delete_by_group_and_scope",
            # a grant made or revoked in a caller's transaction, and one person's grants: read by the grant's natural key
            # or by who made it, in either partition
            "grant_within",
            "revoke_within",
            "list_granted_by",
            "delete_from_store",
            "save_entity",
            "create",
            "find_by_id",
        }
    )
    # v0.8.0 hygiene enrichment: ``date_granted`` server default
    # matches the table DDL. FKs to ``roles`` / ``groups`` /
    # ``namespaces`` and the ``scope_type`` CHECK live in the DDL too:
    # this package's migrations (v001, v012), or the host's own where
    # the host creates the table.
    # v0.8.0 shard 04.6: bare-``id`` PK renamed to ``assignment_id``
    # to standardize on ``<entity>_id`` across all entity tables. The
    # rename happens at the platform DDL side (outside 3tears); the
    # schema declaration here reflects the post-rename column.
    schema = TableSchema(
        name="role_assignments",
        write_generation=WRITE_GENERATION,
        # one row a key, carrying its last write's epoch (append-only L3, decision 3): a restore of a lost change log
        # reads its rows stamped since X a bucket at a time, and a delete marks a row gone in place, so the restore
        # hears it. Stamped, not versioned: a grant is made and revoked, never rewritten (its customer backfilled once): one version a key
        # either way, and versioning needs a scope its writer takes a turn at (ScopeEpochs), which no access write has. agent_acl v006 stamps it
        row_epoch=ROW_STAMPED,
        primary_key=("row_scope", "assignment_id"),
        # a row's key names the assignment, not the group whose cached contribution it changes, so its record carries
        # the group too, live and restored (a table carrying an epoch names them here, not on its class)
        invalidation_columns=("group_id",),
        columns=[
            Column("row_scope", STRING_TYPE, partition=True, server_default="'customer'"),
            Column("assignment_id", UUID_TYPE),
            Column("role_id", UUID_TYPE, immutable=True),
            Column("group_id", UUID_TYPE, immutable=True),
            Column("scope_type", STRING_TYPE, immutable=True),
            Column("scope_namespace_id", UUID_TYPE, nullable=True, immutable=True),
            Column("scope_namespace_type", STRING_TYPE, nullable=True, immutable=True),
            Column("scope_customer_id", UUID_TYPE, nullable=True, immutable=True),
            # the customer whose grant this is, set by every writer (acl v005): a namespace grant's namespace's
            # customer (None for a platform namespace), a type_customer grant's scope_customer_id, None for 'all' and
            # 'subtree'. A customer admin's listing pins it, so a platform grant never shows in a customer's page.
            Column("customer_id", UUID_TYPE, nullable=True, immutable=True),
            # the root of a ``subtree`` scope, as a NAME. containment is
            # a statement about the name space -- namespace ids are
            # minted per row and carry no hierarchy -- and a subtree
            # root need not be a materialized namespace row at all,
            # which is why this is not a second id column.
            Column("scope_namespace_name", STRING_TYPE, nullable=True, immutable=True),
            Column("granted_by", UUID_TYPE, nullable=True, immutable=True),
            Column(
                "date_granted",
                DATETIMETZ_TYPE,
                immutable=True,
                server_default="now()",
            ),
            # ``managed_by`` declares assignment provenance. default
            # ``'manual'`` covers admin-authored rows; agent-side
            # automation passes ``'auto:agent-yaml'``.
            Column("managed_by", STRING_TYPE, server_default="'manual'"),
        ],
        # every index the acl migrations create on the table (v001 its keys, v002, v004 and v009 its readers; v008 left
        # each whole; v009 replaced v004's role and scope-type indexes with the hub's v163 ones, names and all), declared as the DDL creates it, so a keyed read on YugabyteDB names the one that serves it
        # (keys.serving_index) among all of them. WHY all, never some: an index left out is one the hint can never
        # name, so a read it serves best is sent to a worse one that is declared -- a grant's natural-key read (ensure,
        # grant_winner) hinted to (group_id, scope_type), every grant of the group's scope read and filtered, rather
        # than its unique index, one row. test_role_assignment_indexes_match_the_migrations holds each declaration to
        # the migrations' DDL; the purposes, plan tests and reasons stay beside that DDL (and _index_declarations.txt),
        # each read added here only where the frozen DDL cannot name it
        indexes=(
            Index(
                "idx_role_assignments_group_scope",
                "group_id",
                "scope_type",
                purpose="packages/agent/acl/src/threetears/agent/acl/collections.py::"
                "RoleAssignmentCollection._revive_gone_grant",
                plan_test="packages/agent/acl/tests/integration/test_index_plans.py::test_revive_gone_grant",
            ),
            Index("idx_role_assignments_scope_namespace", "scope_namespace_id", where="scope_namespace_id IS NOT NULL"),
            Index(
                "idx_role_assignments_scope_type_customer",
                "scope_customer_id",
                "scope_namespace_type",
                where="scope_type = 'type_customer'",
            ),
            Index(
                "role_assignments_page_by_role_scope_type",
                "role_id",
                "scope_type",
                "assignment_id",
                purpose="packages/core/src/threetears/core/collections/delete_cascade.py::_live_children",
                plan_test="packages/agent/acl/tests/integration/test_index_plans.py::test_restricted_delete_count",
            ),
            Index("role_assignments_page_by_scope_type", "scope_type", "assignment_id"),
            # agent_acl v010: every live grant by id, the customer backfill's pages, never through revoked grants
            Index(
                "role_assignments_live_by_id",
                "assignment_id",
                where="NOT gone",
                asc="assignment_id",
                purpose="packages/agent/acl/src/threetears/agent/acl/collections.py::_customer_backfill_plan",
                plan_test="packages/agent/acl/tests/integration/test_index_plans.py::test_role_assignments_live_page",
            ),
            # agent_acl v013: the live grants one person made
            Index(
                "role_assignments_live_by_granter",
                "granted_by",
                "assignment_id",
                where="NOT gone",
                purpose="packages/agent/acl/src/threetears/agent/acl/collections.py::RoleAssignmentCollection.list_granted_by",
                plan_test="packages/agent/acl/tests/integration/test_index_plans.py::test_role_assignments_by_granter",
            ),
            Index(
                "uq_role_assignments_namespace_grant",
                "group_id",
                "role_id",
                "scope_namespace_id",
                "managed_by",
                unique=True,
                where="scope_type = 'namespace'",
            ),
            Index(
                "uq_role_assignments_all_grant",
                "group_id",
                "role_id",
                "managed_by",
                unique=True,
                where="scope_type = 'all'",
            ),
        ),
        unique_constraints=(UniqueConstraint("uq_role_assignments_assignment_id", "assignment_id"),),
        l1_eviction=Declared(Policy.EVICTABLE, "rows cached on a read by key; a miss reads L2/L3 and refills"),
    )

    @property
    def table_name(self) -> str:
        """return database table name.

        :return: ``"role_assignments"``
        :rtype: str
        """
        return "role_assignments"

    @property
    def entity_class(self) -> type[RoleAssignmentEntity]:
        """return entity class for this collection.

        :return: :class:`RoleAssignmentEntity`
        :rtype: type[RoleAssignmentEntity]
        """
        return RoleAssignmentEntity

    def create(
        self,
        data: dict[str, Any],
    ) -> RoleAssignmentEntity:
        """construct new assignment entity, auto-deriving ``row_scope``.

        ``customer_id`` (acl v005) is the grant's customer, derived here
        from the scope when the shape names it (:func:`_assignment_customer`):
        ``None`` for ``all`` / ``subtree``, ``scope_customer_id`` for
        ``type_customer``. A ``namespace`` grant's customer is its
        namespace's, which only the caller holds: it must pass
        ``customer_id`` (``None`` for a platform namespace).
        ``row_scope`` stores the discriminator
        explicitly (``platform`` for super_admin ``scope_type='all'``
        rows or ``scope_type='type_customer'`` rows whose
        ``scope_customer_id IS NULL``; ``customer`` for every other
        shape) so the partition primitive can guard the row uniformly.

        :param data: row payload; may include ``row_scope`` directly
            (override leaves it alone) or rely on derivation from the
            scope triple
        :ptype data: dict[str, Any]
        :return: newly constructed assignment entity
        :rtype: RoleAssignmentEntity
        :raises ValueError: when a namespace grant names no ``customer_id``, or the one given contradicts the scope
        """
        data = {**data, "customer_id": _assignment_customer(data)}
        if "row_scope" not in data:
            scope_type = data.get("scope_type")
            scope_customer_id = data.get("scope_customer_id")
            if scope_type == "all":
                row_scope = "platform"
            elif scope_type == "subtree":
                # a subtree scope names a node in the namespace-NAME
                # space and no customer at all, so by this rule -- the
                # row's effective customer flows from the scope -- it
                # partitions with the other customerless shapes. the
                # caller's customer comes from the GROUP, which is a
                # different column on a different table.
                row_scope = "platform"
            elif scope_type == "type_customer" and scope_customer_id is None:
                row_scope = "platform"
            else:
                row_scope = "customer"
            data = {**data, "row_scope": row_scope}
        return super().create(data)

    async def find_by_id(
        self,
        assignment_id: UUID,
    ) -> RoleAssignmentEntity | None:
        """resolve assignment by ``assignment_id`` alone (v0.8.0 shard 04.6).

        admin endpoints take ``{assignment_id}`` in the URL but not the
        partition column ``row_scope``. uniqueness across the whole
        table is preserved by the table-level
        ``UNIQUE (assignment_id)`` constraint (renamed from bare
        ``id`` in v0.8.0 shard 04.6).

        :param assignment_id: assignment UUID
        :ptype assignment_id: UUID
        :return: assignment entity or ``None`` when no row exists
        :rtype: RoleAssignmentEntity | None
        """
        read_ticket = self.scan_ticket()  # before the first await
        result: RoleAssignmentEntity | None = None
        if self.l3_pool is not None:
            # both row scopes and the id: the whole primary key, two point reads
            row = await read_row(
                self.l3_pool,
                "role_assignments",
                by={"row_scope": AnyOf(("platform", "customer"), cast=None), "assignment_id": assignment_id},
                records=True,
            )
            if row is not None:
                data = self._coerce_row(dict(row))
                self.write_to_cache_sync(data, read_since=read_ticket)
                result = self.entity_class(data, is_new=False, collection=self)
        return result

    async def load_for_groups(
        self,
        group_ids: Sequence[UUID],
    ) -> list[RoleAssignment]:
        """resolve ``group_ids`` to every assignment they hold.

        returns the protocol-shape :class:`RoleAssignment` dataclass
        instances (NOT :class:`RoleAssignmentEntity`) because the
        unified evaluator's :class:`GrantLoader` Protocol speaks in
        the ACL types.

        this method does NOT accept a ``namespace`` filter; it returns
        every assignment every group in the input set holds. callers
        run :meth:`RoleAssignment.covers` themselves to scope the
        result to a specific namespace (the evaluator does this on the
        hot path; the canonical :class:`CollectionGrantLoader` filters
        on its way out so the Protocol contract is preserved).

        empty input short-circuits without a SQL round-trip.

        :param group_ids: sequence of group UUIDs to resolve
        :ptype group_ids: Sequence[UUID]
        :return: list of assignments held by any group in
            ``group_ids``
        :rtype: list[RoleAssignment]
        """
        result: list[RoleAssignment] = []
        if self.l3_pool is not None and len(group_ids) > 0:
            # row_scope spans both 'platform' (scope_type='all' / NULL
            # scope_customer_id) and 'customer' grants; the unified
            # evaluator's hot path needs every assignment regardless
            # of scope. Read a page at a time under the L3 rail's cap
            # (RAIL_PAGE: the why) through idx_role_assignments_group_scope
            # (group_id, scope_type), the grant id the tiebreak.
            rows = await keyset_rows(
                self.l3_pool,
                "role_assignments",
                columns=(
                    "row_scope",
                    "assignment_id",
                    "role_id",
                    "group_id",
                    "scope_type",
                    "scope_namespace_id",
                    "scope_namespace_type",
                    "scope_customer_id",
                    "scope_namespace_name",
                ),
                by={"group_id": AnyOf(list(group_ids), cast="uuid")},
                order=GRANTS_OF_GROUP_ORDER,
                page=RAIL_PAGE,
            )
            result = [
                RoleAssignment(
                    id=_coerce_uuid(row["assignment_id"]),  # type: ignore[arg-type]
                    role_id=_coerce_uuid(row["role_id"]),  # type: ignore[arg-type]
                    group_id=_coerce_uuid(row["group_id"]),  # type: ignore[arg-type]
                    scope_type=ScopeType(row["scope_type"]),
                    scope_namespace_id=_coerce_uuid(row["scope_namespace_id"]),
                    scope_namespace_type=row["scope_namespace_type"],
                    scope_customer_id=_coerce_uuid(row["scope_customer_id"]),
                    scope_namespace_name=row["scope_namespace_name"],
                )
                for row in rows
            ]
        return result

    def _promoted(self, rows: Sequence[dict[str, Any]], read_ticket: Any) -> list[RoleAssignmentEntity]:
        """rows read by key, as entities, each promoted into L1/L2 as :meth:`find_by_id` promotes one.

        :param rows: the rows
        :ptype rows: Sequence[dict[str, Any]]
        :param read_ticket: the scan ticket taken before the read
        :ptype read_ticket: Any
        :return: the entities
        :rtype: list[RoleAssignmentEntity]
        """
        result: list[RoleAssignmentEntity] = []
        for row in rows:
            data = self._coerce_row(dict(row))
            self.write_to_cache_sync(data, read_since=read_ticket)
            result.append(self.entity_class(data, is_new=False, collection=self))
        return result

    async def list_by_group(self, group_id: UUID) -> list[RoleAssignmentEntity]:
        """every assignment ``group_id`` holds, platform- and customer-scope alike, through
        ``idx_role_assignments_group_scope`` (group_id, scope_type).

        the entity form of :meth:`load_for_groups`, for a caller that needs a grant's provenance
        (``managed_by``, ``granted_by``) as well as its scope.

        :param group_id: the group
        :ptype group_id: UUID
        :return: its assignments, promoted into L1/L2, in no promised order
        :rtype: list[RoleAssignmentEntity]
        """
        read_ticket = self.scan_ticket()  # before the first await
        result: list[RoleAssignmentEntity] = []
        if self.l3_pool is not None:
            rows = await read_by(
                self.l3_pool,
                "role_assignments",
                by={"group_id": group_id},
            )
            result = self._promoted(rows, read_ticket)
        return result

    async def count_by_group(self, group_id: UUID) -> int:
        """how many assignments ``group_id`` holds, counted through ``idx_role_assignments_group_scope``.

        :param group_id: the group
        :ptype group_id: UUID
        :return: the count, zero when none
        :rtype: int
        """
        result = 0
        if self.l3_pool is not None:
            counted = await counts_by(
                self.l3_pool, "role_assignments", column="group_id", values=AnyOf([group_id], cast="uuid")
            )
            result = sum(counted.values())
        return result

    async def list_by_role(self, role_id: UUID) -> list[RoleAssignmentEntity]:
        """every assignment of ``role_id``, both partitions, through ``role_assignments_page_by_role_scope_type``
        (role_id, scope_type, assignment_id): who a role's change reaches.

        :param role_id: the role
        :ptype role_id: UUID
        :return: its assignments, promoted into L1/L2, in no promised order
        :rtype: list[RoleAssignmentEntity]
        """
        read_ticket = self.scan_ticket()  # before the first await
        result: list[RoleAssignmentEntity] = []
        if self.l3_pool is not None:
            # a page at a time in role_assignments_page_by_role_scope_type's order (role_id, scope_type, assignment_id)
            rows = await keyset_rows(
                self.l3_pool,
                "role_assignments",
                columns=_every_column("role_assignments"),
                by={"role_id": role_id},
                order=(Sort("scope_type"), Sort("assignment_id", "uuid")),
                page=RAIL_PAGE,
            )
            result = self._promoted(rows, read_ticket)
        return result

    async def count_by_role(self, role_id: UUID) -> int:
        """how many assignments name ``role_id``, counted through ``role_assignments_page_by_role_scope_type``.

        :param role_id: the role
        :ptype role_id: UUID
        :return: the count, zero when none
        :rtype: int
        """
        result = 0
        if self.l3_pool is not None:
            counted = await counts_by(
                self.l3_pool, "role_assignments", column="role_id", values=AnyOf([role_id], cast="uuid")
            )
            result = sum(counted.values())
        return result

    async def list_scoped_to_namespace(self, namespace_id: UUID) -> list[RoleAssignmentEntity]:
        """every ``scope_type='namespace'`` assignment on ``namespace_id``, through
        ``idx_role_assignments_scope_namespace`` (scope_namespace_id) WHERE scope_namespace_id IS NOT NULL.

        :param namespace_id: the namespace
        :ptype namespace_id: UUID
        :return: its namespace-scope assignments, promoted into L1/L2, in no promised order
        :rtype: list[RoleAssignmentEntity]
        """
        read_ticket = self.scan_ticket()  # before the first await
        result: list[RoleAssignmentEntity] = []
        if self.l3_pool is not None:
            # the namespace index's predicate stated as its guard: only a read stating it is served by that partial
            # index (keys.serving_index); unstated, it was hinted on YugabyteDB to (scope_type, assignment_id), every
            # namespace grant of every namespace read and filtered
            rows = await read_by(
                self.l3_pool,
                "role_assignments",
                by={"scope_namespace_id": namespace_id, "scope_type": ScopeType.NAMESPACE.value},
                where=[Fragment('t."scope_namespace_id" IS NOT NULL')],
            )
            result = self._promoted(rows, read_ticket)
        return result

    async def list_of_type_customer(self, customer_id: UUID, namespace_type: str) -> list[RoleAssignmentEntity]:
        """every ``scope_type='type_customer'`` assignment on a customer's namespaces of one type, through
        ``idx_role_assignments_scope_type_customer`` (scope_customer_id, scope_namespace_type) WHERE
        scope_type = 'type_customer'.

        :param customer_id: the customer
        :ptype customer_id: UUID
        :param namespace_type: the namespace type
        :ptype namespace_type: str
        :return: the assignments, promoted into L1/L2, in no promised order
        :rtype: list[RoleAssignmentEntity]
        """
        read_ticket = self.scan_ticket()  # before the first await
        result: list[RoleAssignmentEntity] = []
        if self.l3_pool is not None:
            rows = await read_by(
                self.l3_pool,
                "role_assignments",
                by={
                    "scope_customer_id": customer_id,
                    "scope_namespace_type": namespace_type,
                    "scope_type": ScopeType.TYPE_CUSTOMER.value,
                },
            )
            result = self._promoted(rows, read_ticket)
        return result

    async def list_by_scope_type(self, scope_type: ScopeType) -> list[RoleAssignmentEntity]:
        """every assignment of one scope type, through ``role_assignments_page_by_scope_type`` (scope_type,
        assignment_id): the ``subtree`` and ``all`` grants a reverse access query weighs against any namespace.

        :param scope_type: the scope type
        :ptype scope_type: ScopeType
        :return: the assignments, promoted into L1/L2, in no promised order
        :rtype: list[RoleAssignmentEntity]
        """
        read_ticket = self.scan_ticket()  # before the first await
        result: list[RoleAssignmentEntity] = []
        if self.l3_pool is not None:
            # a page at a time in role_assignments_page_by_scope_type's order (scope_type, assignment_id)
            rows = await keyset_rows(
                self.l3_pool,
                "role_assignments",
                columns=_every_column("role_assignments"),
                by={"scope_type": scope_type.value},
                order=(Sort("assignment_id", "uuid"),),
                page=RAIL_PAGE,
            )
            result = self._promoted(rows, read_ticket)
        return result

    async def ensure_group_role_assignment(
        self,
        *,
        group_id: UUID,
        role_id: UUID,
        scope_type: str,
        scope_id: UUID | None,
        managed_by: str = "manual",
    ) -> tuple[UUID, bool]:
        """idempotent insert of ``(group, role, scope)`` assignment row.

        returns ``(assignment_id, created)``: the assignment's UUID — an
        existing row's id when the tuple already exists, or a freshly minted
        ``uuid7`` for a newly inserted row — paired with ``created``, ``True``
        only when a new row was inserted. Callers that re-run this on a periodic
        self-heal net use ``created`` to stay quiet (skip logging / side effects)
        when the grant was already present, instead of treating every re-check as
        a fresh materialization.

        **Concurrency.** The lookup and the insert are two statements, and
        the race between them is not theoretical: every hub replica runs
        this at the same moment for the same tool manifest, and on the aibots
        hub that left grants held twice (cobalt-dev, 2026-09-30). A unique
        index under the natural key closes it: ``(group_id, role_id,
        scope_namespace_id, managed_by)`` for namespace scope, ``(group_id,
        role_id, managed_by)`` for ``all``. This package's v001 declares
        both; a host that creates the table itself declares its own (the
        aibots hub's v121). Given that index, this method is
        race-safe: the INSERT is ``ON CONFLICT DO NOTHING``, so the loser's
        insert is absorbed, and the loser reads the row that won -- by the
        natural key in EITHER partition, oldest first -- and answers
        ``created=False``. Without such an index nothing is absorbed and two
        racing callers can both insert, which the evaluator reads as one
        grant; declare the index.
        On YugabyteDB the loser's insert can meet the winner's commit with a
        ``SerializationError`` YugabyteDB does not retry itself; the insert is
        tried again (``_ENSURE_ATTEMPTS``), and the next is absorbed and
        answers the winner.

        **Announced, with its advance.** The table carries a write generation,
        so a statement that may have written it is followed by one eviction of
        the row it names, carrying the group, which advances the generation and
        lets every follower evict that group's cached contribution. A lost race
        announces the winning row: through the L3 broker the insert that was
        absorbed still advanced the generation, and an advance no row is heard
        for drops the table on every follower.

        the ``scope_type`` argument maps to :class:`ScopeType`:

        - ``"namespace"`` — ``scope_id`` is the namespace UUID
        - ``"all"`` — ``scope_id`` must be ``None``
        - ``"type_customer"`` and ``"subtree"`` — not supported via this
          method (raises ``ValueError``); no unique index holds their
          natural key. a subtree grant is written with
          :meth:`grant_within`, a type_customer one with ``create`` and
          ``save_entity``

        the ``managed_by`` argument stamps provenance onto freshly-
        inserted rows. when the row already exists the existing
        ``managed_by`` stays untouched so a manual row accidentally
        re-discovered by a translator is never silently re-classed.

        :param group_id: group UUID to bind
        :ptype group_id: UUID
        :param role_id: role UUID to grant
        :ptype role_id: UUID
        :param scope_type: scope discriminator (``"namespace"`` or
            ``"all"``)
        :ptype scope_type: str
        :param scope_id: namespace UUID for ``"namespace"`` scope;
            must be ``None`` for ``"all"`` scope
        :ptype scope_id: UUID | None
        :param managed_by: provenance marker (``"manual"`` |
            ``"auto:agent-yaml"``); applied only on insert
        :ptype managed_by: str
        :return: ``(assignment_id, created)`` -- the assignment UUID (existing or
            newly inserted) and whether a NEW row was inserted this call
        :rtype: tuple[UUID, bool]
        :raises ValueError: if ``scope_type`` is unsupported or
            ``scope_id`` shape mismatches the scope
        :raises RuntimeError: if no L3 pool is bound, or an insert was absorbed by a
            unique index while no row holds the natural key (a unique index this
            method does not know, conflicting on something other than the grant)
        """
        if scope_type not in ("namespace", "all"):
            raise ValueError(
                f"unsupported scope_type for idempotent ensure: {scope_type}; use grant_within for subtree scope and save_entity for type_customer",
            )
        if scope_type == "namespace" and scope_id is None:
            raise ValueError(
                "scope_type='namespace' requires a non-None scope_id",
            )
        if scope_type == "all" and scope_id is not None:
            raise ValueError(
                "scope_type='all' requires scope_id=None",
            )
        if self.l3_pool is None:
            raise RuntimeError(
                "RoleAssignmentCollection.ensure_group_role_assignment requires an L3 pool",
            )

        row_scope = "platform" if scope_type == "all" else "customer"
        # the grant's rows by its natural key but its provenance (a row of any managed_by holds it): one a managed_by
        # (uq_role_assignments_namespace_grant / _all_grant), so a handful, read unordered through that index and the
        # lowest id taken here. WHY unordered: ordered by assignment_id, no declared index holds the order after these
        # pins, so the primary key's (row_scope, assignment_id) served it and YugabyteDB walked the partition's every
        # grant in id order, filtering, to its first match (keys.serving_index)
        existing = await read_by(
            self.l3_pool,
            "role_assignments",
            by={
                "row_scope": row_scope,
                "group_id": group_id,
                "role_id": role_id,
                "scope_type": scope_type,
                "scope_namespace_id": scope_id,
            },
            columns=("assignment_id",),
        )
        if existing:
            found: UUID = min(row["assignment_id"] for row in existing)
            return found, False
        # the grant's customer (acl v005): a namespace grant's is its namespace's (None for a platform one), read
        # by the namespace's key; an 'all' grant has none
        customer_id = (
            None
            if scope_id is None
            else await k.read_value(self.l3_pool, "namespaces", by={"namespace_id": scope_id}, column="customer_id")
        )
        # every hub replica runs this at once at deploy; on YugabyteDB the insert can meet the winner's commit with a
        # conflict YugabyteDB does not retry itself (see _ENSURE_ATTEMPTS). The insert is tried again: a conflict
        # aborts it, so the failed attempt wrote nothing, and the winner has committed, so the next is absorbed by the
        # natural-key index and answers the winner
        assignment_id, assignment_scope, created = await retry_serialization_conflicts(
            lambda: self._insert_grant(row_scope, group_id, role_id, scope_type, scope_id, managed_by, customer_id),
            attempts=_ENSURE_ATTEMPTS,
            first_wait=_ENSURE_FIRST_WAIT,
            what="a role assignment's ensure",
        )
        if not created:
            log.info(
                "role assignment ensure lost a concurrent insert of the same grant; answering the row that won",
                extra={
                    "extra_data": {
                        "group_id": f"{group_id}",
                        "role_id": f"{role_id}",
                        "scope_type": scope_type,
                        "assignment_id": f"{assignment_id}",
                    }
                },
            )
        # an insert ran (landed, or absorbed by the natural-key index): announce the row that holds the grant
        await self._announce_rows(((assignment_scope, assignment_id),), group_id)
        return assignment_id, created

    async def _insert_grant(
        self,
        row_scope: str,
        group_id: UUID,
        role_id: UUID,
        scope_type: str,
        scope_id: UUID | None,
        managed_by: str,
        customer_id: UUID | None,
    ) -> tuple[UUID, str, bool]:
        """one attempt at :meth:`ensure_group_role_assignment`'s insert: the grant's row, or, when the deploying
        application's natural-key index absorbed it, the row that won. Re-runnable: it decides on what it reads.

        :param row_scope: the partition the grant is filed in
        :ptype row_scope: str
        :param group_id: the grant's group
        :ptype group_id: UUID
        :param role_id: its role
        :ptype role_id: UUID
        :param scope_type: ``"namespace"`` or ``"all"``
        :ptype scope_type: str
        :param scope_id: its namespace, None for ``"all"``
        :ptype scope_id: UUID | None
        :param managed_by: provenance stamped on the row
        :ptype managed_by: str
        :param customer_id: its customer (acl v005)
        :ptype customer_id: UUID | None
        :return: the grant's ``assignment_id`` and ``row_scope``, and whether this attempt inserted it
        :rtype: tuple[UUID, str, bool]
        :raises RuntimeError: when the insert was absorbed by a unique index while no row holds the natural key
        """
        pool = self.required_l3_pool
        granted = datetime.now(UTC)
        # stamped (ROW_STAMPED): the row carries its write's epoch, a fresh stamp of its own statement
        inserted = await pool.fetchval(
            """
            INSERT INTO role_assignments (
                row_scope, assignment_id, role_id, group_id, scope_type,
                scope_namespace_id, scope_namespace_type,
                scope_customer_id, granted_by, date_granted,
                managed_by, epoch, customer_id
            ) VALUES (
                $1, $2, $3, $4, $5, $6, NULL, NULL, NULL, $7, $8, $9, $10
            )
            ON CONFLICT DO NOTHING
            RETURNING assignment_id
            """,
            row_scope,
            uuid7(),
            role_id,
            group_id,
            scope_type,
            scope_id,
            granted,
            managed_by,
            CallerTransaction.stamp_for(None, "role_assignments"),
            customer_id,
        )
        if inserted is not None:
            return inserted, row_scope, True
        # a concurrent ensure inserted the same grant between the lookup and this insert, and the deploying app's
        # natural-key index absorbed ours
        winner_row = await self.grant_winner(group_id, role_id, scope_type, scope_id, managed_by)
        if winner_row is None:
            # or a revoke marked the same grant gone (ROW_STAMPED), and its row, still holding the natural key,
            # absorbed ours: it is made live again as this grant
            revived = await self._revive_gone_grant(
                group_id, role_id, scope_type, scope_id, managed_by, customer_id, granted
            )
            if revived is not None:
                return revived[0], revived[1], True
        if winner_row is None:
            raise RuntimeError(
                f"role assignment ({group_id}, {role_id}, {scope_type}, {scope_id}, {managed_by}) was "
                "not inserted: a unique index absorbed it, yet no row holds that grant; the conflict "
                "is on something other than the grant's natural key"
            )
        return winner_row["assignment_id"], winner_row["row_scope"], False

    async def backfill_customers(self, *, limit: int = 500, cursor: str | None = None) -> CustomerBackfillPage:
        """set ``customer_id`` on one page of grants, read in key order from ``cursor`` (acl v005's backfill).

        Each grant whose recorded customer differs from its scope's (a ``namespace`` grant's namespace's, read by key;
        a ``type_customer`` grant's ``scope_customer_id``; none for ``all`` / ``subtree``) is written by key, one
        statement per customer the page holds, each through :meth:`bypassing_write` so every replica evicts the rows.
        Idempotent: a page already right writes nothing, so a whole walk that writes nothing proves the column filled.
        A caller walks the table page by page, each from the last page's ``next_cursor``, which also resumes a stopped
        walk. v005 adds the column without filling it (expand): the deploying application runs this walk as an
        operator step, and its contract release holds the column by a CHECK once a walk wrote nothing.

        :param limit: the grants a page reads
        :ptype limit: int
        :param cursor: the previous page's ``next_cursor``; the first page when None
        :ptype cursor: str | None
        :return: what the page read and wrote, and the next page's cursor
        :rtype: CustomerBackfillPage
        :raises RuntimeError: when no L3 pool is bound
        """
        pool = self.l3_pool
        if pool is None:
            raise RuntimeError("RoleAssignmentCollection.backfill_customers requires an L3 pool")
        plan = await _customer_backfill_plan(pool, limit=limit, cursor=cursor)
        written: list[tuple[str, UUID, UUID]] = []
        for customer, rows in plan.changes.items():
            keys = [(row_scope, assignment_id) for row_scope, assignment_id, _ in rows]
            async with self.bypassing_write(*keys):
                # cache-bypass: the backfill's keyed UPDATE; every row it names is evicted once it lands
                await k.update_keyed(
                    pool,
                    "role_assignments",
                    values=self.stamped_values({"customer_id": customer}),
                    keys=k.KeyBatch(
                        ("row_scope", "assignment_id"),
                        [[row_scope for row_scope, _, _ in rows], [assignment for _, assignment, _ in rows]],
                        casts=("text", "uuid"),
                    ),
                )
            written.extend(rows)
        return CustomerBackfillPage(read=plan.read, written=tuple(written), next_cursor=plan.next_cursor)

    async def _revive_gone_grant(
        self,
        group_id: UUID,
        role_id: UUID,
        scope_type: str,
        scope_id: UUID | None,
        managed_by: str,
        customer_id: UUID | None,
        granted: datetime,
        *,
        granted_by: UUID | None = None,
        conn: Any = None,
    ) -> tuple[UUID, str] | None:
        """the grant a revoke marked gone that absorbed this insert, made live again in place: its row keeps the
        grant's natural key (``ROW_STAMPED``: a revoke marks the row gone, never deletes it), so the deploying
        application's natural-key index absorbs a new insert of the same grant until quiet-time cleanup removes the
        gone row. One keyed ``UPDATE`` by the natural key, only of a gone row, its epoch risen past a fresh stamp
        (``stamped_values``) and its grant moment and customer the new grant's.

        :param group_id: the grant's group
        :ptype group_id: UUID
        :param role_id: its role
        :ptype role_id: UUID
        :param scope_type: its scope
        :ptype scope_type: str
        :param scope_id: its namespace, None for none
        :ptype scope_id: UUID | None
        :param managed_by: its provenance
        :ptype managed_by: str
        :param customer_id: its customer
        :ptype customer_id: UUID | None
        :param granted: the new grant's moment
        :ptype granted: datetime
        :param granted_by: who makes the new grant, ``None`` for no one person: never whoever made the revoked one
        :ptype granted_by: UUID | None
        :param conn: the caller's transaction's connection the revive joins, or ``None`` for the pool
        :ptype conn: Any
        :return: the revived row's ``assignment_id`` and ``row_scope``; None when no gone row holds the grant
        :rtype: tuple[UUID, str] | None
        """
        # the revived row, named once the statement says which it is, evicted and announced with its group
        async with self.bypassing_write(conn=conn) as write:
            row = (
                await update_keyed(
                    self.required_l3_pool if conn is None else conn,
                    "role_assignments",
                    values=self.stamped_values(
                        {"gone": False, "date_granted": granted, "customer_id": customer_id, "granted_by": granted_by},
                        conn=conn,
                    ),
                    by={
                        "row_scope": k.AnyOf(("platform", "customer"), cast=None),
                        "group_id": group_id,
                        "role_id": role_id,
                        "scope_type": scope_type,
                        "scope_namespace_id": scope_id,
                        "managed_by": managed_by,
                    },
                    where=[Fragment('"gone"')],
                    returning=("assignment_id", "row_scope"),
                    # a revive: the gone row is the one written (keyed.update_keyed writes live rows alone otherwise)
                    with_gone=True,
                )
            ).row
            if row is None:
                write.unchanged()
                return None
            write.touches((row["row_scope"], row["assignment_id"]), rows=[{"group_id": group_id}])
        return row["assignment_id"], row["row_scope"]

    async def grant_winner(
        self, group_id: UUID, role_id: UUID, scope_type: str, scope_id: UUID | None, managed_by: str
    ) -> dict[str, Any] | None:
        """the grant a concurrent ensure won, in either scope (the natural-key index that absorbed the loser spans
        both): read by idx_role_assignments_group_scope (group_id, scope_type); ``scope_id`` None pins IS NULL, as the
        statement's IS NOT DISTINCT FROM did.

        :param group_id: the grant's group
        :ptype group_id: UUID
        :param role_id: its role
        :ptype role_id: UUID
        :param scope_type: its scope
        :ptype scope_type: str
        :param scope_id: its namespace, None for none
        :ptype scope_id: UUID | None
        :param managed_by: its provenance
        :ptype managed_by: str
        :return: the winner's ``row_scope``, ``assignment_id`` and ``date_granted``; None when no row holds the grant
        :rtype: dict[str, Any] | None
        """
        winners = await k.read_by(
            self.required_l3_pool,
            "role_assignments",
            by={
                "row_scope": k.AnyOf(("platform", "customer"), cast=None),
                "group_id": group_id,
                "role_id": role_id,
                "scope_type": scope_type,
                "scope_namespace_id": scope_id,
                "managed_by": managed_by,
            },
            columns=("row_scope", "assignment_id", "date_granted"),
            order=_GRANT_WINNER_ORDER,
        )
        return winners[0] if winners else None

    @staticmethod
    async def _grants_there(
        conn: Any, group_id: UUID, namespace: AclNamespace, beneath: bool
    ) -> list[tuple[str, UUID, UUID, str]]:
        """a group's live grants that name ``namespace``, every role's, by idx_role_assignments_group_scope (group_id,
        scope_type).

        :param conn: what to read on, the caller's transaction
        :ptype conn: Any
        :param group_id: the group
        :ptype group_id: UUID
        :param namespace: the namespace
        :ptype namespace: AclNamespace
        :param beneath: the grants on everything beneath it, rather than those on it alone
        :ptype beneath: bool
        :return: each one's row scope, id, role and provenance
        :rtype: list[tuple[str, UUID, UUID, str]]
        :raises ValueError: when what is beneath a namespace with no name is asked about
        """
        if beneath:
            if not namespace.name:
                raise ValueError(f"namespace {namespace.id} has no name, so nothing is beneath it to grant on")
            rows = await k.read_by(
                conn,
                "role_assignments",
                by={
                    "row_scope": k.AnyOf(("platform", "customer"), cast=None),
                    "group_id": group_id,
                    "scope_type": ScopeType.SUBTREE.value,
                    "scope_namespace_name": namespace.name,
                },
                columns=("row_scope", "assignment_id", "role_id", "managed_by"),
            )
        else:
            rows = await k.read_by(
                conn,
                "role_assignments",
                by={
                    "row_scope": k.AnyOf(("platform", "customer"), cast=None),
                    "group_id": group_id,
                    "scope_type": ScopeType.NAMESPACE.value,
                    "scope_namespace_id": namespace.id,
                },
                columns=("row_scope", "assignment_id", "role_id", "managed_by"),
            )
        return [
            (row["row_scope"], UUID(f"{row['assignment_id']}"), UUID(f"{row['role_id']}"), row["managed_by"])
            for row in rows
        ]

    async def grant_within(
        self,
        conn: Any,
        *,
        group_id: UUID,
        role_id: UUID,
        namespace: AclNamespace,
        beneath: bool = False,
        granted_by: UUID | None = None,
        managed_by: str = "manual",
    ) -> tuple[UUID, bool]:
        """give a group a role on a namespace, or on it and everything beneath it, in the caller's transaction.

        the grant is there or not with the rest of the caller's work, and every cache of it settles when the transaction
        ends. a grant already live is left as it is. one revoked before is made again, by whoever makes it now.

        this writes; it does not decide whether the caller may. a caller acting for a person checks first
        (:func:`~threetears.agent.acl.delegation.resolve_held_beneath` for a grant beneath,
        :func:`~threetears.agent.acl.delegation.held_actions_on` for one namespace, then
        :func:`~threetears.agent.acl.delegation.enforce_within_held_permissions`).

        no unique index holds a subtree grant's natural key, so two callers that take turns on nothing can write it
        twice. the evaluator reads the two as one, and :meth:`revoke_within` removes both.

        :param conn: a connection whose transaction a ``CallerTransaction`` opened
        :ptype conn: Any
        :param group_id: the group that gets it
        :ptype group_id: UUID
        :param role_id: the role
        :ptype role_id: UUID
        :param namespace: the namespace; its name is the subtree's root when ``beneath``
        :ptype namespace: AclNamespace
        :param beneath: cover everything beneath the namespace too, what is made there later included
        :ptype beneath: bool
        :param granted_by: the person who grants it; ``None`` for one a service writes of its own accord
        :ptype granted_by: UUID | None
        :param managed_by: the grant's provenance
        :ptype managed_by: str
        :return: the grant's id, and whether this call made it
        :rtype: tuple[UUID, bool]
        :raises ValueError: when no ``CallerTransaction`` opened ``conn``'s transaction, or the namespace has no name
            to be beneath
        :raises asyncpg.UniqueViolationError: when another transaction made the same grant on one namespace meanwhile
        """
        live = [
            grant_id
            for _, grant_id, role, provenance in await self._grants_there(conn, group_id, namespace, beneath)
            if role == role_id and provenance == managed_by
        ]
        if live:
            return min(live), False
        now = datetime.now(UTC)
        if not beneath:
            # a revoke marks its row gone, and the row keeps the grant's natural key: it is this grant made again
            revived = await self._revive_gone_grant(
                group_id,
                role_id,
                ScopeType.NAMESPACE.value,
                namespace.id,
                managed_by,
                namespace.customer_id,
                now,
                granted_by=granted_by,
                conn=conn,
            )
            if revived is not None:
                return revived[0], True
        grant = self.create(
            {
                "assignment_id": uuid7(),
                "group_id": group_id,
                "role_id": role_id,
                "managed_by": managed_by,
                "granted_by": granted_by,
                "date_granted": now,
                **(
                    {"scope_type": ScopeType.SUBTREE.value, "scope_namespace_name": namespace.name}
                    if beneath
                    else {
                        "scope_type": ScopeType.NAMESPACE.value,
                        "scope_namespace_id": namespace.id,
                        "customer_id": namespace.customer_id,
                    }
                ),
            }
        )
        await self.save_entity(grant, conn=conn)
        return UUID(f"{grant.to_dict()['assignment_id']}"), True

    async def revoke_within(
        self, conn: Any, *, group_id: UUID, namespace: AclNamespace, beneath: bool = False, role_id: UUID | None = None
    ) -> int:
        """take back what :meth:`grant_within` gave, in the caller's transaction, whoever gave it.

        :param conn: a connection whose transaction a ``CallerTransaction`` opened
        :ptype conn: Any
        :param group_id: the group
        :ptype group_id: UUID
        :param namespace: the namespace the grant names
        :ptype namespace: AclNamespace
        :param beneath: whether the grant covers everything beneath it; one that does is never touched by a call
            that says it does not, nor the other way round
        :ptype beneath: bool
        :param role_id: the role; every role the group has there when ``None``
        :ptype role_id: UUID | None
        :return: how many grants were taken back
        :rtype: int
        :raises ValueError: when no ``CallerTransaction`` opened ``conn``'s transaction, or the namespace has no name
            to be beneath
        """
        found = [
            (row_scope, grant_id)
            for row_scope, grant_id, role, _ in await self._grants_there(conn, group_id, namespace, beneath)
            if role_id is None or role == role_id
        ]
        for key in found:
            await self.delete(key, conn=conn)
        return len(found)

    async def list_granted_by(self, user_id: UUID) -> list[RoleAssignmentEntity]:
        """every live grant one person made, through ``role_assignments_live_by_granter``: what they leave behind when
        they go, for someone to keep or take back.

        :param user_id: the person
        :ptype user_id: UUID
        :return: the grants, promoted into L1/L2, in no promised order
        :rtype: list[RoleAssignmentEntity]
        """
        read_ticket = self.scan_ticket()  # before the first await
        result: list[RoleAssignmentEntity] = []
        if self.l3_pool is not None:
            rows = await keyset_rows(
                self.l3_pool,
                "role_assignments",
                columns=_every_column("role_assignments"),
                by={"granted_by": user_id},
                order=(Sort("assignment_id", "uuid"),),
                page=RAIL_PAGE,
            )
            result = self._promoted(rows, read_ticket)
        return result

    async def _announce_rows(self, keys: Sequence[tuple[str, UUID]], group_id: UUID) -> None:
        """evict rows a statement of this class wrote by SQL, in one advance, naming their group.

        :param keys: the rows' primary keys, ``(row_scope, assignment_id)``
        :ptype keys: Sequence[tuple[str, UUID]]
        :param group_id: the group every one of the rows grants to
        :ptype group_id: UUID
        :return: nothing
        :rtype: None
        :raises GenerationUnavailableError: when the table's write generation could not be
            advanced; every row was still evicted and broadcast
        """
        await self.invalidate_cache_many(list(keys), rows=[{"group_id": group_id} for _ in keys])

    async def delete_by_group_and_scope(
        self,
        *,
        group_id: UUID,
        scope_type: str,
        scope_id: UUID | None,
        managed_by: str | None = None,
    ) -> int:
        """delete every assignment matching ``(group, scope)`` predicate.

        symmetric counterpart to :meth:`ensure_group_role_assignment`.
        used when revoking a previously-granted scope; returns the
        number of rows the DB confirms it deleted so callers can
        detect a no-op (zero) vs an actual revocation.

        the ``managed_by`` filter restricts the delete to
        provenance-matched rows; ``None`` (the default) means "no
        filter on managed_by" so every row matching the
        ``(group, scope)`` tuple is removed.

        :param group_id: group UUID whose assignments should be
            removed
        :ptype group_id: UUID
        :param scope_type: scope discriminator (``"namespace"`` or
            ``"all"``)
        :ptype scope_type: str
        :param scope_id: namespace UUID for ``"namespace"`` scope;
            must be ``None`` for ``"all"`` scope
        :ptype scope_id: UUID | None
        :param managed_by: optional provenance filter (``"manual"`` |
            ``"auto:agent-yaml"``); ``None`` means no filter
        :ptype managed_by: str | None
        :return: number of rows deleted (zero when nothing matched)
        :rtype: int
        :raises ValueError: if ``scope_type`` / ``scope_id`` shape is
            invalid
        """
        if scope_type not in ("namespace", "all"):
            raise ValueError(
                f"unsupported scope_type for delete_by_group_and_scope: "
                f"{scope_type}; use the per-id delete for "
                "type_customer scope",
            )
        if scope_type == "namespace" and scope_id is None:
            raise ValueError(
                "scope_type='namespace' requires a non-None scope_id",
            )
        if scope_type == "all" and scope_id is not None:
            raise ValueError(
                "scope_type='all' requires scope_id=None",
            )
        row_scope = "platform" if scope_type == "all" else "customer"
        result: int = 0
        if self.l3_pool is not None:
            # one set of pins for both statements, by idx_role_assignments_group_scope (group_id, scope_type):
            # scope_id None pins IS NULL (as IS NOT DISTINCT FROM did), and a managed_by of None pins no
            # provenance at all (as ``$5 IS NULL OR managed_by = $5`` did)
            # the rows first, so a revocation that matches nothing issues no DELETE: through the L3
            # broker a DELETE advances the table's write generation whether it removed a row or
            # not, and an advance with no row heard for it drops the table on every follower.
            matching = await k.read_by(
                self.l3_pool,
                "role_assignments",
                by={
                    "row_scope": row_scope,
                    "group_id": group_id,
                    "scope_type": scope_type,
                    "scope_namespace_id": scope_id,
                    **({} if managed_by is None else {"managed_by": managed_by}),
                },
                columns=("assignment_id",),
            )
            if matching:
                named = [(row_scope, row["assignment_id"]) for row in matching]
                # every row the revoke may change, carrying the group, evicted and announced in one advance however
                # the statement ends (a statement that raised may still have reached L3)
                async with self.bypassing_write(*named, rows=[{"group_id": group_id} for _ in named]) as write:
                    # marked gone in place, never deleted (ROW_STAMPED): a restore of a lost change log hears the revoke
                    deleted = (
                        await k.update_keyed(
                            self.l3_pool,
                            "role_assignments",
                            values=self.stamped_values({"gone": True}),
                            by={
                                "row_scope": row_scope,
                                "group_id": group_id,
                                "scope_type": scope_type,
                                "scope_namespace_id": scope_id,
                                **({} if managed_by is None else {"managed_by": managed_by}),
                            },
                            where=[Fragment('NOT "gone"')],
                            returning=("assignment_id",),
                        )
                    ).rows
                    result = len(deleted)
                    # a row a concurrent grant added between the read and the statement, named once it is known
                    known = set(named)
                    added = [key for key in dict.fromkeys((row_scope, row["assignment_id"]) for row in deleted)]
                    added = [key for key in added if key not in known]
                    write.touches(*added, rows=[{"group_id": group_id} for _ in added])
        return result


# ---------------------------------------------------------------------------
# NamespaceCollection
# ---------------------------------------------------------------------------


class NamespaceRescopeRefused(RuntimeError):
    """raised when a re-scope would change WHICH customer owns a row.

    :meth:`NamespaceCollection.rescope` exists for one transition:
    ``customer_id`` going from absent to present, or present to absent, on a
    row whose id and name do not move. Carrying a row from one customer to
    another is a different act -- a re-tenanting -- and it is refused here
    rather than expressed, because every grant, every derived schema name and
    every audit record already written against the row names the customer it
    is being moved away from.
    """


@dataclass(frozen=True)
class NamespaceRescope:
    """what a :meth:`NamespaceCollection.rescope` call decided about one row.

    :ivar namespace_id: the row the call addressed
    :ivar moved: whether THIS call was the one that wrote the move. ``False``
        covers three different situations, all of them fine: no row exists
        yet, the row is already in the target scope, or another replica moved
        it between this call's read and its write
    :ivar previous_row_scope: partition the row was in before, or ``None``
        when no row existed
    :ivar previous_customer_id: customer the row carried before, or ``None``
        for a platform-scoped row and for a row that did not exist
    :ivar row_scope: partition the row is in after the call
    :ivar customer_id: customer the row carries after the call
    """

    namespace_id: UUID
    moved: bool
    previous_row_scope: str | None
    previous_customer_id: UUID | None
    row_scope: str
    customer_id: UUID | None


class NamespaceRescopeNotAdvanced(GenerationUnavailableError):
    """a rescope that MOVED its row and could not advance the namespaces table's write generation.

    Raised by :meth:`NamespaceCollection.rescope` after the move committed and the row was
    evicted and announced. It carries what the move decided, so the caller runs everything it
    owes a moved row -- its own invalidations, its audit -- and then raises it: announce first,
    raise last.

    :ivar outcome: what the rescope decided; ``outcome.moved`` is ``True``
    """

    def __init__(self, message: str, *, outcome: NamespaceRescope) -> None:
        """carry the failure and the move it followed.

        :param message: the advance's failure
        :ptype message: str
        :param outcome: what the rescope decided
        :ptype outcome: NamespaceRescope
        :return: nothing
        :rtype: None
        """
        super().__init__(message)
        self.outcome = outcome


class NamespaceCollection(SchemaBackedCollection[NamespaceEntity]):
    """three-tier collection for ``namespaces`` rows.

    CRUD comes from the declarative :class:`TableSchema`; canonical
    lookup helpers (``find_by_id`` / ``get_by_name`` /
    ``find_by_type_and_customer`` / ``get_by_owner_and_customer`` /
    ``list_ids_by_customer_and_type`` / ``list_ids_by_agent_and_type`` /
    ``page_ids``) stay here
    because every rbac-consuming app needs to resolve namespace rows
    by these shapes during evaluator hydration / audit-snapshot
    composition. discovery JOINs that span app-specific tables live on
    deploying-app subclasses.
    """

    tenancy = _ACCESS_MACHINERY_TENANCY

    # a per-namespace access decision reads the namespace row (its customer, its type), so the
    # table carries a write generation like the four access tables, and ``AclCache`` is evicted
    # by its rows (epoch-task-06)
    # so its schema declares ``write_generation=WRITE_GENERATION``, which this class reads (one declaration)
    # keyed by ``namespace_id`` alone (agent_acl v007): ``row_scope`` is a column a rescope changes in place, declared
    # moveable, so the move is recorded on the row and heard live and by a restore (tenant_moves). WHY not the old
    # composite ``(row_scope, namespace_id)``: a rescope changed half the key in place, and with the change-note ring
    # retired a restore never heard the old key go away; and gone-plus-new is not possible, as ``namespace_id`` and
    # ``name`` are unique and foreign-key targets (Pace, 2026-11-25)
    primary_key_column: str = "namespace_id"
    # role_assignments.scope_namespace_id cascades (v001): a namespace's grants go with it, and
    # every cached decision about them must go too
    delete_cascades: ClassVar[tuple[DeleteCascade, ...]] = (
        DeleteCascade("role_assignments", "scope_namespace_id", "CASCADE", parent_column="namespace_id"),
    )
    # v0.8.0 hygiene enrichment: ``metadata`` carries the test
    # fixture's ``DEFAULT '{}'::jsonb`` server default (line 144).
    # Most columns on this table are platform-managed (the deploying
    # app owns the canonical DDL); the ``row_scope`` column is
    # 3tears-side only.
    # v0.8.0 shard 04.6: bare-``id`` PK renamed to ``namespace_id``
    # to standardize on ``<entity>_id`` across all entity tables. The
    # rename happens at the platform DDL side (outside 3tears); the
    # schema declaration here reflects the post-rename column.
    # agent-tools-eligibility shard 01: ``tool_eligible`` /
    # ``skill_eligible`` columns added by the 3tears-side
    # ``agent_tools_platform`` migration package (v001 ``ALTER TABLE
    # namespaces ADD COLUMN IF NOT EXISTS ...``). NOT NULL with
    # DB-side defaults so existing rows keep their pre-shard
    # visibility shape without a backfill. The columns apply to every
    # namespace type but are only meaningful on ``tool``-type rows;
    # other types (``workspace``, ``agent`` ...) inherit the defaults
    # and the eligibility query helpers below additionally filter on
    # ``namespace_type='tool'`` so the flags never widen visibility
    # for non-tool namespaces.
    schema = TableSchema(
        name="namespaces",
        write_generation=WRITE_GENERATION,
        # one row a key, carrying its last write's epoch (append-only L3, decision 3): a restore of a lost change log
        # reads its rows stamped since X a bucket at a time, and a delete marks a row gone in place, so the restore
        # hears it. Stamped, not versioned: a namespace is edited and rescoped in place, a key at a time. agent_acl v006 stamps it
        row_epoch=ROW_STAMPED,
        primary_key="namespace_id",
        # a rescope moves a row between the platform and customer scopes in place (:meth:`NamespaceCollection.rescope`):
        # the write records the scope it left on the row (row_scope_moved_from, _moved_epoch, agent_acl v007), and every
        # record of a change names the row's scope, so a write that moved it names both, live and restored
        moveable=("row_scope",),
        invalidation_columns=("row_scope",),
        columns=[
            # derived from ``customer_id`` (``platform`` <-> ``customer_id IS NULL``), a plain column since v007
            Column("row_scope", STRING_TYPE, server_default="'customer'"),
            Column("namespace_id", UUID_TYPE),
            Column("name", STRING_TYPE),
            Column("namespace_type", STRING_TYPE, immutable=True),
            Column("owner_agent_id", UUID_TYPE, nullable=True, immutable=True),
            # canonical NAME of the namespace row that OWNS this one,
            # self-referential. WITHOUT this entry the Collection
            # neither reads nor writes the column, so the evaluator
            # would see ``None`` on every row and no agent would be
            # recognised as an owner of anything.
            #
            # NOT immutable at this layer: an operator re-homing a
            # namespace under a different owner is a legitimate write.
            # The write that must never happen -- an AGENT binding it
            # through the query broker -- is refused there, where the
            # caller is known to be an agent; declaring it immutable
            # here would break the operator path instead.
            Column("owner_namespace", STRING_TYPE, nullable=True),
            # the namespace row that OWNS this one, BY ID: the stored owner (Pace 2026-11-26). A deployment holding its
            # owners' rows (the hub) keys its foreign key onto ``namespace_id`` through it, so the name index holds
            # live rows only and a deleted namespace's name frees up; what a namespace owns is read by it
            # (:meth:`NamespaceCollection.list_owned_by`). ``owner_namespace`` above stays the owner's NAME, the
            # evaluator's in-process ownership key: an agent pod derives its own name and reads no namespace row.
            # NULL where no owner row exists to name (a hub-less deployment's agents have none).
            Column("owner_namespace_id", UUID_TYPE, nullable=True),
            Column("customer_id", UUID_TYPE, nullable=True, immutable=True),
            Column("schema_name", STRING_TYPE, nullable=True, immutable=True),
            Column(
                "metadata",
                JSONB_TYPE,
                nullable=True,
                server_default="'{}'::jsonb",
            ),
            Column("tool_eligible", BOOL_TYPE, server_default="true"),
            Column("skill_eligible", BOOL_TYPE, server_default="false"),
            # gu-task-02b: ``face_*`` columns added by the 3tears-side
            # ``agent_tools_platform`` migration package (v002 ``ALTER
            # TABLE namespaces ADD COLUMN IF NOT EXISTS ...``). They
            # persist the authored FACE flags (``TearsTool`` cvar ->
            # ``ToolManifestEntry`` field, gu-task-02) that the hub
            # ``ToolNamespaceEmitter`` stamps onto each ``tool``-type
            # row. NOT NULL with DB-side defaults so pre-face rows read
            # as "platform-tool only" without a backfill:
            # ``face_platform_tool`` DEFAULT TRUE (the pre-face shape),
            # ``face_api`` / ``face_mcp`` DEFAULT FALSE (explicit
            # opt-in). Consumed by the API namespace stamp (gu-task-24),
            # MCP export (gu-task-25, reads ``face_mcp``) and the
            # face-flip CRUD re-stamp (gu-task-26).
            Column("face_api", BOOL_TYPE, server_default="false"),
            Column("face_mcp", BOOL_TYPE, server_default="false"),
            Column("face_platform_tool", BOOL_TYPE, server_default="true"),
            # the FOURTH reach face, added by the same platform package's
            # v003 (``ALTER TABLE namespaces ADD COLUMN IF NOT EXISTS
            # face_rest BOOLEAN NOT NULL DEFAULT FALSE`` plus
            # ``face_rest_declaration JSONB``). Declared here for the same
            # reason the three above are: a column the migration adds but
            # the schema never names is a column the generated INSERT never
            # writes and the generated SELECT never returns, so the flag
            # would read FALSE forever no matter what a tool authored.
            #
            # REST needs the pair rather than a boolean because its address
            # is authored rather than derived. The boolean stays for the
            # cheap ``WHERE face_rest`` read and is derived by the writer
            # from ``face_rest_declaration IS NOT NULL``; the JSONB carries
            # the :class:`~threetears.agent.tools.http_operation.RestAffordance`
            # a serving face needs to match a URL and bind its arguments.
            Column("face_rest", BOOL_TYPE, server_default="false"),
            # ``server_default`` on a nullable column looks redundant -- ``DEFAULT
            # NULL`` is what a nullable column already does -- and it is not. A
            # column declared WITHOUT one is written on every INSERT whether or
            # not the caller mentioned it (``build_insert``'s omission rule reads
            # ``col.server_default is not None and col.name not in data``), so
            # declaring it plain would put ``face_rest_declaration`` into the
            # INSERT that every OTHER namespace writer issues -- the knowledge
            # emitter, the workspace emitter, the datasource path -- none of
            # which knows the column exists. Every ``face_*`` column above is
            # declared the same way for the same reason.
            Column("face_rest_declaration", JSONB_TYPE, nullable=True, server_default="NULL"),
            Column("date_created", DATETIMETZ_TYPE, immutable=True),
            Column("date_updated", DATETIMETZ_TYPE),
        ],
        cas_column="date_updated",
        l1_eviction=Declared(Policy.EVICTABLE, "rows cached on a read by key; a miss reads L2/L3 and refills"),
    )

    @property
    def table_name(self) -> str:
        """return database table name.

        :return: ``"namespaces"``
        :rtype: str
        """
        return "namespaces"

    @property
    def entity_class(self) -> type[NamespaceEntity]:
        """return entity class for this collection.

        :return: :class:`NamespaceEntity`
        :rtype: type[NamespaceEntity]
        """
        return NamespaceEntity

    def create(self, data: dict[str, Any]) -> NamespaceEntity:
        """construct new namespace entity, auto-deriving ``row_scope``.

        every namespace row carries ``customer_id`` (nullable for
        platform-scoped rows); ``row_scope`` is the defensive
        discriminator (``platform`` / ``customer``) the partition
        primitive enforces. this override pins ``row_scope`` to the
        value implied by ``customer_id`` so callers continue to pass
        the customer-bearing shape.

        :param data: row payload; may omit ``row_scope`` (override
            sets it) or include it (override leaves explicit values
            untouched)
        :ptype data: dict[str, Any]
        :return: newly constructed (not-yet-persisted) namespace entity
        :rtype: NamespaceEntity
        """
        if "row_scope" not in data:
            customer_id = data.get("customer_id")
            data = {
                **data,
                "row_scope": "platform" if customer_id is None else "customer",
            }
        return super().create(data)

    async def rescope(
        self,
        namespace_id: UUID,
        *,
        customer_id: UUID | None,
    ) -> NamespaceRescope:
        """move one namespace row between the ``platform`` and ``customer`` scopes, in place.

        **Why this is not the ordinary upsert.** ``row_scope`` is DERIVED from
        ``customer_id`` (``platform`` <-> ``customer_id IS NULL``), and
        ``customer_id`` is declared ``immutable=True``: :meth:`save_entity`
        leaves it where it was. This is the one write that changes it.

        **The move is recorded and heard.** The row is keyed by
        ``namespace_id`` alone (agent_acl v007) and ``row_scope`` is declared
        moveable (:mod:`~threetears.core.ddl.tenant_moves`): the keyed UPDATE
        sets ``row_scope_moved_from`` / ``row_scope_moved_epoch`` from the row
        as it was, in the same statement (``stamped_values``), so a restore of
        a lost change log reads the row back under the scope it left as well
        as its own; and the write's record names the key under both scopes.

        **It is an UPDATE, never a delete-and-reinsert, and that is the whole
        safety argument.** Grants reach a namespace by reference:
        ``role_assignments.scope_namespace_id`` carries a foreign key to
        ``namespaces(namespace_id)`` with ``ON DELETE CASCADE``. Removing the
        row to write it again under the new scope would destroy every
        assignment naming it -- including the operator-authored grants nothing
        rebuilds -- with no write anything observes. An in-place UPDATE leaves
        ``namespace_id`` and ``name`` untouched, so every reference survives
        the move unchanged, and no grant is added or removed by it.

        **What is refused.** A row already carrying a DIFFERENT customer raises
        :class:`NamespaceRescopeRefused`. This method's transition is a
        customer appearing or disappearing on a row that stays the same row;
        carrying one company's namespace to another is a re-tenanting, and
        every grant, schema name and audit record already written against the
        row names the customer it would be moved away from.

        **Concurrency.** The UPDATE fences on the scope this call read, so
        two replicas converging on the same destination produce one write and
        one no-op rather than two. The loser reports ``moved=False``, which is
        the same answer it gets for "already in place" -- deliberately, because
        both mean "this call changed nothing and the row is where it should
        be". Nothing here retries: the caller re-attempts its own write, and
        the row is already correct.

        The key is evicted from L1 and L2 and announced to other pods, once
        under the scope the row joined and once under the scope it left, in
        one advance: a cache derived from the row (its customer decides
        access) hears the move whichever scope it held the row under.

        :param namespace_id: the row to move, by its key
        :ptype namespace_id: UUID
        :param customer_id: the customer the row should belong to, or ``None``
            to return it to the platform partition
        :ptype customer_id: UUID | None
        :return: what was decided, including whether this call wrote the move
        :rtype: NamespaceRescope
        :raises NamespaceRescopeRefused: when the row already belongs to a
            different customer
        :raises NamespaceRescopeNotAdvanced: when the row moved and the table's write generation
            could not be advanced; it carries the outcome, for the caller to finish with
        """
        target_scope = row_scope_for_customer(customer_id)
        result = NamespaceRescope(
            namespace_id=namespace_id,
            moved=False,
            previous_row_scope=None,
            previous_customer_id=None,
            row_scope=target_scope,
            customer_id=customer_id,
        )
        if self.l3_pool is not None:
            row = await read_row(
                self.l3_pool,
                "namespaces",
                by={"namespace_id": namespace_id},
                columns=("row_scope", "customer_id"),
                records=True,
            )
            if row is not None:
                result = await self._rescope_existing(
                    namespace_id=namespace_id,
                    customer_id=customer_id,
                    target_scope=target_scope,
                    previous_scope=str(row["row_scope"]),
                    previous_customer=_coerce_uuid(row["customer_id"]),
                )
        return result

    async def _rescope_existing(
        self,
        *,
        namespace_id: UUID,
        customer_id: UUID | None,
        target_scope: str,
        previous_scope: str,
        previous_customer: UUID | None,
    ) -> NamespaceRescope:
        """decide and write the move for a row that is known to exist.

        split from :meth:`rescope` so each half keeps one exit; the reasoning
        for every branch is on that method.

        :param namespace_id: the row being moved
        :ptype namespace_id: UUID
        :param customer_id: the customer the row should belong to
        :ptype customer_id: UUID | None
        :param target_scope: partition implied by ``customer_id``
        :ptype target_scope: str
        :param previous_scope: partition the row is in now
        :ptype previous_scope: str
        :param previous_customer: customer the row carries now
        :ptype previous_customer: UUID | None
        :return: what was decided
        :rtype: NamespaceRescope
        :raises NamespaceRescopeRefused: on a customer-to-customer move
        """
        if previous_customer is not None and customer_id is not None and previous_customer != customer_id:
            raise NamespaceRescopeRefused(
                f"namespaces.{namespace_id}: refusing to re-tenant a row from customer "
                f"{previous_customer} to customer {customer_id}. rescope moves a row "
                f"between the platform and customer partitions; it does not carry a "
                f"namespace, its grants or its derived schema name between customers",
            )
        moved = False
        if previous_scope != target_scope or previous_customer != customer_id:
            # ``required_l3_pool`` rather than ``l3_pool``: the caller only
            # reaches this method having READ a row through the pool, so a
            # ``None`` here would be a wiring change that broke the read too,
            # and it names that rather than raising an attribute error.
            # by its key, fenced on the scope read; ``stamped_values`` records the move (``row_scope`` is moveable)
            written = (
                await update_keyed(
                    self.required_l3_pool,
                    "namespaces",
                    values=self.stamped_values(
                        {"row_scope": target_scope, "customer_id": customer_id, "date_updated": datetime.now(UTC)}
                    ),
                    by={"namespace_id": namespace_id},
                    where=[Fragment('"row_scope" = $1', (previous_scope,))],
                    returning=("namespace_id",),
                )
            ).row
            moved = written is not None
        outcome = NamespaceRescope(
            namespace_id=namespace_id,
            moved=moved,
            previous_row_scope=previous_scope,
            previous_customer_id=previous_customer,
            row_scope=target_scope,
            customer_id=customer_id,
        )
        if moved:
            try:
                # the key under the scope it joined and the scope it left, in the one advance the UPDATE owes, as a
                # save that moves a row names it (tenant_moves): a follower evicting by either scope hears it
                await self.invalidate_cache_many(
                    [namespace_id, namespace_id], rows=[{"row_scope": target_scope}, {"row_scope": previous_scope}]
                )
            except GenerationUnavailableError as exc:
                # the move committed and the key was evicted and announced under both scopes; only the advance
                # failed. The caller still owes the moved row its own tail, so it gets the outcome
                raise NamespaceRescopeNotAdvanced(str(exc), outcome=outcome) from exc
        return outcome

    async def find_by_id(
        self,
        namespace_id: UUID,
    ) -> NamespaceEntity | None:
        """resolve namespace by ``namespace_id`` alone (v0.8.0 shard 04.6).

        the row's key (agent_acl v007): one point read straight from L3,
        promoted into L1/L2.

        :param namespace_id: namespace UUID
        :ptype namespace_id: UUID
        :return: namespace entity or ``None`` when no row exists
        :rtype: NamespaceEntity | None
        """
        read_ticket = self.scan_ticket()  # before the first await
        result: NamespaceEntity | None = None
        if self.l3_pool is not None:
            row = await read_row(self.l3_pool, "namespaces", by={"namespace_id": namespace_id}, records=True)
            if row is not None:
                data = self._coerce_row(dict(row))
                self.write_to_cache_sync(data, read_since=read_ticket)
                result = self.entity_class(data, is_new=False, collection=self)
        return result

    async def get_many(self, namespace_ids: Sequence[UUID]) -> dict[UUID, NamespaceEntity]:
        """resolve many namespaces by ``namespace_id`` in one read, the batch form of :meth:`find_by_id`.

        For a caller that would otherwise ask one row at a time -- an audit snapshot over every
        namespace a member reaches, each a round trip to L3. Rows are promoted into L1/L2 exactly as
        :meth:`find_by_id` promotes one. Empty input reads nothing.

        :param namespace_ids: the namespace UUIDs
        :ptype namespace_ids: Sequence[UUID]
        :return: each found namespace by its id; an id with no row is absent
        :rtype: dict[UUID, NamespaceEntity]
        """
        read_ticket = self.scan_ticket()  # before the first await
        result: dict[UUID, NamespaceEntity] = {}
        if self.l3_pool is not None and len(namespace_ids) > 0:
            # a page at a time under the rail's cap, in the key's order
            rows = await keyset_rows(
                self.l3_pool,
                "namespaces",
                columns=_every_column("namespaces"),
                by={"namespace_id": AnyOf(list(namespace_ids), cast="uuid")},
                order=(Sort("namespace_id", "uuid"),),
                page=RAIL_PAGE,
            )
            for row in rows:
                data = self._coerce_row(dict(row))
                self.write_to_cache_sync(data, read_since=read_ticket)
                key = _coerce_uuid(data["namespace_id"])
                if key is not None:
                    result[key] = self.entity_class(data, is_new=False, collection=self)
        return result

    async def _revive_gone_namespace(
        self,
        namespace_id: UUID,
        *,
        name: str,
        namespace_type: str,
        owner_agent_id: UUID | None,
        owner_namespace: str | None,
        owner_namespace_id: UUID | None,
        customer_id: UUID | None,
        schema_name: str | None,
        metadata: dict[str, Any] | None,
        now: datetime,
    ) -> bool:
        """the namespace a delete marked gone that absorbed :meth:`ensure_namespace`'s insert, made live again in place
        as the new row: a delete marks the row gone (``ROW_STAMPED``), never deletes it, so its key absorbs an insert
        of the same id until quiet-time cleanup removes it. One keyed ``UPDATE`` by the key, only of a gone row, its
        epoch risen past a fresh stamp (``stamped_values``). The gone row may have been of the other scope: its scope is
        set from the new customer like every other column, and a scope it changes is recorded as a move (``row_scope``
        is moveable), so a restore hears the scope it left.

        Evicted and announced with its scope however the statement ends (one that raised may still have reached L3);
        nothing when no gone row held the id.

        :return: whether a gone row was made live
        :rtype: bool
        """
        row_scope = row_scope_for_customer(customer_id)
        async with self.bypassing_write(namespace_id, rows=[{"row_scope": row_scope}]) as write:
            row = (
                await update_keyed(
                    self.required_l3_pool,
                    "namespaces",
                    values=self.stamped_values(
                        {
                            "gone": False,
                            "row_scope": row_scope,
                            "name": name,
                            "namespace_type": namespace_type,
                            "owner_agent_id": owner_agent_id,
                            "owner_namespace": owner_namespace,
                            "owner_namespace_id": owner_namespace_id,
                            "customer_id": customer_id,
                            "schema_name": schema_name,
                            "metadata": Fragment("$1::text::jsonb", (_json.dumps(dict(metadata or {})),)),
                            "date_created": now,
                            "date_updated": now,
                        }
                    ),
                    by={"namespace_id": namespace_id},
                    where=[Fragment('"gone"')],
                    returning=("namespace_id",),
                    # a revive: the gone row is the one written (keyed.update_keyed writes live rows alone otherwise)
                    with_gone=True,
                )
            ).row
            if row is None:
                write.unchanged()
        return row is not None

    async def ensure_namespace(
        self,
        *,
        namespace_id: UUID,
        name: str,
        namespace_type: str,
        owner_agent_id: UUID | None,
        customer_id: UUID | None,
        owner_namespace: str | None = None,
        owner_namespace_id: UUID | None = None,
        schema_name: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> NamespaceEntity:
        """get-or-create one namespace row on a deterministic id, and confirm it is the row asked for.

        for deployments that own their control plane (no hub to ask), and for the hub itself -- one
        write for both, so a row the hub materializes and a row a hub-less application materializes
        cannot drift apart field by field.

        the write is INSERT-IF-ABSENT (``ON CONFLICT DO NOTHING``, no conflict target), never an
        upsert: under a race the loser's insert is absorbed by whichever unique index it meets --
        the primary key, ``UNIQUE (namespace_id)`` or ``UNIQUE (name)`` -- instead of raising, and an
        existing row is never overwritten. the row is then READ BACK by id, and every field asked for
        is compared: a row that exists but means something else (type, owner, customer, name, owner
        namespace, its id, schema) is refused, never silently returned or clobbered.

        where the table carries the ``owner_namespace_id`` foreign key onto ``namespace_id`` (the hub's
        shape), the owner's own namespace row must already exist; this does not create owners.

        :param namespace_id: the row's id, typically derived from its owner (e.g. ``memory_namespace_id``)
        :ptype namespace_id: UUID
        :param name: unique namespace name
        :ptype name: str
        :param namespace_type: the type discriminator (``memory``, ``tool``, ...)
        :ptype namespace_type: str
        :param owner_agent_id: owning agent, if any
        :ptype owner_agent_id: UUID | None
        :param customer_id: owning customer; ``None`` for a platform-scoped row
        :ptype customer_id: UUID | None
        :param owner_namespace: the owning agent's own namespace name -- the key the evaluator's
            ownership short-circuit reads; a row without one is owned by no agent
        :ptype owner_namespace: str | None
        :param owner_namespace_id: that owner's row, by id -- the stored owner, where the deployment holds
            its owners' rows; ``None`` where it holds none (a hub-less deployment's agents)
        :ptype owner_namespace_id: UUID | None
        :param schema_name: backing schema name, where the type has one
        :ptype schema_name: str | None
        :param metadata: row metadata for a NEW row (default ``{}``); an existing row's is not compared
        :ptype metadata: dict[str, Any] | None
        :return: the row
        :rtype: NamespaceEntity
        :raises ValueError: a row with this id exists and disagrees on a requested field, or a unique
            value it carries (the name, or another unique column) is taken by a row with another id
        :raises RuntimeError: the collection has no L3 pool to write through
        :raises Exception: the backend's own error for what the table refuses outright -- a
            ``CHECK`` (e.g. a platform-scoped row of a customer-only type) or a missing owner under
            the ``owner_namespace_id`` foreign key
        """
        if self.l3_pool is None:
            raise RuntimeError("ensure_namespace needs an L3 pool to write through")
        existing = await self.find_by_id(namespace_id)
        if existing is None:
            now = datetime.now(UTC)
            row_scope = "platform" if customer_id is None else "customer"
            pool = self.l3_pool

            async def insert_if_absent() -> None:
                # stamped (ROW_STAMPED): the row carries its write's epoch, a fresh stamp of its own statement
                await pool.execute(
                    "INSERT INTO namespaces (row_scope, namespace_id, name, namespace_type, owner_agent_id, "
                    "owner_namespace, owner_namespace_id, customer_id, schema_name, metadata, date_created, "
                    "date_updated, epoch) VALUES ($1, $2, $3, $4, $5, $6, $12, $7, $8, $9::text::jsonb, $10, $10, $11) "
                    "ON CONFLICT DO NOTHING",
                    row_scope,
                    namespace_id,
                    name,
                    namespace_type,
                    owner_agent_id,
                    owner_namespace,
                    customer_id,
                    schema_name,
                    _json.dumps(dict(metadata or {})),
                    now,
                    CallerTransaction.stamp_for(None, "namespaces"),
                    owner_namespace_id,
                )

            # every replica ensures the same namespace at once; on YugabyteDB the racing inserts of one row deadlock
            # or conflict, which YugabyteDB asks the client to retry (_ENSURE_ATTEMPTS). The aborted attempt wrote
            # nothing and the winner has committed, so the next is absorbed by the row's key
            await retry_serialization_conflicts(
                insert_if_absent,
                attempts=_ENSURE_ATTEMPTS,
                first_wait=_ENSURE_FIRST_WAIT,
                what="a namespace's ensure",
            )
            # announced whether or not a conflict absorbed it: through the L3 broker the INSERT
            # advanced the table's write generation either way, and an advance no row is heard for
            # drops the table on every follower
            await self.invalidate_cache_many([namespace_id], rows=[{"row_scope": row_scope}])
            existing = await self.find_by_id(namespace_id)
            # the revive races as the insert does (racing writes of one row, _ENSURE_ATTEMPTS). A racing replica's revive
            # may make the row live first; this one's then writes nothing (its UPDATE is of a gone row only), so the
            # row is read back whatever the revive returned, and refused below only if it is still missing
            if existing is None:
                await retry_serialization_conflicts(
                    lambda: self._revive_gone_namespace(
                        namespace_id,
                        name=name,
                        namespace_type=namespace_type,
                        owner_agent_id=owner_agent_id,
                        owner_namespace=owner_namespace,
                        owner_namespace_id=owner_namespace_id,
                        customer_id=customer_id,
                        schema_name=schema_name,
                        metadata=metadata,
                        now=now,
                    ),
                    attempts=_ENSURE_ATTEMPTS,
                    first_wait=_ENSURE_FIRST_WAIT,
                    what="a gone namespace's revive",
                )
                # a revive that wrote announced its row (_revive_gone_namespace); the winner's announced its own
                existing = await self.find_by_id(namespace_id)
            if existing is None:
                # absorbed by a unique index other than the id's -- the name, or any unique column the
                # deploying app added (a schema name, say)
                raise ValueError(
                    f"namespace {namespace_id} was not written: a unique value it carries (name {name!r}, "
                    f"schema {schema_name!r}, ...) is already taken by a row with another id"
                )
            log.info(
                "namespace ensured",
                extra={"extra_data": {"namespace_id": str(namespace_id), "namespace_type": namespace_type}},
            )
        wanted = (namespace_type, owner_agent_id, customer_id, name, owner_namespace, owner_namespace_id, schema_name)
        actual = (
            existing.namespace_type,
            existing.owner_agent_id,
            existing.customer_id,
            existing.name,
            existing.owner_namespace,
            existing.owner_namespace_id,
            existing.schema_name,
        )
        if actual != wanted:
            raise ValueError(f"namespace {namespace_id} already exists as {actual}, not {wanted}")
        return existing

    async def get_by_name(self, name: str) -> NamespaceEntity | None:
        """look up namespace by unique name.

        A name found is held in the registry's scan cache as the row's key, and the row read by that key
        through the collection's tiers, until ``namespaces`` is written: the broker resolves a request's
        namespace by name for every statement it runs. A row the held key no longer names by ``name`` is
        looked up by name again. An absent name is read from L3 every time, since a namespace can be
        created by SQL that no collection write announces. Found rows are promoted into L1/L2.

        :param name: unique namespace name
        :ptype name: str
        :return: namespace entity or ``None`` if not found
        :rtype: NamespaceEntity | None
        """
        result: NamespaceEntity | None = None
        registry = self.registry
        cache = None if registry is None else registry.scan_cache
        key = ScanCacheKey("namespaces", "by_name", name)
        held = None if cache is None else cache.get(key)
        if held:
            found = await self.get(UUID(held[0]["namespace_id"]))
            if found is not None and found.name == name:
                result = found
        if result is None and self.l3_pool is not None:
            read_ticket = self.scan_ticket()  # before the first await
            token = None if cache is None else cache.begin_read(("namespaces",))
            row = await read_row(self.l3_pool, "namespaces", by={"name": name}, records=True)
            if row is not None:
                data = self._coerce_row(dict(row))
                self.write_to_cache_sync(data, read_since=read_ticket)
                result = self.entity_class(data, is_new=False, collection=self)
                if cache is not None and token is not None:
                    cache.put(
                        key,
                        [{"namespace_id": str(data["namespace_id"])}],
                        token=token,
                    )
        return result

    async def get_by_agent_id(
        self,
        agent_id: UUID,
        namespace_type: str = "agent",
    ) -> NamespaceEntity | None:
        """look up agent-private namespace by owning agent.

        searches L3 for namespace where ``owner_agent_id`` matches and
        ``namespace_type`` equals the supplied value (default
        ``"agent"`` for the per-agent private namespace shape every
        rbac-consuming app shares). promotes found namespace into
        L1/L2 caches.

        :param agent_id: agent UUID to look up namespace for
        :ptype agent_id: UUID
        :param namespace_type: namespace type discriminator; defaults
            to ``"agent"``
        :ptype namespace_type: str
        :return: namespace entity or ``None`` if not found
        :rtype: NamespaceEntity | None
        """
        read_ticket = self.scan_ticket()  # before the first await
        result: NamespaceEntity | None = None
        if self.l3_pool is not None:
            # private agent namespaces always live in the customer
            # partition: every agent belongs to one customer and the
            # namespace inherits that customer's row_scope.
            row = await read_row(
                self.l3_pool,
                "namespaces",
                by={"row_scope": "customer", "owner_agent_id": agent_id, "namespace_type": namespace_type},
                records=True,
            )
            if row is not None:
                data = self._coerce_row(dict(row))
                self.write_to_cache_sync(data, read_since=read_ticket)
                result = self.entity_class(data, is_new=False, collection=self)
        return result

    async def get_by_owner_and_customer(
        self,
        *,
        namespace_type: str,
        owner_agent_id: UUID | None,
        customer_id: UUID | None,
    ) -> NamespaceEntity | None:
        """look up namespace by ``(namespace_type, owner_agent_id, customer_id)``.

        natural lookup key for per-agent / per-customer typed
        namespaces (one row per ``(agent, customer)`` pair).

        the underlying ``namespaces`` table does NOT carry a unique
        constraint over the triple (only ``id`` is PK and ``name`` /
        ``schema_name`` are unique). callers create one row per triple
        by convention; this method orders by ``id`` ASC and returns
        the first row to guarantee deterministic resolution if
        duplicates ever land.

        promotes the resolved row into L1/L2 caches.

        :param namespace_type: namespace type discriminator
        :ptype namespace_type: str
        :param owner_agent_id: owning agent UUID, or ``None`` for
            agent-agnostic namespaces (e.g. shared rows)
        :ptype owner_agent_id: UUID | None
        :param customer_id: owning customer UUID, or ``None`` for
            platform-scoped rows
        :ptype customer_id: UUID | None
        :return: namespace entity or ``None`` if no row matches the
            triple
        :rtype: NamespaceEntity | None
        """
        read_ticket = self.scan_ticket()  # before the first await
        row_scope = row_scope_for_customer(customer_id)
        result: NamespaceEntity | None = None
        if self.l3_pool is not None:
            # one literal statement per shape, each through its index: an owned row by its agent, an ownerless
            # one by its customer and type (``IS NOT DISTINCT FROM`` on a NULL owner reads no index)
            if owner_agent_id is not None:
                row = next(
                    iter(
                        (
                            await keyset_page(
                                self.l3_pool,
                                "namespaces",
                                columns=None,
                                by={
                                    "row_scope": row_scope,
                                    "namespace_type": namespace_type,
                                    "owner_agent_id": owner_agent_id,
                                    "customer_id": customer_id,
                                },
                                order=[Sort("namespace_id")],
                                limit=1,
                                records=True,
                            )
                        ).rows
                    ),
                    None,
                )
            elif customer_id is not None:
                row = next(
                    iter(
                        (
                            await keyset_page(
                                self.l3_pool,
                                "namespaces",
                                columns=None,
                                by={
                                    "row_scope": row_scope,
                                    "customer_id": customer_id,
                                    "namespace_type": namespace_type,
                                    "owner_agent_id": None,
                                },
                                order=[Sort("namespace_id")],
                                limit=1,
                                records=True,
                            )
                        ).rows
                    ),
                    None,
                )
            else:
                row = next(
                    iter(
                        (
                            await keyset_page(
                                self.l3_pool,
                                "namespaces",
                                columns=None,
                                by={
                                    "row_scope": row_scope,
                                    "customer_id": None,
                                    "namespace_type": namespace_type,
                                    "owner_agent_id": None,
                                },
                                order=[Sort("namespace_id")],
                                limit=1,
                                records=True,
                            )
                        ).rows
                    ),
                    None,
                )
            if row is not None:
                data = self._coerce_row(dict(row))
                self.write_to_cache_sync(data, read_since=read_ticket)
                result = self.entity_class(data, is_new=False, collection=self)
        return result

    async def find_by_type_and_customer(
        self,
        *,
        namespace_type: str,
        customer_id: UUID,
    ) -> list[NamespaceEntity]:
        """return every namespace entity for ``(namespace_type, customer_id)``.

        used where the caller needs the full entity surface (not just
        ids) so it can evaluate per-row authorization against each
        candidate namespace via the unified evaluator and then extract
        the authorized ids from the surviving namespaces.

        rows are NOT promoted into L1/L2 here. typical call shape is a
        scan over a per-customer slice (typically 0-10 rows per
        customer) so the per-row promotion overhead outweighs the L1
        hit ratio. callers that want a single namespace by id chase
        the warmer ``get(id)`` path which promotes naturally.

        :param namespace_type: namespace type discriminator
        :ptype namespace_type: str
        :param customer_id: owning customer UUID
        :ptype customer_id: UUID
        :return: list of namespace entities matching both filters
        :rtype: list[NamespaceEntity]
        """
        result: list[NamespaceEntity] = []
        if self.l3_pool is not None:
            rows = await read_by(
                self.l3_pool,
                "namespaces",
                by={"row_scope": "customer", "customer_id": customer_id, "namespace_type": namespace_type},
                records=True,
            )
            result = [
                self.entity_class(
                    self._coerce_row(dict(row)),
                    is_new=False,
                    collection=self,
                )
                for row in rows
            ]
        return result

    async def list_ids_by_customer_and_type(
        self,
        customer_id: UUID,
        namespace_type: str,
    ) -> list[UUID]:
        """return every namespace id for ``(customer_id, namespace_type)``.

        used by audit-snapshot paths that need to enumerate the
        namespace set a ``type_customer`` scoped assignment covers.
        returning only ids (not full entities) keeps the call cheap.

        :param customer_id: owning customer UUID
        :ptype customer_id: UUID
        :param namespace_type: namespace type discriminator
        :ptype namespace_type: str
        :return: list of namespace UUIDs matching both filters
        :rtype: list[UUID]
        """
        result: list[UUID] = []
        if self.l3_pool is not None:
            rows = await read_by(
                self.l3_pool,
                "namespaces",
                by={"row_scope": "customer", "customer_id": customer_id, "namespace_type": namespace_type},
                columns=("namespace_id",),
                records=True,
            )
            result = [row["namespace_id"] for row in rows if row["namespace_id"] is not None]
        return result

    async def list_ids_by_agent_and_type(
        self,
        agent_id: UUID,
        namespace_type: str,
    ) -> list[UUID]:
        """return the id of every namespace of ``namespace_type`` that ``agent_id`` owns (``owner_agent_id``).

        read by the owner through ``idx_namespaces_owner_agent_id`` (owner_agent_id), so its cost is the agent's own
        rows, never the type's: the hub's ``workspace-allow`` materializer asks which workspaces one agent owns, and
        ``list_by_type`` + a filter on ``owner_agent_id`` read every workspace on the platform to answer it.

        both partitions, each by key: a workspace an agent's token names is filed ``customer``, one from an
        event of the old shape that names no customer is filed ``platform`` (``row_scope`` follows ``customer_id``),
        and :meth:`rescope` moves a row between them. ids only, as :meth:`list_ids_by_customer_and_type`: the
        caller compares them with the ids its grants are bound on, and no row is promoted into L1/L2.

        :param agent_id: the owning agent
        :ptype agent_id: UUID
        :param namespace_type: namespace type discriminator (``workspace`` ...)
        :ptype namespace_type: str
        :return: the owned namespaces' ids, in no promised order; empty without an L3 pool
        :rtype: list[UUID]
        """
        result: list[UUID] = []
        if self.l3_pool is not None:
            rows = await read_by(
                self.l3_pool,
                "namespaces",
                by={
                    "row_scope": AnyOf(_PAGED_SCOPES, cast=None),
                    "owner_agent_id": agent_id,
                    "namespace_type": namespace_type,
                },
                columns=("namespace_id",),
                records=True,
            )
            result = [row["namespace_id"] for row in rows if row["namespace_id"] is not None]
        return result

    async def type_rows(self, namespace_type: str, *, row_scope: str | None = None) -> list[dict[str, Any]]:
        """every namespace row of one type, as read, through ``idx_namespaces_type`` (namespace_type): for a caller
        that caches the rows themselves (a scan cache) and builds no entity.

        :param namespace_type: the type
        :ptype namespace_type: str
        :param row_scope: the one partition read (a tool provider's nodes are all ``platform``); both when None
        :ptype row_scope: str | None
        :return: the rows, in no promised order; empty without an L3 pool
        :rtype: list[dict[str, Any]]
        """
        result: list[dict[str, Any]] = []
        if self.l3_pool is not None and row_scope is None:
            result = await read_by(self.l3_pool, "namespaces", by={"namespace_type": namespace_type})
        elif self.l3_pool is not None:
            result = await read_by(
                self.l3_pool, "namespaces", by={"row_scope": row_scope, "namespace_type": namespace_type}
            )
        return result

    async def list_by_type(self, namespace_type: str) -> list[NamespaceEntity]:
        """every namespace of one type, both partitions, through ``idx_namespaces_type`` (namespace_type), each
        promoted into L1/L2 as :meth:`find_by_id` promotes one.

        :param namespace_type: the type (``model``, ``tool``, ``workspace`` ...)
        :ptype namespace_type: str
        :return: its namespaces, in no promised order
        :rtype: list[NamespaceEntity]
        """
        read_ticket = self.scan_ticket()  # before the first await
        result: list[NamespaceEntity] = []
        for row in await self.type_rows(namespace_type):
            data = self._coerce_row(dict(row))
            self.write_to_cache_sync(data, read_since=read_ticket)
            result.append(self.entity_class(data, is_new=False, collection=self))
        return result

    async def tool_provider_nodes(self, tool_pod_id: str) -> list[dict[str, Any]]:
        """the ``tool_provider`` nodes one tool pod is recorded as owning (``metadata.tool_pod_id``), as read, through
        ``idx_namespaces_tool_provider_pod`` (namespace_type, row_scope, (metadata->>'tool_pod_id')).

        Bounded to the ``platform`` partition, where every provider node is written; a customer-scoped one gets no
        grant, the fail-closed side.

        :param tool_pod_id: the pod, matched against the row's ``metadata.tool_pod_id`` (a bind, never text of the
            statement)
        :ptype tool_pod_id: str
        :return: the nodes' rows, in no promised order; empty without an L3 pool
        :rtype: list[dict[str, Any]]
        """
        result: list[dict[str, Any]] = []
        if self.l3_pool is not None:
            result = await read_by(
                self.l3_pool,
                "namespaces",
                by={
                    Pin.expr("metadata->>'tool_pod_id'"): tool_pod_id,
                    "row_scope": _PROVIDER_NODE_SCOPE,
                    "namespace_type": _PROVIDER_NODE_TYPE,
                },
            )
        return result

    async def tool_provider_ownership(self) -> list[dict[str, Any]]:
        """every ``tool_provider`` node's ``name`` and owning pod (``tool_pod_id``, None when unstamped), in one read
        through ``idx_namespaces_tool_provider_pod``.

        :return: ``{"name", "tool_pod_id"}`` per node, in no promised order; empty without an L3 pool
        :rtype: list[dict[str, Any]]
        """
        result: list[dict[str, Any]] = []
        if self.l3_pool is not None:
            result = await read_by(
                self.l3_pool,
                "namespaces",
                by={"row_scope": _PROVIDER_NODE_SCOPE, "namespace_type": _PROVIDER_NODE_TYPE},
                columns=("name", Selected("metadata->>'tool_pod_id'", "tool_pod_id")),
            )
        return result

    async def tool_provider_names(self) -> list[dict[str, Any]]:
        """every ``tool_provider`` node's ``name`` and nothing else, through ``idx_namespaces_tool_provider_pod``.

        :return: ``{"name"}`` per node, in no promised order; empty without an L3 pool
        :rtype: list[dict[str, Any]]
        """
        result: list[dict[str, Any]] = []
        if self.l3_pool is not None:
            result = await read_by(
                self.l3_pool,
                "namespaces",
                by={"row_scope": _PROVIDER_NODE_SCOPE, "namespace_type": _PROVIDER_NODE_TYPE},
                columns=("name",),
            )
        return result

    async def page_ids(self, *, limit: int, cursor: str | None = None) -> KeyPage:
        """one page of every namespace id, a scope at a time (``platform``, then ``customer``), each through
        ``idx_namespaces_scope_id`` (row_scope, namespace_id): the bounded form of :meth:`list_all_ids`.

        WHY by scope, not by the key alone: the key ``namespace_id`` is hashed on YugabyteDB, so a page past a cursor
        over it would read and sort the whole table (``threetears.core.keyset``, "A hashed lead"); the scope index
        (row_scope hashed, namespace_id in order) is the old primary key's shape, one range a page (agent_acl v007).

        The cursor names the scope it stopped in (``<row_scope>:<the page's own cursor>``); a page that ends
        a scope answers the next scope's start, so a walk reads every id once. A page holds at most
        ``limit`` rows, fewer where a scope ends.

        :param limit: the most ids a page holds, at least one
        :ptype limit: int
        :param cursor: the cursor a previous page answered; the first page when None
        :ptype cursor: str | None
        :return: the page, each row ``{"namespace_id": ...}``; ``next_cursor`` None on the last
        :rtype: KeyPage
        :raises ValueError: when ``cursor`` names no partition
        """
        scope, _, inner = (cursor or f"{_PAGED_SCOPES[0]}:").partition(":")
        if scope not in _PAGED_SCOPES:
            raise ValueError(f"namespace id cursor names no partition: {cursor!r}")
        page = KeyPage(rows=[], next_cursor=None)
        if self.l3_pool is not None:
            found = await keyset_page(
                self.l3_pool,
                "namespaces",
                columns=("namespace_id",),
                by={"row_scope": scope},
                order=(Sort("namespace_id", cast="uuid"),),
                limit=limit,
                cursor=inner or None,
            )
            following = _PAGED_SCOPES.index(scope) + 1
            next_cursor = (
                f"{scope}:{found.next_cursor}"
                if found.next_cursor is not None
                else (f"{_PAGED_SCOPES[following]}:" if following < len(_PAGED_SCOPES) else None)
            )
            page = KeyPage(rows=found.rows, next_cursor=next_cursor)
        return page

    async def list_ids_under_name(self, node: str) -> list[UUID]:
        """return every namespace id at or beneath the name ``node``.

        the expansion of a :attr:`~threetears.agent.acl.types.ScopeType.SUBTREE`
        assignment into the concrete id set an audit snapshot needs,
        mirroring :meth:`page_ids` and
        :meth:`list_ids_by_customer_and_type` so the caller composes one
        id set regardless of scope shape.

        the read is keyed: the node by name (``idx_namespaces_name``),
        and the names beneath it as the byte range ``[node + ".", node + "/")``
        (``idx_namespaces_name_c``, name COLLATE "C"), never a
        ``LIKE`` pattern (a name legally carries ``_``, a ``LIKE``
        wildcard). membership is still decided in python by
        :func:`threetears.core.namespaces.namespace_contains`, the one
        containment rule, so the range only narrows what is read.

        :param node: subtree root name; an empty node expands to
            nothing, never to everything
        :ptype node: str
        :return: list of namespace UUIDs at or beneath ``node``
        :rtype: list[UUID]
        """
        result: list[UUID] = []
        if node and self.l3_pool is not None:
            below = node + NAMESPACE_NAME_SEPARATOR
            # the range is byte-ordered on purpose: under a linguistic collation ``.`` and ``-`` sort as ignorable,
            # so the range would neither hold every name under the node nor only them. One statement: the node and
            # its range as one OR, each arm through its own index (a BitmapOr on PostgreSQL)
            rows = await read_by(
                self.l3_pool,
                "namespaces",
                by={"row_scope": AnyOf(_PAGED_SCOPES, cast=None)},
                columns=("namespace_id", "name"),
                where=[
                    Fragment(
                        't.name = $1 OR (t.name COLLATE "C" >= $2 AND t.name COLLATE "C" < $3)',
                        (node, below, node + _PAST_SEPARATOR),
                    )
                ],
                records=True,
            )
            result = [
                row["namespace_id"]
                for row in rows
                if row["namespace_id"] is not None and row["name"] is not None and namespace_contains(node, row["name"])
            ]
        return result

    async def list_owned_by(self, owner_namespace_id: UUID) -> list[NamespaceEntity]:
        """return every live namespace whose ``owner_namespace_id`` is ``owner_namespace_id``, except the owner itself.

        the finding half of tearing a namespace down. ``owner_namespace_id`` names its
        owner by id (the hub's foreign key onto ``namespace_id``), and a delete of an
        owner is refused while any live row still names it -- so a caller removing a
        namespace removes what this returns first, walking it again for each child
        that owns rows of its own.

        an agent's namespace names ITSELF as its owner. that self-reference is left
        out: it does not block the owner's own delete, and a walker that followed it
        would never finish.

        spans both row_scope partitions: an agent's channel and memory rows are
        customer-scoped while a tool its pods publish may be platform-scoped. rows
        are NOT promoted into L1/L2 -- the caller is about to delete them.

        with no L3 pool this raises rather than answering an empty list: an empty list
        tells a teardown walker the owner is a leaf, and that is a guess when nothing was
        asked.

        :param owner_namespace_id: the owning namespace's id
        :ptype owner_namespace_id: UUID
        :return: the owned namespace entities, ordered by ``namespace_id``
        :rtype: list[NamespaceEntity]
        :raises RuntimeError: if the collection has no L3 pool to ask
        """
        if self.l3_pool is None:
            raise RuntimeError(
                "NamespaceCollection.list_owned_by requires an L3 pool: without one it cannot tell "
                "an owner with no children from one it never checked",
            )
        rows = await read_by(
            self.l3_pool,
            "namespaces",
            by={"row_scope": AnyOf(("platform", "customer"), cast=None), "owner_namespace_id": owner_namespace_id},
            where=[Fragment("namespace_id <> $1", (owner_namespace_id,))],
            records=True,
            order=[Sort("namespace_id")],
        )
        return [self.entity_class(self._coerce_row(dict(row)), is_new=False, collection=self) for row in rows]

    async def schema_in_use(self, schema_name: str) -> bool:
        """return whether any namespace row still names ``schema_name``.

        one schema can be named by several rows: a workspace namespace records its
        AGENT's schema as its own ``schema_name``. so a caller that deletes a row
        may drop that row's schema only once this answers ``False`` -- dropping it
        on the strength of one row would take every other row's data with it.

        spans both row_scope partitions: a platform row names a schema as surely as a
        customer row does (the system namespace carries one).

        with no L3 pool this raises rather than answering: ``False`` means "safe to
        drop", and a caller acts on it with ``DROP SCHEMA ... CASCADE``.

        :param schema_name: the schema to check; an empty name is never in use
        :ptype schema_name: str
        :return: ``True`` while at least one row names the schema
        :rtype: bool
        :raises RuntimeError: if the collection has no L3 pool to ask
        """
        if self.l3_pool is None:
            raise RuntimeError(
                "NamespaceCollection.schema_in_use requires an L3 pool: answering without one would "
                "report a schema free to drop without checking whether any row still names it",
            )
        result = False
        if schema_name:
            result = bool(
                (
                    await holds_any(
                        self.l3_pool,
                        "namespaces",
                        order=["row_scope", "namespace_id"],
                        by={"row_scope": AnyOf(("platform", "customer"), cast=None), "schema_name": schema_name},
                    )
                )
            )
        return result

    async def list_tool_namespaces_for_actor(
        self,
        *,
        actor_user_id: UUID,
        actor_agent_id: UUID,
        cache: Any,
    ) -> list[NamespaceEntity]:
        """list every ``tool``-type namespace this actor may see by default.

        agent-tools-eligibility shard 01 (TE-06). Returns the
        ACL-permitted subset of tool namespaces with
        ``tool_eligible=TRUE`` -- the set the consuming graph build
        step uses as the agent's default tool surface for a turn. The
        ``tool_eligible`` filter is applied INSIDE this method
        (database side) and the ACL filter is applied AFTER fetch (in
        Python via :func:`~threetears.agent.acl.evaluate_decision`)
        because the unified evaluator already has the in-process
        cache to answer per-namespace decisions cheaply.

        Skills cannot widen the default surface via this path; tools
        with ``tool_eligible=FALSE`` are excluded here even when the
        actor would otherwise have ACL grant. Skill-mode visibility
        flows through :meth:`list_skill_eligible_tool_namespaces`
        instead.

        :param actor_user_id: invoking user UUID
        :ptype actor_user_id: UUID
        :param actor_agent_id: invoking agent UUID
        :ptype actor_agent_id: UUID
        :param cache: shared :class:`AclCache` instance used by
            :func:`evaluate_decision` to resolve per-namespace
            ``tool.call`` decisions. Typed ``Any`` because importing
            :class:`AclCache` at module scope would create a circular
            import (the cache module imports the value types this
            module re-uses).
        :ptype cache: Any
        :return: list of namespace entities the actor can see in the
            default tool surface; empty list (never ``None``) when no
            tool is permitted
        :rtype: list[NamespaceEntity]
        """
        return await self._list_tool_namespaces_filtered(
            actor_user_id=actor_user_id,
            actor_agent_id=actor_agent_id,
            cache=cache,
            filter_column="tool_eligible",
        )

    async def list_skill_eligible_tool_namespaces(
        self,
        *,
        actor_user_id: UUID,
        actor_agent_id: UUID,
        cache: Any,
    ) -> list[NamespaceEntity]:
        """list every ACL-permitted tool whose skills-catalog flag is set.

        agent-tools-eligibility shard 01 (TE-05). Returns the
        ACL-permitted subset of tool namespaces with
        ``skill_eligible=TRUE`` -- the set the
        ``3tears-agent-skills`` ``skill_list`` tool UNIONs with prose-
        skill rows so the LLM sees one unified catalog. The
        ``skill_eligible`` filter is applied INSIDE this method
        (database side) and the ACL filter is applied AFTER fetch via
        :func:`~threetears.agent.acl.evaluate_decision`.

        Excluding ACL-denied tools here keeps the catalog truthful:
        the LLM never sees a skill it cannot actually invoke. Skills
        compose visibility within the ACL-permitted set; they cannot
        bypass ACL.

        :param actor_user_id: invoking user UUID
        :ptype actor_user_id: UUID
        :param actor_agent_id: invoking agent UUID
        :ptype actor_agent_id: UUID
        :param cache: shared :class:`AclCache` instance
        :ptype cache: Any
        :return: list of namespace entities the actor may discover
            via the skills catalog; empty list when none qualify
        :rtype: list[NamespaceEntity]
        """
        return await self._list_tool_namespaces_filtered(
            actor_user_id=actor_user_id,
            actor_agent_id=actor_agent_id,
            cache=cache,
            filter_column="skill_eligible",
        )

    async def _list_tool_namespaces_filtered(
        self,
        *,
        actor_user_id: UUID,
        actor_agent_id: UUID,
        cache: Any,
        filter_column: str,
    ) -> list[NamespaceEntity]:
        """shared body for the tool-eligibility / skill-eligibility queries.

        the two public methods differ only in which boolean column
        they filter against; everything else (canonical query shape,
        ACL evaluation, list construction) is identical. one private
        helper keeps the two paths bit-identical so a future tweak
        (additional filter, ordering, caching) lands once.

        :param actor_user_id: invoking user UUID
        :ptype actor_user_id: UUID
        :param actor_agent_id: invoking agent UUID
        :ptype actor_agent_id: UUID
        :param cache: shared :class:`AclCache` instance
        :ptype cache: Any
        :param filter_column: boolean column name to filter against
            (``"tool_eligible"`` or ``"skill_eligible"``); each has its
            own written-out statement, any other name is refused
        :ptype filter_column: str
        :return: list of namespace entities matching the filter AND
            permitted by the unified ACL evaluator
        :rtype: list[NamespaceEntity]
        :raises ValueError: if ``filter_column`` is not one of the
            whitelisted column names
        """
        # whitelist the column name -- the canonical evaluator path
        # would also reject an injected predicate but explicit
        # validation here makes the intent obvious to a reader.
        if filter_column not in ("tool_eligible", "skill_eligible"):
            raise ValueError(
                f"_list_tool_namespaces_filtered: filter_column must "
                f"be 'tool_eligible' or 'skill_eligible'; got {filter_column!r}",
            )
        result: list[NamespaceEntity] = []
        if self.l3_pool is None:
            return result
        # the flagged tool namespaces of both partitions: idx_namespaces_tool_flags (namespace_type, over the rows
        # either flag holds). Each flag is a literal guard, one written-out read a flag: the planner proves it implies
        # the index's predicate (``tool_eligible OR skill_eligible``) on a generic plan too, where a bound ``$n =
        # TRUE`` proves nothing and the flagged-rows index is passed over
        if filter_column == "tool_eligible":
            rows = await read_by(
                self.l3_pool,
                "namespaces",
                by={"row_scope": AnyOf(_PAGED_SCOPES, cast=None), "namespace_type": "tool"},
                where=[Fragment("t.tool_eligible = TRUE")],
                records=True,
            )
        else:
            rows = await read_by(
                self.l3_pool,
                "namespaces",
                by={"row_scope": AnyOf(_PAGED_SCOPES, cast=None), "namespace_type": "tool"},
                where=[Fragment("t.skill_eligible = TRUE")],
                records=True,
            )
        candidates: list[NamespaceEntity] = [
            self.entity_class(
                self._coerce_row(dict(row)),
                is_new=False,
                collection=self,
            )
            for row in rows
        ]
        for entity in candidates:
            data = entity.to_dict()
            ns = AclNamespace(
                id=_coerce_uuid(data.get("namespace_id")),  # type: ignore[arg-type]
                customer_id=_coerce_uuid(data.get("customer_id")),
                namespace_type=str(data.get("namespace_type") or "tool"),
                owner_agent_id=_coerce_uuid(data.get("owner_agent_id")),
                name=data.get("name"),
                owner_namespace=data.get("owner_namespace"),
            )
            ctx = EvaluationContext(
                namespace=ns,
                action="tool.call",
                user_id=actor_user_id,
                agent_id=actor_agent_id,
            )
            permitted = await evaluate_decision(ctx, cache=cache)
            if permitted:
                result.append(entity)
        return result


class ImpersonationGateStatus(StrEnum):
    """``impersonation_gates.status`` -- build-plan.md Chunk 13 (identity-core
    repo), security-model.md's Impersonation paragraph: "the gate (per-tenant
    on/off + optional TTL, request/grant audit trail) lives in agent-acl".

    ``DISABLED -> REQUESTED`` (a customer admin's request) ``-> ENABLED`` (a
    platform-admin grant, optionally TTL'd). An ``ENABLED`` gate whose TTL has
    elapsed reads back as ``DISABLED`` on the next read
    (:meth:`ImpersonationGateCollection.get_effective_status`) without a
    separate write -- test-specifications.md's "Flow: Admin impersonation"
    Edge Case: "gate self-reverts after the TTL elapses".
    """

    DISABLED = "disabled"
    REQUESTED = "requested"
    ENABLED = "enabled"


_IMPERSONATION_GATE_STATUS_VALUES: tuple[str, ...] = tuple(status.value for status in ImpersonationGateStatus)

_IMPERSONATION_GATE_COLUMNS = (
    "customer_id, status, requested_at, requested_by, granted_at, granted_by, "
    "ttl_seconds, expires_at, date_created, date_updated"
)


class ImpersonationGateCollection(SchemaBackedCollection[ImpersonationGateEntity]):
    """three-tier collection for ``impersonation_gates`` rows -- one row per
    tenant, the per-tenant admin act-as gate (security-model.md's
    Impersonation paragraph; entities.py's :class:`ImpersonationGateEntity`
    docstring explains the single-PK shape).

    Unlike :class:`GroupCollection`/:class:`RoleAssignmentCollection`, the
    domain methods below (:meth:`get_effective_status`, :meth:`request_enable`,
    :meth:`grant_enable`, :meth:`disable`) talk to :attr:`l3_pool` directly
    with parameterized SQL rather than routing through the generic
    :meth:`~threetears.core.collections.base.BaseCollection.save_entity`
    three-tier CAS path -- mirrors :meth:`GroupCollection.find_by_id`'s /
    :meth:`GroupCollection.get_by_name`'s existing style (direct
    ``l3_pool.fetchrow`` + :meth:`_coerce_row`) rather than inventing a new
    persistence pattern. A security gate this is deliberately read live on
    every check (no L1/L2 caching layer for gate reads) -- identity-core's
    OWN `TenantAuthPolicyService` (the sibling per-tenant policy read in the
    identity-core repo) makes the identical choice for the same reason: a
    stale cached read of a security gate is a worse failure mode than one
    extra round trip per check.
    """

    tenancy = tenant_column("customer_id")

    primary_key_column: str = "customer_id"
    schema = TableSchema(
        name="impersonation_gates",
        primary_key="customer_id",
        columns=[
            Column("customer_id", UUID_TYPE),
            Column(
                "status",
                ENUM_TYPE,
                enum_type=_IMPERSONATION_GATE_STATUS_VALUES,
                enum_name="impersonation_gate_status",
                server_default=f"'{ImpersonationGateStatus.DISABLED.value}'",
            ),
            Column("requested_at", DATETIMETZ_TYPE, nullable=True),
            Column("requested_by", UUID_TYPE, nullable=True),
            Column("granted_at", DATETIMETZ_TYPE, nullable=True),
            Column("granted_by", UUID_TYPE, nullable=True),
            # NULL ttl_seconds/expires_at = an enabled gate with no TTL (stays
            # enabled until explicitly disabled) -- security-model.md: "per-
            # tenant on/off + OPTIONAL TTL".
            Column("ttl_seconds", INT_TYPE, nullable=True),
            Column("expires_at", DATETIMETZ_TYPE, nullable=True),
            Column("date_created", DATETIMETZ_TYPE, immutable=True, server_default="now()"),
            Column("date_updated", DATETIMETZ_TYPE, server_default="now()"),
        ],
        cas_column="date_updated",
        l1_eviction=Declared(Policy.EVICTABLE, "rows cached on a read by key; a miss reads L2/L3 and refills"),
    )

    @property
    def table_name(self) -> str:
        """return database table name.

        :return: ``"impersonation_gates"``
        :rtype: str
        """
        return "impersonation_gates"

    @property
    def entity_class(self) -> type[ImpersonationGateEntity]:
        """return entity class for this collection.

        :return: :class:`ImpersonationGateEntity`
        :rtype: type[ImpersonationGateEntity]
        """
        return ImpersonationGateEntity

    async def get_effective_status(self, customer_id: UUID, *, now: datetime | None = None) -> ImpersonationGateStatus:
        """Read the gate's current status, applying TTL self-revert.

        No row on file reads as ``DISABLED`` (a tenant that has never
        requested impersonation is gated off by default -- same "absent row
        = the safe default" convention `identity_core/auth/policy.py`'s
        `TenantAuthPolicyService.get` uses for `mfa_enforcement`). An
        ``ENABLED`` row whose ``expires_at`` has passed reads back as
        ``DISABLED`` without a separate write -- the write-back (so a
        subsequent admin listing shows ``disabled`` rather than a stale
        ``enabled`` row) is Hub-repo sweep-job work, out of this package's
        scope; the read-time guarantee alone is what test-specifications.md's
        Edge Case requires and is what every caller of this method actually
        observes.

        :param customer_id: tenant to check
        :ptype customer_id: UUID
        :param now: injectable clock for deterministic TTL-expiry tests;
            defaults to the real current time
        :ptype now: datetime | None
        :return: the effective status
        :rtype: ImpersonationGateStatus
        """
        if self.l3_pool is None:
            return ImpersonationGateStatus.DISABLED
        row = await read_row(
            self.l3_pool,
            "impersonation_gates",
            by={"customer_id": customer_id},
            columns=(
                "customer_id",
                "status",
                "requested_at",
                "requested_by",
                "granted_at",
                "granted_by",
                "ttl_seconds",
                "expires_at",
                "date_created",
                "date_updated",
            ),
            records=True,
        )
        if row is None:
            return ImpersonationGateStatus.DISABLED
        data = self._coerce_row(dict(row))
        status = ImpersonationGateStatus(data["status"])
        if status is ImpersonationGateStatus.ENABLED and data.get("expires_at") is not None:
            current = now if now is not None else datetime.now(UTC)
            if current >= data["expires_at"]:
                return ImpersonationGateStatus.DISABLED
        return status

    async def request_enable(
        self, customer_id: UUID, *, requested_by: UUID, now: datetime | None = None
    ) -> ImpersonationGateEntity:
        """Transition ``disabled -> requested`` -- a customer admin's request
        for impersonation to be enabled on their tenant. Idempotent re-request
        (already ``requested`` or ``enabled``) simply re-stamps
        ``requested_at``/``requested_by`` rather than rejecting -- there is no
        "double request" error state described anywhere in the artifacts.

        :param customer_id: requesting tenant
        :ptype customer_id: UUID
        :param requested_by: the customer admin principal making the request
        :ptype requested_by: UUID
        :param now: injectable clock for deterministic tests
        :ptype now: datetime | None
        :return: the persisted gate row
        :rtype: ImpersonationGateEntity
        """
        current = now if now is not None else datetime.now(UTC)
        assert self.l3_pool is not None, "ImpersonationGateCollection requires an l3_pool"
        row = await self.l3_pool.fetchrow(
            f"""
            INSERT INTO impersonation_gates (customer_id, status, requested_at, requested_by)
            VALUES ($1, $2, $3, $4)
            ON CONFLICT (customer_id) DO UPDATE
                SET status = EXCLUDED.status,
                    requested_at = EXCLUDED.requested_at,
                    requested_by = EXCLUDED.requested_by,
                    date_updated = now()
            RETURNING {_IMPERSONATION_GATE_COLUMNS}
            """,
            customer_id,
            ImpersonationGateStatus.REQUESTED.value,
            current,
            requested_by,
        )
        if row is None:
            raise RuntimeError("impersonation_gates upsert (request_enable) returned no row")
        data = self._coerce_row(dict(row))
        return self.entity_class(data, is_new=False, collection=self)

    async def grant_enable(
        self,
        customer_id: UUID,
        *,
        granted_by: UUID,
        ttl_seconds: int | None,
        now: datetime | None = None,
    ) -> ImpersonationGateEntity:
        """Transition ``requested -> enabled`` -- a platform admin's grant,
        optionally TTL'd. Callable even absent a prior ``request_enable`` row
        (a platform admin can pre-emptively enable a tenant without waiting
        on a customer request) -- upserts rather than requiring a pre-existing
        ``requested`` row, since no artifact describes "grant without a
        pending request" as an error case.

        :param customer_id: tenant to enable
        :ptype customer_id: UUID
        :param granted_by: the platform admin principal granting it
        :ptype granted_by: UUID
        :param ttl_seconds: gate auto-reverts to ``disabled`` this many
            seconds after ``granted_at``; ``None`` = no auto-revert
        :ptype ttl_seconds: int | None
        :param now: injectable clock for deterministic tests
        :ptype now: datetime | None
        :return: the persisted gate row
        :rtype: ImpersonationGateEntity
        """
        current = now if now is not None else datetime.now(UTC)
        expires_at = current + timedelta(seconds=ttl_seconds) if ttl_seconds is not None else None
        assert self.l3_pool is not None, "ImpersonationGateCollection requires an l3_pool"
        row = await self.l3_pool.fetchrow(
            f"""
            INSERT INTO impersonation_gates (customer_id, status, granted_at, granted_by, ttl_seconds, expires_at)
            VALUES ($1, $2, $3, $4, $5, $6)
            ON CONFLICT (customer_id) DO UPDATE
                SET status = EXCLUDED.status,
                    granted_at = EXCLUDED.granted_at,
                    granted_by = EXCLUDED.granted_by,
                    ttl_seconds = EXCLUDED.ttl_seconds,
                    expires_at = EXCLUDED.expires_at,
                    date_updated = now()
            RETURNING {_IMPERSONATION_GATE_COLUMNS}
            """,
            customer_id,
            ImpersonationGateStatus.ENABLED.value,
            current,
            granted_by,
            ttl_seconds,
            expires_at,
        )
        if row is None:
            raise RuntimeError("impersonation_gates upsert (grant_enable) returned no row")
        data = self._coerce_row(dict(row))
        return self.entity_class(data, is_new=False, collection=self)

    async def disable(self, customer_id: UUID, *, now: datetime | None = None) -> ImpersonationGateEntity | None:
        """Explicitly revoke -- ``* -> disabled``, from any prior status.

        The mid-session revocation path test-specifications.md's Error Case
        needs ("gate revoked mid-session stops the next refresh") calls this;
        the caller (identity-core's `impersonation/session.py`) re-checks
        :meth:`get_effective_status` on every refresh, so a revoke here is
        visible on the very next refresh attempt, not just the next TTL
        sweep.

        :param customer_id: tenant to disable
        :ptype customer_id: UUID
        :param now: injectable clock for deterministic tests
        :ptype now: datetime | None
        :return: the updated row, or ``None`` if no gate row existed yet (a
            no-op disable on a tenant that never had a gate row is not an
            error -- the effective status was already ``disabled``)
        :rtype: ImpersonationGateEntity | None
        """
        current = now if now is not None else datetime.now(UTC)
        assert self.l3_pool is not None, "ImpersonationGateCollection requires an l3_pool"
        row = (
            await update_keyed(
                self.l3_pool,
                "impersonation_gates",
                values={"status": ImpersonationGateStatus.DISABLED.value, "date_updated": current},
                by={"customer_id": customer_id},
                returning=(
                    "customer_id",
                    "status",
                    "requested_at",
                    "requested_by",
                    "granted_at",
                    "granted_by",
                    "ttl_seconds",
                    "expires_at",
                    "date_created",
                    "date_updated",
                ),
            )
        ).row
        if row is None:
            return None
        data = self._coerce_row(dict(row))
        return self.entity_class(data, is_new=False, collection=self)


#: the acl migrations' UNIQUE (namespace_id) and uq_namespaces_schema_name_non_workspace (its predicate is no IS NULL / IS NOT NULL one, so the key stands outright: the refusal never refuses what it cannot prove): the keys a keyset read of ``namespaces`` may end its order with (run-time refusal,
#: :func:`threetears.interfaces.keyed.keys.refuse_non_unique_order`), as the database holds them
register_table_keys(
    "namespaces",
    (
        TableKey(("namespace_id",)),
        TableKey(("schema_name",)),
    ),
)


#: the acl migrations' UNIQUE (assignment_id) and the per-scope grant indexes (uq_role_assignments_namespace_grant, uq_role_assignments_all_grant; predicates on scope_type, so each key stands outright): the keys a keyset read of ``role_assignments`` may end its order with (run-time refusal,
#: :func:`threetears.interfaces.keyed.keys.refuse_non_unique_order`), as the database holds them
register_table_keys(
    "role_assignments",
    (
        TableKey(("assignment_id",)),
        TableKey(("group_id", "role_id", "scope_namespace_id", "managed_by")),
        TableKey(("group_id", "role_id", "managed_by")),
    ),
)


#: the acl migrations' uq_roles_platform_name (name) WHERE customer_id IS NULL and uq_roles_customer_name (customer_id, name) WHERE customer_id IS NOT NULL (both among live rows only since v008, which every keyset read of a stamped table reads): the keys a keyset read of ``roles`` may end its order with (run-time refusal,
#: :func:`threetears.interfaces.keyed.keys.refuse_non_unique_order`), as the database holds them
register_table_keys(
    "roles",
    (
        TableKey(("name",), null=("customer_id",)),
        TableKey(("customer_id", "name"), not_null=("customer_id",)),
    ),
)
