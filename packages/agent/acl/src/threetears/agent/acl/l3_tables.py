"""The five access tables as the migrations leave them, as SQLAlchemy ``Table`` objects.

A consumer that holds its database to SQLAlchemy metadata (alembic autogenerate against it) registers these with
:func:`register_acl_tables`. They are not the L1 mirror (:func:`~threetears.agent.acl.tables.register_rbac_l1_tables`,
emitted from the Collection schemas): the stored tables carry ``VARCHAR(n)`` columns, CHECKs, partial and expression
indexes, and a stored ``epoch_bucket`` hashed from the stored key, none of which ``TableSchema`` says, and whose shape
is the migrations' to decide.

So they are written out, and ``tests/integration/test_sqlalchemy_table_parity.py`` builds the migrations in one schema
and these tables in another and holds the two catalogs equal: a migration that changes a table without this module
changing with it fails there, not in a consumer's schema check. The stamping columns (``epoch``, ``gone``,
``epoch_bucket`` and its index, a moveable column's two move columns) come from the frozen
:class:`~threetears.core.data.migrations.stamp_tables.StampingTable` each table was last stamped by, so the bucket is
the expression that migration generated.
"""

from __future__ import annotations

from typing import Any, Final

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    Computed,
    DateTime,
    ForeignKeyConstraint,
    Index,
    MetaData,
    PrimaryKeyConstraint,
    SmallInteger,
    String,
    Table,
    Text,
    UniqueConstraint,
    literal_column,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PgUUID

from threetears.core.cache.l1_lru import L1_EVICTION_INFO
from threetears.core.data.migrations.stamp_tables import StampingTable
from threetears.core.ddl.row_epoch import BUCKET_COLUMN, EPOCH_COLUMN, GONE_COLUMN
from threetears.core.ddl.tenant_moves import moved_epoch_column, moved_from_column

from threetears.agent.acl.collections import (
    GroupCollection,
    GroupMemberCollection,
    NamespaceCollection,
    RoleAssignmentCollection,
    RoleCollection,
    GROUP_NAME_INDEXES,
    declare_group_names,
)
from threetears.agent.acl.migrations.v008_names_hold_live_rows_only import LIVE_LABEL_INDEXES
from threetears.agent.acl.migrations.v006_access_tables_carry_their_epoch import STAMPED_TABLES
from threetears.agent.acl.migrations.v007_namespaces_keyed_by_id import NAMESPACES

__all__ = ["register_acl_tables"]

#: each table as the migration that last stamped it froze it (``namespaces`` re-keyed and re-bucketed by v007)
_STAMPED: Final[dict[str, StampingTable]] = {table.name: table for table in (*STAMPED_TABLES, NAMESPACES)}

#: a subtree grant's root is present and written as containment compares it (v012's CHECK)
_SUBTREE_ROOT: Final[str] = (
    "scope_type <> 'subtree' OR ("
    "scope_namespace_name IS NOT NULL"
    " AND scope_namespace_name <> ''"
    r" AND scope_namespace_name = btrim(scope_namespace_name, E' \t\n\r')"
    " AND scope_namespace_name NOT LIKE '.%'"
    " AND scope_namespace_name NOT LIKE '%.'"
    ")"
)


def _one_of(column: str, values: tuple[str, ...]) -> str:
    """the CHECK expression holding ``column`` to ``values``.

    :param column: the column
    :ptype column: str
    :param values: the values it may take
    :ptype values: tuple[str, ...]
    :return: SQL boolean expression
    :rtype: str
    """
    listed = ", ".join(f"'{value}'" for value in values)
    return f"{column} IN ({listed})"


