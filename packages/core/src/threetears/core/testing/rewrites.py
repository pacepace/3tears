"""the use-the-helper rewrite's proof: each recorded rewrite gives what the statement it replaced gave.

The rewrite tool (``python -m threetears.enforcement.no_whole_reads.rewrite``) records each statement it replaced in the
repo's manifest: the old statement, the helper and its table, columns and pins, each parameter's argument as written.
ONE generated test module per repo walks the manifest and, for each entry:

- :func:`assert_rewrite_same` seeds the entry's table, on a real migrated database (PostgreSQL and YugabyteDB, the same
  calls on each), for every case of :func:`~threetears.core.testing.same_results.assert_same_results` (empty, one, many,
  NULLs, ties, a tenant boundary, a page boundary and one past it), and compares the old statement with the helper call
  as that harness compares them: every row, every column, as multisets. A ``fetchrow`` or ``fetchval`` rewrite is held
  twice: every row its key names (the old statement whole against :func:`~threetears.core.keyed.read_by`), and the one
  row or value (the old statement under ``LIMIT 1`` against :func:`~threetears.core.keyed.read_row` /
  :func:`~threetears.core.keyed.read_value`). A listing (``"shape": "list"``, its ``order`` the statement's
  ``ORDER BY`` terms) is read through ``read_by(order=...)`` and compared in order too: the same rows, in the order's
  sequence of sort values (rows tied on the sort may come in either order, as the statement left them).
- :func:`assert_source_says` checks the module still holds the helper call the manifest records, in the function it
  names, its table, columns and each pin bound to the same argument: the proof is of the code that runs. Pins spread
  into the call from a shared constant (``by={"id": agent_id, **AGENT_CREDENTIAL_RULE}``) are read by the constant's
  value in its module, merged as Python merges them; a spread it cannot read that way (a call, a local, not a mapping
  of columns) fails the check, naming it.

**Counts** (``"shape": "count"``): a ``count(*)`` replaced by :func:`~threetears.core.keyed.aggregate_keyed`'s one
row's count, or an ``EXISTS (SELECT 1 ...)`` by :func:`~threetears.core.keyed.holds_any` walking the entry's ``walk``.
Over the same seed cases, the old statement's one value (``SELECT (<old>) AS answer``) is compared with the helper's:
the same count, the same yes or no, an empty table included.

**Paged reads** (``"shape": "rows"``): a statement read whole, whose call was later turned into
:func:`~threetears.core.keyed.keyset_rows` so each statement keeps under the transport's row cap (the NATS proxy's).
The entry keeps the old statement and its pins and records the call as the source writes it: ``read`` (the columns it
reads), ``order`` (its sort, each term's column, cast, direction and NULLs), ``page`` (its page size as written).
Over the same seed cases the old statement's rows are compared with every row the call reads page after page to the
last at a page of five rows (the seed cases' page: their many-rows and ties cases read in several statements, each
past the place of the one before, and their boundary cases one full statement and one past it), as multisets on the columns both read. A column the call reads beyond the statement's must be a sort column (a page's
place needs it); one the statement read that the call does not is not compared (the call's caller reads only its own).
:func:`record_paged` writes such an entry from the call the module now makes (the rewrite tool's ``repaged``).

**Sweeps** (``"shape": "sweep"``): an expiry ``DELETE`` replaced by :func:`~threetears.core.keyed.delete_before`. Its
table is seeded with rows expired before the cutoff, rows after it, rows on it and rows with no expiry; each statement
runs in a transaction rolled back after it, with a batch holding every expired row and one holding fewer. With room
for all, both delete exactly the same rows; with fewer, each deletes the batch's count of expired rows, the helper the
oldest (its ``ORDER BY``; the old statement named no order). The source check finds the ``delete_before`` call in the
function with the recorded key and column, its collection ``self``.

**Writes** (``"shape": "write"``): an ``UPDATE`` / ``DELETE`` by equality replaced by
:func:`~threetears.core.keyed.update_keyed` / :func:`~threetears.core.keyed.delete_keyed`. Over the same seed cases,
each side runs on its own seeded table in a transaction rolled back after it, and the table as each leaves it (every
column of every row) is compared: the same rows written, to the same values, and no other. A ``SET`` parameter binds
a value no seeded row holds (the write shows), ``now()`` the transaction's own time on both sides (it is the same
within a transaction only per side: compared by being set, not by its instant); an increment (``col = col + 1``) and an
expression (``GREATEST(col, $1)``: its parameters bound as the set column's type) are sent as ``Increment`` and
``Fragment``. A ``RETURNING`` write's returned rows
are compared too (the entry's ``returning`` columns: the old statement's every returned row against the helper's
``rows``). The source check finds the call's table, ``by`` pins, ``values`` and ``returning`` as recorded.

**Seeding.** Each row is built from the table as migrated (its columns, types, NOT NULLs, defaults, enums and unique
keys, read from the catalog), so a table needs no hand-written row factory: every
column the read pins as a parameter is shared by a tenant's rows (the key names many rows), or unique a row where a
unique key would otherwise collide; a column pinned to a literal holds it on two rows in three and another value on the
third; every other column is unique a row, NULL on the NULLs case's odd rows where nullable. The parameters are the
values of the first row (tenant 0); an ``= ANY($n)`` pin's array holds the first row's value and a second tenant's
(``AnyOf`` on the helper's side, with the statement's cast). Foreign keys and triggers are held off while seeding
(``session_replication_role = replica``: the connection must be a superuser's, as a test database's is), and the
table's CHECK constraints are dropped in the test database (:func:`_drop_checks`: the statements are then compared over
more rows than production can hold, never fewer). A pgvector ``vector(n)`` column is seeded as the text of ``n``
dimensions. A column no generic value fits takes ``overrides``: column -> value of a :class:`Seeded`, for the seeded
rows and for a write's SET parameters (:func:`set_value`).

**Stamped tables** (``ROW_STAMPED``, a declaration registered in the process: the repo's test imports its
declarations). Every seeded row is live, its ``gone`` flag false, the read's own rows and every row seeded beside them
(a joined table's, a walk's, a chain's, an ``EXISTS`` guard's): a gone row is one no keyed read answers, so a seed of
gone rows proves the helper skips them, not that it answers what the statement answered. A read of every column
(``SELECT *``, ``dt.*``) is compared on the table's declared columns (and each join's aliases): ``*`` also answers
the L3 table's own columns no declaration names (the gone flag, the restore bucket, a moved column's
``<col>_moved_from`` / ``_moved_epoch``, a retired column), which a keyed read of every column never answers. A
chain's rows are compared distinct: the walk of a stamped table ends a cycle where it comes back
(:func:`~threetears.core.keyed.read_link_chain`), where the statement walked it round to its bound.
"""

from __future__ import annotations

import ast
import importlib
import json
import re
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, Final
from uuid import NAMESPACE_OID, uuid5

from threetears.core.collections.asyncpg_init import register_vector_text_codec
from threetears.core.ddl.row_epoch import GONE_COLUMN
from threetears.core.keyed import (
    AnyOf,
    Count,
    Fragment,
    Increment,
    Joined,
    Max,
    Min,
    Nearest,
    Sum,
    keyset_page,
    keyset_rows,
    Selected,
    Sort,
    aggregate_keyed,
    clause_guards,
    delete_before,
    delete_keyed,
    holds_any,
    index_hint,
    read_by,
    read_by_joined,
    read_nearest,
    read_link_chain,
    read_reached,
    read_row,
    read_value,
    serving_index,
    update_keyed,
)
from threetears.core.keyed._filters import reads_l3
from threetears.core.testing.plans import StatementPlan, explain_statement, on_yugabyte
from threetears.core.testing.same_results import Seeded, assert_same_results
from threetears.interfaces.keyed.keys import declared_columns, stamped_table

__all__ = [
    "assert_rewrite_same",
    "assert_source_says",
    "entry_id",
    "explain_index_read",
    "insert_duplicate",
    "load_manifest",
    "record_paged",
    "row_factory",
    "seed_rows",
]

#: per table, column -> its value for a seed, where the catalog's row does not fit
_Overrides = Mapping[str, Mapping[str, Callable[[Seeded], Any]]]

_BASE_TIME: Final = datetime(2026, 1, 1, tzinfo=UTC)


def load_manifest(path: Path) -> list[dict[str, Any]]:
    """the manifest's entries.

    :param path: the manifest
    :ptype path: Path
    :return: the entries; none when the file is missing
    :rtype: list[dict[str, Any]]
    """
    if not path.is_file():
        return []
    entries: list[dict[str, Any]] = json.loads(path.read_text(encoding="utf-8"))
    return entries


def entry_id(entry: Mapping[str, Any]) -> str:
    """a test id for an entry: ``<path>::<function>:<helper>(<table>)``.

    :param entry: the entry
    :ptype entry: Mapping[str, Any]
    :return: the id
    :rtype: str
    """
    pinned = ",".join(pin["column"] for pin in entry.get("pins", ()))
    return f"{entry['path']}::{entry['function']}:{entry['helper']}({entry['table']}:{pinned})"


@dataclass
class CatalogColumn:
    """one column of a table as its catalog describes it: what a seeded row's value is built from."""

    name: str
    type: str
    category: str
    element_category: str
    nullable: bool
    has_default: bool
    generated: bool
    labels: tuple[str, ...] = ()


@dataclass
class CatalogTable:
    """a table's columns and unique sets as its catalog describes them: the shape a seeded row fills."""

    columns: dict[str, CatalogColumn] = field(default_factory=dict)
    unique: list[frozenset[str]] = field(default_factory=list)
    #: each partial unique index: its key columns and its ``WHERE`` as the catalog writes it
    partial_unique: list[tuple[frozenset[str], str]] = field(default_factory=list)
    #: the table is stamped as the proof reads it (a ``ROW_STAMPED`` declaration, on L3): its rows are seeded live
    stamped: bool = False


async def _drop_checks(conn: Any, table: str) -> None:
    """drop the table's CHECK constraints, in the test database the proof runs on.

    A CHECK narrows which rows the table may hold; the two statements are compared over the rows seeded, so without
    it they are compared over more rows than production can hold, never fewer: a difference on any row fails, and no
    generic row has to satisfy a multi-column rule. Indexes stay, so each statement is planned as it is in production.
    """
    found = await conn.fetchval("SELECT to_regclass($1)::oid", table)
    for check in await conn.fetch("SELECT conname FROM pg_constraint WHERE conrelid = $1 AND contype = 'c'", found):
        name = check["conname"].replace('"', '""')
        await conn.execute(f'ALTER TABLE {table} DROP CONSTRAINT "{name}"')


async def _vectors_as_text(conn: Any) -> None:
    """bind and read pgvector's ``vector`` as its text on ``conn``, as the code under test sends it (``$n::text``
    cast to the vector, ``col::text`` read back).

    asyncpg has no vector codec. On PostgreSQL the extension's type has an ordinary OID and asyncpg falls back to its
    text form; on YugabyteDB ``vector`` is a built-in type (OID 8078), which asyncpg refuses outright ("unhandled
    standard data type") when a seeded row binds one or the table's state is read. A text codec covers both.
    """
    await register_vector_text_codec(conn)


async def _catalog(conn: Any, table: str) -> CatalogTable:
    """the table as migrated: its columns, their types and constraints, its unique keys (``conn`` then binds and
    reads a vector as its text: :func:`_vectors_as_text`)."""
    await _vectors_as_text(conn)
    found = await conn.fetchval("SELECT to_regclass($1)::oid", table)
    if found is None:
        raise AssertionError(f"{table}: no such table on the test database's search path")
    attributes = await conn.fetch(
        "SELECT a.attname, format_type(a.atttypid, a.atttypmod) AS type, t.typcategory::text AS typcategory,"
        " t.typtype::text AS typtype, a.atttypid, COALESCE(e.typcategory::text, '') AS element_category,"
        " a.attnotnull, a.atthasdef, a.attidentity::text AS attidentity, a.attgenerated::text AS attgenerated"
        " FROM pg_attribute a JOIN pg_type t ON t.oid = a.atttypid"
        " LEFT JOIN pg_type e ON e.oid = t.typelem AND t.typcategory = 'A'"
        " WHERE a.attrelid = $1 AND a.attnum > 0 AND NOT a.attisdropped ORDER BY a.attnum",
        found,
    )
    shape = CatalogTable(stamped=stamped_table(table, l3=reads_l3(conn)) is not None)
    for attribute in attributes:
        labels: tuple[str, ...] = ()
        if attribute["typtype"] == "e":
            labels = tuple(
                row["enumlabel"]
                for row in await conn.fetch(
                    "SELECT enumlabel FROM pg_enum WHERE enumtypid = $1 ORDER BY enumsortorder", attribute["atttypid"]
                )
            )
        shape.columns[attribute["attname"]] = CatalogColumn(
            name=attribute["attname"],
            type=attribute["type"],
            category=attribute["typcategory"],
            element_category=attribute["element_category"],
            nullable=not attribute["attnotnull"],
            has_default=attribute["atthasdef"],
            generated=attribute["attidentity"] == "a" or attribute["attgenerated"].strip("\x00") != "",
            labels=labels,
        )
    for index in await conn.fetch(
        "SELECT pg_get_indexdef(indexrelid) AS definition FROM pg_index WHERE indrelid = $1 AND indisunique", found
    ):
        # the key's columns only: a partial index's predicate (`` WHERE namespace_type <> 'workspace'``) keeps rows
        # out of the key, so a row differing there from another still collides on the key while both are in it
        body = index["definition"].split(" USING ", 1)[-1].split(" WHERE ", 1)[0]
        named = {name for name in re.findall(r"\b(\w+)\b", body) if name in shape.columns}
        if named:
            shape.unique.append(frozenset(named))
            if " WHERE " in index["definition"]:
                shape.partial_unique.append((frozenset(named), index["definition"].split(" WHERE ", 1)[1]))
    return shape


def _text_of(column: CatalogColumn, n: int) -> str:
    width = re.search(r"\((\d+)\)", column.type)
    text = f"{column.name}-{n}"
    if width is not None:
        limit = int(width.group(1))
        text = text[-limit:] if len(text) > limit else text
    return text


def _numeric_of(column: CatalogColumn, n: int) -> Decimal:
    """``n`` as a value a ``numeric(precision, scale)`` column holds: its last ``precision`` digits, ``scale`` of them
    after the point, so each ``n`` below ``10 ** precision`` gives its own value and none overflows the column."""
    typed = re.search(r"\((\d+)\s*,\s*(\d+)\)", column.type)
    if typed is None:
        return Decimal(n)
    precision, scale = int(typed.group(1)), int(typed.group(2))
    return Decimal(n % 10**precision).scaleb(-scale)


