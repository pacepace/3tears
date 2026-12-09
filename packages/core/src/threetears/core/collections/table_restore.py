"""a lost change log rebuilt from the tables themselves: ONE keys-unknown record a table changed since X, its resets
and its deleted runs.

Append-only L3 (``design-append-only-l3.md``, decision 3, Pace 2026-11-25): every version of a versioned table
(:func:`~threetears.core.ddl.row_epoch.row_versions`) and every row of a stamped one carries its write's epoch, a hybrid
logical clock stamp, so "what changed since epoch X" is answered by the table itself. A keeper's mark of the log
(position P at time T) vouches that every record appended after P carries stamps at or above X = (T - M) << 15
(:func:`~threetears.core.ddl.row_epoch.restore_floor`).

**One record a table, never its keys.** A restore that named every version's key put 37.09 MiB of a 64 MiB log back
at real size. :class:`ChangedTableRecords`
appends, per table changed since X, its newest reset, its runs deleted since then, and one record of keys unknown whose
``noted_between`` brackets what was written; a follower resolves the keys from the table's own epoch range
(:func:`~threetears.core.collections.epoch_reads.epoch_keys_page`, through the indexes below). No version is read.

**Which tables, from the catalog.** The keeper runs in the hub, which imports no consumer's table classes. Each
versioned table's ``(scope, epoch)`` index carries the table's restore declaration as its comment
(:func:`~threetears.core.ddl.row_epoch.restore_declaration`, written by ``TableSchema.create_statements``): the scope
column, the key, the scope epochs table and prefix, the tenancy. :func:`restored_tables` reads them in one catalog
statement.

**Whether a versioned table changed, from ScopeEpochs.** Never by scanning a data table: a stamped write records its
highest stamp as ``last_epoch`` on every scope it touched (``ScopeEpochs``' "Newest-wins across writers"), so the scopes
holding a version stamped at X or later are exactly those whose ``last_epoch`` is at or above X, read through the epochs
table's ``last_epoch`` index (:func:`changed_scopes`). A scope epochs scope names a table's scope as ``scope_prefix +
value`` (reports: ``state:VA`` for ``join_state_code = 'VA'``); a scope of another prefix (a race) names none of this
table's. The writer's contract this rests on: a write of a row of scope value ``v`` touches ``scope_prefix + v``. A run
marker (:mod:`~threetears.core.ddl.run_markers`) of a changed scope comes back as the whole-table record of its prefix
(:func:`run_marker_changes`), read by its own key ``(table_name, scope)``.

**Whether a stamped table changed, a bucket at a time.** A stamped table (``ROW_STAMPED``: one row a key, updated in
place, its epoch risen on every write) keeps no versions and no scope. Its ``(bucket, epoch)`` index carries a stamped
declaration (:func:`~threetears.core.ddl.row_epoch.stamped_restore_declaration`); the bucket is a stored column the
database derives from the key's hash, one of :data:`~threetears.core.ddl.row_epoch.RESTORE_BUCKETS`. The restore probes
each bucket's ``epoch >= X`` range of that index for one row, gone rows (deletes) among them, and, for a table a write
moves (``TableSchema.moveable``, :mod:`~threetears.core.ddl.tenant_moves`), each bucket's moves since X by the moves
table's key: a fixed count of statements a table, whatever was written.

**A table reset is heard whole.** A ``TRUNCATE`` leaves no row, so whatever resets a table that carries an epoch writes
its reset marker into the run-marker table first (:func:`~threetears.core.ddl.run_markers.table_reset_marker_sql`), at
the reset's epoch. Each table's newest reset since X is read by its key (:func:`table_resets`) and comes back as the
whole table, a reset (:data:`~threetears.core.collections.epoch_change.RESET_REASON`): every follower clears it.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Final

from threetears.core.collections.epoch_change import RESET_REASON, epoch_change_body
from threetears.core.collections.noted_change import NotedChange
from threetears.core.collections.scope_epochs import changed_scopes
from threetears.core.ddl.row_epoch import (
    _CLOCK_SKEW_MS,
    EPOCH_COLUMN,
    RESTORE_DECLARATION_MARK,
    epoch_wall_ms,
    invalidation_columns_of,
)
from threetears.core.ddl.run_markers import RUN_MARKERS_TABLE, TABLE_RESET_SCOPE
from threetears.core.ddl.tenant_moves import key_text_sql
from threetears.core.keyed import AnyOf, Fragment, Sort, keyset_page, keyset_rows
from threetears.core.sql_fragments import quote_identifier
from threetears.core.tenancy import Tenancy, column_tenant_sql, record_tenant
from threetears.observe import get_logger

__all__ = [
    "ChangedTableRecords",
    "RestoredTable",
    "StampedTable",
    "VersionedTable",
    "changed_scopes",
    "key_term",
    "restored_tables",
    "run_marker_changes",
    "table_resets",
]

log = get_logger(__name__)

#: what a run marker's prefix joins its values with (:mod:`~threetears.core.ddl.run_markers`)
_PREFIX_SEPARATOR: Final = "\x1f"


#: every versioned table the database holds, by the restore declaration its (scope, epoch) index carries as its
#: comment; and whether its schema holds the run-marker table. A catalog read, its size the declared indexes
_VERSIONED_TABLES_SQL: Final = f"""
SELECT n.nspname::text AS table_schema, c.relname::text AS table_name, d.description AS declared,
       to_regclass(quote_ident(n.nspname) || '.{RUN_MARKERS_TABLE}') IS NOT NULL AS run_markers