def _stamped(name: str, index: str) -> tuple[Any, ...]:
    """what stamping gave ``name``: its epoch, gone flag and stored bucket, a moveable column's move columns, and the
    ``(epoch_bucket, epoch)`` index, as ``stamp_tables.bucket_statements`` and ``tenant_moves`` render them.

    :param name: the table
    :ptype name: str
    :param index: the bucket index's name, written out by the caller so the no-whole-reads walk reads it as the one
        the stamping migration declared; it must be the name 3tears gives it
    :ptype index: str
    :return: the columns, then the index
    :rtype: tuple[Any, ...]
    :raises ValueError: when ``index`` is not the bucket index's name
    """
    table = _STAMPED[name]
    if index != table.index:
        raise ValueError(f"{name}: its bucket index is {table.index!r}, not {index!r}")
    moved: list[Column[Any]] = []
    for column in table.moveable:
        moved.append(Column(moved_from_column(column), Text(), nullable=True))
        moved.append(Column(moved_epoch_column(column), BigInteger(), nullable=True))
    return (
        Column(EPOCH_COLUMN, BigInteger(), nullable=False),
        Column(GONE_COLUMN, Boolean(), nullable=False, server_default=text("false")),
        Column(BUCKET_COLUMN, SmallInteger(), Computed(table.bucket_expression, persisted=True), nullable=False),
        *moved,
        # ASC as the stamping migration writes it: YugabyteDB range-shards the bucket (a tablet a bucket)
        Index(index, text(f"{BUCKET_COLUMN} ASC"), EPOCH_COLUMN),
    )


def _namespaces_table(metadata: MetaData) -> Table:
    """``namespaces`` as the migrations leave it: keyed by ``namespace_id`` alone (v007).

    :param metadata: the metadata to register it on
    :ptype metadata: MetaData
    :return: the table
    :rtype: Table
    """
    if "namespaces" in metadata.tables:
        return metadata.tables["namespaces"]
    return Table(
        "namespaces",
        metadata,
        Column("row_scope", String(20), nullable=False),
        Column("namespace_id", PgUUID(as_uuid=True), nullable=False),
        Column("name", String(255), nullable=False),
        Column("namespace_type", String(20), nullable=False),
        Column("owner_agent_id", PgUUID(as_uuid=True)),
        Column("customer_id", PgUUID(as_uuid=True)),
        Column("schema_name", String(100)),
        Column("metadata", JSONB(), server_default=text("'{}'::jsonb")),
        Column("owner_namespace", String(255)),
        Column("date_created", DateTime(timezone=True), nullable=False),
        Column("date_updated", DateTime(timezone=True), nullable=False),
        Column("owner_namespace_id", PgUUID(as_uuid=True)),
        *_stamped("namespaces", "namespaces_bucket_epoch"),
        PrimaryKeyConstraint("namespace_id", name="namespaces_pkey"),
        UniqueConstraint("namespace_id", name="uq_namespaces_namespace_id"),
        CheckConstraint(_one_of("row_scope", ("platform", "customer")), name="namespaces_row_scope_check"),
        CheckConstraint(
            "(row_scope = 'platform' AND customer_id IS NULL"
            " AND namespace_type IN ('system', 'model', 'tool', 'tool_provider', 'shared', 'knowledge'))"
            " OR (row_scope = 'customer' AND customer_id IS NOT NULL)",
            name="namespaces_row_scope_customer_check",
        ),
        Index(
            "uq_namespaces_schema_name_non_workspace",
            "schema_name",
            unique=True,
            postgresql_where=text("namespace_type <> 'workspace' AND schema_name IS NOT NULL"),
        ),
        Index("idx_namespaces_type", "namespace_type"),
        Index("idx_namespaces_name", "name"),
        Index("idx_namespaces_name_c", literal_column('name COLLATE "C" ASC')),
        Index("idx_namespaces_customer_type", "customer_id", "namespace_type"),
        Index("idx_namespaces_owner_agent_id", "owner_agent_id"),
        Index("idx_namespaces_schema_name", "schema_name"),
        Index("idx_namespaces_scope_id", "row_scope", "namespace_id"),
        Index("idx_namespaces_owner_namespace_id", "owner_namespace_id"),
        Index("idx_namespaces_tool_provider_pod", "namespace_type", "row_scope", text("(metadata ->> 'tool_pod_id')")),
        # the same table a process caches: a consumer's one metadata serves its L1 too
        info={L1_EVICTION_INFO: NamespaceCollection.schema.l1_eviction},
    )


