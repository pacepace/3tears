"""counts without a count of a table: a statement's own rows, the planner's estimate, or a bounded probe.

A ``count(*)`` of a table reads the table. Each question a count answered has a cheaper answer, and this module is the
one place each is spelled:

- **how many rows a write touched**: the statement says so itself (``UPDATE 3``, ``DELETE 0``, ``INSERT 0 5``):
  :func:`rows_affected` reads it off the status;
- **about how big a table is** (a progress bar, a size class, a choice of plan): the planner's estimate,
  ``pg_class.reltuples`` on PostgreSQL and YugabyteDB, ``duckdb_tables().estimated_size`` on DuckDB:
  :func:`estimated_rows`. None for a table never analysed: an estimate that does not exist is not zero;
- **whether any row is held** (an empty copy, a scope still holding rows): :func:`holds_any`, one ``EXISTS`` of one
  row, and :func:`empty_tables` for several tables in one statement;
- **how many rows each key holds** (a run's rows, to tell a complete load from a cut one): :func:`counts_by`, a
  ``GROUP BY`` of the key's own rows, a bounded batch of keys a statement;
- **how many, up to a bound** (a page's "more than 100", a cap): :func:`count_at_most`, a count of at most
  ``at_most + 1`` rows the key names, never more;
- **how many and how much, over a window** (a tenant set's requests and tokens in a period, by hour or by agent):
  :func:`aggregate_keyed`, counts and sums of the rows a pinned prefix, a set of key values and a range of the next
  column name, grouped or not, a bounded batch of values a statement and the batches added.

Each read that takes a ``by`` reads the rows it names (:func:`~threetears.core.keyed.read_keyed`'s ``by``): a leading
part of the key, or an index declared for the caller's read.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from types import MappingProxyType
from typing import Any, Final, overload

from threetears.core.keyed import _filters
from threetears.core.keyed._filters import (
    AnyOf,
    Derived,
    Fragment,
    Selected,
    bounded_sent,
    whole_counted_sent,
    by_conditions,
    live_only,
    live_read,
    narrowing,
    versions_read,
    reads_l3,
    relation,
    selected_column,
    sent_by,
    yugabyte_index_hint,
)
from threetears.core.backends.dialect import known_on_yugabyte
from threetears.core.backends.protocol import L3AnswerCutError
from threetears.core.declared import whole_read
from threetears.core.sql_fragments import quote_identifier
from threetears.interfaces.keyed.counts import (
    NO_MARK_FLOOR,
    SQL_DIALECT_ATTRIBUTE,
    BoundedCount,
    Count,
    Dialect,
    MarkedCount,
    Max,
    Min,
    Range,
    Sum,
    rows_affected,
)
from threetears.interfaces.keyed.filters import SQL_TYPE
from threetears.interfaces.keyed.filters import quoted_table
from threetears.interfaces.keyed.keys import VersionedTable, marker_seek, reset_cut, versioned_table
from threetears.interfaces.keyed.page import Sort

__all__ = [
    "SQL_DIALECT_ATTRIBUTE",
    "BoundedCount",
    "Dialect",
    "MarkedCount",
    "aggregate_keyed",
    "count_at_most",
    "counts_by",
    "counts_by_relations",
    "empty_tables",
    "estimated_rows",
    "holds_any",
    "read_packed",
    "rows_affected",
]

#: the planner's row estimate of a table, by dialect: ``$1`` the table, ``$2`` its schema (the current one when null)
_ESTIMATE_SQL: Final[Mapping[Dialect, str]] = {
    Dialect.POSTGRES: (
        "SELECT c.reltuples::bigint AS estimate FROM pg_catalog.pg_class c "
        "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
        "WHERE c.relname = $1 AND n.nspname = COALESCE($2, current_schema())"
    ),
    Dialect.DUCKDB: (
        "SELECT estimated_size AS estimate FROM duckdb_tables() "
        "WHERE table_name = $1 AND schema_name = COALESCE($2, current_schema())"
    ),
}


async def estimated_rows(
    conn: Any, table: str, *, schema: str | None = None, dialect: Dialect = Dialect.POSTGRES
) -> int | None:
    """the planner's estimate of ``table``'s rows: no row of the table is read.

    :param conn: anything with an asyncpg-shaped ``fetch``
    :ptype conn: Any
    :param table: the table's name, unquoted, as the catalog holds it
    :ptype table: str
    :param schema: its schema; the connection's current one when None
    :ptype schema: str | None
    :param dialect: the database's catalog to ask
    :ptype dialect: Dialect
    :return: the estimate; None when the table is unknown or was never analysed
    :rtype: int | None
    """
    spelled = Dialect.POSTGRES if dialect is Dialect.YUGABYTE else dialect
    if spelled not in _ESTIMATE_SQL:
        raise ValueError(f"no row estimate is read from {dialect}")
    sql = _ESTIMATE_SQL[spelled]
    rows = await sent_by(conn).fetch(sql, table, schema)
    if not rows:
        return None
    estimate = rows[0]["estimate"]
    # -1 is PostgreSQL 14+'s "never analysed"; YugabyteDB says 0 until its first ANALYZE
    if estimate is None or int(estimate) < 0:
        return None
    return int(estimate)


def _where(by: Mapping[str, Any], live: Sequence[Fragment] = ()) -> tuple[str, list[Any]]:
    conditions, values = by_conditions(by)
    conditions += [fragment.sql for fragment in live]
    return (f" WHERE {' AND '.join(conditions)}" if conditions else ""), values


def _live(conn: Any, table: Any) -> list[str]:
    """the live guard of a stamped L3 table read as ``r`` (:func:`~threetears.core.keyed.live_only`): one condition
    binding no parameter, or none. The stamped half of :func:`~threetears.core.keyed.live_read`, for a statement
    naming each relation's guard in its own clause; its versioned half (``versions_read``) names the relation."""
    return [fragment.sql for fragment in live_only(conn, table, row="r")]


def _ordered(table: str | Derived, order: Sequence[str]) -> str:
    """the ``ORDER BY`` a probe walks its rows in: the table's key (or a declared index's columns) after ``by``, so the
    bound is a walk of that index, never a scan stopped early. A scan the planner stops at a LIMIT reads every row
    before the ones it keeps: a key whose rows lie at the end of the heap is a whole read.

    :raises ValueError: when ``order`` names no column
    """
    if not order:
        raise ValueError(f"a probe of {table} names the key it walks (order=)")
    return " ORDER BY " + ", ".join(f"r.{quote_identifier(column)}" for column in order)


async def count_at_most(
    conn: Any,
    table: str | Derived,
    *,
    at_most: int,
    order: Sequence[str],
    by: Mapping[str, Any] | None = None,
) -> BoundedCount:
    """how many of the rows ``by`` names ``table`` holds (any of its rows when None), counting at most
    ``at_most + 1`` of them: ``SELECT count(*) FROM (SELECT 1 FROM t WHERE <by> ORDER BY <order> LIMIT $n)``.

    Unkeyed, it is a bounded probe of the table's first rows, never more than the bound: the size class of a table no
    estimate is kept for (an L1 cache, a table never analysed).

    :param conn: anything with an asyncpg-shaped ``fetch``
    :ptype conn: Any
    :param table: the table (``schema.table`` quoted a segment at a time), or a derived relation
    :ptype table: str | Derived
    :param at_most: the bound
    :ptype at_most: int
    :param order: the key the probe walks (the table's key, or a declared index's columns): ``by``'s columns and those
        after them
    :ptype order: Sequence[str]
    :param by: the rows to count: a leading part of the key, each a value or an :class:`~threetears.core.keyed.AnyOf`;
        any rows when None
    :ptype by: Mapping[str, Any] | None
    :return: the count, and whether rows past the bound are held
    :rtype: BoundedCount
    :raises ValueError: when ``at_most`` is under zero
    """
    if at_most < 0:
        raise ValueError(f"a bounded count counts at least none, got {at_most}")
    # a versioned table's newest live versions, read in its place (the pins pushed into its DISTINCT ON), a stamped
    # one's live rows alone
    read_from, live = live_read(conn, table, row="r", by=by)
    where, values = _where(by or {}, live)
    ordered = _ordered(table, order)
    source = relation(read_from, "r", values)
    sql = f"SELECT count(*) AS held FROM (SELECT 1 FROM {source}{where}{ordered} LIMIT ${len(values) + 1}) AS held"
    # under a newest read's bounds on a versioned table, its key pins inside the relation (bounded_sent)
    rows = await bounded_sent(conn, table).fetch(sql, *values, at_most + 1)
    held = int(rows[0]["held"])
    return BoundedCount(count=min(held, at_most), more=held > at_most)


