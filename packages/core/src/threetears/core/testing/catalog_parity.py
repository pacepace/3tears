"""whether a package's SQLAlchemy table factories build what its migrations build, read from the Postgres catalog.

A package whose collections cannot say a table's whole shape through ``TableSchema`` (``VARCHAR(n)``, ``SMALLINT``,
``TEXT[]``, a CHECK) hands consumers a hand-written ``Table`` factory, and a consumer's schema check (alembic
autogenerate against its metadata) holds the database to it. A factory that drifts from the migrations fails the
consumer, not the package, so each package pins the two with one test built on this module:

1. :func:`migrated_and_emitted` applies a runner's migrations to one fresh schema and emits the factories'
   ``CREATE TABLE`` / ``CREATE INDEX`` into a second, through the PostgreSQL dialect compiler;
2. it reads each table back from the catalog of both (:func:`table_shape`): every column's type (with its length,
   precision and array element), nullability, default and generation expression; every constraint by name, with its definition and, for a
   foreign key, its ON DELETE action; every index that backs no constraint, by name and definition;
3. the test asserts the two shapes are equal.

Postgres names an unnamed primary key ``<table>_pkey`` and an unnamed unique ``<table>_<columns>_key`` whichever side
declared it, so names are compared too: a constraint the migration names and the factory does not is a difference a
consumer's autogenerate reports, and so is one here.
"""

from __future__ import annotations

from uuid_utils import uuid7
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Any

import asyncpg
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from sqlalchemy.engine.default import DefaultDialect
from sqlalchemy.schema import AddConstraint, CreateIndex, CreateTable

from threetears.core.data.migrations import MigrationRunner
from threetears.core.ddl.session import ConnectionSession
from threetears.core.data.store import DataStore

__all__ = [
    "TableShape",
    "emit_tables",
    "migrated_and_emitted",
    "table_shape",
]

_COLUMNS_SQL = """
SELECT column_name, data_type, udt_name, character_maximum_length, numeric_precision, numeric_scale,
       is_nullable, column_default, generation_expression
  FROM information_schema.columns
 WHERE table_schema = $1 AND table_name = $2
"""

_CONSTRAINTS_SQL = """
SELECT c.conname, c.contype::text AS contype, pg_get_constraintdef(c.oid) AS def, c.confdeltype::text AS on_delete
  FROM pg_constraint c
  JOIN pg_class rel ON rel.oid = c.conrelid
  JOIN pg_namespace ns ON ns.oid = rel.relnamespace
 WHERE ns.nspname = $1 AND rel.relname = $2
"""

_INDEXES_SQL = """
SELECT i.indexname, i.indexdef
  FROM pg_indexes i
  JOIN pg_namespace ns ON ns.nspname = i.schemaname
  JOIN pg_class cls ON cls.relname = i.indexname AND cls.relnamespace = ns.oid
  JOIN pg_index ix ON ix.indexrelid = cls.oid
 WHERE i.schemaname = $1 AND i.tablename = $2
   -- an index a key of this table owns is compared as that constraint; a foreign key's conindid names the index it
   -- references, on the table it references, where it stays an index to compare
   AND NOT EXISTS (
       SELECT 1 FROM pg_constraint c
        WHERE c.conindid = cls.oid AND c.conrelid = ix.indrelid AND c.contype IN ('p', 'u', 'x')
   )
"""


@dataclass(frozen=True, slots=True)
class TableShape:
    """one table as the catalog holds it, with its schema's name taken out of every definition.

    :ivar columns: column name to ``(data_type, udt_name, max_length, precision, scale, is_nullable, default,
        generation_expression)``
    :ivar constraints: constraint name to ``(kind, definition, on_delete)``; ``on_delete`` is ``" "`` but for a
        foreign key. A key a migration added ``NOT VALID`` and never validated renders with those words, which no
        ``CREATE TABLE`` can give it, so such a key fails the comparison rather than passing unseen
    :ivar indexes: name of each index that backs no constraint, to its definition
    """

    columns: dict[str, tuple[Any, ...]]
    constraints: dict[str, tuple[str, str, str]]
    indexes: dict[str, str]


def _unqualified(text: str, schema: str) -> str:
    """``text`` with ``schema``'s qualification taken out, every other character as the catalog rendered it.

    WHY nothing else is normalised: ``pg_get_constraintdef`` and ``pg_indexes.indexdef`` render one catalog state one
    way, and collapsing whitespace would also collapse it inside a string literal (``btrim(x, E' \\t\\n')``).

    :param text: a definition the catalog rendered
    :ptype text: str
    :param schema: the schema it was read from
    :ptype schema: str
    :return: the comparable definition
    :rtype: str
    """
    result = text.replace(f'"{schema}".', "").replace(f"{schema}.", "")
    return result


def _default(value: str | None) -> str | None:
    """a column default without the trailing ``::type`` cast Postgres renders on one emit path and not another.

    :param value: ``information_schema.columns.column_default``
    :ptype value: str | None
    :return: the default, uncast
    :rtype: str | None
    """
    if value is None:
        return None
    marker = value.rfind("::")
    result = (value[:marker] if marker != -1 else value).strip()
    return result