def _declared_alike(existing: Table, group_names_unique: bool) -> Table:
    """the ``groups`` a metadata already holds, refused when it was declared with the other setting.

    :param existing: the table already on the metadata
    :ptype existing: Table
    :param group_names_unique: the setting asked for now
    :ptype group_names_unique: bool
    :return: the table
    :rtype: Table
    :raises ValueError: when its name indexes say the other setting
    """
    if any(index.name in GROUP_NAME_INDEXES for index in existing.indexes) != group_names_unique:
        raise ValueError(
            f"this metadata already declares groups with group_names_unique={not group_names_unique}; it cannot "
            f"also declare it with group_names_unique={group_names_unique}"
        )
    return existing


def _groups_table(metadata: MetaData, group_names_unique: bool) -> Table:
    """``groups`` as the migrations leave it: its name indexes unique, or (names as labels) the live-only indexes by
    name that are not unique, which v001 and v008 build in their place.

    :param metadata: the metadata to register it on
    :ptype metadata: MetaData
    :param group_names_unique: whether a group's name is unique in its scope, as the schema was built
    :ptype group_names_unique: bool
    :return: the table
    :rtype: Table
    :raises ValueError: when the metadata already holds ``groups`` declared with the other setting
    """
    if "groups" in metadata.tables:
        return _declared_alike(metadata.tables["groups"], group_names_unique)
    table = Table(
        "groups",
        metadata,
        Column("row_scope", String(20), nullable=False),
        Column("group_id", PgUUID(as_uuid=True), nullable=False),
        Column("customer_id", PgUUID(as_uuid=True)),
        Column("name", String(255), nullable=False),
        Column("description", Text()),
        Column("date_created", DateTime(timezone=True), nullable=False, server_default=text("now()")),
        Column("date_updated", DateTime(timezone=True), nullable=False, server_default=text("now()")),
        *_stamped("groups", "groups_bucket_epoch"),
        PrimaryKeyConstraint("row_scope", "group_id", name="groups_pkey"),
        UniqueConstraint("group_id", name="uq_groups_group_id"),
        CheckConstraint(_one_of("row_scope", ("platform", "customer")), name="groups_row_scope_check"),
        CheckConstraint("(row_scope = 'platform') = (customer_id IS NULL)", name="groups_row_scope_customer_check"),
        Index(
            "uq_groups_platform_name", "name", unique=True, postgresql_where=text("customer_id IS NULL AND NOT gone")
        ),
        Index(
            "uq_groups_customer_name",
            "customer_id",
            "name",
            unique=True,
            postgresql_where=text("customer_id IS NOT NULL AND NOT gone"),
        ),
        Index("groups_platform_live_by_name", "name", postgresql_where=text("customer_id IS NULL AND NOT gone")),
        Index(
            "groups_customer_live_by_name",
            "customer_id",
            "name",
            "group_id",
            postgresql_where=text("customer_id IS NOT NULL AND NOT gone"),
        ),
        Index("groups_live_by_id", text("group_id ASC"), postgresql_where=text("NOT gone")),
        # the same table a process caches: a consumer's one metadata serves its L1 too
        info={L1_EVICTION_INFO: GroupCollection.schema.l1_eviction},
    )
    # each setting's name indexes are declared above, beside the table, as the walk reads them; the table keeps its
    # setting's pair: the unique ones where names are unique, the live-only ones v001 and v008 build where they are
    # labels
    other = LIVE_LABEL_INDEXES if group_names_unique else GROUP_NAME_INDEXES
    for index in [index for index in table.indexes if index.name in other]:
        table.indexes.discard(index)
    return table


