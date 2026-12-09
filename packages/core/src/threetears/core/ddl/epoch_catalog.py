"""what the catalog says of a table's epoch: whether it carries one, whether it is versioned, and its per-row triggers.

Append-only L3 (``design-append-only-l3.md``, decisions 3 and 4; build plan chunk 7). A page-written table is versioned
(:func:`~threetears.core.ddl.row_epoch.row_versions`): it is its own change record, read back through its
``(scope, epoch)`` index, and needs no change note. A per-row trigger on it is the slow path the design removes: on
YugabyteDB a table with a row trigger loses its writes' read batching (YugabyteDB's docs: batching is "always disabled
for ... relations that have row triggers"; 2026-11-25, 1.58 ms a row with the change-note trigger against 0.43 without,
5,000 existing keys of ``latest_results_candidates_by_id``). So 3tears gives a versioned table no per-row trigger, and
refuses one found on it (:func:`refuse_row_triggers`), at each migration run's end and at the keeper's install, so the
slow path cannot come back by a migration, a hand-written statement or an older replica.

**Which tables are versioned, from the catalog.** A versioned table's ``(scope, epoch)`` index carries its restore
declaration as its comment (:func:`~threetears.core.ddl.row_epoch.restore_declaration`); a stamped table's
``(bucket, epoch)`` index carries a stamped one (``"kind":"stamped"``). The catalog read here takes the first and not
the second, so it needs no class of the table: the hub's process, which imports no consumer's tables, judges them too.

**Whether a table carries an epoch.** Its ``epoch`` column (:data:`~threetears.core.ddl.row_epoch.EPOCH_COLUMN`),
``BIGINT NOT NULL``: a write that carries none is refused by the database itself. Every versioned and stamped table
carries it, and its restore index the declaration (:func:`tables_carrying_epoch` asks both: a bookkeeping table such
as ``scope_epochs`` or the run markers carries the column and no declaration, and is no restore's data).

**Whether a moveable table's schema holds the moves table.** A stamped table a write may move between tenants
(``TableSchema(moveable=...)``, :mod:`~threetears.core.ddl.tenant_moves`) names its moveable columns in its declaration
(``"moveable"``), and every write that moves a row appends to
:data:`~threetears.core.ddl.tenant_moves.TENANT_MOVES_TABLE` in the same schema, in the same statement. Without that
table every such write fails at write time ("relation does not exist"), so it is refused where the database is checked
at start (:func:`refuse_moveable_without_moves`): at each migration run's end and at the keeper's install.

A leaf module of catalog statements: it imports no collection and no Arrow, so the migration runner reaches it.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from typing import Any, Final, Protocol

from threetears.core.ddl.row_epoch import EPOCH_COLUMN, RESTORE_DECLARATION_MARK
from threetears.core.ddl.tenant_moves import TENANT_MOVES_TABLE
from threetears.interfaces.errors import PicklesWhole

__all__ = [
    "refuse_moveable_without_moves",
    "refuse_tables_without_epoch",
    "refuse_row_triggers",
    "tables_carrying_epoch",
]


class _Fetching(Protocol):
    """anything with an asyncpg-shaped ``fetch`` (a pool, a connection)."""

    async def fetch(self, query: str, *args: Any) -> list[Any]:
        """rows of ``query``."""
        ...


#: what a restore declaration's comment starts with, and what a stamped one carries besides (both written with no
#: spaces, ``separators=(",", ":")``)
_DECLARED: Final = f'{{"{RESTORE_DECLARATION_MARK}":%'
_STAMPED: Final = '%"kind":"stamped"%'
#: what a stamped declaration carries when its table names moveable columns (``stamped_restore_declaration``)
_MOVEABLE: Final = '%"moveable":[%'

#: the relations whose index carries a versioned table's restore declaration (not a stamped one's), as a subquery of
#: ``(table_schema, table_name, relid)``: a catalog read, its size the declared indexes
_VERSIONED_RELATIONS: Final = """
SELECT DISTINCT n.nspname::text AS table_schema, c.relname::text AS table_name, c.oid AS relid
FROM pg_description d
JOIN pg_index i ON i.indexrelid = d.objoid
JOIN pg_class c ON c.oid = i.indrelid
JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE d.classoid = 'pg_class'::regclass AND d.objsubid = 0 AND d.description LIKE $1 AND d.description NOT LIKE $2
"""

#: every per-row trigger a user made (not a constraint's internal one) on a versioned table, of one schema or of every
#: schema (``$3`` null). ``tgtype & 1`` is ``TRIGGER_TYPE_ROW`` (``pg_trigger.h``; the same on YugabyteDB)
_ROW_TRIGGERS_SQL: Final = f"""
SELECT v.table_schema, v.table_name, g.tgname::text AS trigger_name
FROM ({_VERSIONED_RELATIONS}) v
JOIN pg_trigger g ON g.tgrelid = v.relid
WHERE NOT g.tgisinternal AND (g.tgtype::int & 1) = 1 AND ($3::text IS NULL OR v.table_schema = $3::text)
ORDER BY 1, 2, 3
"""


#: the tables of one schema among those named that carry the epoch column, ``BIGINT NOT NULL``, AND whose restore index
#: carries the restore declaration, versioned or stamped (the rule ``table_restore.restored_tables`` uses). WHY the
#: declaration: bookkeeping tables hold an ``epoch BIGINT NOT NULL`` too (``scope_epochs``, the run-marker table) and are
#: no restore's data; counted, the hub's broker wrote a change-log record per commit to them that no reader reads, and
#: the keeper logged each as one a restore could not put back (H-8, 1,062 lines in one partial local load). One catalog
#: read by the catalog's keys: the named relations by (namespace, name), their indexes by ``indrelid``, each index's
#: comment by ``(objoid, classoid, objsubid)``. The pattern (:data:`_DECLARED`, a constant holding no quote) is inlined
#: so the statement keeps its three arguments
_CARRYING_EPOCH_SQL: Final = f"""
SELECT c.relname::text AS table_name
FROM pg_attribute a
JOIN pg_class c ON c.oid = a.attrelid
JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname::text = $1 AND c.relname::text = ANY($2::text[]) AND a.attname::text = $3
  AND a.attnotnull AND NOT a.attisdropped AND a.atttypid = 'int8'::regtype
  AND EXISTS (
    SELECT 1
    FROM pg_index i
    JOIN pg_description d ON d.objoid = i.indexrelid AND d.classoid = 'pg_class'::regclass AND d.objsubid = 0
    WHERE i.indrelid = c.oid AND d.description LIKE '{_DECLARED}'
  )