def seed_scalar(column: CatalogColumn, category: str, n: int) -> Any:
    """a value of a column's type, distinct for each ``n``."""
    kind = column.type.split("(")[0].removesuffix("[]").strip()
    if column.labels:
        return column.labels[n % len(column.labels)]
    if kind == "uuid":
        return uuid5(NAMESPACE_OID, f"{column.name}:{n}")
    if category == "S":
        return _text_of(column, n)
    if category == "B":
        return n % 2 == 0
    if category == "N":
        if kind in {"smallint", "integer", "bigint"}:
            return n
        if kind in {"real", "double precision"}:
            return float(n)
        return _numeric_of(column, n)
    if kind == "timestamp with time zone":
        return _BASE_TIME + timedelta(seconds=n)
    if kind == "timestamp without time zone":
        return (_BASE_TIME + timedelta(seconds=n)).replace(tzinfo=None)
    if kind == "date":
        return date(2026, 1, 1) + timedelta(days=n)
    if kind == "time without time zone":
        return time(n // 3600 % 24, n // 60 % 60, n % 60)
    if kind == "interval":
        return timedelta(seconds=n)
    if kind in {"jsonb", "json"}:
        # as its text: a connection with no json codec (asyncpg's default) takes and gives json as text
        return json.dumps({"n": n})
    if kind == "bytea":
        return f"{n}".encode()
    if kind == "inet":
        return f"10.0.{n // 256 % 256}.{n % 256}"
    if kind.rsplit(".", 1)[-1] == "vector":
        # pgvector's text form, as many dimensions as the column declares (format_type: [public.]vector(n))
        dimensions = re.search(r"\((\d+)\)", column.type)
        if dimensions is None:
            raise AssertionError(
                f"column {column.name} ({column.type}): a vector of no declared width; give it an override"
            )
        return "[" + ",".join([str(n), *["0"] * (int(dimensions.group(1)) - 1)]) + "]"
    raise AssertionError(f"column {column.name} ({column.type}): no generic value; give it an override")


def _value(column: CatalogColumn, n: int) -> Any:
    if column.category == "A":
        return [seed_scalar(column, column.element_category, n)]
    return seed_scalar(column, column.category, n)


def _seed_value(shape: CatalogTable, column: CatalogColumn, n: int) -> Any:
    """the value a seeded row of ``shape`` holds in an unpinned ``column``: a stamped table's gone flag false (every
    seeded row live: the module's docstring), else the column's generic value.

    :param shape: the table
    :ptype shape: CatalogTable
    :param column: the column
    :ptype column: CatalogColumn
    :param n: the value's number
    :ptype n: int
    :return: the value
    :rtype: Any
    """
    if shape.stamped and column.name == GONE_COLUMN:
        return False
    return _value(column, n)


def set_value(column: CatalogColumn, n: int, overrides: Mapping[str, Callable[[Seeded], Any]]) -> Any:
    """the value a write's SET parameter ``n`` binds for ``column``: the table's override for the column when given
    (handed a seed past every seeded row, so no row holds it before the write), else the column's generic value.

    :param column: the column the parameter is set into
    :ptype column: CatalogColumn
    :param n: the value's number, past the seeded rows' (900_000 up)
    :ptype n: int
    :param overrides: the table's column -> value of a seed
    :ptype overrides: Mapping[str, Callable[[Seeded], Any]]
    :return: the parameter's value
    :rtype: Any
    """
    if column.name in overrides:
        return overrides[column.name](Seeded(index=n, case="sets", tenant=n, null=False, tie=n))
    return _value(column, n)


def _other(column: CatalogColumn, literal: Any) -> Any:
    """a value of the column other than ``literal``."""
    choices = column.labels
    if choices:
        others = [choice for choice in choices if choice != literal]
        if not others:
            raise AssertionError(f"column {column.name}: no value other than {literal!r} to seed")
        return others[0]
    if isinstance(literal, bool):
        return not literal
    if isinstance(literal, int):
        return literal + 1
    other = _value(column, 999_999)
    return other if other != literal else _value(column, 999_998)


def row_factory(
    shape: CatalogTable,
    entry: Mapping[str, Any],
    overrides: Mapping[str, Callable[[Seeded], Any]],
    *,
    nulled: bool = False,
) -> tuple[Callable[[Seeded], dict[str, Any]], list[Any]]:
    """the row a seed puts in the entry's table, and the old statement's parameters (the first row's).

    ``nulled``: each null-safe pin (``IS NOT DISTINCT FROM $n``) is bound None, and two rows of three hold NULL in
    its column, the third a value -- the case a plain ``= $n`` would read as no row."""
    pins = {pin["column"]: pin for pin in entry["pins"]}
    for column in pins:
        if column not in shape.columns:
            raise AssertionError(f"{entry['table']}: the read pins {column}, which the table has no column of")
    bound = {column for column, pin in pins.items() if pin["kind"] in _BOUND}
    per_row = {column for column in shape.columns if column not in pins}
    for unique in shape.unique:
        # a unique key (a partial one's by its key columns alone) holding a bound column: the bound column is
        # unique a row unless another of its columns already is (a bool, an enum or a pinned column never is)
        apart = [
            column
            for column in unique - bound
            if column not in pins and shape.columns[column].category != "B" and not shape.columns[column].labels
        ]
        if not apart:
            per_row |= unique & bound

    alone = {next(iter(unique)) for unique in shape.unique if len(unique) == 1}

    def value(column: CatalogColumn, seed: Seeded) -> Any:
        pin = pins.get(column.name)
        if column.name in overrides:
            return overrides[column.name](seed)
        if pin is not None and pin["kind"] == "literal":
            return pin["literal"] if seed.index % 3 != 2 else _other(column, pin["literal"])
        if pin is not None and (pin["kind"] == "null" or (nulled and pin["kind"] == "nullsafe")):
            return None if seed.index % 3 != 2 else _value(column, seed.index)
        if pin is not None and pin["kind"] == "anylit":
            # two rows of three hold one of the listed values (each listed value in turn), the third none of them
            listed = list(pin["literal"])
            if seed.index % 3 != 2:
                return listed[seed.index % len(listed)]
            other = _other(column, listed[0])
            while other in listed:
                other = _other(column, other)
            return other
        if pin is None and column.nullable and seed.null:
            return None
        n = seed.index if column.name in per_row else seed.tenant
        if column.name in alone and column.category == "B":
            # a bool unique on its own (a partial "one utility model" index) holds True on one row only
            return n == 0
        return _seed_value(shape, column, n)

    seeded = [
        column
        for column in shape.columns.values()
        if not column.generated and (column.name in overrides or column.name in pins or _seedable(column))
    ]

    def row(seed: Seeded) -> dict[str, Any]:
        return {column.name: value(column, seed) for column in seeded}

    first = Seeded(index=0, case="params", tenant=0, null=False, tie=0)
    # an ANY pin's array: the first row's value and a second tenant's (or row's), so the set is read as a set
    second = Seeded(index=1, case="params", tenant=1, null=False, tie=0)
    params: list[Any] = [None] * len({pin["param"] for pin in pins.values() if pin["kind"] in _BOUND})
    for column, pin in pins.items():
        if pin["kind"] == "param" or (pin["kind"] == "nullsafe" and not nulled):
            params[pin["param"] - 1] = value(shape.columns[column], first)
        elif pin["kind"] == "nullsafe":
            params[pin["param"] - 1] = None
        elif pin["kind"] == "any":
            params[pin["param"] - 1] = [value(shape.columns[column], first), value(shape.columns[column], second)]
    return row, params


#: the pin kinds bound as a parameter: ``= $n``, ``= ANY($n)`` and ``IS NOT DISTINCT FROM $n``
_BOUND: Final[frozenset[str]] = frozenset({"param", "any", "nullsafe"})


def _numbers(pin: Mapping[str, Any]) -> tuple[int, ...]:
    """the statement's parameters a manifest pin or SET binds (a fragment's, in order; none for a literal)."""
    if pin["kind"] in {"fragment", "guard"}:
        return tuple(pin["params"])
    return (pin["param"],) if pin.get("param") else ()


def _seedable(column: CatalogColumn) -> bool:
    """whether a generic value is written to an unpinned column (else it takes its default or NULL)."""
    try:
        _value(column, 0)
    except AssertionError:
        if column.nullable or column.has_default:
            return False
        raise
    return True


def _by(entry: Mapping[str, Any], params: Sequence[Any]) -> dict[str, Any]:
    by: dict[str, Any] = {}
    for pin in entry["pins"]:
        if pin["kind"] in {"param", "nullsafe"}:
            # a null-safe pin bound None is sent IS NULL, as IS NOT DISTINCT FROM NULL reads
            by[pin["column"]] = params[pin["param"] - 1]
        elif pin["kind"] == "anylit":
            by[pin["column"]] = AnyOf(tuple(pin["literal"]), cast=None)
        elif pin["kind"] == "any":
            by[pin["column"]] = AnyOf(params[pin["param"] - 1], cast=pin.get("cast"))
        elif pin["kind"] == "literal":
            by[pin["column"]] = pin["literal"]
        else:
            by[pin["column"]] = None
    return by


def _where(entry: Mapping[str, Any], params: Sequence[Any]) -> list[Fragment]:
    """the entry's guards (each ``WHERE`` conjunct other than an equality) as the ``where=`` fragments its helper call
    takes, bound to the statement's parameters."""
    return [
        Fragment(guard["literal"], tuple(params[number - 1] for number in guard["params"]))
        for guard in entry.get("where", ())
    ]


def _named(spec: str) -> Any:
    """the object ``module:name`` names."""
    module, _, name = spec.partition(":")
    return getattr(importlib.import_module(module), name)


@dataclass(frozen=True)
class _ClauseCase:
    """one subject of an entry's clause (``clauses``): the old statement with the builder's answer written in, its
    parameters with the builder's binds after them, and the helper's guards with the clause's after them."""

    subject: Any
    old_sql: str
    params: list[Any]
    where: list[Fragment]
    #: seeds the other table's rows the clause reads (its builder's ``parents``), the same for every subject; None when
    #: the clause reads the statement's own row alone
    related: Callable[[Any, list[Mapping[str, Any]]], Any] | None = None


def _clause_cases(
    old_sql: str, params: Sequence[Any], where: Sequence[Fragment], entry: Mapping[str, Any]
) -> list[_ClauseCase]:
    """each case an entry's clause is proven in: ``None`` and every subject its builder's proof subjects answer (the
    statement as sent with nothing restricting it, then restricted); one case, as recorded, when it has no clause.

    :raises AssertionError: when the subjects restrict no seeded statement differently from ``None`` (the builder
        answered ``""`` for each), which would prove nothing about the clause
    """
    clauses = entry.get("clauses") or ()
    exists = _exists_guards(entry, old_sql)
    if not clauses:
        return [_ClauseCase(None, old_sql, list(params), list(where), _exists_seeder(entry["table"], exists, params))]
    (clause,) = clauses
    build = _named(clause["build"])
    subjects = [None, *_named(clause["subjects"])()]
    related = _named(clause["parents"]) if clause.get("parents") else None
    cases: list[_ClauseCase] = []
    for subject in subjects:
        bound = list(params)
        text = build(subject, *clause["leading"], bound)
        if subject is not None and not text:
            raise AssertionError(f"{clause['subjects']}: a subject the builder answers no clause for proves nothing")
        cases.append(
            _ClauseCase(
                subject,
                old_sql[: clause["at"]] + text + old_sql[clause["at"] :],
                bound,
                [*where, *clause_guards(build, subject, *clause["respelled"])],
                _both(related, _exists_seeder(entry["table"], exists, bound)),
            )
        )
    return cases


def _assert_clause_restricts(entry: Mapping[str, Any], answered: Mapping[Any, list[int]]) -> None:
    """an entry's clause proof showed the clause at work: over the seed cases, some subject's statement read fewer
    rows (a smaller count) than with no subject, and some read at least one. Otherwise both sides agreeing proves
    nothing about the clause (a clause matching nothing, its parent rows unseeded, reads nothing on either side).

    :param entry: the manifest entry
    :ptype entry: Mapping[str, Any]
    :param answered: per subject (``None`` first), the old statement's row count (or count) in each seed case
    :ptype answered: Mapping[Any, list[int]]
    :return: nothing
    :rtype: None
    :raises AssertionError: when no subject restricted or none kept a row
    """
    if not entry.get("clauses"):
        return
    unrestricted = answered[None]
    subjects = [counts for subject, counts in answered.items() if subject is not None]
    dropped = any(
        restricted < whole for counts in subjects for restricted, whole in zip(counts, unrestricted, strict=True)
    )
    kept = any(count > 0 for counts in subjects for count in counts)
    if not (dropped and kept):
        raise AssertionError(
            f"{entry['function']}: its clause's subjects {'kept no row' if not kept else 'dropped no row'} over the "
            "seed cases, so the proof shows nothing about the clause (seed the rows it reads: clause_parents)"
        )


async def seed_rows(conn: Any, table: str, rows: Sequence[Mapping[str, Any]]) -> None:
    """empty ``table`` and insert ``rows``, every column a row does not give filled as the generic seed fills it
    (unique a row: the row's position): the other table's rows a clause proof reads beside the entry's own
    (``clause_parents``), inside the case's transaction (rolled back after it).

    :param conn: the connection the proof runs on
    :ptype conn: Any
    :param table: the TRUSTED table
    :ptype table: str
    :param rows: the rows, each the columns it fixes (every row the same columns)
    :ptype rows: Sequence[Mapping[str, Any]]
    :return: nothing
    :rtype: None
    """
    await _drop_checks(conn, table)
    await conn.execute(f"DELETE FROM {table}")  # noqa: S608 - a test's own table, in a transaction rolled back
    await _insert_filled(conn, table, rows, first=0, beside=False)


async def _insert_filled(conn: Any, table: str, rows: Sequence[Mapping[str, Any]], *, first: int, beside: bool) -> None:
    """insert ``rows`` into ``table``, every column a row does not give filled as the generic seed fills it, unique a
    row (its position, counted from ``first``); ``beside``: next to rows the table already holds, a row colliding with
    one on a unique key left out (an ``EXISTS`` over the statement's own table, :func:`_exists_seeder`)."""
    if not rows:
        return
    shape = await _catalog(conn, table)
    given = list(rows[0])
    filled = [
        column
        for column in shape.columns.values()
        if column.name not in given and not column.generated and _seedable(column)
    ]
    names = [*given, *(column.name for column in filled)]
    marks = ", ".join(f"${index}" for index in range(1, len(names) + 1))
    conflict = " ON CONFLICT DO NOTHING" if beside else ""
    await conn.executemany(
        f"INSERT INTO {table} ({', '.join(names)}) VALUES ({marks}){conflict}",  # noqa: S608 - trusted identifiers
        [
            (*(row[name] for name in given), *(_seed_value(shape, column, first + index) for column in filled))
            for index, row in enumerate(rows)
        ],
    )


#: an ``EXISTS (`` in a statement; the sub-select it opens runs to its closing parenthesis
_EXISTS_OPEN: Final = re.compile(r"\bEXISTS\s*\(", re.IGNORECASE)
#: the sub-select an ``EXISTS`` guard holds: one table under an alias, matched by equalities
_EXISTS_SELECT: Final = re.compile(
    r"^\s*SELECT\s+1\s+FROM\s+(?P<table>[A-Za-z_][\w.]*)\s+(?:AS\s+)?(?P<alias>[A-Za-z_]\w*)\s+WHERE\s+(?P<where>.+?)\s*$",
    re.IGNORECASE | re.DOTALL,
)
#: one side of an equality in an ``EXISTS`` sub-select: a parameter, a literal, or a qualified column
_EXISTS_TERM: Final = re.compile(
    r"^\s*(?:\$(?P<param>\d+)(?:::[\w.]+)?|'(?P<text>(?:[^']|'')*)'|(?P<number>-?\d+)"
    r"|(?P<qualifier>[A-Za-z_]\w*)\.(?P<column>[A-Za-z_]\w*))\s*$"
)
#: where an ``EXISTS`` guard's related rows are numbered from (their columns no equality fixes), past every seeded row
_EXISTS_ROWS_FROM: Final[int] = 800_000


@dataclass(frozen=True)
class _ExistsGuard:
    """an ``EXISTS`` sub-select in an entry's statement: where it stands (``EXISTS`` up to its closing parenthesis), the
    table it reads, and each column of that table it matches with what: the outer row's column (``outer``), a
    parameter's number (``param``) or a literal (``literal``)."""

    start: int
    end: int
    table: str
    matched: tuple[tuple[str, str, Any], ...]


def _closing(sql: str, opened: int) -> int:
    """the place of the parenthesis closing the one at ``opened`` (quoted text skipped)."""
    depth, quoted = 0, False
    for place in range(opened, len(sql)):
        char = sql[place]
        if char == "'":
            quoted = not quoted
        elif not quoted and char == "(":
            depth += 1
        elif not quoted and char == ")":
            depth -= 1
            if depth == 0:
                return place
    raise AssertionError(f"an EXISTS sub-select is never closed: {sql[opened:]!r}")


def _exists_matched(entry: Mapping[str, Any], body: str) -> tuple[str, tuple[tuple[str, str, Any], ...]]:
    """the table an ``EXISTS`` sub-select reads and what it matches each of its columns with.

    :raises AssertionError: when the sub-select is anything but ``SELECT 1 FROM t a WHERE`` equalities, each between a
        column of ``a`` and the outer row's column, a parameter or a literal (the proof could not seed its rows)
    """
    selected = _EXISTS_SELECT.match(body)
    conjuncts = re.split(r"\s+AND\s+", selected.group("where"), flags=re.IGNORECASE) if selected else []
    unread = AssertionError(
        f"{entry.get('function', entry['table'])}: the proof cannot seed the rows its EXISTS ({' '.join(body.split())}) reads: only "
        "SELECT 1 FROM <table> <alias> WHERE equalities of the alias's columns with the outer row's, a parameter or a "
        "literal are seeded"
    )
    if selected is None or "(" in selected.group("where") or re.search(r"\bOR\b", selected.group("where"), re.I):
        raise unread
    alias = selected.group("alias")
    matched: list[tuple[str, str, Any]] = []
    for conjunct in conjuncts:
        unequal = re.split(r"<>|!=", conjunct)
        if len(unequal) == 2:
            # the alias's column apart from the outer row's: every related row's unseeded columns are its own
            # (numbered past every seeded row), so it holds
            apart = [_EXISTS_TERM.match(side) for side in unequal]
            if None in apart or sorted(term.group("qualifier") == alias for term in apart if term) != [False, True]:
                raise unread
            continue
        sides = conjunct.split("=")
        if len(sides) != 2 or any(mark in conjunct for mark in "<>!"):
            raise unread
        terms = [_EXISTS_TERM.match(side) for side in sides]
        if None in terms:
            raise unread
        inner = [term for term in terms if term is not None and term.group("qualifier") == alias]
        if len(inner) != 1:
            raise unread
        (own,) = inner
        (other,) = [term for term in terms if term is not own and term is not None]
        if other.group("param"):
            matched.append((own.group("column"), "param", int(other.group("param"))))
        elif other.group("text") is not None:
            matched.append((own.group("column"), "literal", other.group("text").replace("''", "'")))
        elif other.group("number"):
            matched.append((own.group("column"), "literal", int(other.group("number"))))
        else:
            matched.append((own.group("column"), "outer", other.group("column")))
    return selected.group("table"), tuple(matched)


def _exists_guards(entry: Mapping[str, Any], old_sql: str) -> list[_ExistsGuard]:
    """each ``EXISTS`` sub-select in ``old_sql`` (one nested in another counts once, the outer), when the entry's
    guards hold one; none otherwise."""
    if not any("EXISTS" in (guard.get("literal") or "").upper() for guard in entry.get("where", ())):
        return []
    found: list[_ExistsGuard] = []
    for opened in _EXISTS_OPEN.finditer(old_sql):
        if found and opened.start() < found[-1].end:
            continue
        close = _closing(old_sql, opened.end() - 1)
        table, matched = _exists_matched(entry, old_sql[opened.end() : close])
        found.append(_ExistsGuard(opened.start(), close + 1, table, matched))
    return found


async def _as_stored(conn: Any, table: str, outer: Mapping[str, Any], needed: Sequence[str]) -> Mapping[str, Any]:
    """a seeded row as ``table`` holds it, when the row factory left a column a guard matches on to the table (a
    generated or defaulted key): found by the plain columns the seed gave it."""
    if all(name in outer for name in needed):
        return outer
    shape = await _catalog(conn, table)
    given = [
        (name, value)
        for name, value in outer.items()
        if value is not None
        and name in shape.columns
        and shape.columns[name].category in {"S", "N", "B", "D", "U"}
        and shape.columns[name].type not in {"json", "jsonb"}
    ]
    if not given:
        raise AssertionError(f"{table}: no plain seeded column finds a row its EXISTS guard matches on")
    found = await conn.fetchrow(
        f"SELECT * FROM {table} WHERE "  # noqa: S608 - the test's own table and columns
        + " AND ".join(f'"{name}" = ${place}' for place, (name, _) in enumerate(given, 1)),
        *(value for _, value in given),
    )
    if found is None:
        raise AssertionError(f"{table}: a seeded row is not found by its own seeded columns")
    return dict(found)


def _exists_seeder(
    table: str, guards: Sequence[_ExistsGuard], params: Sequence[Any]
) -> Callable[[Any, list[Mapping[str, Any]]], Any] | None:
    """seeds the rows each ``EXISTS`` guard reads: for every other seeded row, one row of the guard's
    table matching it (the outer row's columns, the parameters and literals the sub-select names), so the guard holds
    for some subjects and not for the rest. Beside the table's own rows when the guard reads the statement's table.
    None when there is no guard."""
    if not guards:
        return None

    async def related(conn: Any, seeded: list[Mapping[str, Any]]) -> None:
        for place, guard in enumerate(guards):
            rows: list[dict[str, Any]] = []
            needed = [value for _, kind, value in guard.matched if kind == "outer"]
            for index, seed in enumerate(seeded):
                # half the rows, the half alternating with the case's size: a read naming only a few rows (an
                # ``= ANY`` of two) then sees the guard hold for one of them in some cases and fail in others
                if (index + len(seeded)) % 2:
                    continue
                outer = await _as_stored(conn, table, seed, needed)
                row = {
                    column: outer.get(value) if kind == "outer" else params[value - 1] if kind == "param" else value
                    for column, kind, value in guard.matched
                }
                if None not in row.values():
                    rows.append(row)
            await _drop_checks(conn, guard.table)
            await _insert_filled(conn, guard.table, rows, first=_EXISTS_ROWS_FROM + place * 10_000, beside=True)

    return related


def _both(
    first: Callable[[Any, list[Mapping[str, Any]]], Any] | None,
    then: Callable[[Any, list[Mapping[str, Any]]], Any] | None,
) -> Callable[[Any, list[Mapping[str, Any]]], Any] | None:
    """one seeder of related rows running ``first`` then ``then`` (either may be None)."""
    if first is None or then is None:
        return first or then

    async def related(conn: Any, seeded: list[Mapping[str, Any]]) -> None:
        await first(conn, seeded)
        await then(conn, seeded)

    return related


async def _assert_guards_decide(
    conn: Any,
    entry: Mapping[str, Any],
    old_sql: str,
    params: Sequence[Any],
    *,
    wrap: Callable[[str], str] = lambda sql: sql,
    **same: Any,
) -> None:
    """each ``EXISTS`` guard in ``old_sql`` decided some row each way over the seed cases: read as ``FALSE`` the
    statement gives other rows (it held for a subject that mattered), and read as ``TRUE`` other rows again (it failed
    for one). Otherwise the two sides agreeing proves nothing about the guard (its related rows unseeded, it is false on
    both). ``wrap``: the statement as the proof compares it (a count's ``SELECT (...) AS answer``); ``same``: the rest
    of :func:`~threetears.core.testing.same_results.assert_same_results`' arguments, as the entry's proof gives them.

    :raises AssertionError: naming the guard that never held, or never failed, for a row that mattered
    """
    for guard in _exists_guards(entry, old_sql):
        exists = old_sql[guard.start : guard.end]
        for stands, never in ((f"(FALSE AND {exists})", "held"), (f"(TRUE OR {exists})", "failed")):
            # the sub-select kept beside the constant, so each parameter it alone names keeps its type
            variant = wrap(old_sql[: guard.start] + stands + old_sql[guard.end :])

            async def read_as(c: Any, sql: str = variant) -> list[Any]:
                return list(await c.fetch(sql, *params))

            try:
                await assert_same_results(conn, old_sql=wrap(old_sql), params=params, helper=read_as, **same)
            except AssertionError:  # NOSILENT: a difference is the answer sought: the guard decided a row this way
                continue
            constant = stands.split()[0].lstrip("(")
            raise AssertionError(
                f"{entry.get('function', entry['table'])}: its EXISTS over {guard.table} never {never} for a row that "
                f"mattered over the seed cases (read as {constant} the statement gives the same rows), so the proof "
                "shows nothing about it"
            )


def _guard_params(
    shape: CatalogTable,
    entry: Mapping[str, Any],
    params: list[Any],
    bound: set[int],
    overrides: Mapping[str, Callable[[Seeded], Any]],
) -> list[Any]:
    """``params`` grown to every parameter the entry's guards name, each one no pin binds (not in ``bound``) given the
    first seeded row's value of the column its guard compares it with: a range from that row keeps some rows and
    leaves others."""
    first = Seeded(index=0, case="params", tenant=0, null=False, tie=0)
    total = max([len(params), *(number for guard in entry.get("where", ()) for number in guard["params"])])
    grown = [*params, *([None] * (total - len(params)))]
    pinned = {pin["column"]: grown[pin["param"] - 1] for pin in entry["pins"] if pin["kind"] in {"param", "nullsafe"}}
    for guard in entry.get("where", ()):
        for number, compared in zip(guard["params"], guard["compared"], strict=True):
            if number in bound:
                continue
            if compared in pinned and "EXISTS" in (guard.get("literal") or "").upper():
                # an EXISTS matching a column the statement also pins, by a parameter of its own (a copy under one
                # name giving way to a row under another): another value than the pin's, or the row matched is the
                # pinned row itself and the guard holds for every row
                kept_apart = shape.columns[compared]
                apart = (
                    _value(kept_apart, 1) if _value(kept_apart, 1) != pinned[compared] else _value(kept_apart, 999_999)
                )
                grown[number - 1] = apart
                bound.add(number)
                continue
            if compared == ":bool":
                # a truth value standing on its own (``($1 OR col <> 'x')``): False, so the predicate beside it decides
                grown[number - 1] = False
                bound.add(number)
                continue
            column = shape.columns.get(compared)
            if column is None:
                raise AssertionError(f"{entry['table']}: a guard compares ${number} with {compared}, no column of it")
            grown[number - 1] = overrides[compared](first) if compared in overrides else _value(column, 0)
            bound.add(number)
    return grown


def _guarded_params(
    shape: CatalogTable,
    entry: Mapping[str, Any],
    overrides: Mapping[str, Callable[[Seeded], Any]],
    *,
    nulled: bool,
) -> tuple[Callable[[Seeded], dict[str, Any]], list[Any]]:
    """:func:`row_factory`'s row and parameters for a read whose guards name parameters too: the pins numbered
    ``$1..`` among themselves for the row factory, each then placed at its own number, the guards' own after."""
    if not entry.get("where") and not entry.get("nearest"):
        return row_factory(shape, entry, overrides, nulled=nulled)
    numbered = sorted({pin["param"] for pin in entry["pins"] if pin["kind"] in _BOUND})
    compact = {number: place + 1 for place, number in enumerate(numbered)}
    pins = [{**pin, "param": compact[pin["param"]]} if pin["kind"] in _BOUND else pin for pin in entry["pins"]]
    row, pinned = row_factory(shape, {**entry, "pins": pins}, overrides, nulled=nulled)
    params: list[Any] = [None] * max(numbered or [0])
    for number, place in compact.items():
        params[number - 1] = pinned[place - 1]
    return row, _guard_params(shape, entry, params, set(compact), overrides)


async def assert_rewrite_same(conn: Any, entry: Mapping[str, Any], *, overrides: _Overrides | None = None) -> None:
    """the entry's helper call gives what its old statement gave, over every seed case, on ``conn``'s database.

    :param conn: an asyncpg connection to a migrated test database, as a superuser
    :ptype conn: Any
    :param entry: the manifest entry
    :ptype entry: Mapping[str, Any]
    :param overrides: per table, column -> value of a seed, where the generic row does not fit
    :ptype overrides: _Overrides | None
    :return: nothing
    :rtype: None
    :raises AssertionError: naming each case whose rows differ
    """
    if entry.get("shape") == "sweep":
        await _assert_sweep_same(conn, entry)
        return
    if entry.get("shape") == "write":
        await _assert_write_same(conn, entry, overrides=overrides)
        return
    if entry.get("shape") == "rows":
        await _assert_rows_same(conn, entry, overrides=overrides, nulled=False)
        if any(pin["kind"] == "nullsafe" for pin in entry["pins"]):
            await _assert_rows_same(conn, entry, overrides=overrides, nulled=True)
        return
    if entry.get("shape") == "aggregate":
        for part in entry["parts"]:
            sub = _part_entry(entry, part)
            if sub["helper"] == "aggregate_keyed":
                await _assert_count_same(conn, sub, overrides=overrides, nulled=False)
            else:
                await _assert_point_same(conn, sub, overrides=overrides, nulled=False)
        return
    if entry.get("shape") == "count":
        await _assert_count_same(conn, entry, overrides=overrides, nulled=False)
        if any(pin["kind"] == "nullsafe" for pin in entry["pins"]):
            await _assert_count_same(conn, entry, overrides=overrides, nulled=True)
        return
    if entry.get("joins"):
        await _assert_join_same(conn, entry, overrides=overrides)
        return
    if entry.get("chain") and "to" in entry["chain"]:
        await _assert_reached_same(conn, entry)
        return
    if entry.get("chain"):
        await _assert_chain_same(conn, entry)
        return
    await _assert_point_same(conn, entry, overrides=overrides, nulled=False)
    if any(pin["kind"] == "nullsafe" for pin in entry["pins"]):
        await _assert_point_same(conn, entry, overrides=overrides, nulled=True)


#: a chain proof's rows: (its place, the place its link names or None); a chain of four, an unlinked row, and a cycle
#: of three
_CHAIN_LINKS: Final[tuple[tuple[int, int | None], ...]] = (
    (0, 1),
    (1, 2),
    (2, 3),
    (3, None),
    (4, None),
    (5, 6),
    (6, 7),
    (7, 5),
)


async def _assert_chain_same(conn: Any, entry: Mapping[str, Any]) -> None:
    """a chain entry's ``read_link_chain`` call gives what its recursive statement gave: the table seeded with a chain
    of four rows, a row linking nowhere, and a cycle of three; walked from the chain's head, from its last row, from the
    cycle (round it, under a bound of rows), and from a key no row holds, every row and column compared. A stamped
    table's rows are compared distinct (its walk ends a cycle where it comes back: the module's docstring)."""
    table, key, link = entry["table"], entry["chain"]["key"], entry["chain"]["link"]
    await _drop_checks(conn, table)
    shape = await _catalog(conn, table)
    for column in (key, link):
        if column not in shape.columns:
            raise AssertionError(f"{table}: the chain names {column}, which the table has no column of")
    keys = [_value(shape.columns[key], 700_000 + place) for place, _ in _CHAIN_LINKS]
    rows = [{key: keys[place], link: None if linked is None else keys[linked]} for place, linked in _CHAIN_LINKS]
    missing = _value(shape.columns[key], 799_999)
    columns = tuple(entry["columns"])
    differences = []
    await conn.execute("SET session_replication_role = replica")
    try:
        for start, most in ((keys[0], 10), (keys[3], 10), (keys[5], 7), (keys[0], 2), (missing, 10)):
            transaction = conn.transaction()
            await transaction.start()
            try:
                await seed_rows(conn, table, rows)
                old = [dict(row) for row in await conn.fetch(entry["old_sql"], start, most)]
                new = await read_link_chain(conn, table, key=key, link=link, start=start, most=most, columns=columns)
            finally:
                await transaction.rollback()
            said, walked = sorted(map(repr, old)), sorted(map(repr, new))
            if shape.stamped:
                said, walked = sorted(set(said)), sorted(set(walked))
            if said != walked:
                differences.append(f"from {start!r} at most {most}: the statement {old}, the helper {new}")
    finally:
        await conn.execute("SET session_replication_role = DEFAULT")
    assert not differences, f"{entry['function']}: " + "; ".join(differences)


#: a walk proof's links: (the node a row is reached by, the node it leads to, whether its follow / by pins hold);
#: a cycle of three, a branch off it, a row whose pins do not hold (its node reached, never walked past), a row
#: leading into the cycle from outside, and a node with no row
_REACHED_LINKS: Final[tuple[tuple[int, int, bool], ...]] = (
    (0, 1, True),
    (1, 2, True),
    (2, 0, True),
    (1, 3, True),
    (3, 4, False),
    (4, 6, True),
    (5, 1, True),
)


def _held_value(column: CatalogColumn, pin: Mapping[str, Any], *, held: bool) -> Any:
    """a walk row's pinned column: the pin's literal (``held``), or another value."""
    return _join_pin_value(column, pin, held=held)


async def _assert_reached_same(conn: Any, entry: Mapping[str, Any]) -> None:
    """a walk entry's ``read_reached`` call gives what its recursive statement gave: the table seeded with
    :data:`_REACHED_LINKS` (a cycle, a branch, a row its pins stop, a way in from outside), walked from every node and
    from one no row holds, every answered row compared (both answer distinct rows, in no promised order)."""
    table, walk = entry["table"], entry["chain"]
    on, to = walk["on"], walk["to"]
    await _drop_checks(conn, table)
    shape = await _catalog(conn, table)
    pinned = [*walk["follow"], *walk["by"]]
    for column in (on, to, *(pin["column"] for pin in (*pinned, *entry["pins"]))):
        if column not in shape.columns:
            raise AssertionError(f"{table}: the walk names {column}, which the table has no column of")
    nodes = [_value(shape.columns[on], 700_000 + place) for place in range(8)]
    rows = []
    for source, target, held in _REACHED_LINKS:
        row = {on: nodes[source], to: nodes[target]}
        for pin in pinned:
            row[pin["column"]] = _held_value(shape.columns[pin["column"]], pin, held=held)
        rows.append(row)
    # the start's own pins other than ``on`` (a downstream walk's source kind): the value the walked rows hold
    held_by = {pin["column"]: rows[0][pin["column"]] for pin in pinned}
    columns = tuple(entry["columns"])
    differences = []
    await conn.execute("SET session_replication_role = replica")
    try:
        for place in [*range(len(nodes)), None]:
            node = _value(shape.columns[on], 799_999) if place is None else nodes[place]
            params = []
            for pin in entry["pins"]:
                column = pin["column"]
                params.append(node if column in (on, to) else held_by.get(column, rows[0].get(column)))
            start = {pin["column"]: params[index] for index, pin in enumerate(entry["pins"])}
            transaction = conn.transaction()
            await transaction.start()
            try:
                await seed_rows(conn, table, rows)
                old = [dict(row) for row in await conn.fetch(entry["old_sql"], *params)]
                new = await read_reached(
                    conn,
                    table,
                    start=start,
                    on=on,
                    to=to,
                    columns=columns,
                    by=_by({"pins": walk["by"]}, ()) or None,
                    follow=_by({"pins": walk["follow"]}, ()) or None,
                )
            finally:
                await transaction.rollback()
            if sorted(map(repr, old)) != sorted(map(repr, new)):
                differences.append(f"from {start!r}: the statement {old}, the helper {new}")
    finally:
        await conn.execute("SET session_replication_role = DEFAULT")
    assert not differences, f"{entry['function']}: " + "; ".join(differences)


#: the stray rows a joined table holds that no read row's values match
_JOIN_STRAYS: Final = 2


def _join_pin_value(column: CatalogColumn, pin: Mapping[str, Any], *, held: bool) -> Any:
    """a joined table's pinned column on a seeded row: the pin's value (``held``), or another."""
    if pin["kind"] == "null":
        return None if held else _value(column, 0)
    literal = pin["literal"][0] if pin["kind"] == "anylit" else pin["literal"]
    if held:
        return literal
    other = _other(column, literal)
    while pin["kind"] == "anylit" and other in pin["literal"]:
        other = _other(column, other)
    return other


def _joined_rows(
    shape: CatalogTable, join: Mapping[str, Any], seeded: Sequence[Mapping[str, Any]]
) -> list[dict[str, Any]]:
    """a joined table's rows for one seed case, from the read's seeded rows: for each distinct value the read's rows
    hold in the columns it is joined on (a NULL part matches nothing, so none), in turn: one row matching it; two (where
    no unique key of the joined table's columns and pins forbids it) and one matching it but for a pin; none, but one
    matching it but for a pin. Then rows matching no read row. Each row fixes its join and pin columns only."""
    on: dict[str, str] = dict(join["on"])
    pins = {pin["column"]: pin for pin in join["pins"]}
    for column in [*on, *pins]:
        if column not in shape.columns:
            raise AssertionError(f"{join['table']}: the join names {column}, which the table has no column of")
    fixed = set(on) | set(pins)
    twice = not any(unique <= fixed for unique in shape.unique)
    unpinned = bool(pins) and not any(unique <= set(on) for unique in shape.unique)
    values: list[tuple[Any, ...]] = []
    for row in seeded:
        value = tuple(row[ours] for ours in on.values())
        if all(part is not None for part in value) and value not in values:
            values.append(value)

    def made(value: Sequence[Any], *, held: bool) -> dict[str, Any]:
        made_row = dict(zip(on, value, strict=True))
        for column, pin in pins.items():
            made_row[column] = _join_pin_value(shape.columns[column], pin, held=held)
        return made_row

    rows: list[dict[str, Any]] = []
    for place, value in enumerate(values):
        if place % 3 == 0:
            rows.append(made(value, held=True))
        elif place % 3 == 1:
            rows += [made(value, held=True)] * (2 if twice else 1)
            if unpinned:
                rows.append(made(value, held=False))
        elif unpinned:
            rows.append(made(value, held=False))
    for stray in range(_JOIN_STRAYS):
        rows.append(made([_value(shape.columns[column], 800_000 + stray) for column in on], held=True))
    # a counted join's table: every nullable column it does not join or pin on NULL on every other row (whatever the
    # entry records it counts), so a count of the rows where a column holds a value differs from a count of every row
    rows = [dict(made_row) for made_row in rows]
    if join.get("counts"):
        for column in shape.columns.values():
            if column.name in fixed or not column.nullable or column.generated or not _seedable(column):
                continue
            for place, made_row in enumerate(rows):
                made_row[column.name] = None if place % 2 == 1 else _value(column, 900_000 + place)
    return rows


async def _assert_join_same(conn: Any, entry: Mapping[str, Any], *, overrides: _Overrides | None) -> None:
    """a joined read's ``read_by_joined`` call gives what its old statement gave, over every seed case: the read's
    table seeded as a point read's, each joined table from the read's seeded rows (:func:`_joined_rows`), compared as
    every row and column, in the order's values when ordered."""
    table = entry["table"]
    await _drop_checks(conn, table)
    shape = await _catalog(conn, table)
    row, params = _guarded_params(shape, entry, (overrides or {}).get(table, {}), nulled=False)
    by = _by(entry, params)
    where = _where(entry, params)
    columns = _selected(entry["columns"])
    order = [_sort(term) for term in entry.get("order", ())]
    joined_shapes: dict[str, CatalogTable] = {}
    for join in entry["joins"]:
        await _drop_checks(conn, join["table"])
        joined_shapes[join["table"]] = await _catalog(conn, join["table"])
    joins = [
        Joined(
            join["table"],
            on=dict(join["on"]),
            columns=dict(join["columns"]),
            left=join["left"],
            by=_by({"pins": join["pins"]}, ()) or None,
            matched=join["matched"] or None,
            counts=dict(join.get("counts") or {}),
        )
        for join in entry["joins"]
    ]

    async def related(c: Any, seeded: list[Mapping[str, Any]]) -> None:
        for join in entry["joins"]:
            await seed_rows(c, join["table"], _joined_rows(joined_shapes[join["table"]], join, seeded))

    # a page (``limit``): its LIMIT bound inside the seeded rows, compared exact before the boundary
    limit = entry.get("limit")
    rows: int | None = None
    if limit is not None:
        rows = _TOP_N if "param" in limit else int(limit["literal"])
        if "param" in limit:
            params = [*params, _TOP_N]
    own = entry.get("order", ())[: entry["key_from"]] if limit is not None else entry.get("order", ())
    await conn.execute("SET session_replication_role = replica")
    try:
        await assert_same_results(
            conn,
            table=table,
            row=row,
            old_sql=entry["old_sql"],
            params=params,
            helper=lambda c: read_by_joined(
                c, table, by=by, columns=columns, joins=joins, where=where, order=order, limit=rows
            ),
            columns=_compared(conn, entry),
            order_by=[term.get("shown", term["column"]) for term in own] or None,
            ordered=bool(order),
            related=related,
            limited=limit is not None,
        )
    finally:
        await conn.execute("SET session_replication_role = DEFAULT")


def _compared(conn: Any, entry: Mapping[str, Any]) -> list[str] | None:
    """the columns a read proof compares: every column (None) unless the entry reads every column (``SELECT *``, a
    joined read's ``dt.*``: no recorded columns) of a stamped table, whose ``*`` answers its L3 columns no declaration
    names (the module's docstring); then its declared columns, and each join's aliases (its columns and counts).

    :param conn: the connection the proof runs on
    :ptype conn: Any
    :param entry: the manifest entry
    :ptype entry: Mapping[str, Any]
    :return: the columns compared, or None for every column
    :rtype: list[str] | None
    """
    if entry.get("columns") is not None:
        return None
    declared = stamped_table(entry["table"], l3=reads_l3(conn))
    if declared is None:
        return None
    aliases = [alias for join in entry.get("joins") or () for alias in (*join["columns"], *(join.get("counts") or {}))]
    return list(dict.fromkeys([*declared.columns, *aliases]))


def _sort(term: Mapping[str, Any]) -> Sort:
    """a listing entry's ``ORDER BY`` term as the ``Sort`` its ``read_by`` call takes."""
    return Sort(term["column"], descending=term["descending"], nulls=term["nulls"])


async def _assert_point_same(
    conn: Any, entry: Mapping[str, Any], *, overrides: _Overrides | None, nulled: bool
) -> None:
    """the read entry's helper call gives what its old statement gave, over every seed case; ``nulled``: each
    null-safe pin bound None over rows holding NULL there (:func:`row_factory`)."""
    table = entry["table"]
    await _drop_checks(conn, table)
    shape = await _catalog(conn, table)
    seeds = dict((overrides or {}).get(table, {}))
    if entry.get("nearest"):
        seeds[entry["nearest"]["column"]] = _nearby(shape, entry["nearest"]["column"])
    row, params = _guarded_params(shape, entry, seeds, nulled=nulled)
    by = _by(entry, params)
    where = _where(entry, params)
    columns = _selected(entry["columns"])
    old_sql = entry["old_sql"]
    order = [_sort(term) for term in entry.get("order", ())]
    await conn.execute("SET session_replication_role = replica")
    try:
        if entry.get("nearest"):
            await _assert_nearest_same(conn, entry, row, params, by, where, shape)
            return
        if entry.get("shape") == "first":
            await _assert_first_same(conn, entry, row, params, by, order, where)
            return
        answered: dict[Any, list[int]] = {}
        cases = _clause_cases(old_sql, params, where, entry)
        for case in cases:
            answered[case.subject] = await _assert_read_case(conn, entry, row, case, by, columns, order)
        _assert_clause_restricts(entry, answered)
        await _assert_guards_decide(
            conn,
            entry,
            cases[0].old_sql,
            cases[0].params,
            wrap=lambda sql: _widened(sql, columns, entry.get("order", ()))[0],
            table=table,
            row=row,
            order_by=[term["column"] for term in entry.get("order", ())] or None,
            ordered=bool(order),
            related=cases[0].related,
        )
    finally:
        await conn.execute("SET session_replication_role = DEFAULT")


async def _assert_read_case(
    conn: Any,
    entry: Mapping[str, Any],
    row: Callable[[Seeded], dict[str, Any]],
    case: _ClauseCase,
    by: dict[str, Any],
    columns: tuple[Any, ...] | None,
    order: list[Sort],
) -> list[int]:
    """one case of a read entry: every row its key names (``read_by``), then the one row or value it read; answers
    the old statement's row count in each seed case."""
    table, old_sql, params, where = entry["table"], case.old_sql, case.params, case.where
    proof_sql, proof_columns = _widened(old_sql, columns, entry.get("order", ()))
    compared = _compared(conn, entry)
    answered = await assert_same_results(
        conn,
        table=table,
        row=row,
        old_sql=proof_sql,
        params=params,
        helper=lambda c: read_by(c, table, by=by, columns=proof_columns, records=True, order=order, where=where),
        columns=compared,
        order_by=[term["column"] for term in entry.get("order", ())] or None,
        ordered=bool(order),
        related=case.related,
    )
    if entry["helper"] == "read_row":

        async def one_row(c: Any) -> list[Any]:
            found = await read_row(c, table, by=by, columns=columns, records=True, where=where)
            return [] if found is None else [found]

        await assert_same_results(
            conn,
            table=table,
            row=row,
            old_sql=f"SELECT * FROM ({old_sql}) AS o LIMIT 1",  # noqa: S608 - the manifest's own statement
            params=params,
            helper=one_row,
            columns=compared,
            related=case.related,
        )
    elif entry["helper"] == "read_value":
        # a read_value reads one plain column (the codemod refuses an expression there)
        column: str = entry["columns"][0]

        async def one_value(c: Any) -> list[dict[str, Any]]:
            return [{column: await read_value(c, table, by=by, column=column, where=where)}]

        await assert_same_results(
            conn,
            table=table,
            row=row,
            old_sql=f'SELECT (SELECT o."{column}" FROM ({old_sql}) AS o LIMIT 1) AS "{column}"',  # noqa: S608
            params=params,
            helper=one_value,
            related=case.related,
        )
    return [len(rows) for rows in answered]


#: an aggregate's class, by its SQL function
_AGGREGATES: Final[dict[str, Any]] = {"count": Count, "max": Max, "min": Min, "sum": Sum}


def _aggregate_of(item: Mapping[str, Any]) -> Any:
    """one aggregate item of an aggregate entry's part as ``aggregate_keyed`` takes it."""
    column = item["column"]
    made = _AGGREGATES[item["function"]]
    return made() if column is None else made(f't."{column}"')


def _aggregate_text(item: Mapping[str, Any]) -> str:
    """one aggregate item as the codemod writes it: ``Count()``, ``Max('t."col"')``."""
    made = _AGGREGATES[item["function"]].__name__
    if item["column"] is None:
        return f"{made}()"
    expression = 't."' + item["column"] + '"'
    return f"{made}({expression!r})"


def _renumbered_pin(pin: Mapping[str, Any], place: Mapping[int, int]) -> dict[str, Any]:
    return {
        **pin,
        "param": None if pin.get("param") is None else place[pin["param"]],
        "params": [place[number] for number in pin.get("params") or ()],
    }


def _part_entry(entry: Mapping[str, Any], part: Mapping[str, Any]) -> dict[str, Any]:
    """one part of an aggregate entry as an entry of its own: its statement (``sql``, numbered from ``$1``), its pins
    and guards numbered as it is, its arguments; a count entry of its aggregates (``items``), or a ``read_row`` point
    entry of its columns."""
    numbers = sorted(
        {
            number
            for pin in (*part["pins"], *part["guards"])
            for number in ([pin["param"]] if pin.get("param") is not None else list(pin.get("params") or ()))
        }
    )
    place = {number: index for index, number in enumerate(numbers, start=1)}
    sub: dict[str, Any] = {
        "path": entry.get("path"),
        "function": entry.get("function"),
        "table": part["table"],
        "old_sql": part["sql"],
        "pins": [_renumbered_pin(pin, place) for pin in part["pins"]],
        "where": [_renumbered_pin(guard, place) for guard in part["guards"]],
        "args": [entry["args"][number - 1] for number in numbers],
    }
    if part["items"][0]["function"] == "value":
        return {**sub, "shape": "point", "helper": "read_row", "columns": [item["column"] for item in part["items"]]}
    return {**sub, "shape": "count", "helper": "aggregate_keyed", "columns": None, "items": list(part["items"])}


async def _assert_count_same(
    conn: Any, entry: Mapping[str, Any], *, overrides: _Overrides | None, nulled: bool
) -> None:
    """a count entry's helper answers what its old statement answered, over every seed case: the count of the rows
    its pins name (``aggregate_keyed``), or whether any is held (``holds_any``)."""
    table = entry["table"]
    await _drop_checks(conn, table)
    shape = await _catalog(conn, table)
    row, params = _guarded_params(shape, entry, (overrides or {}).get(table, {}), nulled=nulled)
    by = _by(entry, params)
    where = _where(entry, params)

    await conn.execute("SET session_replication_role = replica")
    try:
        counted_by: dict[Any, list[int]] = {}
        cases = _clause_cases(entry["old_sql"], params, where, entry)
        for case in cases:

            async def answered(c: Any, guards: list[Fragment] = case.where) -> list[dict[str, Any]]:
                if entry["helper"] == "holds_any":
                    return [{"answer": await holds_any(c, table, order=entry["walk"], by=by)}]
                if entry.get("items"):
                    aggregates = {item["name"]: _aggregate_of(item) for item in entry["items"]}
                    return await aggregate_keyed(c, table, aggregates=aggregates, by=by, where=guards)
                counted = await aggregate_keyed(c, table, aggregates={"n": Count()}, by=by, where=guards)
                return [{"answer": counted[0]["n"]}]

            olds = await assert_same_results(
                conn,
                table=table,
                row=row,
                # the manifest's own statement: an aggregate entry's one row as it is, a count's one value
                old_sql=(
                    f"SELECT * FROM ({case.old_sql}) AS o"  # noqa: S608
                    if entry.get("items")
                    else f'SELECT ({case.old_sql}) AS "answer"'  # noqa: S608
                ),
                params=case.params,
                helper=answered,
                related=case.related,
            )
            if not entry.get("items"):
                counted_by[case.subject] = [int(dict(rows[0])["answer"] or 0) for rows in olds]
        _assert_clause_restricts(entry, counted_by)
        await _assert_guards_decide(
            conn,
            entry,
            cases[0].old_sql,
            cases[0].params,
            wrap=lambda sql: f'SELECT ({sql}) AS "answer"',  # noqa: S608 - the manifest's own statement
            table=table,
            row=row,
            related=cases[0].related,
        )
    finally:
        await conn.execute("SET session_replication_role = DEFAULT")


#: the rows a top-n read's ``LIMIT $n`` is bound to in the comparison: inside the seed cases' 12- and 25-row tables,
#: so the boundary falls among the rows (and among the tied ones)
_TOP_N: Final[int] = 3


async def _assert_first_same(
    conn: Any,
    entry: Mapping[str, Any],
    row: Callable[[Seeded], dict[str, Any]],
    params: list[Any],
    by: dict[str, Any],
    order: list[Sort],
    where: list[Fragment],
) -> None:
    """a first-of or top-n entry (shape ``first``): ``keyset_page``'s first page, its order completed by the key, gives
    the old ``LIMIT`` statement's rows (:func:`~threetears.core.testing.same_results.assert_same_results`,
    ``limited``: exact before the boundary, sort values at it)."""
    table = entry["table"]
    limit = entry["limit"]
    if "param" in limit:
        params = [*params, _TOP_N]
        rows = _TOP_N
    else:
        rows = int(limit["literal"])
    own = entry["order"][: entry["key_from"]]
    cases = _clause_cases(entry["old_sql"], params, where, entry)
    for case in cases:
        proof_sql, proof_columns = _widened(case.old_sql, _selected(entry["columns"]), own)

        async def first_page(
            c: Any, guards: list[Fragment] = case.where, selected: tuple[Any, ...] | None = proof_columns
        ) -> list[Any]:
            return (
                await keyset_page(
                    c,
                    table,
                    columns=selected,
                    by=by,
                    where=guards,
                    order=order,
                    limit=rows,
                    records=True,
                )
            ).rows

        await assert_same_results(
            conn,
            table=table,
            row=row,
            old_sql=proof_sql,
            params=case.params,
            helper=first_page,
            columns=_compared(conn, entry),
            order_by=[term["column"] for term in own],
            ordered=True,
            limited=True,
            related=case.related,
        )
    await _assert_guards_decide(
        conn,
        entry,
        cases[0].old_sql,
        cases[0].params,
        wrap=lambda sql: _widened(sql, _selected(entry["columns"]), own)[0],
        table=table,
        row=row,
        order_by=[term["column"] for term in own],
        ordered=True,
        limited=True,
        related=cases[0].related,
    )


#: the page a paged entry's call is proven at: the seed cases' own page, so their 25 and 12 rows are read in several
#: statements, each past the place of the one before, and their page boundary is one full statement and one past it.
#: A page of one row proves no more (the same statements, a smaller LIMIT) and sends five times the statements: on
#: YugabyteDB one entry's proof then ran past ten minutes (2026-11-30)
_ROWS_PAGE: Final[int] = 5

#: the keywords a paged entry's ``keyset_rows`` call may write: ``visible`` and ``with_gone`` change the rows read
_ROWS_KEYWORDS: Final[frozenset[str]] = frozenset({"columns", "by", "order", "page", "where"})


def _term(sort: Sort) -> dict[str, Any]:
    """a ``Sort`` as a paged entry records it."""
    return {
        "column": sort.column,
        "cast": sort.cast,
        "descending": sort.descending,
        "nullable": sort.nullable,
        "nulls": sort.nulls,
    }


def _module_of(path: str) -> str:
    """the importable module a repo-relative source path is (its part after ``src/``).

    :raises AssertionError: when the path is under no ``src/``
    """
    parts = Path(path).with_suffix("").parts
    assert "src" in parts, f"{path}: not under a src/ directory, so its module cannot be imported"
    return ".".join(parts[len(parts) - parts[::-1].index("src") :])


def _evaluated(path: str, written: ast.expr) -> Any:
    """the value of an expression a module writes, evaluated in that module's namespace: a constant it names, one it
    imports, or a call of its own (``_every_column("groups")``). The module is imported as the repo's tests import it."""
    namespace = vars(importlib.import_module(_module_of(path)))
    # the source's own expression, from the module the proof is of; never text from elsewhere
    return eval(compile(ast.Expression(written), path, "eval"), dict(namespace))  # noqa: S307


def _old_names(conn: Any, entry: Mapping[str, Any]) -> list[str] | None:
    """the columns the old statement read, by name: its recorded columns (an expression's alias), a stamped table's
    declared ones for ``SELECT *``, or None (every column of a table with no declaration)."""
    if entry["columns"] is None:
        return _compared(conn, entry)
    return [column if isinstance(column, str) else column["alias"] for column in entry["columns"]]


def _rows_compared(entry: Mapping[str, Any], old: Sequence[str] | None) -> list[str]:
    """the columns a paged entry's proof compares: those the call reads that the old statement read too.

    :raises AssertionError: when the call reads a column the statement did not that no sort term names (it would
        answer what the statement never did), or nothing both read
    """
    read: list[str] = list(entry["read"])
    if old is None:
        return read
    sorted_by = {term["column"] for term in entry["order"]}
    beyond = [column for column in read if column not in old and column not in sorted_by]
    assert not beyond, f"{entry['function']}: keyset_rows reads {beyond}, which the statement did not read"
    compared = [column for column in read if column in old]
    assert compared, f"{entry['function']}: keyset_rows reads no column the statement read"
    return compared


async def _assert_rows_same(conn: Any, entry: Mapping[str, Any], *, overrides: _Overrides | None, nulled: bool) -> None:
    """a paged entry (shape ``rows``): ``keyset_rows`` read page after page to the last gives every row the old
    statement gave, over every seed case, at :data:`_ROWS_PAGE`, compared on the columns both read."""
    table = entry["table"]
    await _drop_checks(conn, table)
    shape = await _catalog(conn, table)
    row, params = _guarded_params(shape, entry, dict((overrides or {}).get(table, {})), nulled=nulled)
    by = _by(entry, params)
    where = _where(entry, params)
    order = [Sort(**term) for term in entry["order"]]
    read = tuple(entry["read"])
    compared = _rows_compared(entry, _old_names(conn, entry))
    await conn.execute("SET session_replication_role = replica")
    try:
        cases = _clause_cases(entry["old_sql"], params, where, entry)
        for case in cases:

            async def every_page(c: Any, guards: list[Fragment] = case.where) -> list[Any]:
                return await keyset_rows(c, table, columns=read, by=by, order=order, page=_ROWS_PAGE, where=guards)

            await assert_same_results(
                conn,
                table=table,
                row=row,
                old_sql=case.old_sql,
                params=case.params,
                helper=every_page,
                columns=compared,
                ordered=False,
                page_size=_ROWS_PAGE,
                related=case.related,
            )
        await _assert_guards_decide(
            conn,
            entry,
            cases[0].old_sql,
            cases[0].params,
            table=table,
            row=row,
            columns=compared,
            ordered=False,
            related=cases[0].related,
        )
    finally:
        await conn.execute("SET session_replication_role = DEFAULT")


def _rows_says(call: ast.Call, entry: Mapping[str, Any], function: ast.AST) -> bool:
    """whether a ``keyset_rows`` call is the paged entry's: its table, ``by`` pins and guards as recorded, the columns
    and sort its ``columns=`` / ``order=`` come to in its module (written out, or a name or call there), its page as
    written, and nothing else (no ``visible``, no ``with_gone``)."""
    if len(call.args) != 2 or not (isinstance(call.args[1], ast.Constant) and call.args[1].value == entry["table"]):
        return False
    keywords = {keyword.arg: keyword.value for keyword in call.keywords}
    if not set(keywords) <= _ROWS_KEYWORDS or not {"columns", "by", "order", "page"} <= set(keywords):
        return False
    if not _pins_say(keywords["by"], entry["pins"], entry["args"], entry["path"], function):
        return False
    if not _where_says(keywords, entry) or not _same_expression(keywords["page"], entry["page"]):
        return False
    try:
        columns = _evaluated(entry["path"], keywords["columns"])
        sorts = _evaluated(entry["path"], keywords["order"])
    except NameError:  # NOSILENT: a local's columns or sort, which the module's namespace cannot say: not the entry's
        return False
    return (
        isinstance(columns, Sequence)
        and list(columns) == list(entry["read"])
        and isinstance(sorts, Sequence)
        and all(isinstance(sort, Sort) for sort in sorts)
        and [_term(sort) for sort in sorts] == list(entry["order"])
    )


def _restated(entry: Mapping[str, Any], pin: Mapping[str, Any], value: ast.expr) -> tuple[str, str] | None:
    """an ``= ANY($n::<cast>[])`` pin whose argument was a one-element list (``[group_id]``) that the call now binds as
    its element (``by={"group_id": group_id}``): the statement restated with ``= $n`` and the element's text, the
    same rows (an array of one value matches exactly the rows equal to it); None for any other pin."""
    if pin["kind"] != "any":
        return None
    argument = ast.parse(entry["args"][pin["param"] - 1], mode="eval").body
    if not (isinstance(argument, ast.List) and len(argument.elts) == 1):
        return None
    element = ast.unparse(argument.elts[0])
    if not _same_expression(value, element):
        return None
    pattern = re.compile(
        rf"\b{re.escape(pin['column'])}\s*=\s*ANY\(\s*\${pin['param']}(?!\d)(?:::\w+\[\])?\s*\)", re.IGNORECASE
    )
    if len(pattern.findall(entry["old_sql"])) != 1:
        return None
    return pattern.sub(f"{pin['column']} = ${pin['param']}", entry["old_sql"]), element


def record_paged(repo_root: Path, entry: Mapping[str, Any]) -> dict[str, Any] | str:
    """a read entry (shape ``point``: ``read_by``, no order) whose call the module has since turned into a
    ``keyset_rows`` read of the same table in the same function, recorded as a paged entry (shape ``rows``) of the
    same old statement: what the call now reads and pins, held to the statement's rows by :func:`assert_rewrite_same`.

    A pin stays as recorded, written as before; an ``= ANY($n)`` pin over a one-element list now bound as its element
    restates the statement with ``= $n`` (the same rows). Refused, with the reason: another shape, no or several
    ``keyset_rows`` calls of the table there, a ``visible`` / ``with_gone``, a pin or guard not written as recorded, a
    sort expression, a column read beyond the statement's that no sort term names, and a record the source check
    then does not find.

    :param repo_root: the repo
    :ptype repo_root: Path
    :param entry: the manifest entry
    :ptype entry: Mapping[str, Any]
    :return: the paged entry, or why the call cannot be recorded as one
    :rtype: dict[str, Any] | str
    """
    if entry.get("shape") != "point" or entry["helper"] != "read_by" or entry.get("order") or entry.get("joins"):
        return "not a whole read_by entry"
    tree = ast.parse((repo_root / entry["path"]).read_text(encoding="utf-8"))
    function = _function(tree, entry["function"])
    if function is None:
        return f"no function {entry['function']}"
    calls = [
        node
        for node in ast.walk(function)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "keyset_rows"
        and len(node.args) == 2
        and isinstance(node.args[1], ast.Constant)
        and node.args[1].value == entry["table"]
    ]
    if len(calls) != 1:
        return f"{len(calls)} keyset_rows calls of {entry['table']} there"
    (call,) = calls
    keywords = {keyword.arg: keyword.value for keyword in call.keywords}
    if not set(keywords) <= _ROWS_KEYWORDS or not {"columns", "by", "order", "page"} <= set(keywords):
        return f"keyset_rows writes {sorted(str(name) for name in keywords)}"
    by = keywords["by"]
    recorded = {pin["column"]: pin for pin in entry["pins"]}
    if not isinstance(by, ast.Dict):
        return "its by= is not a dict of columns"
    named = [key.value for key in by.keys if isinstance(key, ast.Constant) and isinstance(key.value, str)]
    if len(named) != len(by.keys):
        return "its by= is not a dict of columns"
    if set(named) != set(recorded):
        return "its by= pins other columns than the statement"
    old_sql, args, pins = entry["old_sql"], list(entry["args"]), []
    for column, value in zip(named, by.values, strict=True):
        pin = recorded[column]
        if not _pin_says(value, pin, args):
            restated = _restated({**entry, "old_sql": old_sql, "args": args}, pin, value)
            if restated is None:
                return f"its pin of {column} is not written as recorded"
            old_sql, args[pin["param"] - 1] = restated
            pin = {**pin, "kind": "param", "cast": None}
        pins.append(dict(pin))
    try:
        sorts = _evaluated(entry["path"], keywords["order"])
        read = _evaluated(entry["path"], keywords["columns"])
    except NameError as unnamed:
        return f"its columns or sort name a local ({unnamed})"
    if not all(isinstance(sort, Sort) and sort.expression is None for sort in sorts):
        return "a sort that is not a column"
    if not all(isinstance(column, str) for column in read):
        return "a column read by an expression"
    paged = {
        **entry,
        "shape": "rows",
        "helper": "keyset_rows",
        "old_sql": old_sql,
        "args": args,
        "pins": pins,
        "line": call.lineno,
        "new_call": ast.unparse(call),
        "read": list(read),
        "order": [_term(sort) for sort in sorts],
        "page": ast.unparse(keywords["page"]),
    }
    declared = declared_columns(entry["table"])
    old = _old_names(None, entry) if entry["columns"] is not None else (None if declared is None else list(declared))
    try:
        _rows_compared(paged, old)
        assert_source_says(repo_root, paged)
    except AssertionError as refused:
        return str(refused)
    return paged


def _vector_width(shape: CatalogTable, column: str) -> int:
    """the dimensions a vector column declares (``vector(1536)``)."""
    declared = shape.columns.get(column)
    width = re.search(r"\((\d+)\)", declared.type) if declared is not None else None
    if width is None:
        raise AssertionError(f"{column}: no vector column of a declared width")
    return int(width.group(1))


def _nearby(shape: CatalogTable, column: str) -> Callable[[Seeded], Any]:
    """a nearest proof's vector for each seeded row: ``[1, tie, 0, ...]``, so each row's distance from the proof's
    vector ``[1, 0, ...]`` (L2 and cosine alike) grows with its sort value, and rows tied there stand at one distance."""
    width = _vector_width(shape, column)

    def vector(seed: Seeded) -> str:
        return "[" + ",".join(["1", str(seed.tie), *["0"] * (width - 2)]) + "]"

    return vector


async def _assert_nearest_same(
    conn: Any,
    entry: Mapping[str, Any],
    row: Callable[[Seeded], dict[str, Any]],
    params: list[Any],
    by: dict[str, Any],
    where: list[Fragment],
    shape: CatalogTable,
) -> None:
    """a nearest-rows entry (``read_nearest``): its rows nearest the proof's vector ``[1, 0, ...]``, under the old
    statement's ``LIMIT``, are the old statement's, compared nearest first by the similarity both select (exact before
    the boundary, the similarity at it, where rows tie).

    Both sides read with plain index scans off (:func:`_exact_nearest`), so the proof compares the rows each statement
    names, never what an approximate vector index happened to find."""
    async with _exact_nearest(conn):
        await _assert_nearest_rows(conn, entry, row, params, by, where, shape)


@asynccontextmanager
async def _exact_nearest(conn: Any) -> AsyncIterator[None]:
    """``conn`` with plain index scans off while a nearest proof runs: every vector ordering sorts exactly.

    Why: an HNSW index scan is approximate. It returns the ``ef_search`` nearest entries it reaches, rolled-back
    seed rows of earlier cases among them (identical vectors, dead until a vacuum), and the read's filters apply after.
    Whether the planner takes it turns on the table's statistics, which earlier tests and autovacuum move: CI
    (2026-12-01, runs 46756690881 and 46756951146) failed ``find_same_event`` and ``find_similar_for_dedup``'s guard
    proof on code that passed an hour before; under a forced HNSW plan the guard read as ``TRUE`` (it can only add rows)
    read none where the statement read one. Bitmap
    scans stay on, so the keyed filters still seek; the index plans themselves are held by the plan tests.
    """
    await conn.execute("SET enable_indexscan = off")
    try:
        yield
    finally:
        await conn.execute("RESET enable_indexscan")


async def _assert_nearest_rows(
    conn: Any,
    entry: Mapping[str, Any],
    row: Callable[[Seeded], dict[str, Any]],
    params: list[Any],
    by: dict[str, Any],
    where: list[Fragment],
    shape: CatalogTable,
) -> None:
    """:func:`_assert_nearest_same`'s comparison, on a connection that sorts every vector ordering exactly."""
    near = entry["nearest"]
    if near["similarity"] is None:
        raise AssertionError(f"{entry['table']}: a nearest read selecting no similarity cannot be compared by distance")
    vector = "[" + ",".join(["1", *["0"] * (_vector_width(shape, near["column"]) - 1)]) + "]"
    limit = entry["limit"]
    numbers = [near["param"], *([limit["param"]] if "param" in limit else [])]
    full = [*params, *([None] * (max([len(params), *numbers]) - len(params)))]
    full[near["param"] - 1] = vector
    rows = _TOP_N
    if "param" in limit:
        full[limit["param"] - 1] = _TOP_N
    else:
        rows = int(limit["literal"])
    columns = _selected(entry["columns"])
    nearest = Nearest(
        near["column"], vector, operator=near["operator"], schema=near["schema"], similarity=near["similarity"]
    )
    cases = _clause_cases(entry["old_sql"], full, where, entry)
    for case in cases:

        async def nearest_rows(c: Any, guards: list[Fragment] = case.where) -> list[Any]:
            return await read_nearest(
                c, entry["table"], by=by, nearest=nearest, limit=rows, columns=columns, where=guards, records=True
            )

        await assert_same_results(
            conn,
            table=entry["table"],
            row=row,
            old_sql=case.old_sql,
            params=case.params,
            helper=nearest_rows,
            order_by=[near["similarity"]],
            ordered=True,
            limited=True,
            related=case.related,
        )
    await _assert_guards_decide(
        conn,
        entry,
        cases[0].old_sql,
        cases[0].params,
        table=entry["table"],
        row=row,
        order_by=[near["similarity"]],
        ordered=True,
        limited=True,
        related=cases[0].related,
    )


async def _assert_write_same(conn: Any, entry: Mapping[str, Any], *, overrides: _Overrides | None) -> None:
    """the write entry's helper call leaves the table as its old statement left it, over every seed case.

    :param conn: an asyncpg connection to a migrated test database, as a superuser
    :ptype conn: Any
    :param entry: the manifest entry (``shape`` ``write``)
    :ptype entry: Mapping[str, Any]
    :param overrides: per table, column -> value of a seed, where the generic row does not fit
    :ptype overrides: _Overrides | None
    :return: nothing
    :rtype: None
    :raises AssertionError: naming each case whose table after the write differs
    """
    await _assert_write_cases(conn, entry, overrides=overrides, nulled=False)
    if any(pin["kind"] == "nullsafe" for pin in entry["pins"]):
        await _assert_write_cases(conn, entry, overrides=overrides, nulled=True)


async def _assert_write_cases(
    conn: Any, entry: Mapping[str, Any], *, overrides: _Overrides | None, nulled: bool
) -> None:
    """the write entry over every seed case; ``nulled``: each null-safe pin bound None (:func:`row_factory`)."""
    table = entry["table"]
    await _drop_checks(conn, table)
    shape = await _catalog(conn, table)
    # the pins numbered $1.. among themselves for the row factory, then each placed at its own number
    numbered = sorted({pin["param"] for pin in entry["pins"] if pin["kind"] in _BOUND})
    compact = {number: place + 1 for place, number in enumerate(numbered)}
    pins = [{**pin, "param": compact[pin["param"]]} if pin["kind"] in _BOUND else pin for pin in entry["pins"]]
    row, pinned = row_factory(shape, {**entry, "pins": pins}, (overrides or {}).get(table, {}), nulled=nulled)
    total = max(
        [number for pin in (*entry["pins"], *entry["sets"], *entry.get("where", ())) for number in _numbers(pin)] or [0]
    )
    params: list[Any] = [None] * total
    for number, place in compact.items():
        params[number - 1] = pinned[place - 1]
    for offset, pin in enumerate(entry["sets"]):
        for number in _numbers(pin):
            if params[number - 1] is not None:
                continue
            column = shape.columns.get(pin["column"])
            if column is None:
                raise AssertionError(f"{table}: the write sets {pin['column']}, which the table has no column of")
            # a value no seeded row holds, so the write shows in the table after it (a fragment's parameters are
            # taken as the set column's type: GREATEST(col, $1), COALESCE($1::jsonb, col))
            params[number - 1] = set_value(column, 900_000 + offset, (overrides or {}).get(table, {}))
    set_numbers = {number for pin in entry["sets"] for number in _numbers(pin)}
    params = _guard_params(shape, entry, params, {*compact, *set_numbers}, (overrides or {}).get(table, {}))
    by = _by(entry, params)
    where = _where(entry, params)
    values: dict[str, Any] = {}
    for pin in entry["sets"]:
        if pin["kind"] == "param":
            values[pin["column"]] = params[pin["param"] - 1]
        elif pin["kind"] == "literal":
            values[pin["column"]] = pin["literal"]
        elif pin["kind"] == "now":
            values[pin["column"]] = Fragment("now()")
        elif pin["kind"] == "increment":
            values[pin["column"]] = Increment(pin["literal"])
        elif pin["kind"] == "fragment":
            values[pin["column"]] = Fragment(pin["literal"], tuple(params[number - 1] for number in pin["params"]))
        else:
            values[pin["column"]] = None

    returning = list(entry.get("returning") or ())

    async def helper(c: Any) -> list[Any]:
        if entry["helper"] == "update_keyed":
            written = await update_keyed(c, table, values=values, by=by, returning=returning, where=where)
        else:
            written = await delete_keyed(c, table, by=by, returning=returning, where=where)
        return written.rows

    # now() differs between the two sides' transactions: compared by whether it was set, not by its instant
    now_columns = {pin["column"] for pin in entry["sets"] if pin["kind"] == "now"}
    kept = [name for name in shape.columns if name not in now_columns]
    listed = ", ".join(f'"{name}"' for name in kept)
    stamped = "".join(f', "{name}" IS NOT NULL AS "{name}__set"' for name in sorted(now_columns))
    state_sql = f"SELECT {listed}{stamped} FROM {table}"  # noqa: S608 - the test's own table
    related = _exists_seeder(table, _exists_guards(entry, entry["old_sql"]), params)
    await conn.execute("SET session_replication_role = replica")
    try:
        await assert_same_results(
            conn,
            table=table,
            row=row,
            old_sql=entry["old_sql"],
            params=params,
            helper=helper,
            columns=returning or None,
            state_sql=state_sql,
            related=related,
        )
        await _assert_guards_decide(
            conn,
            entry,
            entry["old_sql"],
            params,
            table=table,
            row=row,
            columns=returning or None,
            state_sql=state_sql,
            related=related,
        )
    finally:
        await conn.execute("SET session_replication_role = DEFAULT")


def _write_says(call: ast.Call, entry: Mapping[str, Any], function: ast.AST) -> bool:
    """whether a write helper call names the entry's table, pins and values as recorded."""
    keywords = {keyword.arg: keyword.value for keyword in call.keywords}
    if len(call.args) != 2 or not (isinstance(call.args[1], ast.Constant) and call.args[1].value == entry["table"]):
        return False

    def matches(written: ast.expr | None, pins: Sequence[Mapping[str, Any]]) -> bool:
        return _pins_say(written, pins, entry["args"], entry["path"], function)

    if not matches(keywords.get("by"), entry["pins"]) or not _where_says(keywords, entry):
        return False
    returning = keywords.get("returning")
    if entry.get("returning"):
        if not isinstance(returning, ast.Tuple | ast.List):
            return False
        if [element.value for element in returning.elts if isinstance(element, ast.Constant)] != entry["returning"]:
            return False
    elif returning is not None:
        return False
    if entry["helper"] == "update_keyed":
        return matches(_stamped_dict(keywords.get("values")), entry["sets"])
    return "values" not in keywords


def _stamped_dict(values: ast.expr | None) -> ast.expr | None:
    """a write's ``values=`` as the dict it sets: written as one, or wrapped in the call stamping a stamped table's
    epoch beside it (``self.stamped_values({...}, conn=c)``, ``stamped_values(SCHEMA, {...})``, a repo's
    ``stamped_set(conn, table, {...})``): that call's one dict argument. Anything else as written.

    :param values: the call's ``values`` keyword, or None
    :ptype values: ast.expr | None
    :return: the dict it sets, or ``values`` as written
    :rtype: ast.expr | None
    """
    if not isinstance(values, ast.Call):
        return values
    dicts = [argument for argument in values.args if isinstance(argument, ast.Dict)]
    return dicts[0] if len(dicts) == 1 else values


def _where_says(keywords: Mapping[str | None, ast.expr], entry: Mapping[str, Any]) -> bool:
    """whether a helper call's ``where=`` holds the entry's guards, each ``Fragment(<text>, (<arguments>))`` as recorded
    and in order; none written for none recorded."""
    guards = entry.get("where") or ()
    clauses = entry.get("clauses") or ()
    written = keywords.get("where")
    if not guards and not clauses:
        return written is None
    if not isinstance(written, ast.List | ast.Tuple) or len(written.elts) != len(guards) + len(clauses):
        return False
    spread = written.elts[len(guards) :]
    return all(
        _pin_says(value, guard, entry["args"]) for value, guard in zip(written.elts, guards, strict=False)
    ) and all(
        isinstance(value, ast.Starred) and _same_expression(value.value, clause["call"])
        for value, clause in zip(spread, clauses, strict=True)
    )


def _pin_says(value: ast.expr, pin: Mapping[str, Any], args: Sequence[str]) -> bool:
    """whether a helper call's pinned or set value is the entry's: its argument, ``AnyOf(<argument>, cast=...)``,
    ``Fragment("now()")``, the literal, or None."""
    if pin["kind"] in {"param", "nullsafe"}:
        return _same_expression(value, args[pin["param"] - 1])
    if pin["kind"] == "anylit":
        listed = ", ".join(repr(literal) for literal in pin["literal"])
        return _same_expression(value, f"AnyOf(({listed}{',' if len(pin['literal']) == 1 else ''}), cast=None)")
    if pin["kind"] == "any":
        return _same_expression(value, f"AnyOf({args[pin['param'] - 1]}, cast={pin.get('cast')!r})")
    if pin["kind"] == "now":
        return _same_expression(value, 'Fragment("now()")')
    if pin["kind"] == "increment":
        return _same_expression(value, f"Increment({pin['literal']!r})")
    if pin["kind"] in {"fragment", "guard"}:
        if not pin["params"] and _same_expression(value, f"Fragment({pin['literal']!r})"):
            # a fragment binding nothing, written without its empty arguments: the same fragment
            return True
        bound = ", ".join(args[number - 1] for number in pin["params"])
        tail = "," if len(pin["params"]) == 1 else ""
        return _same_expression(value, f"Fragment({pin['literal']!r}, ({bound}{tail}))")
    return isinstance(value, ast.Constant) and value.value == (pin["literal"] if pin["kind"] == "literal" else None)


def _pins_say(
    written: ast.expr | None,
    pins: Sequence[Mapping[str, Any]],
    args: Sequence[str],
    path: str,
    function: ast.AST,
) -> bool:
    """whether a helper call's ``by=`` / ``start=`` / ``values=`` dict pins the recorded columns, in their order, each
    as recorded: written out (``{"id": agent_id}``), or spread in from a shared constant
    (``{"id": agent_id, **AGENT_CREDENTIAL_RULE}``).

    Why a spread is read by its value: a repo writes a rule once (the pins a row must match to be issued a credential)
    and spreads it into every read that applies it, so its keys and values are not in the call's text. The constant is
    evaluated in the call's module's namespace, as :func:`_evaluated` reads a paged call's ``columns=`` / ``order=``:
    the value the code runs with, however its module spells it (``MappingProxyType({...})``, an enum's ``.value``, a
    tuple named beside it). The keys merge as Python merges a dict display (a key keeps its first place, the last value
    written for it wins), and a spread's values are held to the pins by value (:func:`_pin_holds`). A spread the check
    cannot read without running code, or that is not a mapping of column names, fails the check naming it
    (:func:`_spread_pins`): never a pass on a guess.

    :param written: the call's keyword, or None
    :ptype written: ast.expr | None
    :param pins: the pins recorded for it, in order
    :ptype pins: Sequence[Mapping[str, Any]]
    :param args: the entry's arguments as written
    :ptype args: Sequence[str]
    :param path: the module's repo-relative path
    :ptype path: str
    :param function: the function the call is in
    :ptype function: ast.AST
    :return: whether it pins exactly the recorded columns, each as recorded
    :rtype: bool
    :raises AssertionError: when a spread cannot be read as a mapping of column names
    """
    if not isinstance(written, ast.Dict):
        return False
    # function-local: the call's pins as Python builds the dict, column -> (written out?, its expression or value)
    merged: dict[Any, tuple[bool, Any]] = {}
    for key, value in zip(written.keys, written.values, strict=True):
        if key is None:
            for column, held in _spread_pins(path, function, value).items():
                merged[column] = (False, held)
        elif isinstance(key, ast.Constant):
            merged[key.value] = (True, value)
        else:
            return False
    if list(merged) != [pin["column"] for pin in pins]:
        return False
    return all(
        _pin_says(value, pin, args) if is_written else _pin_holds(value, pin)
        for (is_written, value), pin in zip(merged.values(), pins, strict=True)
    )


def _spread_pins(path: str, function: ast.AST, spread: ast.expr) -> Mapping[str, Any]:
    """the mapping a ``**spread`` in a helper call's pins comes to: a module-level name (or ``module.NAME``),
    evaluated in its module's namespace.

    :raises AssertionError: naming the spread, when it is not a name (a call, a subscript: reading it would run
        code), names a local or a parameter of the function (the module's namespace does not say its value), is not
        in the module's namespace, or is not a mapping of column names
    """
    shown = f"{path}: the spread **{ast.unparse(spread)}"
    root: ast.expr = spread
    while isinstance(root, ast.Attribute):
        root = root.value
    if not isinstance(root, ast.Name):
        raise AssertionError(
            f"{shown} is not a module-level name (NAME or module.NAME), so its pins cannot be read without running code"
        )
    # function-local: the names the function binds itself, which shadow the module's (a call at module level binds
    # none of its own: its names are the module's)
    bound: set[str] = set()
    if not isinstance(function, ast.Module):
        bound = {
            node.id for node in ast.walk(function) if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store)
        }
        bound |= {node.arg for node in ast.walk(function) if isinstance(node, ast.arg)}
    if root.id in bound:
        raise AssertionError(f"{shown} names a local or a parameter, whose value its module's namespace cannot say")
    try:
        held = _evaluated(path, spread)
    except (NameError, AttributeError) as unread:
        raise AssertionError(f"{shown} is not in its module's namespace ({unread})") from unread
    if not isinstance(held, Mapping) or not all(isinstance(column, str) for column in held):
        raise AssertionError(f"{shown} is a {type(held).__name__}, not a mapping of column names to pins")
    return held