def _group_members_table(metadata: MetaData) -> Table:
    """``group_members`` as the migrations leave it: a member may be a group (v012).

    :param metadata: the metadata to register it on
    :ptype metadata: MetaData
    :return: the table
    :rtype: Table
    """
    if "group_members" in metadata.tables:
        return metadata.tables["group_members"]
    return Table(
        "group_members",
        metadata,
        Column("id", PgUUID(as_uuid=True), nullable=False),
        Column("group_id", PgUUID(as_uuid=True), nullable=False),
        Column("member_type", String(10), nullable=False),
        Column("member_id", PgUUID(as_uuid=True), nullable=False),
        Column("customer_id", PgUUID(as_uuid=True)),
        Column("date_added", DateTime(timezone=True), nullable=False, server_default=text("now()")),
        *_stamped("group_members", "group_members_bucket_epoch"),
        PrimaryKeyConstraint("group_id", "id", name="group_members_pkey"),
        CheckConstraint(_one_of("member_type", ("user", "agent", "group")), name="group_members_member_type_check"),
        ForeignKeyConstraint(["group_id"], ["groups.group_id"], name="group_members_group_fk", ondelete="CASCADE"),
        Index("idx_group_members_group_id", "group_id"),
        Index("idx_group_members_reverse", "member_type", "member_id"),
        Index("group_members_live_by_group", "group_id", "id", postgresql_where=text("NOT gone")),
        # the same table a process caches: a consumer's one metadata serves its L1 too
        info={L1_EVICTION_INFO: GroupMemberCollection.schema.l1_eviction},
    )


def _roles_table(metadata: MetaData) -> Table:
    """``roles`` as the migrations leave it.

    :param metadata: the metadata to register it on
    :ptype metadata: MetaData
    :return: the table
    :rtype: Table
    """
    if "roles" in metadata.tables:
        return metadata.tables["roles"]
    return Table(
        "roles",
        metadata,
        Column("role_id", PgUUID(as_uuid=True), nullable=False),
        Column("name", String(255), nullable=False),
        Column("description", Text(), nullable=False),
        Column("permissions", JSONB(), nullable=False),
        Column("is_builtin", Boolean(), nullable=False, server_default=text("false")),
        Column("customer_id", PgUUID(as_uuid=True)),
        Column("date_created", DateTime(timezone=True), nullable=False, server_default=text("now()")),
        Column("date_updated", DateTime(timezone=True), nullable=False, server_default=text("now()")),
        *_stamped("roles", "roles_bucket_epoch"),
        PrimaryKeyConstraint("role_id", name="roles_pkey"),
        Index("uq_roles_platform_name", "name", unique=True, postgresql_where=text("customer_id IS NULL AND NOT gone")),
        Index(
            "uq_roles_customer_name",
            "customer_id",
            "name",
            unique=True,
            postgresql_where=text("customer_id IS NOT NULL AND NOT gone"),
        ),
        # the same table a process caches: a consumer's one metadata serves its L1 too
        info={L1_EVICTION_INFO: RoleCollection.schema.l1_eviction},
    )