async def holds_any(
    conn: Any, table: str | Derived, *, order: Sequence[str], by: Mapping[str, Any] | None = None
) -> bool:
    """whether ``table`` holds any row ``by`` names (any row at all when None): one row read, at most.

    :param conn: anything with an asyncpg-shaped ``fetch``
    :ptype conn: Any
    :param table: the table, a TRUSTED identifier
    :ptype table: str
    :param order: the key the probe walks (the table's key, or a declared index's columns)
    :ptype order: Sequence[str]
    :param by: the rows asked about, a leading part of the key; None asks whether the table is empty
    :ptype by: Mapping[str, Any] | None
    :return: whether a row is held
    :rtype: bool
    """
    read_from, live = live_read(conn, table, row="r", by=by)
    where, values = _where(by or {}, live)
    source = relation(read_from, "r", values)
    rows = await bounded_sent(conn, table).fetch(
        f"SELECT 1 AS held FROM {source}{where}{_ordered(table, order)} LIMIT 1", *values
    )
    return bool(rows)


def _newest_exists(table: VersionedTable, read_as: str, *, alias: str = "r") -> str:
    """the ``SELECT`` answering one row when ``table`` holds any key whose newest version a read sees, none when it
    holds none: what an existence probe asks ``EXISTS`` of. The same answer as a row of
    :func:`~threetears.interfaces.keyed.keys.newest_relation` (each key's newest version at or above the reset cut, not
    a gone marker, no newer run marker), found without choosing every key's newest. Any version read (``alias``, past
    the reset cut and not a gone marker) names a key; that key's
    newest version is sought (``LATERAL``, a seek of the stored key ``(key..., epoch)``: its live versions, each with
    no newer version, ``NOT EXISTS``, ``LIMIT 1``) and judged against the run markers (``LATERAL``, a seek of the
    markers' key, ``LIMIT 1``), and the first key whose newest is live answers (``LIMIT 1``). No ``DISTINCT ON``, no
    ``ORDER BY``, no hash.

    WHY a key's newest is sought from any of its versions, and not each version asked whether it is the newest: a
    versioned table is appended to, so in storage order a key's older versions come before its newest. Asked of each
    version (ad2f50e90's anti-join), PostgreSQL's planner chose a sequential scan whenever the probe was a subquery
    (c84f98eff) and read every superseded version first: 160,002 rows for 20,000 keys of 5 versions, all live
    (``test_empty_probe_plan_live``, 2026-12-02; the merge anti-join ad2f50e90 got was a planner choice, not a bound).
    Sought from the first version read, the probe stops at the first key whose newest is live, whatever the storage
    order and whatever the superseded versions: 11 rows read on PostgreSQL (a key's versions, walked oldest first,
    and a seek of each one's newer ones), 7 on YugabyteDB (its stored key holds the newest first). What it still reads
    past: the versions of keys whose newest is gone or under a run marker that it meets first, each key once
    (PostgreSQL memoizes the seek a key).

    WHY the run markers are a ``LATERAL ... LIMIT 1`` here (:func:`~threetears.interfaces.keyed.keys.marker_seek`) and
    the keys module's ``LEFT JOIN`` elsewhere (``_marker_join``): a read of every key judges them a key at a time,
    where YugabyteDB's hash of the table's markers is one request; this probe
    judges one key's newest, or a few, and joined YugabyteDB hashed the markers all the same (2026-12-02).

    WHY (reports, prod 2026-12-02): the empty probe read the table through ``newest_relation``, whose
    ``DISTINCT ON (key) ... ORDER BY key, epoch DESC`` with nothing pinned sorts every version of the table before its
    ``LIMIT 1``: on a 1.08M-row versioned table it exceeded the 5 s read deadline (``QUERY_TIMEOUT``) in ten loads.

    :param table: the declaration
    :ptype table: VersionedTable
    :param read_as: the table as the read names it (``schema.table`` or bare)
    :ptype read_as: str
    :param alias: the alias the version probed is read by
    :ptype alias: str
    :return: the ``SELECT``
    :rtype: str
    """
    relation = quoted_table(read_as)
    kept, newer, chosen = "kept", "newer_version", "n"
    epoch, gone = quote_identifier(table.epoch), quote_identifier(table.gone)
    kept_key = " AND ".join(
        f"{kept}.{quote_identifier(column)} = {alias}.{quote_identifier(column)}" for column in table.key
    )
    newer_key = " AND ".join(
        f"{newer}.{quote_identifier(column)} = {kept}.{quote_identifier(column)}" for column in table.key
    )
    # the key's newest live version: its versions (the key pinned), the one with no newer version, if it is not gone
    newest = (
        f" CROSS JOIN LATERAL (SELECT {kept}.* FROM {relation} AS {kept} WHERE {kept_key} "
        f"AND NOT {kept}.{gone} AND NOT EXISTS (SELECT 1 FROM {relation} AS {newer} WHERE {newer_key} "
        f"AND {newer}.{epoch} > {kept}.{epoch}) LIMIT 1) AS {chosen}"
    )
    marked = ""
    conditions = [f"NOT {alias}.{gone}"]
    if table.markers is not None:
        marked = " " + marker_seek(table, chosen, read_as)
        conditions.append("gone_hit.hit IS NULL")
    # the reset cut on the version read: a key's newest is at or above it when any of its versions is
    floor = reset_cut(table, alias, read_as)
    conditions = [*([floor] if floor is not None else []), *conditions]
    # DECLARED a probe (Pace 2026-12-02, "declare it"): the no-whole-reads gate cannot bound a read that steps past
    # gone or superseded versions to the first key whose newest is live (an unknown-predicate to it), so its bound is
    # the live plan test on PostgreSQL and YugabyteDB, never a key it pins
    return whole_read(
        f"SELECT 1 FROM {relation} AS {alias}{newest}{marked} WHERE {' AND '.join(conditions)} LIMIT 1",
        kind="probe",
        reason=(
            "the empty-table probe asks one row; stepping past gone rows it has no worst-case bound and stops at "
            "the first key whose newest version is live: PostgreSQL 160,002 -> 11 rows, YugabyteDB 7 rows on "
            "100,000 versions; prod table 1.08M rows, 5 s read deadline"
        ),
        ruling="Pace 2026-12-02: the empty-table probe is declared a probe, proven by the live plan test on PG and YB",
        proof=(
            "packages/core/tests/integration/test_empty_probe_plan_live.py::"
            "test_the_empty_probe_stops_at_the_first_live_version_and_never_sorts_or_hashes_the_table"
        ),
    )


def _probed(conn: Any, table: str) -> str:
    """what :func:`empty_tables` reads a table it probes as, ``r``: a versioned L3 table's first version that is its
    key's newest live one, as a subquery (:func:`_newest_exists`: no ``DISTINCT ON`` or sort of the table); else the
    table quoted, a stamped one's live guard after it
    (:func:`~threetears.core.keyed.live_read`). The ``SELECT 1 ... LIMIT 1`` over it is written in
    :func:`empty_tables`, so the probe reads one row a table whatever relation it reads.

    WHY not the newest relation for a versioned table (reports, prod 2026-12-02): its ``DISTINCT ON ... ORDER BY``
    with nothing pinned sorted every version before the ``LIMIT 1``, and on a 1.08M-row table exceeded the 5 s read
    deadline in ten loads.

    WHY the relation, not the whole ``SELECT``: the live guard is the one 3tears adds beside every read of a stamped
    table at run time, as :func:`holds_any`'s is; written into a ``SELECT`` here it was a predicate the no-whole-reads
    gate cannot see (``unknown-predicate``, 2026-12-02), where the probe it belongs to reads one row."""
    versioned = versioned_table(table, l3=reads_l3(conn))
    if versioned is not None:
        return f"({_newest_exists(versioned, table)}) AS r"
    _, live = live_read(conn, table, row="r")
    guards = " AND ".join(fragment.sql for fragment in live)
    return f"{quote_identifier(table)} AS r" + (f" WHERE {guards}" if guards else "")