def _pin_holds(held: Any, pin: Mapping[str, Any]) -> bool:
    """whether a pin's value, spread in from a constant (its module having evaluated it), is the recorded pin: the
    literal (of the literal's own type: ``False`` is not ``0``), ``None``, ``AnyOf(<the literals>, cast=None)``,
    ``Fragment("now()")``, ``Increment(<n>)`` or a fragment binding nothing. A pin bound to the call's argument never
    comes from a constant: refused."""
    kind = pin["kind"]
    if kind in {"param", "nullsafe", "any"} or (kind in {"fragment", "guard"} and pin["params"]):
        return False
    if kind == "anylit":
        return (
            isinstance(held, AnyOf)
            and held.cast is None
            and not held.as_list
            and [(type(value), value) for value in held.values] == [(type(value), value) for value in pin["literal"]]
        )
    if kind == "now":
        return bool(held == Fragment("now()"))
    if kind == "increment":
        return bool(held == Increment(pin["literal"]))
    if kind in {"fragment", "guard"}:
        return bool(held == Fragment(pin["literal"]))
    expected = pin["literal"] if kind == "literal" else None
    return type(held) is type(expected) and held == expected


def _function(tree: ast.Module, qualified: str) -> ast.AST | None:
    if qualified == "<module>":
        return tree
    node: ast.AST = tree
    for part in qualified.split("."):
        children = [
            child
            for child in ast.iter_child_nodes(node)
            if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef) and child.name == part
        ]
        if not children:
            return None
        node = children[0]
    return node