def _role_assignments_table(metadata: MetaData) -> Table:
    """``role_assignments`` as the migrations leave it: a grant may cover a subtree (v012).

    :param metadata: the metadata to register it on
    :ptype metadata: MetaData
    :return: the table
    :rtype: Table
    """
    if "role_assignments" in metadata.tables:
        return metadata.tables["role_assignments"]
    return Table(
        "role_assignments",
        metadata,
        Column("row_scope", String(20), nullable=False),
        Column("assignment_id", PgUUID(as_uuid=True), nullable=False),
        Column("role_id", PgUUID(as_uuid=True), nullable=False),
        Column("group_id", PgUUID(as_uuid=True), nullable=False),
        Column("scope_type", String(16), nullable=False),
        Column("scope_namespace_id", PgUUID(as_uuid=True)),
        Column("scope_namespace_type", String(255)),
        Column("scope_namespace_name", String(255)),
        Column("scope_customer_id", PgUUID(as_uuid=True)),
        Column("granted_by", PgUUID(as_uuid=True)),
        Column("date_granted", DateTime(timezone=True), nullable=False, server_default=text("now()")),
        Column("managed_by", String(64), nullable=False, server_default=text("'manual'")),
        Column("customer_id", PgUUID(as_uuid=True)),
        *_stamped("role_assignments", "role_assignments_bucket_epoch"),
        PrimaryKeyConstraint("row_scope", "assignment_id", name="role_assignments_pkey"),
        UniqueConstraint("assignment_id", name="uq_role_assignments_assignment_id"),
        CheckConstraint(
            _one_of("scope_type", ("namespace", "subtree", "type_customer", "all")),
            name="role_assignments_scope_type_check",
        ),
        CheckConstraint(_SUBTREE_ROOT, name="role_assignments_subtree_root_check"),
        ForeignKeyConstraint(["group_id"], ["groups.group_id"], name="role_assignments_group_fk", ondelete="CASCADE"),
        ForeignKeyConstraint(["role_id"], ["roles.role_id"], name="role_assignments_role_fk", ondelete="RESTRICT"),
        ForeignKeyConstraint(
            ["scope_namespace_id"],
            ["namespaces.namespace_id"],
            name="role_assignments_scope_namespace_fk",
            ondelete="CASCADE",
        ),
        Index("idx_role_assignments_group_scope", "group_id", "scope_type"),
        Index(
            "idx_role_assignments_scope_namespace",
            "scope_namespace_id",
            postgresql_where=text("scope_namespace_id IS NOT NULL"),
        ),
        Index(
            "idx_role_assignments_scope_type_customer",
            "scope_customer_id",
            "scope_namespace_type",
            postgresql_where=text("scope_type = 'type_customer'"),
        ),
        Index(
            "uq_role_assignments_namespace_grant",
            "group_id",
            "role_id",
            "scope_namespace_id",
            "managed_by",
            unique=True,
            postgresql_where=text("scope_type = 'namespace'"),
        ),
        Index(
            "uq_role_assignments_all_grant",
            "group_id",
            "role_id",
            "managed_by",
            unique=True,
            postgresql_where=text("scope_type = 'all'"),
        ),
        Index("role_assignments_page_by_scope_type", text("scope_type ASC"), "assignment_id"),
        Index("role_assignments_page_by_role_scope_type", "role_id", "scope_type", "assignment_id"),
        Index("role_assignments_live_by_id", text("assignment_id ASC"), postgresql_where=text("NOT gone")),
        Index("role_assignments_live_by_granter", "granted_by", "assignment_id", postgresql_where=text("NOT gone")),
        # the same table a process caches: a consumer's one metadata serves its L1 too
        info={L1_EVICTION_INFO: RoleAssignmentCollection.schema.l1_eviction},
    )


def register_acl_tables(metadata: MetaData, *, group_names_unique: bool = True) -> dict[str, Table]:
    """register the five access tables on ``metadata`` as the migrations leave them, and return them by name.

    Idempotent with the same setting: a table already on ``metadata`` comes back as it is. A metadata holds one table a
    name, so a consumer registers these or the L1 mirror (:func:`~threetears.agent.acl.tables.register_rbac_l1_tables`)
    on any one metadata, never both.

    It declares the process's ``groups`` setting too (:func:`~threetears.agent.acl.collections.declare_group_names`),
    and no key: the keys a keyset read of ``groups`` may hold come only from the schema's catalog
    (:func:`~threetears.agent.acl.collections.declare_group_keys_from_the_catalog`, which a migration run ends with
    and a process serving without migrating calls at start-up), and a catalog read of a schema built the other way
    from this metadata refuses. A refused call changes neither the metadata nor the process's declarations.

    :param metadata: the metadata to register them on
    :ptype metadata: MetaData
    :param group_names_unique: as the schema was built (:func:`threetears.agent.acl.migrations.register`): False
        declares ``groups`` without ``uq_groups_platform_name`` and ``uq_groups_customer_name``, which those migrations
        then never create, and with the live-only indexes by name they build in their place
    :ptype group_names_unique: bool
    :return: table name to table, in the order they are created, each before any table whose foreign key names it
    :rtype: dict[str, Table]
    :raises ValueError: when ``metadata`` already holds ``groups`` declared with the other setting, or this process
        already declared ``groups`` with the other setting
    """
    # both refusals before anything changes: the metadata's groups, then the process's declaration, then the tables
    if "groups" in metadata.tables:
        _declared_alike(metadata.tables["groups"], group_names_unique)
    # the setting alone: the keys come only from the catalog (declare_group_keys_from_the_catalog), which refuses a
    # schema built the other way
    declare_group_names(group_names_unique)
    tables = (
        _namespaces_table(metadata),
        _groups_table(metadata, group_names_unique),
        _group_members_table(metadata),
        _roles_table(metadata),
        _role_assignments_table(metadata),
    )
    return {table.name: table for table in tables}