FROM pg_description d
JOIN pg_index i ON i.indexrelid = d.objoid
JOIN pg_class c ON c.oid = i.indrelid
JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE d.classoid = 'pg_class'::regclass AND d.objsubid = 0 AND d.description LIKE $1
ORDER BY 1, 2
"""


@dataclass(frozen=True, slots=True)
class VersionedTable:
    """one versioned table as its restore declaration names it.

    :ivar schema: its schema
    :ivar table: its name
    :ivar scope: the scope column its (scope, epoch) index leads with
    :ivar keys: its primary key's columns, in order
    :ivar instants: those of them spelled as their UTC text
    :ivar epochs: the scope epochs table of its schema
    :ivar scope_prefix: how that table names one of its scopes
    :ivar tenancy: its tenancy
    :ivar run_markers: whether its schema holds the run-marker table
    :ivar columns: its declared invalidation columns, the tenant column of a column tenancy among them
    """

    schema: str
    table: str
    scope: str
    keys: tuple[str, ...]
    instants: frozenset[str]
    epochs: str
    scope_prefix: str
    tenancy: Tenancy
    run_markers: bool
    columns: tuple[str, ...] = ()

    @property
    def relation(self) -> str:
        """the table as the keyed helpers name it, ``schema.table``.

        :return: it
        :rtype: str
        """
        return f"{self.schema}.{self.table}"


@dataclass(frozen=True, slots=True)
class StampedTable:
    """one stamped table as its restore declaration names it.

    :ivar schema: its schema
    :ivar table: its name
    :ivar bucket: the bucket column its (bucket, epoch) index leads with
    :ivar buckets: how many buckets: the values ``0`` to ``buckets - 1``
    :ivar keys: its primary key's columns, in order
    :ivar instants: those of them spelled as their UTC text
    :ivar tenancy: its tenancy
    :ivar moveable: the columns a write may move its rows between tenants by (``TableSchema.moveable``)
    :ivar columns: its declared invalidation columns, the tenant column of a column tenancy among them
    :ivar run_markers: whether its schema holds the run-marker table (its reset markers)
    """

    schema: str
    table: str
    bucket: str
    buckets: int
    keys: tuple[str, ...]
    instants: frozenset[str]
    tenancy: Tenancy
    moveable: tuple[str, ...] = ()
    columns: tuple[str, ...] = ()
    run_markers: bool = False

    @property
    def moved_columns(self) -> tuple[str, ...]:
        """its moveable columns a record names: its invalidation columns a write may change in place, whose moves a
        restore reads back with the value a row left (none when no record names a moveable column: a key alone, on
        ``_all`` or its tenant, is what every follower of it hears).

        :return: the columns, in declared order
        :rtype: tuple[str, ...]
        """
        return tuple(column for column in self.columns if column in self.moveable)

    @property
    def relation(self) -> str:
        """the table as the keyed helpers name it, ``schema.table``.

        :return: it
        :rtype: str
        """
        return f"{self.schema}.{self.table}"


#: a table a restore reads: versioned, a scope at a time; or stamped, a bucket at a time
RestoredTable = VersionedTable | StampedTable


def _tenancy(value: dict[str, Any]) -> Tenancy:
    """the tenancy a restore declaration names; a table of no tenant (none, undeclared) is restored on ``_all``, as its
    change notes were.

    :param value: the declaration
    :ptype value: dict[str, Any]
    :return: the tenancy
    :rtype: Tenancy
    """
    kind = str(value["tenancy"])
    column = value.get("tenant_column")
    if kind == "column":
        return Tenancy("column", str(column))
    return Tenancy("schema") if kind == "schema" else Tenancy("undeclared")


def _declared(schema: str, table: str, text: str, run_markers: bool) -> RestoredTable:
    """the table a restore declaration names.

    :param schema: the table's schema
    :ptype schema: str
    :param table: its name
    :ptype table: str
    :param text: its index's comment
    :ptype text: str
    :param run_markers: whether its schema holds the run-marker table
    :ptype run_markers: bool
    :return: the table
    :rtype: RestoredTable
    :raises ValueError: when the comment is not a restore declaration
    """
    value = json.loads(text)
    if not isinstance(value, dict) or value.get(RESTORE_DECLARATION_MARK) != 1:
        raise ValueError(f"{schema}.{table}'s restore index names no restore declaration: {text!r}")
    tenancy = _tenancy(value)
    columns = invalidation_columns_of(value)
    if value.get("kind") == "stamped":
        return StampedTable(
            schema=schema,
            table=table,
            bucket=str(value["bucket"]),
            buckets=int(value["buckets"]),
            keys=tuple(str(key) for key in value["keys"]),
            instants=frozenset(str(key) for key in value["instants"]),
            tenancy=tenancy,
            moveable=tuple(str(column) for column in value.get("moveable", ())),
            columns=columns,
            run_markers=run_markers,
        )
    return VersionedTable(
        schema=schema,
        table=table,
        scope=str(value["scope"]),
        keys=tuple(str(key) for key in value["keys"]),
        instants=frozenset(str(key) for key in value["instants"]),
        epochs=str(value["epochs"]),
        scope_prefix=str(value["scope_prefix"]),
        tenancy=tenancy,
        run_markers=run_markers,
        columns=columns,
    )


async def restored_tables(pool: Any) -> list[RestoredTable]:
    """every versioned and stamped table the database holds, from the restore declarations of their restore indexes
    (a versioned table's (scope, epoch), a stamped table's (bucket, epoch)): one catalog statement.

    :param pool: the keeper's L3 pool
    :ptype pool: Any
    :return: the tables, in schema and name order
    :rtype: list[RestoredTable]
    """
    rows = await pool.fetch(_VERSIONED_TABLES_SQL, f'{{"{RESTORE_DECLARATION_MARK}":%')
    return [
        _declared(str(row["table_schema"]), str(row["table_name"]), str(row["declared"]), bool(row["run_markers"]))
        for row in rows
    ]


def _literal(text: str) -> str:
    """``text`` as a SQL string literal.

    :param text: a TRUSTED name (a table's, a tenant token)
    :ptype text: str
    :return: the literal
    :rtype: str
    """
    return "'" + text.replace("'", "''") + "'"


def key_term(table: RestoredTable, column: str) -> str:
    """a key column of a row as a record spells it: its text, a ``timestamptz`` as its UTC instant.

    :param table: the table
    :ptype table: RestoredTable
    :param column: the column
    :ptype column: str
    :return: the expression
    :rtype: str
    """
    # the moves table's keys are spelled by the same function, so a move's key is the row's (tenant_moves)
    return key_text_sql(column, instant=column in table.instants)


def column_value_sql(table: RestoredTable, column: str) -> str:
    """an invalidation column of a row as a record names it, its text.

    :param table: the table
    :ptype table: RestoredTable
    :param column: the column
    :ptype column: str
    :return: the expression
    :rtype: str
    """
    return f"t.{quote_identifier(column)}::text"


def tenant_value_sql(table: RestoredTable) -> str:
    """a row's tenant token as a record names it (:mod:`threetears.core.tenancy`): its schema's, its tenant column's,
    or ``NULL`` (``_all``).

    :param table: the table
    :ptype table: RestoredTable
    :return: the expression
    :rtype: str
    """
    tenancy = table.tenancy
    if tenancy.kind == "column":
        # record_tenant's column branch, row by row: its SQL twin
        return column_tenant_sql(str(tenancy.column))
    tenant = record_tenant(table.schema, tenancy)
    return "NULL::text" if tenant is None else f"{_literal(tenant)}::text"


def moved_tenant_sql(table: StampedTable) -> str:
    """a moves row's tenant token as a record names it: the tenant the move left (its ``tenant``) for a column tenancy,
    else the table's own (:func:`tenant_value_sql`).

    :param table: the moved table
    :ptype table: StampedTable
    :return: the expression, over the moves row ``t``
    :rtype: str
    """
    if table.tenancy.kind == "column":
        return 't."tenant"'
    return tenant_value_sql(table)


def moves_relation(table: StampedTable) -> str:
    """the moves table of ``table``'s schema, as the keyed helpers name it.

    :param table: the moved table
    :ptype table: StampedTable
    :return: ``schema.threetears_tenant_moves``
    :rtype: str
    """
    # spelled here, not by TENANT_MOVES_TABLE: the no-whole-reads walk reads the relation this answers from its own
    # text, and judges each read of it by the moves table's declared key (test_run_markers_schema holds them equal)
    return f"{table.schema}.threetears_tenant_moves"


def _whole_tenant(table: RestoredTable) -> str | None:
    """the tenant a change of all of ``table`` is heard under: its schema's, or ``_all`` (``None``) for a column tenancy
    (every tenant's) and an undeclared one. The one rule (:func:`~threetears.core.tenancy.record_tenant`), for a change
    of no one row, so the key is the one its owner's reader reads.

    :param table: the table
    :ptype table: RestoredTable
    :return: the tenant token
    :rtype: str | None
    """
    return record_tenant(table.schema, table.tenancy)


async def _newest_reset(pool: Any, table: RestoredTable, floor: int, ceiling: int | None = None) -> int | None:
    """the epoch of ``table``'s NEWEST reset marker at ``floor`` or later (to ``ceiling``, when named), read by the
    run-marker table's key ``(table_name, scope)`` backwards: one row. The newest, because a reset voids every version
    and every older reset before it (each follower already reloads on it), so a restore reads the table's
    changes from it, never from an older one.

    :param pool: the keeper's L3 pool
    :ptype pool: Any
    :param table: the table
    :ptype table: RestoredTable
    :param floor: the lowest epoch read
    :ptype floor: int
    :param ceiling: the highest epoch read; ``None`` for every one from ``floor`` on (a restore's)
    :ptype ceiling: int | None
    :return: the epoch, or ``None`` when the range holds no reset
    :rtype: int | None
    """
    if not table.run_markers:
        return None
    bounds = [Fragment('t."epoch" >= $1', (floor,))]
    if ceiling is not None:
        bounds.append(Fragment('t."epoch" <= $1', (ceiling,)))
    # a reset's prefix is always empty (table_reset_marker_sql), so the key's range backwards is newest first
    found = await keyset_page(
        pool,
        f"{table.schema}.{RUN_MARKERS_TABLE}",
        columns=("prefix", "epoch"),
        by={"table_name": table.table, "scope": TABLE_RESET_SCOPE},
        order=[Sort("prefix", descending=True), Sort("epoch", cast="bigint", descending=True)],
        limit=1,
        where=bounds,
    )
    return int(found.rows[0]["epoch"]) if found.rows else None


def _reset_change(table: RestoredTable, floor: int) -> NotedChange:
    """``table`` reset: ONE whole-table change, a reset, under the table's tenant.

    :param table: the table
    :ptype table: RestoredTable
    :param floor: X, named as the change's ``s_min``
    :ptype floor: int
    :return: the change
    :rtype: NotedChange
    """
    return NotedChange(
        table=table.table,
        tenant=_whole_tenant(table),
        whole_table=True,
        reason=RESET_REASON,
        s_min=floor,
        declared=table,
    )


async def table_resets(pool: Any, table: RestoredTable, floor: int, ceiling: int | None = None) -> list[NotedChange]:
    """``table`` reset (emptied by a ``TRUNCATE``) at ``floor`` or later (to ``ceiling``, when named): its newest reset
    marker (:func:`~threetears.core.ddl.run_markers.table_reset_marker_sql`), read by the run-marker table's key
    ``(table_name, scope)``, as ONE whole-table change, a reset, under the table's tenant (``_all`` for a column
    tenancy, whose every tenant it clears).

    :param pool: the keeper's L3 pool
    :ptype pool: Any
    :param table: the table
    :ptype table: RestoredTable
    :param floor: X, named as the change's ``s_min``
    :ptype floor: int
    :param ceiling: the highest epoch read; ``None`` for every one from ``floor`` on (a restore's)
    :ptype ceiling: int | None
    :return: the change, or none
    :rtype: list[NotedChange]
    """
    if await _newest_reset(pool, table, floor, ceiling) is None:
        return []
    return [_reset_change(table, floor)]


async def run_marker_changes(
    pool: Any, table: VersionedTable, values: Sequence[str], floor: int, ceiling: int | None = None
) -> list[NotedChange]:
    """the runs of ``table`` deleted at ``floor`` or later (to ``ceiling``, when named) in the scopes ``values``, as
    whole-table changes of their prefixes, one per tenant: read by the run-marker table's key ``(table_name, scope)``.

    :param pool: the keeper's L3 pool
    :ptype pool: Any
    :param table: the table
    :ptype table: VersionedTable
    :param values: the scopes' values
    :ptype values: Sequence[str]
    :param floor: X, named as the changes' ``s_min``
    :ptype floor: int
    :param ceiling: the highest epoch read; ``None`` for every one from ``floor`` on (a restore's)
    :ptype ceiling: int | None
    :return: the changes
    :rtype: list[NotedChange]
    """
    if not table.run_markers or not values:
        return []
    bounds = [Fragment('t."epoch" >= $1', (floor,))]
    if ceiling is not None:
        bounds.append(Fragment('t."epoch" <= $1', (ceiling,)))
    rows = await keyset_rows(
        pool,
        f"{table.schema}.{RUN_MARKERS_TABLE}",
        columns=("scope", "prefix", "epoch"),
        by={"table_name": table.table, "scope": AnyOf(list(values))},
        order=[Sort("scope"), Sort("prefix"), Sort("epoch", cast="bigint")],
        where=bounds,
    )
    tenancy = table.tenancy
    # function-local: each tenant's prefixes, each onto its newest marker's epoch read (the one L3 hides by)
    prefixes: dict[str | None, dict[tuple[tuple[str, str], ...], int]] = {}
    for row in rows:
        parts = str(row["prefix"]).split(_PREFIX_SEPARATOR)
        named = dict(zip(table.keys, parts, strict=False))
        # a column table's run names its tenant when its prefix holds the tenant column; else it is no one row's
        tenant = record_tenant(table.schema, tenancy, named.get(str(tenancy.column)) if tenancy.column else None)
        held = prefixes.setdefault(tenant, {})
        key = tuple(named.items())
        held[key] = max(held.get(key, 0), int(row["epoch"]))
    return [
        NotedChange(
            table=table.table,
            tenant=tenant,
            whole_table=True,
            prefixes=tuple(dict(prefix) for prefix in held),
            s_min=floor,
            declared=table,
            prefix_epochs=tuple(held.values()),
        )
        for tenant, held in prefixes.items()
    ]


def _instant(epoch: int) -> datetime:
    """the wall instant an epoch was stamped at, to the millisecond (a bracket's end, as ``noted_between`` names it).

    :param epoch: the epoch
    :ptype epoch: int
    :return: the instant, UTC
    :rtype: datetime
    """
    return datetime.fromtimestamp(epoch_wall_ms(epoch) / 1000, UTC)


class ChangedTableRecords:
    """what a restore appends of each table changed since X: ONE keys-unknown record a table, never its keys.

    Why: naming every version's key put 37.09 MiB
    of a 64 MiB log back at real size (420 records; ``lsf_projections`` alone 26.5 MiB) and the log later filled and
    froze a load. One keys-unknown record a table bounds that share by the number of tables, never by rows changed.

    Per table, in this order: its NEWEST reset since X (the whole table, a reset), its runs deleted since then (their
    prefixes, a reach no key list names, as many consecutive records as fit them within the record bound:
    :func:`~threetears.core.collections.epoch_change.changed_prefix_runs`; their share is bounded by the prefixes of
    the runs deleted since X, never by rows changed. Why: after a whole load of 3,734 runs one record of
    ``lsf_county_projections``'s was 392,639 bytes, past the 262,144-byte bound, and no restore landed), then, when anything was written since then, one record of keys unknown under
    the table's tenant whose ``noted_between`` brackets it: from the instant of X (or of that reset) to the restore's
    read time. A follower resolves the keys from the table's own epoch range (``epoch_keys_page``). No ``scopes``, no
    file, no row key. Whether anything was written is read, never counted: a versioned table's changed scopes from its
    scope epochs table's ``last_epoch`` index (:func:`changed_scopes`, a row a changed scope), a stamped table's every
    bucket probed for one row stamped since (and every bucket's moves). No version is read.

    :ivar tables: the tables a change was streamed of
    :ivar scopes: the changed-scope reads made (one statement each)
    :ivar buckets: the bucket probes made (one statement each, at most one row)
    """

    def __init__(
        self, pool: Any, tables: Sequence[RestoredTable], floor: int, read_at: datetime, database: str | None
    ) -> None:
        """capture what the stream reads; no I/O.

        :param pool: the keeper's L3 pool
        :ptype pool: Any
        :param tables: the versioned and stamped tables
        :ptype tables: Sequence[RestoredTable]
        :param floor: X
        :ptype floor: int
        :param read_at: the database's clock once the restoring log takes writes: every write after it is appended
            there by its writer
        :ptype read_at: datetime
        :param database: the database the records name
        :ptype database: str | None
        """
        self._pool = pool
        self._tables = tuple(tables)
        self._floor = floor
        # S past the read: a writer's clock may run that far ahead of the database's, so a lost write stamped just
        # before the loss is inside the bracket (_CLOCK_SKEW_MS, the margin X already holds below)
        self._until = read_at + timedelta(milliseconds=_CLOCK_SKEW_MS)
        self._database = database
        self.tables = 0
        self.scopes = 0
        self.buckets = 0

    def __aiter__(self) -> AsyncIterator[NotedChange]:
        return self._stream()

    def _unknown(self, table: RestoredTable, since: int) -> NotedChange:
        """the one keys-unknown record of ``table`` written since ``since``.

        :param table: the table
        :ptype table: RestoredTable
        :param since: X, or the table's newest reset since X
        :ptype since: int
        :return: the change, its one body prebuilt
        :rtype: NotedChange
        """
        noted = (min(_instant(since), self._until), self._until)
        # restored: a follower hearing it drops or asks its writer instead of paging the bracket from L3 on every pod
        # (EpochChange.restored); only this record says so, a reset or run marker the restore writes is its plain form
        body = epoch_change_body(
            table.table,
            None,
            keys_unknown=True,
            noted_between=noted,
            database=self._database,
            s_min=self._floor,
            restored=True,
        )
        return NotedChange(table=table.table, tenant=_whole_tenant(table), bodies=(body,), s_min=self._floor)

    async def _stream(self) -> AsyncIterator[NotedChange]:
        # function-local: the scopes each epochs table names changed since X, read once even when tables share it
        changed: dict[tuple[str, str], list[str]] = {}
        for table in self._tables:
            reset = await _newest_reset(self._pool, table, self._floor)
            since = self._floor if reset is None else reset
            if reset is not None:
                yield _reset_change(table, self._floor)
            if isinstance(table, StampedTable):
                written = await self._stamped_written(table, since)
            else:
                values = await self._changed_values(table, since, changed)
                for change in await run_marker_changes(self._pool, table, values, since):
                    yield change
                written = bool(values)
            if written:
                yield self._unknown(table, since)
            if written or reset is not None:
                self.tables += 1

    async def _changed_values(
        self, table: VersionedTable, since: int, changed: dict[tuple[str, str], list[str]]
    ) -> list[str]:
        """the scope values of ``table`` a stamped write touched at ``since`` or later.

        :param table: the table
        :ptype table: VersionedTable
        :param since: X, or the table's newest reset
        :ptype since: int
        :param changed: the scopes read since X, by epochs table (this stream's own)
        :ptype changed: dict[tuple[str, str], list[str]]
        :return: the values
        :rtype: list[str]
        """
        named = (table.schema, table.epochs)
        if since != self._floor:
            self.scopes += 1
            scopes = await changed_scopes(self._pool, table.schema, table.epochs, since)
        else:
            if named not in changed:
                self.scopes += 1
                changed[named] = await changed_scopes(self._pool, table.schema, table.epochs, since)
            scopes = changed[named]
        prefix = table.scope_prefix
        return [scope[len(prefix) :] for scope in scopes if scope.startswith(prefix)]

    async def _stamped_written(self, table: StampedTable, since: int) -> bool:
        """whether any row of the stamped ``table`` was stamped (or moved) at ``since`` or later: every bucket's range
        probed, one row each, and every bucket's moves for a table a write moves. A fixed count a table (its buckets,
        twice for a moveable one), whatever was written, so the restore's statements never vary with the rows.

        :param table: the table
        :ptype table: StampedTable
        :param since: X, or the table's newest reset
        :ptype since: int
        :return: whether one was
        :rtype: bool
        """
        written = False
        for bucket in range(table.buckets):
            # the bucket's rows, a gone row (a delete) among them: one range of the (bucket, epoch) index
            found = await self._probe(table, bucket, since)
            written = written or found
        for bucket in range(table.buckets if table.moved_columns else 0):
            # the bucket's moves: one range of the moves table's key (table_name, scope, epoch), one row at most
            self.buckets += 1
            moves = await keyset_page(
                self._pool,
                moves_relation(table),
                columns=("epoch",),
                by={"table_name": table.table, "scope": str(bucket)},
                order=[Sort("epoch", cast="bigint")],
                limit=1,
                where=[Fragment('t."epoch" >= $1', (since,))],
            )
            written = written or bool(moves.rows)
        return written

    async def _probe(self, table: StampedTable, bucket: int, since: int) -> bool:
        """whether ``bucket`` of the stamped ``table`` holds a row stamped at ``since`` or later, a gone row (a delete)
        among them: one range of the table's (bucket, epoch) index, one row at most.

        It takes the table's own record, not a run-time relation and columns, so the read is the index range it is
        to anyone reading it: the record's relation, one pin of its bucket column, the epoch bounded from below.

        :param table: the table
        :ptype table: StampedTable
        :param bucket: the bucket
        :ptype bucket: int
        :param since: the lowest epoch
        :ptype since: int
        :return: whether one is
        :rtype: bool
        """
        self.buckets += 1
        found = await keyset_page(
            self._pool,
            table.relation,
            columns=(EPOCH_COLUMN,),
            by={table.bucket: bucket},
            order=[Sort(EPOCH_COLUMN, cast="bigint")],
            limit=1,
            where=[Fragment('t."epoch" >= $1', (since,))],
            with_gone=True,
        )
        return bool(found.rows)