def _same_expression(written: ast.expr, recorded: str) -> bool:
    return ast.dump(written) == ast.dump(ast.parse(recorded.strip(), mode="eval").body)


def _module_columns(tree: ast.Module, name: str) -> list[Any] | None:
    """the elements of the module-level tuple or list of literals ``name`` is assigned, or None when it is not one."""
    for statement in tree.body:
        if isinstance(statement, ast.Assign):
            targets, value = statement.targets, statement.value
        elif isinstance(statement, ast.AnnAssign) and statement.value is not None:
            targets, value = [statement.target], statement.value
        else:
            continue
        if any(isinstance(target, ast.Name) and target.id == name for target in targets):
            return _column_elements(value)
    return None


def _column_element(element: ast.expr) -> Any:
    """one written column: a literal's value, or a ``Selected("<expression>", "<alias>")`` as the manifest records
    it (``{"expr", "alias"}``); None for anything else."""
    if isinstance(element, ast.Constant):
        return element.value
    if (
        isinstance(element, ast.Call)
        and isinstance(element.func, ast.Name)
        and element.func.id == "Selected"
        and len(element.args) == 2
        and not element.keywords
        and all(isinstance(arg, ast.Constant) and isinstance(arg.value, str) for arg in element.args)
    ):
        expression, alias = (arg.value for arg in element.args if isinstance(arg, ast.Constant))
        return {"expr": expression, "alias": alias}
    return None


