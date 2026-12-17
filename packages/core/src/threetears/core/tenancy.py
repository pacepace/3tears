"""which tenant a table's change records belong to, so a pod reads only its own tenants' changes.

The epoch change log (``{ns}-epoch-changes``) keys every record by tenant first, then table:
``{tenant}.{table}.e``. A pod's grant names its own tenants' keys (its agent's schema whole, ``s-agent_<hex>.>``;
for a tool pod that owns a provider space, that space's schema whole, ``s-ns_<hex>.>``; and the platform tables
its role already reads for its customer and for ``_all``), so it reads only the records of the rows it may read,
whose values (``ChangedRow.value``) are then no more readable than the collections bucket's. A tool pod's own
space is read as ``PodTenants(schema=<its ns_<hex>>)``, which its host names through
``ToolServerBootstrap.collection_tenants``; the SDK's provider pod takes the schema from the hub's handshake
reply (``schema_name``, from the hub of 2026-11-20 on; an older hub names none). A pod that owns two or more spaces has no one schema to read as, so it
runs as ``PodTenants()`` (a documented limit: its own tables have no readable generation).
Platform services (the hub, the registry, the gateway) read every tenant through the wildcard
``*.{table}.e``.

**A table declares its tenancy** (:attr:`BaseCollection.tenancy`, or ``TableSchema.tenancy``), never
guessed:

- :data:`TENANT_BY_SCHEMA`: an agent-schema table: the tenant is the schema the row lives in;
- :func:`tenant_column`: a platform table with a tenant column (the customer an RLS policy names): the
  tenant is that column's value. The column joins the class's invalidation columns, so every record and
  note carries it;
- :func:`no_tenant`: a platform-wide table, with the reason: one ``_all`` key every follower reads.

A class that declares none is :data:`TENANCY_UNDECLARED`: its records go on ``_all``, which is correct
for every follower but isolates nothing; the collection census fails on it. A whole-table change (a
truncate, a file load) or one whose keys are unknown carries no row: in an agent schema it belongs to that
schema alone and goes under its ``s-`` key, named by the writer that knows the schema; on a platform table
it spans customers and goes on ``_all``.

**A pod reads by each table's declaration** (:class:`PodTenants`): a schema table under its own schema's key
only, a platform table under its customer's key and ``_all``, so the keys it reads are exactly the keys its
grant names, with no second table list to drift from the declarations. A table it cannot read (no key for its
tenants, or a key the broker refuses) is a wiring error, not an outage:
:class:`~threetears.core.exceptions.ChangeLogKeyRefusedError`, remembered by the reader and said at ERROR.

**Detection is unchanged.** A follower walks each key it may read after its one mark per table, merged by
the log's sequence; the token is still the log's global sequence. An interior record of a live log cannot
disappear (the stream denies deletes and refuses a full append), so a lost record is detected per key the
way it was per table: by the log's first sequence (``aged_out``) and its incarnation.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final, Literal

if TYPE_CHECKING:
    from threetears.core.collections.epoch_change import ChangedRow

__all__ = [
    "ALL_TENANTS",
    "PodTenants",
    "TENANCY_UNDECLARED",
    "TENANT_BY_SCHEMA",
    "Tenancy",
    "column_tenant_sql",
    "epoch_change_filter",
    "epoch_change_key",
    "no_tenant",
    "owner_reads",
    "record_tenant",
    "rows_with_tenants",
    "schema_tenant",
    "tenant_column",
    "value_tenant",
]

#: the tenant every follower of a table reads: platform-wide tables, whole-table and keys-unknown changes
ALL_TENANTS: Final = "_all"

#: a tenant token: one subject token the grants can name
_TOKEN: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9_-]{1,62}$")

#: a table as the key's middle: subject tokens of identifier characters
_TABLE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9_-]+(\.[A-Za-z0-9_-]+)*$")

#: the token that ends every record key, so a grant on ``{tenant}.{table}.>`` names exactly one table
_SUFFIX: Final = "e"

#: the digest length a token that cannot be a subject token is replaced by
_DIGEST: Final = 24


@dataclass(frozen=True, slots=True)
class Tenancy:
    """how a table's change records are partitioned by tenant.

    :ivar kind: ``schema``, ``column``, ``none`` or ``undeclared``
    :ivar column: the tenant column, for ``column``
    :ivar reason: why the table has no tenant, for ``none``
    """

    kind: Literal["schema", "column", "none", "undeclared"]
    column: str | None = None
    reason: str | None = None

    def __post_init__(self) -> None:
        """refuse a declaration missing what it needs.

        :return: nothing
        :rtype: None
        :raises ValueError: a column tenancy without a column, or a ``none`` without a reason
        """
        if self.kind == "column" and (not self.column or not _TABLE.match(self.column)):
            raise ValueError(f"a column tenancy names its tenant column; got {self.column!r}")
        if self.kind == "none" and (not isinstance(self.reason, str) or not self.reason.strip()):
            raise ValueError("no_tenant needs a reason: say why this table's changes are platform-wide")


#: an agent-schema table: the tenant is the schema the row lives in
TENANT_BY_SCHEMA: Final = Tenancy("schema")

#: a table that declares no tenancy: its records go on ``_all``, and the census lists it
TENANCY_UNDECLARED: Final = Tenancy("undeclared")


def tenant_column(column: str) -> Tenancy:
    """a platform table whose tenant is ``column``'s value (the customer an RLS policy names).

    :param column: the tenant column
    :ptype column: str
    :return: the declaration
    :rtype: Tenancy
    """
    return Tenancy("column", column=column)


def no_tenant(reason: str) -> Tenancy:
    """a platform-wide table: every follower of it reads its one ``_all`` key.

    :param reason: why its changes belong to no tenant
    :ptype reason: str
    :return: the declaration
    :rtype: Tenancy
    """
    return Tenancy("none", reason=reason)


def _token(prefix: str, value: str) -> str:
    """``{prefix}-{value}`` when that is one subject token, otherwise ``h-`` and a digest of ``value``.

    The same rule the change-note trigger used until the ring retired, so a restored record's tenant and a written
    record's agree.

    :param prefix: the token's kind
    :ptype prefix: str
    :param value: the schema or column value
    :ptype value: str
    :return: the token
    :rtype: str
    """
    token = f"{prefix}-{value}"
    if _TOKEN.match(token):
        return token
    return f"h-{hashlib.sha256(value.encode()).hexdigest()[:_DIGEST]}"


def column_tenant_sql(column: str, row: str = "t") -> str:
    """the SQL of a row's tenant token by its tenant column's value, as :func:`value_tenant` derives it (the same rule
    as :func:`_token`): ``v-`` and the value when that is one subject token, otherwise ``h-`` and a digest of it;
    ``NULL`` for a ``NULL`` value. For a read that keeps a column-tenancy table's rows to one tenant's, or names each
    row's tenant (a restore's records, :mod:`threetears.core.collections.epoch_reads`).

    :param column: the tenant column, a TRUSTED identifier
    :ptype column: str
    :param row: the row's alias in the statement
    :ptype row: str
    :return: the expression
    :rtype: str
    """
    value = f'{row}."{column.replace(chr(34), chr(34) * 2)}"::text'
    return (
        f"(CASE WHEN {value} IS NULL THEN NULL WHEN ('v-' || {value}) ~ '{_TOKEN.pattern}' "
        f"THEN 'v-' || {value} ELSE 'h-' || left(encode(sha256(convert_to({value}, 'UTF8')), 'hex'), "
        f"{_DIGEST}) END)"
    )


def schema_tenant(schema: str) -> str:
    """the tenant of a row in ``schema`` (an agent's namespace schema).

    :param schema: the schema
    :ptype schema: str
    :return: the tenant token
    :rtype: str
    """
    return _token("s", schema)


def value_tenant(value: str) -> str:
    """the tenant of a row whose tenant column holds ``value`` (as text).

    :param value: the column's value
    :ptype value: str
    :return: the tenant token
    :rtype: str
    """
    return _token("v", value)


def record_tenant(schema: str | None, tenancy: Tenancy, value: str | None = None) -> str | None:
    """the change-log tenant a change of a table of ``tenancy`` kept in ``schema`` goes under, ``None`` for ``_all``:
    THE one rule. Every writer of a record (a live commit, a lost write's recovery, a log restore) and every reader
    (:meth:`PodTenants.keys_for`, so :func:`owner_reads`) derives a key by it, so one change is one record under the
    key its owner's reader reads.

    - a schema table (:data:`TENANT_BY_SCHEMA`): ``s-{schema}``, wherever the schema is; ``None`` when no schema is
      named (a writer refuses that itself, ``SchemaTenantUnknownError``: never ``_all``, where none of its pods read);
    - a column table (:func:`tenant_column`): ``v-{value}`` for a row whose tenant column holds ``value``; ``_all``
      for a change of no one row (a reset, keys unknown) or a ``NULL`` value;
    - every other table (:func:`no_tenant`, :data:`TENANCY_UNDECLARED`): ``_all``, in whichever schema it lives. A
      table that declares no tenancy in a pod's own schema is read by its owner under ``_all``
      (``PodTenants(schema=...).keys_for``), so its records go there, never under the schema's ``s-`` key.

    The SQL twin of the column branch is :func:`column_tenant_sql` (a read naming each row's tenant).

    :param schema: the schema the table is kept in
    :ptype schema: str | None
    :param tenancy: the table's declaration
    :ptype tenancy: Tenancy
    :param value: a column table's row's tenant column value (as text), ``None`` for a change of no one row
    :ptype value: str | None
    :return: the tenant token, ``None`` for ``_all``
    :rtype: str | None
    """
    if tenancy.kind == "schema":
        return None if schema is None else schema_tenant(schema)
    if tenancy.kind == "column" and value is not None:
        return value_tenant(value)
    return None


@dataclass(frozen=True, slots=True)
class PodTenants:
    """the tenants an agent or tool pod reads in the change log: the only shape a pod's reader takes.

    Which keys a table is read under follows the table's declared tenancy (:meth:`keys_for`), the same
    declaration its writer keys the records by and its host builds the pod's grant from.

    :ivar schema: the namespace schema the pod reads as its own (an agent's ``agent_<hex>``; a tool pod's own
        provider space's ``ns_<hex>``, :func:`threetears.core.namespaces.build_namespace_schema_name`; for a tool
        pod's owner stack, the owning agent's), or ``None`` when it reads no schema table
    :ivar customer: the customer the pod belongs to, or ``None`` for a pod of no one customer (it reads a
        platform table's ``_all`` records only)
    """

    schema: str | None = None
    customer: str | None = None

    def keys_for(self, tenancy: Tenancy) -> tuple[str, ...]:
        """the tenants a table of ``tenancy`` is read under.

        :param tenancy: the table's declaration
        :ptype tenancy: Tenancy
        :return: the tenant tokens: ``s-{schema}`` for a schema table; ``v-{customer}`` and ``_all`` for a
            table with a tenant column; ``_all`` for every other
        :rtype: tuple[str, ...]
        :raises ValueError: for a schema table, when the pod reads no schema of its own
        """
        if tenancy.kind == "schema" and self.schema is None:
            raise ValueError("a pod that reads no schema of its own reads no schema table's records")
        # the one rule (record_tenant): the key a change of the pod's own schema's table goes under, and for a column
        # table its customer's rows' key beside _all, where a change of no one customer goes
        own = record_tenant(self.schema, tenancy) or ALL_TENANTS
        if tenancy.kind == "column" and self.customer is not None:
            return (record_tenant(self.schema, tenancy, self.customer) or ALL_TENANTS, own)
        return (own,)


def owner_reads(schema: str | None, tenancy: Tenancy, tenant: str | None) -> bool:
    """whether the owner of a table of ``tenancy`` kept in ``schema`` reads its change records under ``tenant``: the
    one key rule for an owed delta file (``EpochChange.delta_file_owed``), which only the table's owner writes, and only
    from a record its own reader finds. A record naming one under any other key names a file nobody writes, and every
    platform reader of ``*.{table}.e`` would wait on it for ever.

    The owner is the pod that owns the schema, read as ``PodTenants(schema=schema)`` (an agent's owner stack, a tool
    pod's own space), so this is that reader's own :meth:`PodTenants.keys_for`: ``s-{schema}`` for a schema table,
    ``_all`` for every other (a column table's owner names no customer). A schema table with no schema named has no
    owner's key.

    :param schema: the schema the table is kept in (the owner's space)
    :ptype schema: str | None
    :param tenancy: the table's declaration
    :ptype tenancy: Tenancy
    :param tenant: the record's tenant, ``None`` for ``_all``
    :ptype tenant: str | None
    :return: whether the owner's reader reads that key
    :rtype: bool
    """
    if tenancy.kind == "schema" and schema is None:
        return False
    return (tenant or ALL_TENANTS) in PodTenants(schema=schema).keys_for(tenancy)


def _row_tenant(tenancy: Tenancy, columns: Mapping[str, str | None] | None) -> str | None:
    """the tenant of one changed row, from its invalidation columns; ``None`` when it is ``_all``'s.

    A schema tenancy is named by whoever knows the row's schema (the writer that ran the statement),
    never from the row: ``None`` here.

    :param tenancy: the table's declaration
    :ptype tenancy: Tenancy
    :param columns: the row's invalidation columns
    :ptype columns: Mapping[str, str | None] | None
    :return: the tenant token, or ``None``
    :rtype: str | None
    """
    if tenancy.kind != "column" or tenancy.column is None or not columns:
        return None
    value = columns.get(tenancy.column)
    return record_tenant(None, tenancy, None if value is None else str(value))


def _table_segment(table: str) -> str:
    """the table as the key's middle: verbatim when it is subject tokens, otherwise a digest.

    :param table: the table
    :ptype table: str
    :return: the segment
    :rtype: str
    """
    if _TABLE.match(table):
        return table
    return f"d-{hashlib.sha256(table.encode()).hexdigest()[:_DIGEST]}"


def epoch_change_key(table: str, tenant: str | None) -> str:
    """the change-log key a record of ``table`` for ``tenant`` is appended under.

    :param table: the table
    :ptype table: str
    :param tenant: the tenant token; ``None`` for ``_all``
    :ptype tenant: str | None
    :return: ``{tenant}.{table}.e``
    :rtype: str
    :raises ValueError: when ``tenant`` is not a subject token
    """
    owner = tenant or ALL_TENANTS
    if not _TOKEN.match(owner):
        raise ValueError(f"a tenant is one subject token of {_TOKEN.pattern}; got {owner!r}")
    return f"{owner}.{_table_segment(table)}.{_SUFFIX}"


def epoch_change_filter(table: str) -> str:
    """the subject filter of every tenant's records of ``table``, for a platform reader.

    :param table: the table
    :ptype table: str
    :return: ``*.{table}.e``
    :rtype: str
    """
    return f"*.{_table_segment(table)}.{_SUFFIX}"


def rows_with_tenants(tenancy: Tenancy, rows: Sequence[ChangedRow] | None) -> Sequence[ChangedRow] | None:
    """``rows`` with each row's tenant named from ``tenancy``'s tenant column.

    A row whose tenant its writer already named keeps it (a schema tenancy, named by whoever ran the
    statement in that schema); a whole-table change has no rows, and goes on ``_all``.

    :param tenancy: the table's declaration
    :ptype tenancy: Tenancy
    :param rows: the rows, or ``None`` for the whole table
    :ptype rows: Sequence[ChangedRow] | None
    :return: the rows, each with its tenant
    :rtype: Sequence[ChangedRow] | None
    """
    if rows is None or tenancy.kind != "column":
        return rows
    return [
        row if row.tenant is not None else row.model_copy(update={"tenant": _row_tenant(tenancy, row.columns)})
        for row in rows
    ]