ORDER BY 1
"""

#: every stamped table that declares a moveable column, of one schema or of every schema (``$5`` null), whose schema
#: holds no moves table (``$4``), with its declaration: a catalog read, its size the declared indexes
_MOVEABLE_WITHOUT_MOVES_SQL: Final = """
SELECT DISTINCT n.nspname::text AS table_schema, c.relname::text AS table_name, d.description::text AS declaration
FROM pg_description d
JOIN pg_index i ON i.indexrelid = d.objoid
JOIN pg_class c ON c.oid = i.indrelid
JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE d.classoid = 'pg_class'::regclass AND d.objsubid = 0
  AND d.description LIKE $1 AND d.description LIKE $2 AND d.description LIKE $3
  AND ($5::text IS NULL OR n.nspname::text = $5::text)
  AND NOT EXISTS (
    SELECT 1 FROM pg_class m WHERE m.relnamespace = n.oid AND m.relname::text = $4::text AND m.relkind IN ('r', 'p')
  )
ORDER BY 1, 2
"""


class _MovesTableMissingError(PicklesWhole, RuntimeError):
    """stamped tables declare a moveable column, but their schema holds no moves table: every write that moves a row
    would fail at write time.

    :ivar found: ``schema.table (moveable: columns)`` for each one found
    :ivar schemas: the schemas that lack the moves table
    """

    def __init__(self, found: tuple[str, ...], schemas: tuple[str, ...]) -> None:
        self.found = found
        self.schemas = schemas
        listed = "\n".join(f"  - {each}" for each in found)
        missing = "\n".join(f"  - {schema}.{TENANT_MOVES_TABLE}" for schema in schemas)
        super().__init__(
            "\n\n"
            "=====================================================================================================\n"
            f"REFUSED: a moveable stamped table's schema has no {TENANT_MOVES_TABLE} table\n"
            "=====================================================================================================\n"
            f"{listed}\n\n"
            "Missing:\n"
            f"{missing}\n\n"
            "Each table above declares TableSchema(moveable=(...)): a write that changes that column moves the row\n"
            f"between tenants and, in the same statement, appends the move to {TENANT_MOVES_TABLE} in the table's\n"
            "own schema. Without that table every such write fails at write time with 'relation does not exist'.\n\n"
            "How to fix:\n"
            "  1. In a migration of the same package (the same schema) that creates the moveable table, create the\n"
            "     moves table beside it:\n"
            "         from threetears.core.collections.tenant_moves import TENANT_MOVES_SCHEMA\n"
            "         for statement in TENANT_MOVES_SCHEMA.create_statements(yugabyte=<True on YugabyteDB>):\n"
            "             await store.execute(statement)\n"
            "  2. Run the migrations again; this check runs at the end of every migration run and at the keeper's\n"
            "     install.\n"
            "=====================================================================================================\n"
        )


class _PerRowTriggerError(PicklesWhole, RuntimeError):
    """a versioned (page-written) table carries a per-row trigger: every write to it would pay the slow path.

    :ivar found: ``schema.table: trigger`` for each one found
    """

    def __init__(self, found: tuple[str, ...]) -> None:
        self.found = found
        listed = "\n".join(f"  - {each}" for each in found)
        super().__init__(
            "\n\n"
            "=====================================================================================================\n"
            "REFUSED: a versioned (page-written) table carries a PER-ROW TRIGGER\n"
            "=====================================================================================================\n"
            f"{listed}\n\n"
            "A versioned table (TableSchema(row_epoch=row_versions(...))) is append-only and is its own change\n"
            "record: a restore reads it back through its (scope, epoch) index, so it needs no change note and no\n"
            "trigger. On YugabyteDB a row trigger switches off the writes' read batching, and each row then pays its\n"
            "own read and flush (1.58 ms a row against 0.43 without, 2026-11-25). 3tears refuses to run beside one.\n\n"
            "How to fix:\n"
            "  1. Drop the trigger in a migration: DROP TRIGGER IF EXISTS <trigger> ON <schema>.<table>;\n"
            "     A change-note trigger (threetears_change_note*) left by an older release goes with\n"
            "     threetears.core.data.migrations.ring_cutover.drop_ring_on (the cutover's step).\n"
            "  2. Whatever the trigger computed, compute in the write itself (the broker stamps every row's epoch;\n"
            "     a derived column is a GENERATED column, never a trigger).\n"
            "  3. Run the migrations again; this check runs at the end of every migration run and at the keeper's\n"
            "     install.\n"
            "=====================================================================================================\n"
        )


async def _row_triggers_on_versioned(conn: _Fetching, schema: str | None = None) -> tuple[str, ...]:
    """every per-row trigger on a versioned table, of ``schema`` or (None) of every schema, as ``schema.table: name``.

    :param conn: a pool or a connection
    :ptype conn: _Fetching
    :param schema: the one schema judged; None judges every schema
    :ptype schema: str | None
    :return: the triggers found, in schema, table and trigger order
    :rtype: tuple[str, ...]
    """
    rows = await conn.fetch(_ROW_TRIGGERS_SQL, _DECLARED, _STAMPED, schema)
    return tuple(f"{row['table_schema']}.{row['table_name']}: {row['trigger_name']}" for row in rows)


async def refuse_row_triggers(conn: _Fetching, schema: str | None = None) -> None:
    """refuse a per-row trigger on any versioned table of ``schema`` (None: of every schema).

    :param conn: a pool or a connection
    :ptype conn: _Fetching
    :param schema: the one schema judged; None judges every schema
    :ptype schema: str | None
    :return: nothing
    :rtype: None
    :raises _PerRowTriggerError: when one is found, naming each
    """
    found = await _row_triggers_on_versioned(conn, schema)
    if found:
        raise _PerRowTriggerError(found)


async def _moveable_without_moves(
    conn: _Fetching, schema: str | None = None
) -> tuple[tuple[str, str, tuple[str, ...]], ...]:
    """every stamped table of ``schema`` (None: of every schema) that declares a moveable column while its schema holds
    no :data:`~threetears.core.ddl.tenant_moves.TENANT_MOVES_TABLE`. One catalog read.

    :param conn: a pool or a connection
    :ptype conn: _Fetching
    :param schema: the one schema judged; None judges every schema
    :ptype schema: str | None
    :return: ``(schema, table, moveable columns)`` of each, in schema and table order
    :rtype: tuple[tuple[str, str, tuple[str, ...]], ...]
    """
    rows = await conn.fetch(_MOVEABLE_WITHOUT_MOVES_SQL, _DECLARED, _STAMPED, _MOVEABLE, TENANT_MOVES_TABLE, schema)
    return tuple(
        (
            str(row["table_schema"]),
            str(row["table_name"]),
            tuple(str(column) for column in json.loads(row["declaration"]).get("moveable", ())),
        )
        for row in rows
    )


async def refuse_moveable_without_moves(conn: _Fetching, schema: str | None = None) -> None:
    """refuse a stamped table of ``schema`` (None: of every schema) that declares a moveable column while its schema
    holds no moves table (:func:`_moveable_without_moves`). One catalog read.

    :param conn: a pool or a connection
    :ptype conn: _Fetching
    :param schema: the one schema judged; None judges every schema
    :ptype schema: str | None
    :return: nothing
    :rtype: None
    :raises _MovesTableMissingError: when one is found, naming each table, its schema and how to create the moves table
    """
    found = await _moveable_without_moves(conn, schema)
    if found:
        raise _MovesTableMissingError(
            tuple(f"{owner}.{table} (moveable: {', '.join(columns)})" for owner, table, columns in found),
            tuple(sorted({owner for owner, _, _ in found})),
        )


async def tables_carrying_epoch(conn: _Fetching, schema: str, tables: Iterable[str]) -> frozenset[str]:
    """the tables of ``schema`` among ``tables`` that carry the epoch column (``BIGINT NOT NULL``) and whose restore
    index carries the restore declaration (:data:`_CARRYING_EPOCH_SQL`): a bookkeeping table with an epoch column and no
    declaration (``scope_epochs``, the run markers) is not one. One catalog read.

    :param conn: a pool or a connection
    :ptype conn: _Fetching
    :param schema: the schema
    :ptype schema: str
    :param tables: the table names
    :ptype tables: Iterable[str]
    :return: those that carry it
    :rtype: frozenset[str]
    """
    names = sorted(set(tables))
    if not names:
        return frozenset()
    rows = await conn.fetch(_CARRYING_EPOCH_SQL, schema, names, EPOCH_COLUMN)
    return frozenset(str(row["table_name"]) for row in rows)


class _TableWithoutEpochError(PicklesWhole, RuntimeError):
    """switched-on tables that carry no epoch: their writes would reach no reader of what changed.

    :ivar tables: ``schema.table`` of each
    """

    def __init__(self, tables: Iterable[str]) -> None:
        self.tables = tuple(sorted(tables))
        super().__init__(
            "switched-on tables carry no epoch, so a restore, the writers' backstop and a keys-unknown page would "
            f"never hear their writes: {list(self.tables)}. How to fix: declare each table's row epoch in its "
            "TableSchema, row_versions(scope, ...) for a page-written table or ROW_STAMPED for one row a key updated "
            "in place, and migrate it (epoch BIGINT NOT NULL, its restore index); or stop declaring a write "
            "generation for it"
        )


async def refuse_tables_without_epoch(conn: _Fetching, schema: str, tables: Iterable[str]) -> frozenset[str]:
    """the switched-on ``tables`` of ``schema`` that carry no epoch, refused (:class:`_TableWithoutEpochError`): with
    the change-note ring retired (append-only L3 chunk 7) nothing else records their writes for a restore, the
    writers' backstop or a keys-unknown page, so a lost advance of one could never be announced. One catalogue read.

    :param conn: a pool or a connection
    :ptype conn: _Fetching
    :param schema: the schema
    :ptype schema: str
    :param tables: the switched-on tables a run declares: bare, judged in ``schema``, or ``other_schema.table`` for a
        table a run's package creates in a second schema of its database (the hub's audit table), judged in its own
    :ptype tables: Iterable[str]
    :return: none: a table without an epoch is refused
    :rtype: frozenset[str]
    :raises _TableWithoutEpochError: when one carries none
    """
    by_schema: dict[str, set[str]] = {}
    for name in frozenset(tables):
        home, _, bare = name.rpartition(".")
        by_schema.setdefault(home or schema, set()).add(bare)
    missing: set[str] = set()
    for home, names in sorted(by_schema.items()):
        carrying = await tables_carrying_epoch(conn, home, names)
        missing |= {name if home == schema else f"{home}.{name}" for name in names - carrying}
    if missing:
        raise _TableWithoutEpochError(name if "." in name else f"{schema}.{name}" for name in missing)
    return frozenset(missing)