def _column_elements(value: ast.expr) -> list[Any] | None:
    """a tuple or list of written columns (:func:`_column_element`), or None when any is not one."""
    if not isinstance(value, ast.Tuple | ast.List):
        return None
    elements = [_column_element(element) for element in value.elts]
    return None if any(element is None for element in elements) else elements


def _selected(columns: Sequence[Any] | None) -> tuple[Any, ...] | None:
    """a manifest entry's columns as a helper takes them: each ``{"expr", "alias"}`` a :class:`Selected`."""
    if columns is None:
        return None
    return tuple(column if isinstance(column, str) else Selected(column["expr"], column["alias"]) for column in columns)


def _widened(old_sql: str, columns: tuple[Any, ...] | None, order: Sequence[Mapping[str, Any]]) -> tuple[str, Any]:
    """the old statement and the helper's columns, each with every ``ORDER BY`` column the statement does not select
    added to its select list: what the proof compares, so the rows' order is checked by their sort values. The call the
    codemod writes reads the statement's own columns; only the proof reads these. Unchanged when it selects them all.

    :raises AssertionError: when the statement's top-level ``FROM`` is not found
    """
    if columns is None:
        return old_sql, columns
    names = {column if isinstance(column, str) else column.alias for column in columns}
    missing = [term["column"] for term in order if term["column"] not in names]
    if not missing:
        return old_sql, columns
    depth, quoted = 0, False
    for at, char in enumerate(old_sql):
        if char == "'":
            quoted = not quoted
        elif not quoted and char == "(":
            depth += 1
        elif not quoted and char == ")":
            depth -= 1
        elif (
            not quoted
            and depth == 0
            and old_sql[at : at + 4].upper() == "FROM"
            and old_sql[at - 1 : at].isspace()
            and old_sql[at + 4 : at + 5].isspace()
        ):
            head = old_sql[:at].rstrip()
            return f"{head}, {', '.join(missing)} {old_sql[at:]}", (*columns, *missing)
    raise AssertionError(f"no top-level FROM in {old_sql[:80]!r}")