async def empty_tables(conn: Any, tables: Sequence[str]) -> list[str]:
    """which of ``tables`` hold no row, in one statement: a probe of one row each.

    :param conn: anything with an asyncpg-shaped ``fetch``
    :ptype conn: Any
    :param tables: the tables, TRUSTED identifiers
    :ptype tables: Sequence[str]
    :return: the empty ones, in the order given
    :rtype: list[str]
    """
    if not tables:
        return []
    # a versioned table holding only "gone" markers (or rows under a newer run marker), or a stamped one holding only
    # gone rows, holds no row a read sees: its probe reads past them to the first live one
    probes = ", ".join(
        f"NOT EXISTS (SELECT 1 FROM {_probed(conn, table)} LIMIT 1) AS e{index}" for index, table in enumerate(tables)
    )
    rows = await bounded_sent(conn, *tables).fetch(f"SELECT {probes}")
    answer = rows[0]
    return [table for index, table in enumerate(tables) if answer[f"e{index}"]]


async def aggregate_keyed(
    conn: Any,
    table: str | Derived,
    *,
    aggregates: Mapping[str, Count | Sum | Max | Min],
    by: Mapping[str, Any] | None = None,
    ranges: Sequence[Range] = (),
    where: Sequence[Fragment] = (),
    group: Sequence[str | Selected] = (),
    batch: int = 999,
) -> list[dict[str, Any]]:
    """counts, sums, largest and smallest values of the rows of ``table`` that ``by`` pins and ``ranges`` bound,
    grouped by ``group`` or not: :func:`counts_by`'s keyed ``GROUP BY`` with any aggregates, a window and any group::

        SELECT <group>, count(*) AS "requests", SUM(<expr>) AS "tokens" FROM <table> AS t
         WHERE <by> AND (t."created" >= $lo AND t."created" < $hi) AND <where> GROUP BY <group>

    ``by`` and the range's column together must be a leading part of the key (or of an index declared for the
    caller's read), the range's column last: each statement reads only the rows they name. An :class:`AnyOf` in
    ``by`` (a tenant set) is named ``batch`` values a statement (the largest when several), and the statements'
    answers merged: a group's counts and sums added, the larger :class:`Max` and the smaller :class:`Min` kept. With ``group`` and no aggregate it is the keyed distinct values
    of the group, each once however many batches hold it.

    :param conn: anything with an asyncpg-shaped ``fetch``
    :ptype conn: Any
    :param table: the table (``schema.table``), or a derived relation
    :ptype table: str | Derived
    :param aggregates: each answer's name, a TRUSTED identifier -> its :class:`Count`, :class:`Sum`, :class:`Max` or
        :class:`Min`
    :ptype aggregates: Mapping[str, Count | Sum | Max | Min]
    :param by: the prefix pinned (a value, None, or an :class:`AnyOf` of values)
    :ptype by: Mapping[str, Any] | None
    :param ranges: ranges of ONE column, the column after the prefix, OR-ed
    :ptype ranges: Sequence[Range]
    :param where: filters beside the key, each a fragment written as ``t."col"`` from ``$1``
    :ptype where: Sequence[Fragment]
    :param group: the columns or :class:`Selected` expressions (a time bucket) grouped by, each answered under its
        name; none: one row
    :ptype group: Sequence[str | Selected]
    :param batch: the most values of the batched :class:`AnyOf` a statement names
    :ptype batch: int
    :return: one row a group (its group values and aggregates by name); ungrouped, exactly one row (a count of no
        row is 0, a sum, largest or smallest of none None)
    :rtype: list[dict[str, Any]]
    :raises ValueError: when neither ``by`` nor ``ranges`` names the rows (the whole table), the ranges name more
        than one column, nothing is answered (no aggregate and no group), or ``batch`` is under one
    """
    pinned = dict(by or {})
    if not pinned and not ranges:
        raise ValueError(f"a keyed aggregate of {table} names its rows (by=, ranges=): the whole table is not read")
    if len({one.column for one in ranges}) > 1:
        raise ValueError(f"a keyed aggregate's ranges are of one column, the one after its prefix, got {ranges}")
    if not aggregates and not group:
        raise ValueError("a keyed aggregate answers an aggregate or a group")
    if batch < 1:
        raise ValueError(f"a keyed aggregate names at least one value a statement, got batch={batch}")
    names = [part.alias if isinstance(part, Selected) else part for part in group]
    empty = {name: 0 if isinstance(aggregate, Count) else None for name, aggregate in aggregates.items()}
    merged: dict[tuple[Any, ...], dict[str, Any]] = {}
    # a versioned table's newest live versions, read in its place, a stamped one's live rows alone
    sender = bounded_sent(conn, table)
    for chunk in _value_chunks(pinned, batch):
        # the chunk's key pins inside a versioned table's newest relation (a range past them stays the planner's)
        read_from, guarded = live_read(conn, table, where, by=chunk)
        for row in await sender.fetch(*_aggregate_statement(read_from, aggregates, chunk, ranges, guarded, group)):
            held = merged.setdefault(tuple(row[name] for name in names), {name: row[name] for name in names} | empty)
            for name, aggregate in aggregates.items():
                value = row[name]
                if isinstance(aggregate, Count):
                    held[name] += int(value)
                elif value is None:
                    continue
                elif held[name] is None:
                    held[name] = value
                elif isinstance(aggregate, Sum):
                    held[name] += value
                elif isinstance(aggregate, Max):
                    held[name] = max(held[name], value)
                else:
                    held[name] = min(held[name], value)
    if not group and not merged:
        return [dict(empty)]
    return list(merged.values())


def _value_chunks(pinned: Mapping[str, Any], batch: int) -> list[dict[str, Any]]:
    """``pinned`` a statement at a time: its largest :class:`AnyOf` cut into ``batch`` values each (none for no
    value); unchanged when it holds none."""
    sets = [column for column, value in pinned.items() if isinstance(value, AnyOf)]
    if not sets:
        return [dict(pinned)]
    column = max(sets, key=lambda name: len(pinned[name].values))
    named: AnyOf = pinned[column]
    unique = list(dict.fromkeys(named.values))
    return [
        {**pinned, column: AnyOf(unique[start : start + batch], named.cast, as_list=named.as_list)}
        for start in range(0, len(unique), batch)
    ]


def _aggregate_statement(
    table: str | Derived,
    aggregates: Mapping[str, Count | Sum | Max | Min],
    pinned: Mapping[str, Any],
    ranges: Sequence[Range],
    where: Sequence[Fragment],
    group: Sequence[str | Selected],
) -> tuple[str, ...]:
    """one batch's statement and its parameters."""
    conditions, params = by_conditions(pinned, alias="t")
    edges: list[str] = []
    for one in ranges:
        column = f"t.{quote_identifier(one.column)}"
        bounds: list[str] = []
        for value, operator in ((one.low, ">="), (one.high, "<=" if one.high_inclusive else "<")):
            if value is None:
                continue
            params.append(value)
            bounds.append(
                f"{column} {operator} {f'${len(params)}' if one.cast is None else f'CAST(${len(params)} AS {one.cast})'}"
            )
        edges.append(f"({' AND '.join(bounds)})")
    if edges:
        conditions.append(f"({' OR '.join(edges)})")
    for fragment in where:
        conditions.append(narrowing(fragment, len(params)))
        params += list(fragment.params)
    grouped = [part.expression if isinstance(part, Selected) else f"t.{quote_identifier(part)}" for part in group]
    items = [selected_column(part) for part in group]
    for name, aggregate in aggregates.items():
        if isinstance(aggregate, Count):
            counted = "*" if aggregate.expression is None else aggregate.expression
            items.append(f"count({counted}) AS {quote_identifier(name)}")
        else:
            function = "SUM" if isinstance(aggregate, Sum) else "MAX" if isinstance(aggregate, Max) else "MIN"
            items.append(f"{function}({aggregate.expression}) AS {quote_identifier(name)}")
    clause = f" GROUP BY {', '.join(grouped)}" if grouped else ""
    sql = f"SELECT {', '.join(items)} FROM {relation(table, 't', params)} WHERE {' AND '.join(conditions)}{clause}"
    return (sql, *params)