async def table_shape(conn: asyncpg.Connection, schema: str, table: str) -> TableShape:
    """read ``schema.table`` from the catalog.

    :param conn: any connection to the database
    :ptype conn: asyncpg.Connection
    :param schema: the schema
    :ptype schema: str
    :param table: the table
    :ptype table: str
    :return: its shape
    :rtype: TableShape
    """
    columns = {
        r["column_name"]: (
            r["data_type"],
            r["udt_name"],
            r["character_maximum_length"],
            r["numeric_precision"],
            r["numeric_scale"],
            r["is_nullable"],
            _default(r["column_default"]),
            r["generation_expression"],
        )
        for r in await conn.fetch(_COLUMNS_SQL, schema, table)
    }
    constraints = {
        r["conname"]: (r["contype"], _unqualified(r["def"], schema), r["on_delete"])
        for r in await conn.fetch(_CONSTRAINTS_SQL, schema, table)
    }
    indexes = {
        r["indexname"]: _unqualified(r["indexdef"], schema) for r in await conn.fetch(_INDEXES_SQL, schema, table)
    }
    result = TableShape(columns=columns, constraints=constraints, indexes=indexes)
    return result


async def emit_tables(conn: asyncpg.Connection, tables: Iterable[sa.Table]) -> None:
    """create ``tables`` and their indexes, in the order given, in ``conn``'s ``search_path`` schema.

    The DDL is compiled with the ``named`` paramstyle: under the default ``pyformat`` the compiler doubles every ``%``
    (``LIKE '.%%'``) for a driver that would substitute parameters into it, and nothing substitutes into DDL sent
    whole. A unique constraint over exactly the primary key's columns is added after the ``CREATE TABLE``, by ``ALTER
    TABLE``: Postgres folds it into the primary key when both are in one ``CREATE TABLE``, while a table whose key
    was moved onto a unique column (``ALTER TABLE ... ADD PRIMARY KEY``) holds both, as its migrations left it.

    :param conn: a connection whose ``search_path`` names the target schema first
    :ptype conn: asyncpg.Connection
    :param tables: the tables, each before any table whose foreign key names it
    :ptype tables: Iterable[sa.Table]
    :return: nothing
    :rtype: None
    """
    # typed through DefaultDialect, whose constructor takes paramstyle: SQLAlchemy leaves the dialect classes' own
    # constructors unannotated
    dialect_class: type[DefaultDialect] = postgresql.dialect
    dialect = dialect_class(paramstyle="named")
    for table in tables:
        key = {column.name for column in table.primary_key.columns}
        over_the_key = [
            constraint
            for constraint in table.constraints
            if isinstance(constraint, sa.UniqueConstraint) and {column.name for column in constraint.columns} == key
        ]
        await conn.execute(str(CreateTable(table).compile(dialect=dialect)))
        for constraint in over_the_key:
            await conn.execute(str(AddConstraint(constraint).compile(dialect=dialect)))
        for index in sorted(table.indexes, key=lambda index: str(index.name)):
            await conn.execute(str(CreateIndex(index).compile(dialect=dialect)))


async def migrated_and_emitted(
    dsn: str, runner: MigrationRunner, tables: Sequence[sa.Table], *, compared: Iterable[str] | None = None
) -> tuple[dict[str, TableShape], dict[str, TableShape]]:
    """build ``runner``'s migrations in one fresh schema and ``tables`` in another, and read both.

    Platform and agent packages are both applied, each schema reached through ``search_path``; the two schemas are
    dropped afterwards.

    :param dsn: an asyncpg DSN for a disposable database
    :ptype dsn: str
    :param runner: every package the tables' migrations need, registered as a consumer would (a held contract step
        attached where the factories describe the table after it)
    :ptype runner: MigrationRunner
    :param tables: the factories' tables, each before any table whose foreign key names it
    :ptype tables: Sequence[sa.Table]
    :param compared: the tables to read; every one of ``tables`` when not given (a table emitted only so a foreign
        key resolves is left out)
    :ptype compared: Iterable[str] | None
    :return: each compared table's shape as migrated, then as emitted
    :rtype: tuple[dict[str, TableShape], dict[str, TableShape]]
    """
    names = list(compared) if compared is not None else [table.name for table in tables]
    base = f"parity_{uuid7().hex}"
    migrated_schema, emitted_schema = f"{base}_mig", f"{base}_fac"
    conn = await asyncpg.connect(dsn)
    try:
        for schema in (migrated_schema, emitted_schema):
            await conn.execute(f'CREATE SCHEMA "{schema}"')
        try:
            await conn.execute(f'SET search_path TO "{migrated_schema}"')
            store = DataStore.over_session(ConnectionSession(conn))
            async with store.ddl_session() as locked:
                await runner.apply_for_platform_schema(locked)
                await runner.apply_for_agent_schema(locked)
            await conn.execute(f'SET search_path TO "{emitted_schema}"')
            await emit_tables(conn, tables)
            await conn.execute("SET search_path TO DEFAULT")
            migrated = {name: await table_shape(conn, migrated_schema, name) for name in names}
            emitted = {name: await table_shape(conn, emitted_schema, name) for name in names}
        finally:
            for schema in (migrated_schema, emitted_schema):
                await conn.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
    finally:
        await conn.close()
    return migrated, emitted