def _written_columns(columns: ast.expr | None, tree: ast.Module) -> list[Any] | None:
    """the columns a call names: a tuple or list of literals written in the call, or a module-level name assigned one."""
    if isinstance(columns, ast.Tuple | ast.List):
        return _column_elements(columns)
    if isinstance(columns, ast.Name):
        return _module_columns(tree, columns.id)
    return None


#: the rows a sweep's table is seeded with: this many expired before the cutoff, as many after it, plus one on it and
#: one with no expiry, each under one of two purposes
_SWEEP_EXPIRED: Final = 12


async def _sweep_rows(conn: Any, entry: Mapping[str, Any]) -> tuple[list[str], datetime]:
    """seed the sweep's table, inside the caller's transaction: its rows' keys, and the cutoff."""
    table, key, column = entry["table"], entry["key"], entry["column"]
    shape = await _catalog(conn, table)
    if column not in shape.columns or any(part not in shape.columns for part in key):
        raise AssertionError(f"{table}: the sweep names {key} and {column}, which the table does not hold")
    cutoff = _BASE_TIME
    expiries: list[datetime | None] = [cutoff - timedelta(minutes=n + 1) for n in range(_SWEEP_EXPIRED)]
    expiries += [cutoff + timedelta(minutes=n + 1) for n in range(_SWEEP_EXPIRED)]
    expiries += [cutoff, None]
    seeded = [c for c in shape.columns.values() if not c.generated and c.name not in {*key, column} and _seedable(c)]
    names = [*key, column, *(c.name for c in seeded)]
    for n, expiry in enumerate(expiries):
        values: list[Any] = [f"{part}-{n % 2}" if part == key[0] else f"{part}-{n}" for part in key]
        values += [expiry, *(_seed_value(shape, c, n) for c in seeded)]
        places = ", ".join(f"${i}" for i in range(1, len(values) + 1))
        quoted = ", ".join(f'"{name}"' for name in names)
        await conn.execute(f"INSERT INTO {table} ({quoted}) VALUES ({places})", *values)  # noqa: S608 - test table
    return names, cutoff