#: the counted column's pin when the index a count is served by is chosen (``yugabyte_index_hint``): each statement
#: binds it to each value named (``= ANY($n)``, one seek a value on YugabyteDB, which hands the set to storage as one
#: request), so it binds the index's column as a single value does. Not a text, so it never states a partial
#: predicate.
#:
#: WHY the hint (3tears #100, coordinator): YugabyteDB counted one conversation's 10 active schedules for the wake cap
#: through the primary key, reading its 400 rows, on 6 of 6 fresh ANALYZEs, rather than the declared
#: ``idx_wake_schedules_conv_active``; statistics did not move it (S/o99/probe/wakecount-yb.log), as for read_by (#87).
_COUNTED: Final[object] = object()


async def counts_by(
    conn: Any,
    table: str | Derived,
    *,
    column: str,
    values: AnyOf | None = None,
    where: Sequence[Fragment] = (),
    by: Mapping[str, Any] | None = None,
    batch: int = 999,
    cast: str | None = "text",
    nullable: bool = True,
) -> dict[Any, int]:
    """how many rows of ``table`` each value of ``column`` holds (within ``by``), ``batch`` values a statement.

    With neither ``values`` nor ``where``, every value of ``column`` within the prefix ``by`` is counted, ``batch``
    values a statement in the column's order (``... AND "column" > $last GROUP BY "column" ORDER BY "column" LIMIT
    batch``): each statement reads the rows of its own groups through the ``(by, column)`` index, never the prefix's
    rows at once. ``cast`` is the column's SQL type the page's last value binds as (None binds it as it is: SQLite).

    ``SELECT "column", count(*) FROM t WHERE <by> AND "column" = ANY($n::<cast>[]) GROUP BY "column"``: each statement
    counts the rows its own keys name, so ``by`` and ``column`` together must be a leading part of the key (or of an
    index declared for the caller's read). The values are named by ``values``, or by ``where`` (a bounded subquery on
    the source's own record, ``"run_id" IN (SELECT run_id FROM runs WHERE status = 'ok' AND ...)``) in one statement.

    :param conn: anything with an asyncpg-shaped ``fetch``
    :ptype conn: Any
    :param table: the table (``schema.table``), or a derived relation
    :ptype table: str | Derived
    :param column: the column counted by, a TRUSTED identifier
    :ptype column: str
    :param values: its values, and how they bind (an array, or a list for a warehouse); None when ``where`` names them
    :ptype values: AnyOf | None
    :param where: filters naming the rows counted beside ``by``, each a fragment from ``$1``
    :ptype where: Sequence[Fragment]
    :param by: the prefix pinned ahead of it (a state, a tenant); ``column`` pinned here to an :class:`AnyOf` (with no
        ``values``) names the values counted, as ``values`` does
    :ptype by: Mapping[str, Any] | None
    :param batch: the most values a statement names (or, paging every value, the most groups a statement answers)
    :ptype batch: int
    :param cast: the column's SQL type, binding the last value of a page when every value is counted; None binds it
        as it is (SQLite)
    :ptype cast: str | None
    :param nullable: False when ``column`` is declared NOT NULL (a key column, a ``Column(nullable=False)``):
        counting every value, no statement counts the NULL group (it holds no row); True counts it apart, one keyed
        statement after the pages
    :ptype nullable: bool
    :return: value -> its rows; a value holding none is absent
    :rtype: dict[Any, int]
    :raises ValueError: when ``batch`` is under one, ``by`` pins ``column`` to other than an :class:`AnyOf` (an
        :class:`AnyOf` there, with no ``values``, names the values counted), or neither ``values``, ``where`` nor a
        prefix ``by`` names the rows
    """
    values, by = _counted_pin(column, values, by)
    if values is None and not where:
        return await _counts_paged(
            conn, table, column=column, by=dict(by or {}), batch=batch, cast=cast, nullable=nullable
        )
    counted = await counts_by_relations(
        conn, {"": table}, column=column, values=values, where=where, by=by, batch=batch
    )
    return counted[""]


def _counted_pin(
    column: str, values: AnyOf | None, by: Mapping[str, Any] | None
) -> tuple[AnyOf | None, Mapping[str, Any] | None]:
    """a count by ``column`` whose ``by=`` pins that column to an :class:`AnyOf` (and names no ``values``): those are
    the values counted, so ``by={"run_id": AnyOf(runs), **others}`` counts each run's rows as
    ``values=AnyOf(runs), by=others`` does; anything else as given.

    :param column: the column counted by
    :ptype column: str
    :param values: the values named apart, or None
    :ptype values: AnyOf | None
    :param by: the pins
    :ptype by: Mapping[str, Any] | None
    :return: the values and the pins left
    :rtype: tuple[AnyOf | None, Mapping[str, Any] | None]
    """
    if values is not None or not by or not isinstance(by.get(column), AnyOf):
        return values, by
    rest = {name: value for name, value in by.items() if name != column}
    return by[column], rest or None


async def _counts_paged(
    conn: Any, table: str | Derived, *, column: str, by: dict[str, Any], batch: int, cast: str | None, nullable: bool
) -> dict[Any, int]:
    """every value of ``column`` within the prefix ``by`` counted, ``batch`` groups a statement in its order.

    :raises ValueError: when ``by`` is empty (that is the whole table), names ``column``, or ``batch`` is under one
    """
    if not by:
        raise ValueError(
            f"a keyed count names its values of {column}, a filter naming them, or the prefix of {table} it counts "
            "every value within (by=)"
        )
    if column in by:
        raise ValueError(f"{column} is counted by, so it is not also pinned")
    if batch < 1:
        raise ValueError(f"a keyed count answers at least one group a statement, got {batch}")
    if cast is not None and not SQL_TYPE.match(cast):
        raise ValueError(f"counts_by: {cast!r} is not a SQL type name")
    quoted = quote_identifier(column)
    counted: dict[Any, int] = {}
    last: Any = None
    # the index holding (by, column) in the column's order, named to YugabyteDB (_COUNTED's why)
    hint = await yugabyte_index_hint(conn, table, by, [Sort(column)], alias="r", live=True)
    read_from = versions_read(conn, table, by=by)
    sender = bounded_sent(conn, table)
    while True:
        conditions, params = by_conditions(by)
        conditions += _live(conn, table)
        conditions.append(f"{quoted} IS NOT NULL")
        if last is not None:
            params.append(last)
            conditions.append(f"{quoted} > ${len(params)}{'' if cast is None else f'::{cast}'}")
        sql = hint + (
            f"SELECT {quoted} AS counted, count(*) AS held FROM {relation(read_from, 'r', params)} WHERE {' AND '.join(conditions)}"
            f" GROUP BY {quoted} ORDER BY {quoted} LIMIT {batch}"
        )
        rows = await sender.fetch(sql, *params)
        for row in rows:
            counted[row["counted"]] = int(row["held"])
        if len(rows) < batch:
            break
        last = rows[-1]["counted"]
    if not nullable:
        # a column declared NOT NULL has no NULL group to count
        return counted
    # the NULL group, which no "> last" reaches: one keyed count of its own
    nulls = {**by, column: None}
    conditions, params = by_conditions(nulls)
    conditions += _live(conn, table)
    hint = await yugabyte_index_hint(conn, table, nulls, [], alias="r", live=True)
    rows = await sender.fetch(
        f"{hint}SELECT count(*) AS held FROM {relation(versions_read(conn, table, by=nulls), 'r', params)} "
        f"WHERE {' AND '.join(conditions)}",
        *params,
    )
    if rows and int(rows[0]["held"]):
        counted[None] = int(rows[0]["held"])
    return counted


@overload
async def counts_by_relations(
    conn: Any,
    tables: Mapping[str, str | Derived],
    *,
    column: str,
    values: AnyOf | None = None,
    where: Sequence[Fragment] = (),
    by: Mapping[str, Any] | None = None,
    batch: int = 999,
    packed_rows: int | None = None,
    groups: int | None = None,
    packed_as: str = "packed",
    since: None = None,
    group: Mapping[str, str] | None = None,
    max_of: Sequence[str] = (),
    fresh: str | None = None,
    pins: Mapping[str, Mapping[str, Any]] | None = None,
    page: None = None,
    ahead: None = None,
) -> dict[str, dict[Any, int]]: ...


