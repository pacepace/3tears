"""point reads: the rows one key names, bound as a hand-written ``WHERE a = $1 AND b = $2`` binds it.

The one spelling of the read a module used to write as text and send through ``fetch``, ``fetchrow`` or ``fetchval``::

    SELECT t."id", t."name" FROM "agents" AS t WHERE t."id" = $1 AND t."is_deleted" = $2

Each pinned column is compared with one parameter, ``= $n``, whose type the database infers from the column, exactly as
it inferred it for the statement written by hand, so a ``uuid`` key takes a ``UUID`` (or its text) and its index is read
by it; a ``None`` pins ``IS NULL``; an :class:`~threetears.core.keyed.AnyOf` pins a set. Where :func:`read_keyed` reads a
batch of keys, this reads one: the rows of one key, the first of them, or the first column of the first.

The read is keyed when its pinned columns cover a leading part of the table's key, or the leading column of an index
declared for the caller's read; the no-whole-reads rule judges each call by the statement it sends
(:mod:`threetears.enforcement.no_whole_reads.helpers`), under the caller's name. A read pinning nothing reads the table
whole, and is refused.

IO only: one statement, awaited on the caller's connection (anything with an asyncpg-shaped ``fetch``).
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import Annotated, Any, Literal, overload

from threetears.core.keyed._filters import (
    Fragment,
    bounded_sent,
    Lock,
    Selected,
    live_read,
    one_statement_guards,
    reads_l3,
    sent_by,
)
from threetears.core.ddl.row_epoch import GONE_COLUMN
from threetears.core.keyed._joining import Joined, check_joins, join_rows, joined_columns, lateral_joins
from threetears.core.keyed.inline import InlineDuckDB
from threetears.core.keyed.page import yugabyte_index_hint
from threetears.core.keyed.threaded import ThreadedDuckDB
from threetears.interfaces.keyed.filters import (
    AnyOf,
    Derived,
    by_conditions,
    narrowing,
    quote_identifier,
    quoted_table,
    relation,
    selected_column,
)
from threetears.interfaces.keyed.keys import default_projection, primary_key, stated_literals
from threetears.interfaces.keyed.page import Sort
from threetears.interfaces.keyed.point import (
    Nearest,
    PatternCount,
    TextRank,
    read_by_statement,
    read_nearest_statement,
    read_row_statement,
    then_terms,
)
from threetears.interfaces.keyed.rows import DeclaredScope
from threetears.observe import get_logger
from threetears.observe.metrics import counter

__all__ = [
    "read_by",
    "read_nearest",
    "read_row",
    "read_state_arrow",
    "read_value",
]

_logger = get_logger(__name__)

#: how many times a ranked read asks again, each time for twice the rows, while the engine has answered a row twice
#: and the read is short of its limit. Past it the read answers the distinct rows it has, logged at ERROR. WHY a bound
#: this high: YugabyteDB repeats the last rows of a vector index scan's page when a filter its storage cannot apply
#: makes it read a second page (pacepace/3tears#1685), a few rows a read, so a read rarely asks more than once.
_WIDENINGS = 6

_WIDENED = counter(
    "threetears_nearest_widenings_total",
    description="ranked reads asked again for twice the rows, the store having answered a row twice, by table",
    label_names=("table",),
)

#: the hidden column a joined ranked read counts its ranked rows under, before a repeated row is dropped
_RANKED_COUNT = "_nearest_ranked"


@overload
async def read_by(
    conn: Any,
    table: str | Derived,
    *,
    by: Mapping[str, Any],
    columns: Sequence[str | Selected] | None = ...,
    records: Literal[False] = ...,
    lock: Lock | None = ...,
    where: Sequence[Fragment] = ...,
    order: Sequence[Sort] = ...,
) -> list[dict[str, Any]]: ...


@overload
async def read_by(
    conn: Any,
    table: str | Derived,
    *,
    by: Mapping[str, Any],
    columns: Sequence[str | Selected] | None = ...,
    records: Literal[True],
    lock: Lock | None = ...,
    where: Sequence[Fragment] = ...,
    order: Sequence[Sort] = ...,
) -> list[Any]: ...


async def read_by(
    conn: Any,
    table: str | Derived,
    *,
    by: Mapping[str, Any],
    columns: Sequence[str | Selected] | None = None,
    records: bool = False,
    lock: Lock | None = None,
    where: Sequence[Fragment] = (),
    order: Sequence[Sort] = (),
) -> list[dict[str, Any]] | list[Any]:
    """every row of ``table`` the pinned columns name: what ``fetch`` of the hand-written statement answered.

    :param conn: anything with an asyncpg-shaped ``fetch(query, *params)``
    :ptype conn: Any
    :param table: the table, a TRUSTED identifier, or a :class:`~threetears.core.keyed.Derived` relation read as one
    :ptype table: str | Derived
    :param by: column -> its value (``= $n``, typed by the column), ``None`` (``IS NULL``) or an
        :class:`~threetears.core.keyed.AnyOf`; columns are TRUSTED identifiers; at least one
    :ptype by: Mapping[str, Any]
    :param columns: the columns read, TRUSTED identifiers or :class:`~threetears.core.keyed.Selected` expressions;
        every column of the table, in its order, when None
    :ptype columns: Sequence[str | Selected] | None
    :param records: answer the rows as the connection answers them (asyncpg ``Record``s on a direct connection), with
        no copy into a dict; dicts when False
    :ptype records: bool
    :param lock: the row lock taken on the rows read (``FOR UPDATE OF t NOWAIT``, say), in the caller's transaction;
        none when None
    :ptype lock: Lock | None
    :param where: guards beside the pins, each a fragment written as ``t."col"`` from ``$1``; none when empty
    :ptype where: Sequence[Fragment]
    :param order: the sort the rows come in, the columns after the pins in the key or index serving the read; none
        when empty
    :ptype order: Sequence[Sort]
    :return: the rows, in ``order``, else in no promised order
    :rtype: list[dict[str, Any]] | list[Any]
    :raises ValueError: when nothing is pinned, or ``columns`` is empty
    """
    # a versioned table's newest live versions, its key pins named inside the relation, a stamped one's live rows
    read_from, where = live_read(conn, table, where, lock=lock, by=by)
    sql, params = read_by_statement(read_from, by=by, columns=columns, lock=lock, where=where, order=order)
    # on YugabyteDB, a read names the declared index that serves its pins and order (unordered: binds the most pins)
    sql = (await yugabyte_index_hint(conn, table, by, order, where=where, live=True)) + sql
    # under a newest read's bounds on a versioned table (bounded_sent)
    rows = list(await bounded_sent(conn, table).fetch(sql, *params))
    return rows if records else [dict(row) for row in rows]


@overload
async def read_row(
    conn: Any,
    table: str,
    *,
    by: Mapping[str, Any],
    columns: Sequence[str | Selected] | None = ...,
    records: Literal[False] = ...,
    lock: Lock | None = ...,
    where: Sequence[Fragment] = ...,
    beside: Derived | None = ...,
) -> dict[str, Any] | None: ...


@overload
async def read_row(
    conn: Any,
    table: str,
    *,
    by: Mapping[str, Any],
    columns: Sequence[str | Selected] | None = ...,
    records: Literal[True],
    lock: Lock | None = ...,
    where: Sequence[Fragment] = ...,
    beside: Derived | None = ...,
) -> Any: ...


async def read_row(
    conn: Any,
    table: str,
    *,
    by: Mapping[str, Any],
    columns: Sequence[str | Selected] | None = None,
    records: bool = False,
    lock: Lock | None = None,
    where: Sequence[Fragment] = (),
    beside: Derived | None = None,
) -> dict[str, Any] | Any | None:
    """the first row of ``table`` the pinned columns name, or None: what ``fetchrow`` of the hand-written statement
    answered (one row asked for, ``LIMIT 1``; which one, where the key names several, is the database's, as it was).

    :param conn: anything with an asyncpg-shaped ``fetch(query, *params)``
    :ptype conn: Any
    :param table: the table, a TRUSTED identifier
    :ptype table: str
    :param by: as :func:`read_by`'s
    :ptype by: Mapping[str, Any]
    :param columns: as :func:`read_by`'s
    :ptype columns: Sequence[str | Selected] | None
    :param records: as :func:`read_by`'s; the row is then typed as the connection's (``Any``), as ``fetchrow``'s was
    :ptype records: bool
    :param lock: the row lock taken on the rows read (``FOR UPDATE OF t NOWAIT``, say), in the caller's transaction;
        none when None
    :ptype lock: Lock | None
    :param where: guards beside the pins, each a fragment written as ``t."col"`` from ``$1``; none when empty
    :ptype where: Sequence[Fragment]
    :param beside: a TRUSTED table-less derived row read beside the table's (``b``), its values taken before the
        select list runs (:func:`~threetears.interfaces.keyed.read_row_statement`); none when None
    :ptype beside: Derived | None
    :return: the row, or None when the key names none
    :rtype: dict[str, Any] | Any | None
    :raises ValueError: when nothing is pinned, or ``columns`` is empty
    """
    read_from, where = live_read(conn, table, where, lock=lock, by=by)
    sql, params = read_row_statement(read_from, by=by, columns=columns, lock=lock, where=where, beside=beside)
    rows = list(await bounded_sent(conn, table).fetch(sql, *params))
    if not rows:
        return None
    return rows[0] if records else dict(rows[0])


async def read_value(
    conn: Any, table: str, *, by: Mapping[str, Any], column: str, where: Sequence[Fragment] = ()
) -> Any:
    """one column of the first row of ``table`` the pinned columns name, or None: what ``fetchval`` of the
    hand-written statement answered (None both when the key names no row and when the column holds none).

    :param conn: anything with an asyncpg-shaped ``fetch(query, *params)``
    :ptype conn: Any
    :param table: the table, a TRUSTED identifier
    :ptype table: str
    :param by: as :func:`read_by`'s
    :ptype by: Mapping[str, Any]
    :param column: the column, a TRUSTED identifier
    :ptype column: str
    :param where: guards beside the pins, each a fragment written as ``t."col"`` from ``$1``; none when empty
    :ptype where: Sequence[Fragment]
    :return: its value, or None
    :rtype: Any
    :raises ValueError: when nothing is pinned
    """
    read_from, where = live_read(conn, table, where, by=by)
    sql, params = read_row_statement(read_from, by=by, columns=(column,), where=where)
    rows = list(await bounded_sent(conn, table).fetch(sql, *params))
    return rows[0][column] if rows else None


async def read_nearest(
    conn: Any,
    table: str,
    *,
    by: Mapping[str, Any],
    nearest: Nearest | TextRank | PatternCount,
    limit: int,
    columns: Sequence[str | Selected] | None = None,
    records: bool = False,
    where: Sequence[Fragment] = (),
    joins: Sequence[Joined] = (),
    batch: int | None = None,
) -> list[Any]:
    """the ``limit`` rows of ``table`` the pinned columns name nearest to a vector, nearest first: what ``fetch`` of
    the hand-written ``... ORDER BY embedding <=> $n LIMIT $k`` answered
    (:func:`~threetears.interfaces.keyed.read_nearest_statement`); or, given a :class:`TextRank`, best matched by a
    text query, best first (``... ORDER BY ts_rank_cd(search_vector, websearch_to_tsquery(...)) DESC LIMIT $k``); or,
    given a :class:`PatternCount`, by how many of its ``ILIKE`` patterns each row matches, best first, then its
    ``then`` columns (:func:`_pattern_count_statement`: one statement, its ``LEFT`` joins inside it).

    The order is the distance (or rank) alone, so an approximate-nearest-neighbour index on the vector column (its
    purpose naming the caller) answers it; the no-whole-reads rule judges the call by the statement it sends.

    With ``joins``, each row is then joined to its parent rows (``LEFT JOIN media med ON ...``), each joined table read
    by the values the ranked rows hold (one keyed batch, :func:`~threetears.core.keyed.read_joined`), never a join the
    planner may drive from the joined side. A row matching several is answered once for each, in rank order, and the
    first ``limit`` joined rows are kept: what ``ORDER BY ... LIMIT`` over the hand-written ``LEFT JOIN`` kept, since a
    row's joined copies share its rank. Each join is a ``LEFT`` (or counted) one: an inner join would drop rows after
    the limit that the statement dropped before it, so a parent every row has (a foreign key's) is joined ``LEFT``.

    A ranked read of a table with a declared primary key answers each row once, whatever the engine answered: the
    nearest copy is kept (told by the key's columns not pinned to one value, read and dropped after when ``columns``
    leaves them out), and while that leaves the read short of ``limit`` and the store may hold more, it asks again for
    twice the rows (:data:`_WIDENINGS`; WHY there). A relation with no declared key is read once, as the engine answers.
    With ``records`` and a key column added, the rows are dicts.

    :param conn: anything with an asyncpg-shaped ``fetch(query, *params)``
    :ptype conn: Any
    :param table: the table, a TRUSTED identifier
    :ptype table: str
    :param by: as :func:`read_by`'s; at least one column
    :ptype by: Mapping[str, Any]
    :param nearest: the vector column, the vector (its text), the distance, and the similarity's name if selected;
        or the ``tsvector`` column, the query's text and the rank's name; or the patterns counted over fields
    :ptype nearest: Nearest | TextRank | PatternCount
    :param limit: how many rows, at most
    :ptype limit: int
    :param columns: as :func:`read_by`'s; the similarity (or rank), when named, after them
    :ptype columns: Sequence[str | Selected] | None
    :param records: as :func:`read_by`'s; with ``joins``, the rows are dicts
    :ptype records: bool
    :param where: as :func:`read_by`'s
    :ptype where: Sequence[Fragment]
    :param joins: the tables joined after the ranked read, in order, each ``LEFT`` or counted
        (:class:`~threetears.core.keyed.Joined`); none when empty
    :ptype joins: Sequence[Joined]
    :param batch: the most values a joined table's statement names; None: the connection's
    :ptype batch: int | None
    :return: the rows, nearest (or best) first
    :rtype: list[Any]
    :raises ValueError: when nothing is pinned, ``columns`` is empty, ``limit`` is negative, or a join is an inner
        one or names nothing to join on
    """
    # a versioned table's newest live versions, read in its place, the pins on its key named inside its DISTINCT ON
    # (a ranked read's LIMIT is by its rank, past the key, so it reads its pinned scope's newest versions first), a
    # stamped one's live rows alone; a joined table is joined inside the statement, where no live read reaches it,
    # so an append-only one is refused (a versioned one's every version, a stamped one's gone rows)
    read_from, where = live_read(conn, table, where, by=by)
    # sent under a newest read's bounds (work_mem): the relation sorts its pinned scope's versions (a fill's bounds:
    # no keyed batch's fetch limit, so the engine is not asked). WHY no LIMIT inside the relation: the read's LIMIT is
    # by its rank, which only each key's newest version holds; a LIMIT inside would cut keys before they are ranked.
    # The pins inside bound its scope, and work_mem holds its sort
    sender = bounded_sent(conn, table)
    # a versioned table's every version is refused; a stamped one's lookups are guarded in place (NOT j."gone")
    guarded = one_statement_guards(conn, [join.table for join in joins], f"a ranked read of {table} joining")
    if isinstance(nearest, PatternCount):
        sql, params = _pattern_count_statement(read_from, by, nearest, limit, columns, where, joins, guarded)
        rows = list(await sender.fetch(sql, *params))
        return rows if records and not joins else [dict(row) for row in rows]
    # a row the engine answers twice is answered once, the nearest copy kept, and the read asks again for more rows
    # while it is short of ``limit`` and the store may hold more (_distinct_ranked): WHY at _WIDENINGS
    key = _repeat_key(table, by)
    if not joins:
        read, added = _with_key(columns, key)

        async def ranked(ask: int) -> list[Any]:
            sql, params = read_nearest_statement(
                read_from, by=by, nearest=nearest, limit=ask, columns=read, where=where
            )
            return list(await sender.fetch(sql, *params))

        rows = await _distinct_ranked(ranked, limit, key, table)
        if records and not added:
            return rows
        return [_without(dict(row), added) for row in rows]
    check_joins(table, joins)
    if any(not (join.left or join.counts) for join in joins):
        raise ValueError(f"a ranked read of {table} joins LEFT only (an inner join drops rows past the limit)")
    read, hidden = joined_columns(columns, joins)
    read, added = _with_key(read, key)
    hidden = [*hidden, *(column for column in added if column not in hidden)]
    if all(not (join.counts or join.matched) for join in joins) and _ranked_by(nearest) is not None:
        # One statement: the ranked rows, each joined to its parents by key (a LATERAL lookup per ranked row). The
        # ranked read then a keyed batch of the parents (join_rows) cost a second round trip: at real size (20k
        # media_content rows of one user, PostgreSQL) the FTS search took 5.96 ms against the hand-written join's
        # 4.92 ms (A/A gap 5%), over the bar of "not slower than the old statement" (S/c2/lat, coordinator
        # 2026-11-14). LATERAL keeps the lookup driven from the ranked rows: as a plain join YugabyteDB hashed every
        # file of the agent. The joined rows are ordered by the rank the ranked read selects (the similarity, or the
        # text rank): ranked_sql is itself wrapped to re-sort by distance (read_nearest_statement), so the distance
        # is not in its outer select list. Counted and matched joins, and a vector read naming no similarity, keep
        # the two-step read. Measured on this one statement (2 users x 10k rows, 1024-dim, quiet, S/c2/lat/run2.log):
        # PostgreSQL content FTS 2.44 ms against the bare ranked read's 2.33 and the old join's 2.60, chunk
        # within_memory 5.81 / 5.73 / 5.69; semantic 39.9 ms against the old 1567; YugabyteDB at most 1.14x the bare
        # read. Guarded by packages/core/tests/integration/test_nearest_join_leg_speed_live.py (2x the bare read, one
        # statement a read).

        async def joined_ranked(ask: int) -> tuple[list[Any], int, int]:
            # the one-statement read (_joined_nearest_statement), asked again for more ranked rows while a repeated
            # ranked row, dropped inside the statement, leaves it short of ``limit`` joined rows (_widened)
            sql, params = read_nearest_statement(
                read_from, by=by, nearest=nearest, limit=ask, columns=read, where=where
            )
            joined_sql, joined_params = _joined_nearest_statement(
                sql, list(params), nearest, joins, guarded, distinct=key, limit=limit
            )
            rows = [dict(row) for row in await sender.fetch(joined_sql, *joined_params)]
            # with no key the statement counts nothing and is read once (below)
            answered = rows[0][_RANKED_COUNT] if rows and key is not None else len(rows)
            for row in rows:
                row.pop(_RANKED_COUNT, None)
            # a joined read is complete at ``limit`` rows whatever repeated: each ranked row answers once for each parent
            return rows, len(rows), answered

        joined = (await joined_ranked(limit))[0] if key is None else await _widened(joined_ranked, limit, table)
        return [_without(row, hidden) for row in joined]

    async def ranked_rows(ask: int) -> list[Any]:
        sql, params = read_nearest_statement(read_from, by=by, nearest=nearest, limit=ask, columns=read, where=where)
        return list(await sender.fetch(sql, *params))

    found = [dict(row) for row in await _distinct_ranked(ranked_rows, limit, key, table)]
    return (await join_rows(conn, found, joins, batch=batch, hidden=hidden))[:limit]


def _repeat_key(table: str, by: Mapping[str, Any]) -> tuple[str, ...] | None:
    """the columns that tell one row of ``table`` from another among a pinned read's rows: its declared primary key's,
    less those pinned to one value; None when it declares none, or every key column is pinned to one value (one row).

    :param table: the table read
    :ptype table: str
    :param by: the read's pins
    :ptype by: Mapping[str, Any]
    :return: the key columns a repeated row is told by, or None
    :rtype: tuple[str, ...] | None
    """
    key = primary_key(table)
    if key is None:
        return None
    varying = tuple(column for column in key if column not in by or isinstance(by[column], AnyOf))
    return varying or None


def _with_key(
    columns: Sequence[str | Selected] | None, key: tuple[str, ...] | None
) -> tuple[Sequence[str | Selected] | None, list[str]]:
    """the columns a ranked read reads so each row carries its key, and the key columns added to them for that.

    :param columns: the read's columns; every one when None
    :ptype columns: Sequence[str | Selected] | None
    :param key: the key columns a repeated row is told by, or None
    :ptype key: tuple[str, ...] | None
    :return: the columns read, and those added (dropped from the rows after)
    :rtype: tuple[Sequence[str | Selected] | None, list[str]]
    """
    if key is None or columns is None:
        return columns, []
    named = {column.alias if isinstance(column, Selected) else column for column in columns}
    added = [column for column in key if column not in named]
    return ([*columns, *added] if added else columns), added


def _without(row: dict[str, Any], columns: Sequence[str]) -> dict[str, Any]:
    """``row`` less ``columns``, which the read added for itself."""
    for column in columns:
        del row[column]
    return row


def _first_of_each(rows: Sequence[Any], key: tuple[str, ...]) -> list[Any]:
    """``rows`` with each row after its first copy dropped, a copy told by ``key``: the first is the nearest.

    :param rows: the ranked rows, nearest first
    :ptype rows: Sequence[Any]
    :param key: the columns one row is told from another by
    :ptype key: tuple[str, ...]
    :return: each row once, in order
    :rtype: list[Any]
    """
    seen: set[tuple[Any, ...]] = set()
    kept: list[Any] = []
    for row in rows:
        told = tuple(row[column] for column in key)
        if told not in seen:
            seen.add(told)
            kept.append(row)
    return kept


async def _widened(read: Callable[[int], Awaitable[tuple[list[Any], int, int]]], limit: int, table: str) -> list[Any]:
    """the rows of a ranked read asked for again, twice as many each time, until it holds ``limit`` distinct rows or
    the store has no more: a page shorter than asked, or a page twice as large holding no row the last did not.

    :param read: one read asking for that many ranked rows: its distinct rows, how many it holds, and how many ranked
        rows the store answered
    :ptype read: Callable[[int], Awaitable[tuple[list[Any], int, int]]]
    :param limit: how many rows the caller asked for
    :ptype limit: int
    :param table: the table, for the log
    :ptype table: str
    :return: the distinct rows, at most ``limit``
    :rtype: list[Any]
    """
    ask = limit
    held = -1
    rows: list[Any] = []
    for widening in range(_WIDENINGS + 1):
        if widening:
            # each ask again is a costlier statement than the last: counted, so how often a store's repeats make a
            # read widen is a rate to watch, not only the ERROR past the last
            _WIDENED.labels(table=table).inc()
        rows, distinct, answered = await read(ask)
        if distinct >= limit or answered < ask or distinct <= held:
            return rows
        held = distinct
        ask *= 2
    _logger.error(
        "a ranked read still answered repeated rows after asking for many more: answering the distinct rows it holds",
        extra={"extra_data": {"table": table, "limit": limit, "asked": ask // 2, "distinct": held}},
    )
    return rows


async def _distinct_ranked(
    ranked: Callable[[int], Awaitable[list[Any]]], limit: int, key: tuple[str, ...] | None, table: str
) -> list[Any]:
    """a ranked read's rows, each once, up to ``limit``, asked again for more while a repeat leaves it short.

    :param ranked: the ranked read, given how many rows to ask for
    :ptype ranked: Callable[[int], Awaitable[list[Any]]]
    :param limit: how many rows the caller asked for
    :ptype limit: int
    :param key: the columns a repeated row is told by; None reads once, as the engine answers
    :ptype key: tuple[str, ...] | None
    :param table: the table, for the log
    :ptype table: str
    :return: the rows, nearest first
    :rtype: list[Any]
    """
    if key is None:
        return await ranked(limit)
    told = key

    async def read(ask: int) -> tuple[list[Any], int, int]:
        answered = await ranked(ask)
        kept = _first_of_each(answered, told)
        return kept[:limit], len(kept), len(answered)

    return await _widened(read, limit, table)


def _pattern_count_statement(
    table: str | Derived,
    by: Mapping[str, Any],
    rank: PatternCount,
    limit: int,
    columns: Sequence[str | Selected] | None,
    where: Sequence[Fragment],
    joins: Sequence[Joined],
    guarded: frozenset[str] = frozenset(),
) -> tuple[str, list[Any]]:
    """the rows ``by`` (and ``where``) name of ``table`` that match any of ``rank``'s patterns, each ``LEFT`` joined to
    the rows of each joined table its columns name, best first by how many patterns a row matches, then by ``then``,
    up to ``limit``::

        SELECT t.*, j2."description" AS "template_description",
               (CASE WHEN t."column_name" ILIKE ($2::text[])[1] OR j2."description" ILIKE ($2::text[])[1]
                     THEN 1 ELSE 0 END + ...) AS "match_score"
          FROM "datasource_columns" AS t
          LEFT JOIN "datasource_tables" AS j1 ON j1."datasource_id" = t."datasource_id" AND ...
          LEFT JOIN "table_template_columns" AS j2 ON j2."template_id" = j1."template_id" AND ...
         WHERE t."datasource_id" = $1 AND (t."column_name" ILIKE ANY($2::text[]) OR j2."description" ILIKE ANY(...))
         ORDER BY "match_score" DESC, t."schema_name", t."table_name", t."column_name" LIMIT $3

    The joins are plain ``LEFT JOIN``s, inside the ranked read: a field a join adds ranks the row before the limit
    cuts, so the joined rows are read beside the pinned ones (the planner's hash join of each joined table), never
    after them as :func:`_joined_nearest_statement`'s ``LATERAL`` lookups of the ranked few are. A join's ``on``
    names a column of the row or a name an earlier join adds; its ``by`` pins its own columns. A joined table in
    ``guarded`` (a stamped L3 table) joins its live rows alone, ``NOT jN."gone"`` in its ``ON``.

    :return: the statement and its binds
    :rtype: tuple[str, list[Any]]
    :raises ValueError: when nothing is pinned, ``limit`` is negative, or a join is not a plain ``LEFT`` one or names
        nothing to join on
    """
    if not by:
        raise ValueError(f"a ranked read of {table} pins at least one column")
    if limit < 0:
        raise ValueError(f"a ranked read of {table} asks for no fewer than no rows, got {limit}")
    if joins:
        check_joins(table if isinstance(table, str) else "a derived relation", joins)
    if any(not join.left or join.counts or join.matched for join in joins):
        raise ValueError(f"a pattern-ranked read of {table} joins plain LEFT joins only")
    conditions, params = by_conditions(by, alias="t", stated=stated_literals(table))
    for fragment in where:
        conditions.append(narrowing(fragment, len(params)))
        params += list(fragment.params)
    qualifier: dict[str, str] = {}
    joined: list[str] = []
    selected = [default_projection(table)] if columns is None else [selected_column(column) for column in columns]
    for number, join in enumerate(joins, start=1):
        alias = f"j{number}"
        on = [
            f"{alias}.{quote_identifier(column)} = {qualifier.get(row, 't.' + quote_identifier(row))}"
            for column, row in join.on.items()
        ]
        pinned, values = by_conditions(join.by or {}, first=len(params) + 1, alias=alias)
        params += values
        if join.table in guarded:
            # in the ON clause, so a row whose joined row is gone keeps its place with the join's columns NULL
            pinned = [*pinned, f"NOT {alias}.{quote_identifier(GONE_COLUMN)}"]
        joined.append(f" LEFT JOIN {quoted_table(join.table)} AS {alias} ON {' AND '.join([*on, *pinned])}")
        for name, column in join.columns.items():
            selected.append(f"{alias}.{quote_identifier(column)} AS {quote_identifier(name)}")
            qualifier[name] = f"{alias}.{quote_identifier(column)}"
    fields = [qualifier.get(field, f"t.{quote_identifier(field)}") for field in rank.fields]
    params.append(list(rank.patterns))
    patterns = f"${len(params)}::text[]"
    # a row passes when a field matches any pattern (each field's ILIKE ANY, the engine's own loop over the array);
    # only the rows passing count their patterns, one array scan a row
    conditions.append(f"({' OR '.join(f'{field} ILIKE ANY({patterns})' for field in fields)})")
    # WHY each pattern its own CASE over the one array's element, and not ``(SELECT count(*) FROM unnest($n) ...)``
    # (2026-11-15, measured at the hub search's real size, 117,540 columns, PostgreSQL, scratchpad h3/search): the
    # count sub-select is run once a passing row, and its set-up cost 1.75x / 1.78x / 1.81x / 1.11x the hand-written
    # statement for 1 / 3 / 8 / 1 broad tokens (pg1.log); a CASE an element is what the hand-written statement
    # summed, at its cost: 1.03x / 1.00x / 0.98x / 0.60x on PostgreSQL (pg2.log), 1.00x / 1.01x / 0.98x / 1.09x on
    # YugabyteDB (yb1.log). The patterns stay ONE array parameter whatever their number
    score = " + ".join(
        f"CASE WHEN {' OR '.join(f'{field} ILIKE ({patterns})[{place}]' for field in fields)} THEN 1 ELSE 0 END"
        for place in range(1, len(rank.patterns) + 1)
    )
    selected.append(f"({score or '0'}) AS {quote_identifier(rank.rank)}")
    params.append(limit)
    limited = len(params)
    order = f"{quote_identifier(rank.rank)} DESC{then_terms(rank.then)}"
    # a versioned table's relation binds its key pins (keyed.versions_read): bound after the limit, renumbered past it
    source = relation(table, "t", params)
    sql = (
        f"SELECT {', '.join(selected)} FROM {source}{''.join(joined)} "
        f"WHERE {' AND '.join(conditions)} ORDER BY {order} LIMIT ${limited}"
    )
    return sql, params


def _ranked_by(nearest: Nearest | TextRank) -> str | None:
    """the column a ranked read's rows say their rank under, best first when sorted descending: a text read's rank,
    a vector read's similarity (``1 - distance``); None for a vector read naming no similarity."""
    return nearest.rank if isinstance(nearest, TextRank) else nearest.similarity


def _joined_nearest_statement(
    ranked_sql: str,
    params: list[Any],
    nearest: Nearest | TextRank,
    joins: Sequence[Joined],
    guarded: frozenset[str] = frozenset(),
    *,
    distinct: tuple[str, ...] | None = None,
    limit: int | None = None,
) -> tuple[str, list[Any]]:
    """the ranked statement (:func:`~threetears.interfaces.keyed.read_nearest_statement`'s) as a derived table, each
    of its rows ``LEFT JOIN LATERAL``-ed to the rows of each joined table its columns name (``j1."media_id" =
    r."media_id"`` and the join's own pins), best first by the rank it selects (:func:`_ranked_by`), up to the same
    ``LIMIT``: what :func:`join_rows` over the ranked rows answered, a row matching several parents once for each.

    :param ranked_sql: the ranked statement
    :ptype ranked_sql: str
    :param params: its binds, the limit last
    :ptype params: list[Any]
    :param nearest: the rank it orders by, naming the column it selects the rank under
    :ptype nearest: Nearest | TextRank
    :param joins: the joins, each a plain LEFT one
    :ptype joins: Sequence[Joined]
    :param guarded: the joined tables read as stamped L3 tables, each lookup guarded to its live rows
    :ptype guarded: frozenset[str]
    :param distinct: the key columns a ranked row the engine answered twice is kept once by (``DISTINCT ON``, the
        ranked rows counted before under :data:`_RANKED_COUNT`, so a caller can tell a short page from a repeat), and
        the joined rows limited to ``limit`` in place of the ranked read's own; None joins every ranked row
    :ptype distinct: tuple[str, ...] | None
    :param limit: the joined rows kept, with ``distinct``
    :ptype limit: int | None
    :return: the statement and its binds
    :rtype: tuple[str, list[Any]]
    """
    ranked = _ranked_by(nearest)
    assert ranked is not None
    binds = list(params)
    joined, laterals = lateral_joins(joins, binds, guarded=guarded)
    selected = ", ".join(["r.*", *joined])
    order = quote_identifier(ranked)
    # each statement is written whole, the ranked statement spliced in as a derived table's body: the no-whole-reads
    # walk reads a body handed in as its caller's (judged where read_nearest_statement writes it), and a body chosen
    # in a branch as text it cannot read
    if distinct is None:
        sql = f"SELECT {selected} FROM ({ranked_sql}) AS r{laterals} ORDER BY r.{order} DESC LIMIT ${len(params)}"
    else:
        # the copies of a repeated row are the same row: DISTINCT ON keeps one, whichever; the count is the window's,
        # taken over the ranked rows before DISTINCT drops a copy
        on = ", ".join(f"d.{quote_identifier(column)}" for column in distinct)
        binds.append(limit)
        sql = (
            f"SELECT {selected} FROM (SELECT DISTINCT ON ({on}) d.*, count(*) OVER () AS"
            f" {quote_identifier(_RANKED_COUNT)} FROM ({ranked_sql}) AS d) AS r{laterals}"
            f" ORDER BY r.{order} DESC LIMIT ${len(binds)}"
        )
    return sql, binds


async def read_state_arrow(
    conn: Any,
    table: str,
    *,
    scope_column: Annotated[str, DeclaredScope],
    state: Any,
    columns: Sequence[str] | None = None,
) -> Any:
    """every row of a LOCAL copy's table that one state holds, pinned by the table's declared state column
    (``scope_column = $1``), as DuckDB's own Arrow answer: one state's rows of the pod's own copy, never L3.

    For a table whose key does not name its state (AP results: the state is a row column, ``TableSchema.delta_scope``),
    the only bound read of one state's rows. The no_whole_reads rule judges the call bounded only when
    ``scope_column`` flows from a :class:`~threetears.interfaces.keyed.DeclaredScope` source (the table's own
    declaration); any other column is a predicate it cannot see.

    :param conn: the copy's DuckDB, an :class:`~threetears.core.keyed.InlineDuckDB` or
        :class:`~threetears.core.keyed.ThreadedDuckDB`
    :ptype conn: Any
    :param table: the table, a TRUSTED identifier
    :ptype table: str
    :param scope_column: the table's declared state column, a TRUSTED identifier
    :ptype scope_column: str
    :param state: the state's value of the column (``= $1``, typed by the column)
    :ptype state: Any
    :param columns: the columns read, TRUSTED identifiers; every column of the table when None
    :ptype columns: Sequence[str] | None
    :return: the rows
    :rtype: pyarrow.Table
    :raises ValueError: when ``conn`` reads L3: a state's rows there are read by key, never by this
    :raises TypeError: when ``conn`` is no DuckDB copy
    """
    if reads_l3(conn):
        raise ValueError(f"read_state_arrow reads a local copy, never L3: {table} by {scope_column} on {conn!r}")
    if not isinstance(conn, InlineDuckDB | ThreadedDuckDB):
        raise TypeError(f"read_state_arrow reads a DuckDB copy, not {type(conn).__name__}")
    sql, params = read_by_statement(table, by={scope_column: state}, columns=columns)
    return await sent_by(conn).fetch_arrow(sql, *params, types=None)