async def _left(conn: Any, entry: Mapping[str, Any]) -> set[tuple[Any, ...]]:
    key = ", ".join(f'"{part}"' for part in entry["key"])
    return {tuple(row) for row in await conn.fetch(f"SELECT {key} FROM {entry['table']}")}  # noqa: S608 - test table


async def _assert_sweep_same(conn: Any, entry: Mapping[str, Any]) -> None:
    """the sweep entry's ``delete_before`` deletes what its old statement deleted, on ``conn``'s database.

    :param conn: an asyncpg connection to a migrated test database
    :ptype conn: Any
    :param entry: the manifest entry (``shape`` ``sweep``)
    :ptype entry: Mapping[str, Any]
    :return: nothing
    :rtype: None
    :raises AssertionError: naming the batch whose deleted rows differ
    """
    table, key, column = entry["table"], entry["key"], entry["column"]
    await _drop_checks(conn, table)
    for batch in (_SWEEP_EXPIRED + 5, _SWEEP_EXPIRED // 3):
        deleted: dict[str, set[tuple[Any, ...]]] = {}
        expired: set[tuple[Any, ...]] = set()
        oldest: set[tuple[Any, ...]] = set()
        for side in ("old", "helper"):
            transaction = conn.transaction()
            await transaction.start()
            try:
                await conn.execute(f"DELETE FROM {table}")  # noqa: S608 - the test's own table, in its transaction
                _, cutoff = await _sweep_rows(conn, entry)
                before = await _left(conn, entry)
                named = ", ".join(f'"{part}"' for part in key)
                expired = {
                    tuple(row)
                    for row in await conn.fetch(
                        f'SELECT {named} FROM {table} WHERE "{column}" < $1 ORDER BY "{column}"',  # noqa: S608
                        cutoff,
                    )
                }
                ordered = await conn.fetch(
                    f'SELECT {named} FROM {table} WHERE "{column}" < $1 ORDER BY "{column}" LIMIT {batch}',  # noqa: S608
                    cutoff,
                )
                oldest = {tuple(row) for row in ordered}
                if side == "old":
                    await conn.execute(entry["old_sql"], cutoff, batch)
                else:
                    await delete_before(
                        table,
                        collection=None,
                        conn=conn,
                        key=key,
                        column=column,
                        before=cutoff,
                        page=batch,
                        most_pages=1,
                    )
                deleted[side] = before - await _left(conn, entry)
            finally:
                await transaction.rollback()
        if batch >= len(expired):
            assert deleted["old"] == deleted["helper"] == expired, (
                f"{table} batch {batch}: the old statement deleted {sorted(deleted['old'])}, delete_before "
                f"{sorted(deleted['helper'])}, the expired rows are {sorted(expired)}"
            )
        else:
            assert len(deleted["old"]) == len(deleted["helper"]) == batch, (table, batch, deleted)
            assert deleted["old"] <= expired and deleted["helper"] == oldest, (table, batch, deleted, oldest)


def _sweep_says(call: ast.Call, entry: Mapping[str, Any]) -> bool:
    keywords = {keyword.arg: keyword.value for keyword in call.keywords}
    collection = keywords.get("collection")
    if not (isinstance(collection, ast.Name) and collection.id == "self"):
        return False
    column = keywords.get("column")
    if not (isinstance(column, ast.Constant) and column.value == entry["column"]):
        return False
    key = keywords.get("key")
    if not isinstance(key, ast.Tuple | ast.List):
        return False
    written = [element.value for element in key.elts if isinstance(element, ast.Constant)]
    return written == list(entry["key"]) and bool(call.args) and ast.unparse(call.args[0]) == entry["table_argument"]


def _says(call: ast.Call, entry: Mapping[str, Any], tree: ast.Module, function: ast.AST) -> bool:
    if entry.get("shape") == "sweep":
        return _sweep_says(call, entry)
    if entry.get("shape") == "write":
        return _write_says(call, entry, function)
    if entry.get("shape") == "rows":
        return _rows_says(call, entry, function)
    keywords = {keyword.arg: keyword.value for keyword in call.keywords}
    if entry.get("chain") and "to" in entry["chain"]:
        return _reached_says(call, entry, function)
    if entry.get("chain"):
        chained = (
            f"read_link_chain(c, {entry['table']!r}, key={entry['chain']['key']!r}, link={entry['chain']['link']!r}, "
            f"start={entry['args'][0]}, most={entry['args'][1]}, columns={tuple(entry['columns'])!r})"
        )
        # the call as written, its connection (whatever the code names it) read as ``c``
        sent = ast.Call(func=call.func, args=[ast.Name("c", ast.Load()), *call.args[1:]], keywords=call.keywords)
        return _same_expression(ast.parse(ast.unparse(sent), mode="eval").body, chained)
    if len(call.args) != 2 or not (isinstance(call.args[1], ast.Constant) and call.args[1].value == entry["table"]):
        return False
    if not _pins_say(keywords.get("by"), entry["pins"], entry["args"], entry["path"], function):
        return False
    if not _where_says(keywords, entry):
        return False
    if entry.get("shape") == "count":
        return _count_says(keywords, entry)
    if entry["helper"] == "read_value":
        column = keywords.get("column")
        return isinstance(column, ast.Constant) and column.value == entry["columns"][0]
    if entry.get("shape") == "first" and not _first_says(keywords, entry):
        return False
    if entry.get("nearest") and not _nearest_says(keywords.get("nearest"), entry):
        return False
    if entry.get("joins"):
        if not _joins_say(keywords.get("joins"), entry["joins"]):
            return False
    else:
        records = keywords.get("records")
        if not (isinstance(records, ast.Constant) and records.value is True):
            return False
    if not _order_says(keywords.get("order"), entry.get("order", ())):
        return False
    columns = keywords.get("columns")
    if entry["columns"] is None:
        return columns is None or (isinstance(columns, ast.Constant) and columns.value is None)
    written: list[Any] | None = _written_columns(columns, tree)
    return written is not None and written == list(entry["columns"])


def _part_says(call: ast.Call, entry: Mapping[str, Any], part: Mapping[str, Any], function: ast.AST) -> bool:
    """whether a helper call is an aggregate entry's part: of its table, pinned and guarded as recorded, asking its
    aggregates under their names (``aggregate_keyed``) or its columns (``read_row``; ``read_value`` its one column),
    and nothing else."""
    if len(call.args) != 2 or not (isinstance(call.args[1], ast.Constant) and call.args[1].value == part["table"]):
        return False
    keywords = {keyword.arg: keyword.value for keyword in call.keywords}
    if not _pins_say(keywords.get("by"), part["pins"], entry["args"], entry["path"], function):
        return False
    if not _where_says(keywords, {"where": part["guards"], "args": entry["args"]}):
        return False
    items = part["items"]
    asked = set(keywords) - {"by", "where"}
    assert isinstance(call.func, ast.Name)
    if call.func.id == "aggregate_keyed":
        aggregates = keywords.get("aggregates")
        written = "{" + ", ".join(f"{item['name']!r}: {_aggregate_text(item)}" for item in items) + "}"
        return asked == {"aggregates"} and aggregates is not None and _same_expression(aggregates, written)
    if call.func.id == "read_value":
        column = keywords.get("column")
        return asked == {"column"} and isinstance(column, ast.Constant) and column.value == items[0]["column"]
    columns = keywords.get("columns")
    return (
        asked == {"columns"}
        and columns is not None
        and _same_expression(columns, repr(tuple(item["column"] for item in items)))
    )


def _reached_says(call: ast.Call, entry: Mapping[str, Any], function: ast.AST) -> bool:
    """whether a ``read_reached`` call is the entry's walk: its table, its start pinned as recorded, its ``on``,
    ``to``, columns and its ``follow`` / ``by`` literals, and nothing else."""
    walk = entry["chain"]
    if len(call.args) != 2 or not (isinstance(call.args[1], ast.Constant) and call.args[1].value == entry["table"]):
        return False
    keywords = {keyword.arg: keyword.value for keyword in call.keywords}
    if not _pins_say(keywords.get("start"), entry["pins"], entry["args"], entry["path"], function):
        return False
    expected = {"start", "on", "to", "columns"} | {argument for argument in ("follow", "by") if walk[argument]}
    if set(keywords) != expected:
        return False
    for argument in ("follow", "by"):
        if walk[argument]:
            pinned = "{" + ", ".join(f"{pin['column']!r}: {_pin_text(pin)}" for pin in walk[argument]) + "}"
            if not _same_expression(keywords[argument], pinned):
                return False
    return (
        _same_expression(keywords["on"], repr(walk["on"]))
        and _same_expression(keywords["to"], repr(walk["to"]))
        and _same_expression(keywords["columns"], repr(tuple(entry["columns"])))
    )


def _count_says(keywords: Mapping[str | None, ast.expr], entry: Mapping[str, Any]) -> bool:
    """whether a count's helper call walks the entry's ``walk`` (``holds_any``) or counts every row
    (``aggregate_keyed(aggregates={"n": Count()})``), and asks nothing else."""
    if entry["helper"] == "holds_any":
        order = keywords.get("order")
        if not isinstance(order, ast.List | ast.Tuple):
            return False
        written = [element.value for element in order.elts if isinstance(element, ast.Constant)]
        return written == list(entry["walk"]) and set(keywords) == {"order", "by"}
    aggregates = keywords.get("aggregates")
    return (
        aggregates is not None
        and _same_expression(aggregates, '{"n": Count()}')
        and set(keywords) == {"aggregates", "by"} | ({"where"} if entry.get("where") or entry.get("clauses") else set())
    )


def _first_says(keywords: Mapping[str | None, ast.expr], entry: Mapping[str, Any]) -> bool:
    """whether a ``keyset_page`` call reads the first-of entry's ``LIMIT`` (its argument, or its literal) and, for a
    ``SELECT *``, every column (``columns=None``)."""
    limit = entry["limit"]
    recorded = entry["args"][limit["param"] - 1] if "param" in limit else str(limit["literal"])
    limited = keywords.get("limit")
    if limited is None or not _same_expression(limited, recorded):
        return False
    every = keywords.get("columns")
    return entry["columns"] is not None or (isinstance(every, ast.Constant) and every.value is None)


def _nearest_says(nearest: ast.expr | None, entry: Mapping[str, Any]) -> bool:
    """whether a ``read_nearest`` call's ``nearest=`` is the entry's: the same column, the vector its statement bound
    at the recorded parameter, the same distance, schema and similarity's name."""
    near = entry["nearest"]
    parts = [repr(near["column"]), entry["args"][near["param"] - 1]]
    if near["operator"] != "<=>":
        parts.append(f"operator={near['operator']!r}")
    if near["schema"] != "public":
        parts.append(f"schema={near['schema']!r}")
    if near["similarity"] is not None:
        parts.append(f"similarity={near['similarity']!r}")
    return nearest is not None and _same_expression(nearest, f"Nearest({', '.join(parts)})")


def _joins_say(joins: ast.expr | None, recorded: Sequence[Mapping[str, Any]]) -> bool:
    """whether a ``read_by_joined`` call's ``joins=`` is the entry's, join for join: each ``Joined`` of the same
    table, matched on the same pairs, adding the same columns, as left, pinned and flagged as recorded."""
    if not isinstance(joins, ast.List | ast.Tuple) or len(joins.elts) != len(recorded):
        return False
    for written, join in zip(joins.elts, recorded, strict=True):
        parts = [repr(join["table"]), f"on={dict(join['on'])!r}", f"columns={dict(join['columns'])!r}"]
        if join["left"]:
            parts.append("left=True")
        if join["pins"]:
            pinned = ", ".join(repr(pin["column"]) + ": " + _pin_text(pin) for pin in join["pins"])
            parts.append("by={" + pinned + "}")
        if join["matched"]:
            parts.append(f"matched={join['matched']!r}")
        if join.get("counts"):
            parts.append(f"counts={dict(join['counts'])!r}")
        # a mapping's order says nothing about the join, and the manifest is written with sorted keys
        if not _same_expression(
            _keys_sorted(written), ast.unparse(_keys_sorted(_parsed(f"Joined({', '.join(parts)})")))
        ):
            return False
    return True


def _parsed(text: str) -> ast.expr:
    """an expression's tree."""
    return ast.parse(text, mode="eval").body


def _keys_sorted(node: ast.expr) -> ast.expr:
    """``node`` with each dict display whose keys are all string literals written in key order (a copy)."""

    class _Sorting(ast.NodeTransformer):
        def visit_Dict(self, display: ast.Dict) -> ast.AST:
            self.generic_visit(display)
            keys = display.keys
            if all(isinstance(key, ast.Constant) and isinstance(key.value, str) for key in keys):
                pairs = sorted(
                    zip(keys, display.values, strict=True), key=lambda pair: str(getattr(pair[0], "value", ""))
                )
                display.keys = [key for key, _ in pairs]
                display.values = [value for _, value in pairs]
            return display

    copied = ast.parse(ast.unparse(node), mode="eval").body
    sorted_node: ast.expr = _Sorting().visit(copied)
    return sorted_node


def _pin_text(pin: Mapping[str, Any]) -> str:
    """a joined table's pin (a literal, a set of literals, or NULL) as its ``by=`` writes it."""
    if pin["kind"] == "anylit":
        listed = ", ".join(repr(value) for value in pin["literal"])
        return f"AnyOf(({listed}{',' if len(pin['literal']) == 1 else ''}), cast=None)"
    if pin["kind"] == "literal":
        return repr(pin["literal"])
    return "None"


def _order_says(order: ast.expr | None, terms: Sequence[Mapping[str, Any]]) -> bool:
    """whether a read's ``order=`` is the entry's sort, term for term (none written for none recorded)."""
    if not terms:
        return order is None
    if not isinstance(order, ast.List | ast.Tuple) or len(order.elts) != len(terms):
        return False
    for written, term in zip(order.elts, terms, strict=True):
        parts = [repr(term["column"])]
        if term["descending"]:
            parts.append("descending=True")
        if term["nulls"] is not None:
            parts.append(f"nulls={term['nulls']!r}")
        if not _same_expression(written, f"Sort({', '.join(parts)})"):
            return False
    return True


def assert_source_says(repo_root: Path, entry: Mapping[str, Any]) -> None:
    """the entry's module holds, in the function it names, the helper call the entry records.

    :param repo_root: the repo
    :ptype repo_root: Path
    :param entry: the manifest entry
    :ptype entry: Mapping[str, Any]
    :return: nothing
    :rtype: None
    :raises AssertionError: when the function or the call is not there as recorded
    """
    tree = ast.parse((repo_root / entry["path"]).read_text(encoding="utf-8"))
    function = _function(tree, entry["function"])
    assert function is not None, f"{entry['path']}: no function {entry['function']}"
    if entry.get("shape") == "aggregate":
        for part in entry["parts"]:
            helpers = {"aggregate_keyed"} if part["items"][0]["function"] != "value" else {"read_row", "read_value"}
            sent = [
                node
                for node in ast.walk(function)
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in helpers
            ]
            assert any(_part_says(call, entry, part, function) for call in sent), (
                f"{entry['path']}::{entry['function']}: no call of {part['table']} as the manifest's part records it"
            )
        return
    calls = [
        node
        for node in ast.walk(function)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == entry["helper"]
    ]
    assert any(_says(call, entry, tree, function) for call in calls), (
        f"{entry['path']}::{entry['function']}: no {entry['helper']} call of {entry['table']} as the manifest records it"
        f" (by {[pin['column'] for pin in entry.get('pins', ())]}, args {entry.get('args')})"
    )


#: the rows an index plan's table is seeded with, and the tenants they are split between: a bound value names one
#: tenant's rows (a twentieth of the table), so reading through the index is the plan's only sensible choice
_PLAN_ROWS: Final[int] = 400
_PLAN_TENANTS: Final[int] = 20


async def explain_index_read(conn: Any, entry: Mapping[str, Any]) -> StatementPlan:
    """the plan of an index's read (an index-purpose manifest entry: its ``table``, ``sql`` and ``pins``) over its
    table seeded on ``conn``'s migrated test database, everything rolled back after.

    The table is seeded as :func:`assert_rewrite_same` seeds it (:func:`row_factory`), :data:`_PLAN_ROWS` rows over
    :data:`_PLAN_TENANTS` tenants, each pinned column bound to the first tenant's value; PostgreSQL then gathers the
    table's statistics. A sequential scan is priced out (``enable_seqscan``), so the plan shows which index the read's
    shape goes through rather than whether a seed this small is worth one: the test asks that it is the entry's.

    Each bound column but the last names :data:`_PLAN_SPREAD` times more rows than the one after it (the last names
    one tenant's), and a read that orders names :data:`_PLAN_SPREAD` tenants: an index shorter than the read's bound
    columns (the primary key's lead) finds more rows than the index under test, and a sort a page needs costs more
    than walking the index in order.

    :param conn: an asyncpg connection to a migrated test database, as a superuser
    :ptype conn: Any
    :param entry: the manifest entry
    :ptype entry: Mapping[str, Any]
    :return: the read's analysed plan
    :rtype: StatementPlan
    """
    table = entry["table"]
    yugabyte = await on_yugabyte(conn)
    transaction = conn.transaction()
    await transaction.start()
    try:
        await _drop_checks(conn, table)
        shape = await _catalog(conn, table)
        row, params = row_factory(shape, entry, _coarser_leads(shape, entry))
        await conn.execute("SET LOCAL session_replication_role = replica")
        rows = [
            row(Seeded(index=index, case="plan", tenant=index % _PLAN_TENANTS, null=False, tie=index))
            for index in range(_PLAN_ROWS)
        ]
        await conn.execute(f"DELETE FROM {table}")  # noqa: S608 - a test's own table, in a transaction rolled back
        columns = list(rows[0])
        marks = ", ".join(f"${number}" for number in range(1, len(columns) + 1))
        await conn.executemany(
            f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({marks})",  # noqa: S608 - trusted test identifiers
            [tuple(seeded[column] for column in columns) for seeded in rows],
        )
        if not yugabyte:
            await conn.execute(f"ANALYZE {table}")
        await conn.execute("SET LOCAL enable_seqscan = off")
        hint = _declared_hint(entry, params) if yugabyte else ""
        return await explain_statement(conn, hint + entry["sql"], *params, yugabyte=yugabyte)
    finally:
        await transaction.rollback()


#: an index-purpose entry's read's sort, as the keyed helpers write it (the table read as ``t``)
_ENTRY_ORDER: Final = re.compile(r'\bORDER BY t\."(\w+)"( DESC)?', re.IGNORECASE)

#: a column compared to a text in a manifest entry's statement (``t."status" = 'open'``, ``(status = 'proposed')``)
_ENTRY_TEXT: Final[re.Pattern[str]] = re.compile(r"""(?<![\w"])(?:t\.)?"?([a-z_]\w*)"?\s*=\s*'((?:[^']|'')*)'""")


def _declared_hint(entry: Mapping[str, Any], params: Sequence[Any]) -> str:
    """the hint a keyed helper starts the entry's read with on YugabyteDB, as production sends it: the declared index
    serving its pins and order (:func:`~threetears.core.keyed.serving_index`, over the tables its purposes' modules
    declare), named to pg_hint_plan; nothing for a read not written over ``t`` or one only the primary key serves.

    :param entry: the manifest entry (its ``table``, ``sql``, ``pins`` and ``purpose``)
    :ptype entry: Mapping[str, Any]
    :param params: the values its read is bound to
    :ptype params: Sequence[Any]
    :return: the hint and a space, or the empty string
    :rtype: str
    """
    if f'FROM "{entry["table"]}" AS t' not in entry["sql"]:
        return ""
    for purpose in str(entry.get("purpose", "")).split(";"):
        path = purpose.strip().split("::", 1)[0]
        if "/src/" in path and path.endswith(".py"):
            # its module declares the table (a TableSchema registers its indexes when its class is built)
            importlib.import_module(path.split("/src/", 1)[1].removesuffix(".py").replace("/", "."))
    by: dict[str, Any] = {pin["column"]: params[pin["param"] - 1] for pin in entry["pins"] if pin["kind"] == "param"}
    # a text the statement compares a column to (a partial index's WHERE kept in the read, a literal pin) is pinned,
    # as the helper's literal pin is: a partial index serves only a read stating its predicate (keys.serving_index)
    for column, text in _ENTRY_TEXT.findall(entry["sql"]):
        by.setdefault(column, text.replace("''", "'"))
    order = [Sort(column, descending=bool(down)) for column, down in _ENTRY_ORDER.findall(entry["sql"])]
    index = serving_index(entry["table"], by, order)
    return "" if index is None or index.primary else index_hint(index)


async def insert_duplicate(conn: Any, entry: Mapping[str, Any]) -> None:
    """insert into the entry's table (an index-purpose manifest entry declaring a unique index's ``constraint``) a
    row, then a second one equal to it on the index's columns (its ``param`` pins) and on its partial ``WHERE``'s
    literals (its ``literal`` pins), differing on every other column; everything rolled back after.

    The second insert is the one the unique index refuses: the caller asserts the database raises, naming the index.
    The table's CHECK constraints are dropped and its triggers off as :func:`explain_index_read`'s seed has them, so
    only the index stands between the two rows.

    :param conn: an asyncpg connection to a migrated test database, as a superuser
    :ptype conn: Any
    :param entry: the manifest entry (its ``table`` and ``pins``)
    :ptype entry: Mapping[str, Any]
    :return: nothing; the second insert raises when the index holds
    :rtype: None
    """
    table = entry["table"]
    transaction = conn.transaction()
    await transaction.start()
    try:
        await _drop_checks(conn, table)
        shape = await _catalog(conn, table)
        # each index column held to one value (a literal pin both rows hold), every other column its row's own
        held = {
            **entry,
            "pins": [
                {**pin, "kind": "literal", "literal": _value(shape.columns[pin["column"]], 0)}
                if pin["kind"] == "param"
                else pin
                for pin in entry["pins"]
            ],
        }
        row, _ = row_factory(shape, held, {})
        await conn.execute("SET LOCAL session_replication_role = replica")
        first, second = (
            row(Seeded(index=index, case="refuses", tenant=index, null=False, tie=index)) for index in (0, 1)
        )
        columns = list(first)
        marks = ", ".join(f"${number}" for number in range(1, len(columns) + 1))
        insert = f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({marks})"  # noqa: S608 - trusted test identifiers
        await conn.execute(insert, *(first[column] for column in columns))
        await conn.execute(insert, *(second[column] for column in columns))
    finally:
        await transaction.rollback()


#: how many more rows each leading bound column of an index plan's read names than the column after it
_PLAN_SPREAD: Final[int] = 5


def _coarser_leads(shape: CatalogTable, entry: Mapping[str, Any]) -> dict[str, Callable[[Seeded], Any]]:
    """the seed values of an index plan's bound columns: each one :data:`_PLAN_SPREAD` times coarser than the next
    (:func:`explain_index_read`), the last one tenant's, or :data:`_PLAN_SPREAD` tenants' when the read orders.

    :param shape: the table as migrated
    :ptype shape: CatalogTable
    :param entry: the manifest entry (its ``pins`` in the index's order, its ``sql``)
    :ptype entry: Mapping[str, Any]
    :return: column -> its value of a seed
    :rtype: dict[str, Callable[[Seeded], Any]]
    """
    bound = [pin["column"] for pin in entry["pins"]]
    last = _PLAN_SPREAD if " ORDER BY " in entry["sql"] else 1
    overrides: dict[str, Callable[[Seeded], Any]] = {}
    for place, name in enumerate(bound):
        coarse = last * _PLAN_SPREAD ** (len(bound) - 1 - place)
        if coarse > 1:
            overrides[name] = _coarse_value(shape.columns[name], coarse)
    for key, where in shape.partial_unique:
        if not key <= set(bound):
            continue
        # every row of a tenant is alike on this partial unique key: they are seeded outside its WHERE (a column the
        # read does not bind held off the predicate's literal), as only one such row could be inside it
        held = re.fullmatch(r"\(*(\w+) = '((?:[^']|'')*)'(?:::[\w ]+)?\)*", where.strip())
        if held is None or held.group(1) in bound or held.group(1) not in shape.columns:
            raise ValueError(
                f"a partial unique index on bound columns {sorted(key)} with a WHERE the seed cannot keep out: {where}"
            )
        overrides[held.group(1)] = _other_than(shape.columns[held.group(1)], held.group(2).replace("''", "'"))
    return overrides


def _other_than(column: CatalogColumn, literal: str) -> Callable[[Seeded], Any]:
    """a column's seed value that is never ``literal``: another of its enum's labels, or a text beside it."""
    others = [label for label in column.labels if label != literal]
    chosen: Any = others[0] if others else f"{literal}-not"

    def value(_seed: Seeded) -> Any:
        return chosen

    return value


def _coarse_value(column: CatalogColumn, coarse: int) -> Callable[[Seeded], Any]:
    """a column's seed value shared by ``coarse`` tenants in a row."""

    def value(seed: Seeded) -> Any:
        return _value(column, seed.tenant // coarse)

    return value