@overload
async def counts_by_relations(
    conn: Any,
    tables: Mapping[str, str | Derived],
    *,
    column: str,
    values: AnyOf | None = None,
    where: Sequence[Fragment] = (),
    by: Mapping[str, Any] | None = None,
    batch: int = 999,
    packed_rows: int | None = None,
    groups: int | None = None,
    packed_as: str = "packed",
    since: Mapping[str, Mapping[str, str | None]],
    group: Mapping[str, str] | None = None,
    max_of: Sequence[str] = (),
    fresh: str | None = None,
    pins: None = None,
    page: int | None = None,
    ahead: Mapping[str, Mapping[str, Mapping[str, str | None]]] | None = None,
) -> dict[str, list[MarkedCount]]: ...


async def counts_by_relations(
    conn: Any,
    tables: Mapping[str, str | Derived],
    *,
    column: str,
    values: AnyOf | None = None,
    where: Sequence[Fragment] = (),
    by: Mapping[str, Any] | None = None,
    batch: int = 999,
    packed_rows: int | None = None,
    groups: int | None = None,
    packed_as: str = "packed",
    since: Mapping[str, Mapping[str, str | None]] | None = None,
    group: Mapping[str, str] | None = None,
    max_of: Sequence[str] = (),
    fresh: str | None = None,
    pins: Mapping[str, Mapping[str, Any]] | None = None,
    page: int | None = None,
    ahead: Mapping[str, Mapping[str, Mapping[str, str | None]]] | None = None,
) -> dict[str, dict[Any, int]] | dict[str, list[MarkedCount]]:
    """:func:`counts_by` over several relations at once: one statement a batch, a ``UNION ALL`` of each relation's
    keyed count, so a warehouse answers every relation in the statements one relation took.

    A statement answers at most ``batch`` groups over every relation together: each names ``batch // len(tables)``
    values (at least one).

    With ``packed_rows`` (a transport that cuts an answer at a row cap: the datasource rail's 1,000), every group of
    every relation is counted in ONE statement, its answer packed: each group a text (``relation``, the value and its
    count, joined by ``CHR(31)``), the texts numbered and set side by side, as many to a row as keep the answer at or
    under ``packed_rows`` rows, by SQL every engine the platform admits spells alike (``ROW_NUMBER``, ``CASE``,
    ``MAX``). A value comes back as the one ``values`` named whose text it is; counted by ``where`` alone, as its
    text. ``packed_as`` names the packed text's column (a caller's own name for it).

    With ``since`` (a source's change record: each relation's rows past its saved marks), each relation's rows past
    any of its marks are grouped by ``column`` and, where ``group`` names one, the relation's own second column, in
    ONE statement, a ``UNION ALL`` tagged by relation (packed with ``packed_rows`` as above)::

        SELECT <relation>, column, CAST(<group> AS VARCHAR), count(*), CAST(max(<max_of>) AS VARCHAR) ...,
               max(CASE WHEN CAST(<fresh> AS TIMESTAMP) > CAST($m AS TIMESTAMP) THEN 1 ELSE 0 END)
          FROM <relation> WHERE <by> AND <where>
           AND (CAST(<stamp> AS TIMESTAMP) > CAST($n AS TIMESTAMP) OR ...)
         GROUP BY column, <group>

    Each stamp is compared as a timestamp whatever its column's type (a warehouse's text stamp too); a stamp with no
    mark yet is past :data:`NO_MARK_FLOOR`, which every stamp is, and a NULL stamp is past nothing. Each relation
    reads only its rows past the marks through its stamp's index: a relation with nothing past them answers none.
    The answer is :class:`MarkedCount` groups, per label.

    With ``page`` beside ``since`` (a transport that cuts an answer at a row cap, and a backlog whose groups outnumber
    it: the datasource rail's 1,000, a cold load's minutes of uploads past the marks), the groups come in keyset pages
    of at most ``page`` groups, every page read: ordered by the relation's place, the value's text and the group's text
    (a NULL as the empty text, before every value), each page the groups past the last one answered. The page's
    boundary is a group's key, so a group is counted whole in one page or not at all: none split, none skipped, none
    twice. A page the transport cuts anyway (a reply's bytes) is read again in halves, a cut page of one group raised.

    :param conn: anything with an asyncpg-shaped ``fetch``
    :ptype conn: Any
    :param tables: a label -> each relation (``schema.table``, or a derived relation)
    :ptype tables: Mapping[str, str | Derived]
    :param column: the column counted by, in every relation
    :ptype column: str
    :param values: its values; None when ``where`` names them
    :ptype values: AnyOf | None
    :param where: filters naming the rows counted beside ``by``, each a fragment from ``$1``, the same in every
        relation
    :ptype where: Sequence[Fragment]
    :param by: the prefix pinned in every relation
    :ptype by: Mapping[str, Any] | None
    :param batch: the most groups a statement answers (unpacked)
    :ptype batch: int
    :param packed_rows: the most rows the one packed statement may answer; unpacked when None
    :ptype packed_rows: int | None
    :param groups: packed with no ``values``, the most groups ``where`` (or ``since``) can name over every relation
        together (its packing is taken from it)
    :ptype groups: int | None
    :param packed_as: the packed text's column name, a TRUSTED identifier
    :ptype packed_as: str
    :param since: label -> its marks: each stamp column -> the mark its rows are past (None: no mark yet, the floor);
        every label named, each with at least one stamp
    :ptype since: Mapping[str, Mapping[str, str | None]] | None
    :param group: with ``since``, label -> the relation's second group column, TRUSTED; a label absent groups by
        ``column`` alone
    :ptype group: Mapping[str, str] | None
    :param max_of: with ``since``, the columns (in every relation) whose newest value each group answers, as text
    :ptype max_of: Sequence[str]
    :param fresh: with ``since``, the stamp (among each relation's marks) past whose mark a group is :attr:`fresh
        <MarkedCount.fresh>`
    :ptype fresh: str | None
    :param pins: label -> pins ANDed into that relation's part of the statement alone (as ``by``: a value, or an
        :class:`AnyOf`, ``as_list`` honoured), beside ``by`` and ``where``: a relation keyed by a column the others
        lack (one sorted by ``data_time`` among ones sorted by ``run_id``) is read by its own key in the same one
        statement; packed too. Not with ``since``
    :ptype pins: Mapping[str, Mapping[str, Any]] | None
    :param page: with ``since``, the most groups a statement answers, every page read (unpaged, one statement, when
        None); not with ``packed_rows``
    :ptype page: int | None
    :param ahead: with ``since``, label -> a value of ``column`` -> that value's own marks, the same stamps as the
        relation's and each at or past its mark: the value's rows are those past its own marks, every other value's
        those past the relation's (a source's change record kept per state: a state a load already took further than
        the rest names only its rows past its own mark), and its fresh flag is judged by its own marks too. Still one
        statement (or one a page): the relation's marks bound every part, so each reads only its rows past them
    :ptype ahead: Mapping[str, Mapping[str, Mapping[str, str | None]]] | None
    :return: label -> value -> its rows; every label present. With ``since``: label -> its groups past the marks
    :rtype: dict[str, dict[Any, int]] | dict[str, list[MarkedCount]]
    :raises ValueError: as :func:`counts_by`, when no relation is named, or packed with neither ``values`` nor
        ``groups``, or ``packed_rows`` under one; with ``since``, when a label has no marks, ``values`` is given, or
        ``fresh`` is not a stamp of every relation's marks; ``group``, ``max_of`` or ``fresh`` without ``since``;
        ``pins`` naming a label ``tables`` does not, pinning ``column`` or a column ``by`` pins, or given with ``since``;
        ``page`` under one, beside ``packed_rows``, or without ``since``
    :raises L3AnswerCutError: paged, when the transport cuts a page of one group
    """
    quote_identifier(packed_as)
    if since is None:
        values, by = _counted_pin(column, values, by)
    own = _own_pins(tables, column, by, pins)
    if since is not None and own:
        raise ValueError("pins= narrows a relation's count by its own key: it is not given with since=")
    if since is not None:
        return await _counts_since(
            conn,
            tables,
            column,
            since,
            group or {},
            max_of,
            fresh,
            where,
            dict(by or {}),
            values,
            packed_rows,
            groups,
            packed_as,
            page,
            ahead or {},
        )
    if ahead:
        raise ValueError("ahead= names a value's own marks past a relation's: it needs since=")
    if group or max_of or fresh is not None or page is not None:
        raise ValueError("group=, max_of=, fresh= and page= group the rows past a relation's marks: they need since=")
    if batch < 1:
        raise ValueError(f"a keyed count answers at least one group a statement, got {batch}")
    if not tables:
        raise ValueError("a keyed count names at least one relation")
    pinned = dict(by or {})
    if column in pinned:
        raise ValueError(f"{column} is counted by, so it is not also pinned")
    if values is None and not where:
        raise ValueError(f"a keyed count names its values of {column}, or a filter naming them")
    labels = list(tables)
    counted: dict[str, dict[Any, int]] = {label: {} for label in labels}
    quoted = quote_identifier(column)
    # each stamped table's rows are its live ones alone: a count never counts a gone row
    live = {label: _live(conn, tables[label]) for label in labels}
    if packed_rows is not None:
        await _counts_packed(conn, tables, counted, column, values, where, pinned, packed_rows, groups, packed_as, own)
        return counted
    if values is not None and await _counts_each_key(conn, values, pinned):
        await _counts_seeking(conn, tables, counted, column, values, where, pinned, batch, own)
        return counted
    if values is None:
        chunks: list[dict[str, Any]] = [{}]
    else:
        unique = list(dict.fromkeys(values.values))
        size = max(1, batch // len(labels))
        chunks = [
            {column: AnyOf(unique[start : start + size], values.cast, as_list=values.as_list)}
            for start in range(0, len(unique), size)
        ]
    # one relation's count names its declared index to YugabyteDB, the counted column bound per value (_COUNTED's
    # why); several relations' UNION ALL reads each by the alias r, which one hint could not tell apart
    hint = ""
    if len(labels) == 1:
        served = {**pinned, **own.get(labels[0], {}), **({} if values is None else {column: _COUNTED})}
        hint = await yugabyte_index_hint(conn, tables[labels[0]], served, [], alias="r", live=True)
    for chunk in chunks:
        conditions, params = by_conditions({**pinned, **chunk})
        for fragment in where:
            conditions.append(narrowing(fragment, len(params)))
            params += list(fragment.params)
        clauses = _branch_clauses(labels, conditions, params, own, live=live)
        parts = [
            f"SELECT {index} AS relation, {quoted} AS counted, count(*) AS held FROM "
            f"{relation(versions_read(conn, tables[label], by={**pinned, **chunk, **own.get(label, {})}), 'r', params)} "
            f"WHERE {clauses[label]} GROUP BY {quoted}"
            for index, label in enumerate(labels)
        ]
        for row in await (await whole_counted_sent(conn, *tables.values())).fetch(
            hint + " UNION ALL ".join(parts), *params
        ):
            counted[labels[int(row["relation"])]][row["counted"]] = int(row["held"])
    return counted


def _own_pins(
    tables: Mapping[str, str | Derived],
    column: str,
    by: Mapping[str, Any] | None,
    pins: Mapping[str, Mapping[str, Any]] | None,
) -> dict[str, Mapping[str, Any]]:
    """``counts_by_relations``' ``pins=`` checked: label -> its own pins, the labels with none left out.

    :raises ValueError: for a label ``tables`` does not name, a pin of the counted column, or of a column ``by`` pins
    """
    own: dict[str, Mapping[str, Any]] = {}
    for label, pinned in (pins or {}).items():
        if label not in tables:
            raise ValueError(f"pins= names {label!r}, which is not one of the relations counted")
        for name in pinned:
            if name == column:
                raise ValueError(f"{column} is counted by, so it is not also pinned")
            if name in (by or {}):
                raise ValueError(f"{name} is pinned in every relation by by=, so not again for {label!r}")
        if pinned:
            own[label] = pinned
    return own


def _branch_clauses(
    labels: Sequence[str],
    conditions: Sequence[str],
    params: list[Any],
    own: Mapping[str, Mapping[str, Any]],
    *,
    alias: str | None = None,
    live: Mapping[str, Sequence[str]] = MappingProxyType({}),
) -> dict[str, str]:
    """each relation's ``WHERE``: the shared ``conditions``, then its own pins (``pins=``), their values appended to
    ``params`` (one list for the whole ``UNION ALL``) and numbered after them, then its live guard where it is a
    stamped table (``live``: label -> its guard, binding nothing)."""
    clauses: dict[str, str] = {}
    for label in labels:
        extra: list[str] = []
        if label in own:
            extra, values = by_conditions(own[label], first=len(params) + 1, alias=alias)
            params += values
        clauses[label] = " AND ".join([*conditions, *extra, *live.get(label, ())])
    return clauses


async def _counts_each_key(conn: Any, values: AnyOf, pinned: Mapping[str, Any]) -> bool:
    """whether a count of ``values`` seeks each value apart (:func:`_counts_seeking`): on PostgreSQL L3, for values
    bound as a typed array beside a pinned prefix (the near tie :func:`_counts_seeking` names is between the set and
    the prefix; with no prefix the set is the only index condition). Not on YugabyteDB, which hands ``= ANY`` to
    storage as one request (a seek a value there was 6.9 ms against 1.0 ms for 100 values); nor on a reader naming its
    dialect (a warehouse's: Redshift has no ``LATERAL``) or an in-process DuckDB or SQLite."""
    if not pinned or values.as_list or values.cast is None or not reads_l3(conn):
        return False
    return not await known_on_yugabyte(conn)


async def _counts_seeking(
    conn: Any,
    tables: Mapping[str, str | Derived],
    counted: dict[str, dict[Any, int]],
    column: str,
    values: AnyOf,
    where: Sequence[Fragment],
    pinned: Mapping[str, Any],
    batch: int,
    own: Mapping[str, Mapping[str, Any]] = MappingProxyType({}),
) -> None:
    """count each value's rows with a seek of its own: ``FROM unnest($n::<cast>[]) AS counted_keys(counted_key) CROSS JOIN
    LATERAL (SELECT count(*) ... WHERE <by> AND column = counted_key)``, a value with no row answering none.

    PostgreSQL 16 plans ``column = ANY($n)`` beside a pinned prefix as a near tie between the index condition holding
    the set (each value's rows) and one holding the prefix alone, the set rechecked on every row of the prefix; which
    one it takes moves with ``ANALYZE``'s sample: 15 of 40 samples read a state's 6,000 rows to count the 3,000 of 100
    geographies. Each value its own seek reads only its rows, on every sample, and took 0.99 ms against 1.17 ms."""
    unique = list(dict.fromkeys(values.values))
    size = max(1, batch // len(tables))
    quoted = quote_identifier(column)
    for start in range(0, len(unique), size):
        conditions, params = by_conditions(pinned, alias="r")
        for fragment in where:
            conditions.append(narrowing(fragment, len(params)))
            params += list(fragment.params)
        params.append(unique[start : start + size])
        keys = f"unnest(${len(params)}::{values.cast}[]) AS counted_keys(counted_key)"
        labels = list(tables)
        clauses = _branch_clauses(
            labels,
            [*conditions, f"r.{quoted} = counted_keys.counted_key"],
            params,
            own,
            alias="r",
            live={label: _live(conn, tables[label]) for label in labels},
        )
        parts = [
            f"SELECT {index} AS relation, counted_keys.counted_key AS counted, c.held FROM {keys} CROSS JOIN LATERAL "
            f"(SELECT count(*) AS held FROM {relation(versions_read(conn, tables[label], by=pinned), 'r', params)} "
            f"WHERE {clauses[label]}) AS c WHERE c.held > 0"
            for index, label in enumerate(labels)
        ]
        for row in await (await whole_counted_sent(conn, *tables.values())).fetch(" UNION ALL ".join(parts), *params):
            counted[labels[int(row["relation"])]][row["counted"]] = int(row["held"])


#: what joins a packed count's fields: the relation's place, the value's text, its count
_PACKED_SEPARATOR: Final = chr(31)

#: the type a packed text is cast to: sized, since Redshift reads a bare ``VARCHAR`` as ``VARCHAR(256)`` and cuts a
#: longer text to it (a long ``model_version``); 65535 is Redshift's widest (``VARCHAR(MAX)``), and PostgreSQL,
#: YugabyteDB and DuckDB take the same spelling
_PACKED_TEXT: Final = "VARCHAR(65535)"


async def _counts_packed(
    conn: Any,
    tables: Mapping[str, str | Derived],
    counted: dict[str, dict[Any, int]],
    column: str,
    values: AnyOf | None,
    where: Sequence[Fragment],
    pinned: Mapping[str, Any],
    packed_rows: int,
    groups: int | None,
    packed_as: str = "packed",
    own: Mapping[str, Mapping[str, Any]] = MappingProxyType({}),
) -> None:
    """every group of every relation counted in one statement, its texts packed several to a row (into ``counted``).

    :raises ValueError: when ``packed_rows`` is under one, or neither ``values`` nor ``groups`` bounds the groups
    """
    if packed_rows < 1:
        raise ValueError(f"a packed count answers at least one row, got {packed_rows}")
    labels = list(tables)
    named: dict[str, Any] = {}
    by = dict(pinned)
    if values is not None:
        unique = list(dict.fromkeys(values.values))
        named = {str(value): value for value in unique}
        by[column] = AnyOf(unique, values.cast, as_list=values.as_list)
        items = len(unique) * len(labels)
    elif groups is not None:
        items = groups
    else:
        raise ValueError(f"a packed count of {column} names its values, or the most groups its filter names (groups=)")
    if items == 0:
        return
    conditions, params = by_conditions(by)
    for fragment in where:
        conditions.append(narrowing(fragment, len(params)))
        params += list(fragment.params)
    clauses = _branch_clauses(
        labels, conditions, params, own, live={label: _live(conn, tables[label]) for label in labels}
    )
    quoted = quote_identifier(column)
    alias = quote_identifier(packed_as)
    texts = " UNION ALL ".join(
        f"SELECT '{index}' || CHR(31) || {_nullable_text(quoted)} || CHR(31) || CAST(count(*) AS {_PACKED_TEXT}) "
        f"AS {alias} "
        f"FROM {relation(versions_read(conn, tables[label], by=by), 'r', params)} WHERE {clauses[label]} "
        f"GROUP BY {quoted}"
        for index, label in enumerate(labels)
    )
    for fields in await _packed_rows(conn, texts, params, items, packed_rows, alias, tables.values()):
        place, value, held = fields
        text = _unpacked_text(value)
        counted[labels[int(place)]][named.get(text, text) if named and text is not None else text] = int(held)


def _nullable_text(expression: str) -> str:
    """a packed field's text: ``v`` and the value's text, or empty for NULL, so a NULL never nulls the whole text."""
    return f"COALESCE('v' || CAST({expression} AS {_PACKED_TEXT}), '')"


def _unpacked_text(field: str) -> str | None:
    return field[1:] if field else None


async def _packed_rows(
    conn: Any,
    texts: str,
    params: Sequence[Any],
    items: int,
    packed_rows: int,
    alias: str,
    relations: Iterable[Any] = (),
) -> list[list[str]]:
    """the fields of each packed text ``texts`` answers, packed several to a row so at most ``packed_rows`` come."""
    return [
        text.split(_PACKED_SEPARATOR)
        for text in await _packed_cells(conn, texts, params, items, packed_rows, alias, relations)
    ]


async def _packed_cells(
    conn: Any,
    texts: str,
    params: Sequence[Any],
    items: int,
    packed_rows: int,
    alias: str,
    relations: Iterable[Any] = (),
) -> list[str]:
    """each text ``texts`` answers (its column ``alias``), packed several to a row so at most ``packed_rows`` come:
    the texts numbered from 0, ``width`` a row (a 1-based number would start a row more at the last). Under a newest
    read's bounds when ``relations`` (those ``texts`` reads) name a versioned L3 table (:func:`bounded_sent`)."""
    width = max(1, -(-items // packed_rows))
    cells = ", ".join(f"MAX(CASE WHEN n % {width} = {cell} THEN {alias} END) AS c{cell}" for cell in range(width))
    sql = (
        f"SELECT {cells} FROM (SELECT ROW_NUMBER() OVER (ORDER BY {alias}) - 1 AS n, {alias} FROM ({texts}) AS texts) "
        f"AS numbered GROUP BY n - n % {width}"
    )
    return [
        str(text)
        for row in await bounded_sent(conn, *relations).fetch(sql, *params)
        for text in dict(row).values()
        if text is not None
    ]


async def read_packed(
    conn: Any,
    relation: str | Derived,
    column: str | Selected,
    *,
    by: Mapping[str, Any] | None = None,
    where: Sequence[Fragment] = (),
    packed_rows: int,
    items: int,
    packed_as: str = "packed",
) -> list[str]:
    """each text of ``column`` the rows ``by`` and ``where`` name hold, read packed several to a row so at most
    ``packed_rows`` rows come back: for a reader answering at most so many rows a statement (the hub's rail, its row
    cap), a read of up to ``items`` short texts in one statement. In the texts' order; a NULL is no text (left out).

    :param conn: anything with an asyncpg-shaped ``fetch``
    :ptype conn: Any
    :param relation: the relation read, a TRUSTED name or a :class:`Derived` select
    :ptype relation: str | Derived
    :param column: the column read (TRUSTED), or a :class:`Selected` text expression of the row's columns (``r.``)
    :ptype column: str | Selected
    :param by: columns pinned, each a value, ``None`` (``IS NULL``) or an :class:`AnyOf`; none when None
    :ptype by: Mapping[str, Any] | None
    :param where: conditions beside the pins, each a fragment written as ``r."col"`` from ``$1``
    :ptype where: Sequence[Fragment]
    :param packed_rows: the most rows the statement answers, at least one
    :ptype packed_rows: int
    :param items: the most texts the rows hold (what sizes each row's width)
    :ptype items: int
    :param packed_as: the packed column's alias
    :ptype packed_as: str
    :return: the texts
    :rtype: list[str]
    :raises ValueError: when ``packed_rows`` is under one or ``items`` is negative
    """
    if packed_rows < 1:
        raise ValueError(f"a packed read answers at least one row, got {packed_rows}")
    if items < 0:
        raise ValueError(f"a packed read holds no fewer than no texts, got {items}")
    if items == 0:
        return []
    conditions, params = by_conditions(dict(by or {}))
    read_from, guarded = live_read(conn, relation, where, row="r", by=by)
    for fragment in guarded:
        conditions.append(narrowing(fragment, len(params)))
        params += list(fragment.params)
    alias = quote_identifier(packed_as)
    text = column.expression if isinstance(column, Selected) else f"r.{quote_identifier(column)}"
    clause = f" WHERE {' AND '.join(conditions)}" if conditions else ""
    texts = f"SELECT CAST({text} AS {_PACKED_TEXT}) AS {alias} FROM {_filters.relation(read_from, 'r', params)}{clause}"
    return await _packed_cells(conn, texts, params, items, packed_rows, alias, (relation,))


def _past_marks(marks: Mapping[str, str | None], first: int) -> tuple[str, list[Any], dict[str, str]]:
    """rows past any of ``marks``, each stamp a timestamp; the condition, its parameters from ``first``, and each
    stamp's comparison (for the fresh flag)."""
    compared: dict[str, str] = {}
    params: list[Any] = []
    for stamp, mark in marks.items():
        params.append(NO_MARK_FLOOR if mark is None else mark)
        compared[stamp] = (
            f"CAST({quote_identifier(stamp)} AS TIMESTAMP) > CAST(${first + len(params) - 1} AS TIMESTAMP)"
        )
    return f"({' OR '.join(compared.values())})", params, compared


async def _counts_since(
    conn: Any,
    tables: Mapping[str, str | Derived],
    column: str,
    since: Mapping[str, Mapping[str, str | None]],
    group: Mapping[str, str],
    max_of: Sequence[str],
    fresh: str | None,
    where: Sequence[Fragment],
    pinned: dict[str, Any],
    values: AnyOf | None,
    packed_rows: int | None,
    groups: int | None,
    packed_as: str,
    page: int | None = None,
    ahead: Mapping[str, Mapping[str, Mapping[str, str | None]]] | None = None,
) -> dict[str, list[MarkedCount]]:
    """every relation's groups past its marks, one statement, or keyset pages of ``page`` groups
    (:func:`counts_by_relations` with ``since``).

    :raises ValueError: as :func:`counts_by_relations` says for ``since``
    """
    if page is not None and page < 1:
        raise ValueError(f"a paged count answers at least one group a page, got {page}")
    if page is not None and packed_rows is not None:
        raise ValueError("a paged count reads every page under the cap: it is not packed (packed_rows=) too")
    if not tables:
        raise ValueError("a keyed count names at least one relation")
    if values is not None:
        raise ValueError("a count past marks counts the groups its marks name: values= is not given with since=")
    if column in pinned:
        raise ValueError(f"{column} is counted by, so it is not also pinned")
    labels = list(tables)
    unmarked = [label for label in labels if not since.get(label)]
    if unmarked:
        raise ValueError(f"a count past marks names each relation's marks; none for {unmarked}")
    if fresh is not None and any(fresh not in since[label] for label in labels):
        raise ValueError(f"fresh={fresh!r} is a stamp each relation's marks name")
    unknown = set(group) - set(labels)
    if unknown:
        raise ValueError(f"group= names relations not counted: {sorted(unknown)}")
    own_marks = ahead or {}
    if set(own_marks) - set(labels):
        raise ValueError(f"ahead= names relations not counted: {sorted(set(own_marks) - set(labels))}")
    for label, by_value in own_marks.items():
        if any(set(marks) != set(since[label]) for marks in by_value.values()):
            raise ValueError(f"ahead= for {label!r} names the stamps its marks do, each value's")
    answer: dict[str, list[MarkedCount]] = {label: [] for label in labels}
    conditions, params = by_conditions(pinned)
    for fragment in where:
        conditions.append(narrowing(fragment, len(params)))
        params += list(fragment.params)
    quoted = quote_identifier(column)
    newest = [f"CAST(max({quote_identifier(name)}) AS VARCHAR)" for name in max_of]
    parts: list[tuple[int, str, str, str, str]] = []
    # paged: each relation's FROM, WHERE and its group's key text, for the page's statement
    paged: list[tuple[int, str, str, str, str, str, str]] = []
    for index, label in enumerate(labels):
        past, marks, compared = _past_marks(since[label], len(params) + 1)
        params += marks
        fresh_when = "" if fresh is None else f"WHEN {compared[fresh]} THEN 1 "
        by_value = own_marks.get(label) or {}
        if by_value:
            # WHY (reports, Pace 2026-11-25): a state a load already took past the table's low-water mark names only
            # its rows past its own; the relation's marks still bound the part, so it reads only rows past them
            own_values: list[str] = []
            branches: list[str] = []
            fresh_cases: list[str] = []
            for value, value_marks in sorted(by_value.items()):
                params.append(value)
                named = f"${len(params)}"
                own_values.append(named)
                value_past, value_params, value_compared = _past_marks(value_marks, len(params) + 1)
                params += value_params
                branches.append(f"({quoted} = {named} AND {value_past})")
                if fresh is not None:
                    fresh_cases.append(
                        f"WHEN {quoted} = {named} THEN CASE WHEN {value_compared[fresh]} THEN 1 ELSE 0 END "
                    )
            past = (
                f"({past} AND ({quoted} IS NULL OR {quoted} NOT IN ({', '.join(own_values)}) "
                f"OR {' OR '.join(branches)}))"
            )
            fresh_when = "".join(fresh_cases) + fresh_when
        grouped = group.get(label)
        group_text = "CAST(NULL AS VARCHAR)" if grouped is None else f"CAST({quote_identifier(grouped)} AS VARCHAR)"
        flag = "0" if fresh is None else f"max(CASE {fresh_when}ELSE 0 END)"
        clause = " AND ".join([*conditions, past, *_live(conn, tables[label])])
        source = relation(versions_read(conn, tables[label], by=pinned), "r", params)
        tail = f"FROM {source} WHERE {clause} GROUP BY {quoted}"
        extra = "" if grouped is None else f", {quote_identifier(grouped)}"
        parts.append((index, group_text, flag, tail, extra))
        group_key = "''" if grouped is None else _nullable_text(quote_identifier(grouped))
        paged.append((index, group_text, flag, source, clause, extra, group_key))
    newest_columns = "".join(f", {stamp} AS m{at}" for at, stamp in enumerate(newest))
    if page is not None:
        # keyset pages on (the relation's place, the value's text, the group's text): each text 'v' and the value's,
        # or empty for NULL (_nullable_text), so a NULL is ordered as a value and no comparison is NULL. The
        # boundary is three parameters after the marks' (the first page's is before every key: -1, '', ''), a
        # condition on the grouped columns alone in each relation's WHERE, so a group's rows are all in a page or
        # none: never split. A relation before the boundary's reads nothing: its place against the parameter alone,
        # a filter PostgreSQL decides once, before its rows are read
        value_key = _nullable_text(quoted)
        at, value_at, group_at = len(params) + 1, len(params) + 2, len(params) + 3
        sql = " UNION ALL ".join(
            f"SELECT {index} AS relation, {quoted} AS counted, {group_text} AS grp, count(*) AS held{newest_columns}, "
            f"{flag} AS fresh, {value_key} AS value_key, {group_key} AS group_key FROM {source} WHERE {clause} "
            f"AND {index} >= ${at} AND ({index} > ${at} OR {value_key} > ${value_at} OR ({value_key} = ${value_at} "
            f"AND {group_key} > ${group_at})) GROUP BY {quoted}{extra}"
            for index, group_text, flag, source, clause, extra, group_key in paged
        )
        boundary: tuple[int, str, str] = (-1, "", "")
        size = page
        while True:
            try:
                rows = await bounded_sent(conn, *tables.values()).fetch(
                    f"SELECT * FROM ({sql}) AS paged ORDER BY relation, value_key, group_key LIMIT {size}",
                    *params,
                    *boundary,
                )
            except L3AnswerCutError:
                # the transport cut the page under its row cap (the hub's reply bytes): the page read again at half
                # its size, and the rest of the read keeps the smaller page; a page of one group cut is raised
                if size == 1:
                    raise
                size //= 2
                continue
            for row in rows:
                answer[labels[int(row["relation"])]].append(_marked(row, max_of))
            if len(rows) < size:
                return answer
            boundary = (int(rows[-1]["relation"]), str(rows[-1]["value_key"]), str(rows[-1]["group_key"]))
    if packed_rows is not None:
        if packed_rows < 1:
            raise ValueError(f"a packed count answers at least one row, got {packed_rows}")
        if groups is None:
            raise ValueError("a packed count past marks names the most groups its marks can name (groups=)")
        if groups == 0:
            return answer
        alias = quote_identifier(packed_as)
        texts = " UNION ALL ".join(
            f"SELECT '{index}' || CHR(31) || {_nullable_text(quoted)} || CHR(31) || "
            f"COALESCE('v' || {group_text}, '') || CHR(31) || CAST(count(*) AS VARCHAR) || CHR(31) || "
            + "".join(f"COALESCE('v' || {stamp}, '') || CHR(31) || " for stamp in newest)
            + f"CAST({flag} AS VARCHAR) AS {alias} {tail}{extra}"
            for index, group_text, flag, tail, extra in parts
        )
        for fields in await _packed_rows(conn, texts, params, groups, packed_rows, alias, tables.values()):
            place, value, grouped_text, held, *stamps, flagged = fields
            answer[labels[int(place)]].append(
                MarkedCount(
                    value=_unpacked_text(value),
                    group=_unpacked_text(grouped_text),
                    rows=int(held),
                    newest={name: _unpacked_text(stamp) for name, stamp in zip(max_of, stamps, strict=True)},
                    fresh=bool(int(flagged)),
                )
            )
        return answer
    sql = " UNION ALL ".join(
        f"SELECT {index} AS relation, {quoted} AS counted, {group_text} AS grp, count(*) AS held{newest_columns}, "
        f"{flag} AS fresh {tail}{extra}"
        for index, group_text, flag, tail, extra in parts
    )
    for row in await bounded_sent(conn, *tables.values()).fetch(sql, *params):
        answer[labels[int(row["relation"])]].append(_marked(row, max_of))
    return answer


def _marked(row: Mapping[str, Any], max_of: Sequence[str]) -> MarkedCount:
    """one answered group past the marks, unpacked."""
    return MarkedCount(
        value=row["counted"],
        group=None if row["grp"] is None else str(row["grp"]),
        rows=int(row["held"]),
        newest={name: None if row[f"m{at}"] is None else str(row[f"m{at}"]) for at, name in enumerate(max_of)},
        fresh=bool(int(row["fresh"])),
    )
