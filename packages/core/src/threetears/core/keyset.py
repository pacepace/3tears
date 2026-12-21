"""One keyset pager for L3: every row a statement shape names, a page at a time, past the last key read.

The L3 rail answers at most :data:`~threetears.core.backends.protocol.L3_RAIL_ROW_CAP` rows a
statement and does not say when it cut, so a read that might pass it asks for one row more than a
page and pages on a unique key until a page comes back without that row. The whole-table copies
(:func:`~threetears.core.collections.complete_copy.read_l3_rows`) and the key-led read's paging of
one leading value (``SqlL3Backend.fetch_led_by``) both page through :func:`read_keyset_pages`, so the
two cannot drift apart in how they step, stop, or spell a name.

**What bounds a page is the order it is read in.** Each page is ``ORDER BY`` the key named here. A page
touches about its own rows only when an index answers the filters in that order: its leading columns
pinned by the equality filters, then the key's columns in the key's order. Otherwise every page reads and
sorts every row the filters leave (YugabyteDB, a state of 33,222 rows: 34 pages, about 1.13M rows read,
10.1 s). A filtered reader whose schema declares such an index pages on
:meth:`~threetears.core.collections.schema_backed.TableSchema.keyset_order`, not the bare primary key.

**How a page steps past its cursor.** After the first page the statement names the cursor three ways, all
the same rows: ``k1 >= $1``, the row comparison ``(k1, k2, ...) > ($1, $2, ...)``, and its expansion
``k1 > $1 OR (k1 = $1 AND (k2 > $2 OR ...))``. Postgres seeks the index by the row comparison; with only the
expansion it plans a bitmap scan and sorts. A one-column key needs none of this: ``(k1) > ($1)`` is a plain
comparison both seek by.

**On YugabyteDB the cursor steps down the key.** YugabyteDB seeks no row comparison inside a hashed index's bucket
(2026.1: it reads the bucket from its start), and seeks the three forms by the leading bound alone, the rest a filter:
each page read its leading value's rows again from their start (a state of 100,000 rows in ten groups, 999 rows a
page: 645,050 rows read; with only the row comparison it rechecks above storage and reads twice a page). So past a
cursor ``(v1, ..., vn)`` (after the columns the equality filters pin) each statement names one step, an equality
prefix and one range: ``k1 = v1 AND ... AND k(n-1) = v(n-1) AND kn > vn`` first, and when that step's page comes back
short, the step below it, ``... AND k(n-1) > v(n-1)``, down to ``k1 > v1``; a full page starts again from the deepest
step past its own last key. The steps name every row past the cursor once, in key order, and YugabyteDB seeks each
and stops at the ``LIMIT``: a statement a page, and one short one more at each step's end
(:meth:`_KeysetStatement._stepped`).

**A hashed lead (YugabyteDB).** YugabyteDB hashes a key's first column unless its declaration says ``ASC``: the
rows of one lead value sit in one bucket, in the order of the rest of the key, and the buckets in no order at all.
The leading bound cannot seek a hashed column, so a page past a cursor reads every row of the table and sorts it
(2026.1: a 200,000-row table, 50 values, every page scanned 200,000 rows; a cold start of 1,000,000 rows read the
table a thousand times). A reader whose declaration leaves the lead hashed names its array type (``lead_array``),
and on YugabyteDB the read walks the lead: its values from ``SELECT DISTINCT``, which YugabyteDB answers from the
bucket heads (one read, a row a value), in the database's order; then each value's rows, ``lead = $1`` and the rest
of the key past the cursor, which seeks inside the bucket (1,000 rows scanned for a page of 1,000). Values whose
rows are fewer than a page go together, ``lead = ANY($1)``, as many as about fill one (:func:`_next_group`), so a
lead of many small values costs a statement a page, not one a value. The rows come in the key's order, as the
cursor's form reads them. Postgres pages by the cursor as above: there ``DISTINCT`` reads the whole table.

**A hashed lead a set filter pins** (``where_any`` naming the key's first column, ``lead_array`` named, on
YugabyteDB): the filter's values are walked the same way, put in the database's order a page of them a statement, by
statements over the values alone (``unnest``, no table read). Paged by the cursor instead, ``lead = ANY(values)`` read every row of
every value on every page and sorted them across values (YugabyteDB, 33,528 rows in three pages: 33,528 scanned a
page, two sorts on disk). An ordered lead -- Postgres, or a lead declared ``ASC`` -- pages by the cursor: its index
answers ``lead = ANY(values)`` in key order and stops at the page, and a set that fits one page is one statement
(the walk measured about twice the rows it answered on Postgres 16, and costs a set of small values a statement
for their order and more for their rows). On Postgres such a read names its cursor by the row comparison alone,
the one Postgres seeks by: beside ``lead = ANY(values)`` the leading bound and the expansion only shrink its row
estimate until, a few pages from the end, it plans a bitmap scan of every row left in the set and sorts them
(Postgres 16, ten values of 3,000 rows: 85,019 rows scanned for 30,029; by the row comparison alone, 31,028). And
past the first page each statement there names a window of the values not yet passed, at most a few hundred, put in
order a page at a time by the same statements over the values alone: with the whole set, or all of the rest, Postgres scans the
whole table once it estimates a few pages left (6,001 values of two rows in a table of 30,000: 189,008 rows scanned
for 12,012; windowed, 12,001).

**How many rows a page asks for.** A transport that answers pages (``fetch_page`` /
``fetch_arrow_page``, :class:`~threetears.core.backends.protocol.L3Page`) says in each reply the bytes its
broker cuts a reply at, when it cuts by bytes. The first page asks for ``page_size`` rows; each after, for
as many as the bytes a row took fit in :data:`_BUDGET_SHARE` of the announced cap, so a state's rows take a
few statements, not one a thousand rows. A broker that announces no cap (one that cuts at
:data:`~threetears.core.backends.protocol.L3_RAIL_ROW_CAP` rows, or a direct pool) is paged ``page_size``
rows a statement, as before. A reply the broker cut is the statement's first rows in key order: it is
taken as a short page, and the read steps past its last row.
"""

from __future__ import annotations

from collections.abc import AsyncGenerator, Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Annotated, Any, Final

from threetears.core.backends.arrow_reply import counted_type, flag_type, l3_fetch_arrow, without_running
from threetears.core.backends.dialect import known_on_yugabyte
from threetears.core.backends.protocol import L3Page
from threetears.core.backends.read_bounds import bounded_read
from threetears.core.keyed._filters import Fragment, live_only, narrowing, newest_of, newest_sent
from threetears.core.sql_fragments import equality_conditions, quote_identifier
from threetears.interfaces.keyed.filters import quoted_table
from threetears.interfaces.keyed.keys import (
    NEWEST_KEPT,
    NEWEST_LIVE,
    NEWEST_READ,
    KnownFloor,
    VersionedTable,
    marker_seek,
    newest_relation,
    newest_settings,
    next_newest_keys,
    reset_cut,
    reset_floor_read,
)
from threetears.interfaces.keyed.page import seek_legs_at
from threetears.interfaces.keyed.rows import DeclaredScope
from threetears.observe import get_logger

__all__ = [
    "KeysetRead",
    "keyset_arrow_pages",
    "keyset_pages",
    "keyset_scope_pages",
    "keyset_scope_values",
    "read_keyset_pages",
]

#: the share of a byte-capped reply a page is sized to fill: rows vary in width, so a page sized to the whole
#: cap from the rows before would be cut about half the time
_BUDGET_SHARE: Final = 0.8

#: the most rows a byte-sized page asks for, whatever its rows' width
_MOST_ROWS_A_PAGE: Final = 1_000_000

#: the most lead values one statement of a hashed lead's walk names (``= ANY`` the values)
_MOST_LEADS_A_STATEMENT: Final = 1_000

#: the most values of a set pinning an ordered lead that one statement past the first page names on Postgres: an index
#: scan of a value costs Postgres 16 a descent, so past a few hundred values a scan of the whole table looks cheaper
#: (60,000 rows: 300 values planned the index, 400 the table, at 1.0 vs 4.8 ms); 200 leaves room under that
_MOST_LEADS_A_SEEK: Final = 200

#: the most lead values a hashed lead's walk takes; each page of them reads every value again from the bucket
#: heads, so past this the walk's cost grows with the square of the values, and the read goes on by the cursor
_MOST_LEADS: Final = 20_000

_logger = get_logger(__name__)

#: the column a versioned fill page's statement answers beside each key it read: whether the page keeps it (its
#: newest version live, and the read's filters past the key holding of it)
_KEPT: Final = NEWEST_KEPT


def _next_rows(page: L3Page, rows: int, asked: int) -> int:
    """how many rows the next page asks for: as many as fit in the announced cap at this page's bytes a row;
    as many as this one when no cap was announced.

    :param page: the page just read
    :ptype page: L3Page
    :param rows: how many rows it answered
    :ptype rows: int
    :param asked: how many it asked for
    :ptype asked: int
    :return: the next page's rows
    :rtype: int
    """
    if page.reply_cap is None or rows == 0 or page.reply_bytes <= 0:
        return asked
    fitting = int(page.reply_cap * _BUDGET_SHARE * rows / page.reply_bytes)
    return max(1, min(fitting, _MOST_ROWS_A_PAGE))


@dataclass(frozen=True)
class KeysetRead:
    """what a keyset read answered, and how many statements it took.

    :param rows: the rows, in key order
    :ptype rows: list[dict[str, Any]]
    :param statements: the SELECTs issued, one a page
    :ptype statements: int
    """

    rows: list[dict[str, Any]]
    statements: int


async def read_keyset_pages(
    l3: Any,
    select_from: str,
    key: Sequence[str],
    *,
    where: Mapping[str, Any] | None = None,
    where_any: Mapping[str, tuple[str, Sequence[Any]]] | None = None,
    page_size: int,
    quote: Callable[[str], str] = quote_identifier,
    mark: Callable[[str, int], str] | None = None,
    after: Sequence[Any] | None = None,
    conditions: Sequence[Fragment] = (),
    lead_array: str | None = None,
    table: str | None = None,
) -> KeysetRead:
    """every row ``select_from`` names (within ``where``), in ``key`` order, ``page_size`` rows a statement.

    :func:`keyset_pages`, its pages gathered into one list.

    :param l3: anything with an asyncpg-shaped ``fetch(query, *params)``: an L3 backend, or a
        caller's connection
    :ptype l3: Any
    :param select_from: ``SELECT <projection> FROM <table>``, spelled by the caller in its own policy;
        the projection must carry every ``key`` column under its own name
    :ptype select_from: str
    :param key: the columns to page on, TRUSTED identifiers; unique within ``where``, so paging
        steps past no row
    :ptype key: Sequence[str]
    :param where: equality filters naming the rows; every row when None
    :ptype where: Mapping[str, Any] | None
    :param where_any: set filters beside them, column -> (its array type, the values it may hold): each one
        ``"column" = ANY($n::<array type>)``, every value bound at once as one array, so a page is one statement
        however many values there are
    :ptype where_any: Mapping[str, tuple[str, Sequence[Any]]] | None
    :param page_size: rows a page keeps; the statement asks for one more, so ``page_size + 1`` must
        not pass the transport's cap
    :ptype page_size: int
    :param quote: how ``key`` and ``where``'s columns are spelled: quoted (the default), or
        :func:`~threetears.core.sql_fragments.as_written` beside a schema's unquoted names
    :ptype quote: Callable[[str], str]
    :param mark: the cursor's placeholder for a key column and its number, with any write cast it
        needs (a schema's ``render_param``, so a jsonb key binds ``$n::jsonb``); a plain ``$n``
        when None
    :ptype mark: Callable[[str, int], str] | None
    :param after: the key the read starts past; the first row when None
    :ptype after: Sequence[Any] | None
    :param conditions: filters beside ``where``, each a fragment from ``$1`` (``"due_at" IS NOT NULL``, a partial
        index's own predicate; a range on a key column), so the read goes through that index
    :ptype conditions: Sequence[Fragment]
    :param lead_array: the SQL array type of the key's leading column, named when its declaration leaves it hashed
        on YugabyteDB (:func:`keyset_pages`)
    :ptype lead_array: str | None
    :param table: the table ``select_from`` reads (with no alias), as it names it: where it is a versioned L3 table
        (``TableSchema(row_epoch=row_versions(...))``) every page holds only its keys' newest live versions, so the
        cursor's key is unique among them (:func:`~threetears.interfaces.keyed.keys.newest_relation`); where it is a
        stamped one (``ROW_STAMPED``), only its live rows (:func:`_live_conditions`); None reads every row named (refused
        for a select naming a versioned or stamped L3 table)
    :ptype table: str | None
    :return: the rows and the statement count (a hashed lead's walk counts the pages it read, not its reads of the
        lead's values)
    :rtype: KeysetRead
    :raises ValueError: when ``page_size`` is under one
    """
    rows: list[dict[str, Any]] = []
    statements = 0
    async for page in keyset_pages(
        l3,
        select_from,
        key,
        where=where,
        where_any=where_any,
        page_size=page_size,
        quote=quote,
        mark=mark,
        after=after,
        conditions=conditions,
        lead_array=lead_array,
        table=table,
    ):
        statements += 1
        rows.extend(page)
    return KeysetRead(rows=rows, statements=statements)


async def keyset_pages(
    l3: Any,
    select_from: str,
    key: Sequence[str],
    *,
    where: Mapping[str, Any] | None = None,
    where_any: Mapping[str, tuple[str, Sequence[Any]]] | None = None,
    page_size: int,
    quote: Callable[[str], str] = quote_identifier,
    mark: Callable[[str, int], str] | None = None,
    after: Sequence[Any] | None = None,
    conditions: Sequence[Fragment] = (),
    lead_array: str | None = None,
    table: str | None = None,
) -> AsyncGenerator[list[dict[str, Any]], None]:
    """the rows ``select_from`` names (within ``where``), in ``key`` order, one page a statement as each is read.

    For a reader that must not hold every row at once: each page is handed over before the next is
    asked for, so what it keeps of a page is up to it. A page handed over is the reader's own: nothing here reads it
    again, so a reader may empty it where it frees best (a refill's pages are emptied on a worker thread, their rows
    freed there and not on the loop: ``SchemaBackedCollection._l3_pages``). One page per statement, in order; the last
    may be empty (the rows ended on a page boundary), and a read of no rows is one empty page. A read
    that walks a hashed lead (the module's "A hashed lead") hands over no empty page but that one.

    :param l3: anything with an asyncpg-shaped ``fetch(query, *params)``
    :ptype l3: Any
    :param select_from: ``SELECT <projection> FROM <table>``, as :func:`read_keyset_pages` takes it
    :ptype select_from: str
    :param key: the columns to page on, TRUSTED identifiers, unique within ``where``
    :ptype key: Sequence[str]
    :param where: equality filters naming the rows; every row when None
    :ptype where: Mapping[str, Any] | None
    :param where_any: set filters beside them, as :func:`read_keyset_pages` takes them
    :ptype where_any: Mapping[str, tuple[str, Sequence[Any]]] | None
    :param page_size: rows a page keeps; ``page_size + 1`` must not pass the transport's cap
    :ptype page_size: int
    :param quote: how ``key`` and ``where``'s columns are spelled
    :ptype quote: Callable[[str], str]
    :param mark: the cursor's placeholder for a key column and its number; a plain ``$n`` when None
    :ptype mark: Callable[[str, int], str] | None
    :param after: the key the read starts past (a drain's saved place: the last key a previous read took); the
        first row when None
    :ptype after: Sequence[Any] | None
    :param conditions: filters beside ``where``, each a fragment from ``$1`` (``"due_at" IS NOT NULL``, a partial
        index's own predicate; a range on a key column), so the read goes through that index
    :ptype conditions: Sequence[Fragment]
    :param lead_array: the SQL array type of the key's leading column (``text[]``), named when the table's
        declaration leaves that column hashed on YugabyteDB (its default for a key's first column): on YugabyteDB
        the read then walks each lead value in turn (the module's "A hashed lead"); None pages by the cursor alone
    :ptype lead_array: str | None
    :param table: the table ``select_from`` reads (with no alias), as it names it: where it is a versioned L3 table
        (``TableSchema(row_epoch=row_versions(...))``) every page holds only its keys' newest live versions, so the
        cursor's key is unique among them (:func:`~threetears.interfaces.keyed.keys.newest_relation`); where it is a
        stamped one (``ROW_STAMPED``), only its live rows (:func:`_live_conditions`); None reads every row named (refused
        for a select naming a versioned or stamped L3 table)
    :ptype table: str | None
    :return: the pages, as they are read
    :rtype: AsyncGenerator[list[dict[str, Any]], None]
    :raises ValueError: when ``page_size`` is under one
    """
    shape = _ReadShape(
        select_from,
        key,
        where,
        where_any,
        page_size,
        quote,
        mark,
        _live_conditions(l3, table, select_from, conditions),
        await _known(l3, _newest(l3, table, select_from)),
    )
    reads = _DictReads(l3, page_size)
    pinned = await _pinned_lead(reads.engine, shape, lead_array)
    if pinned.walk is not None:
        async for page in _lead_walk(reads, shape, pinned.walk[0], after, given=pinned.walk[1]):
            yield page
        return
    walked = await _hashed_lead(reads.engine, shape, lead_array)
    if walked is not None:
        async for page in _lead_walk(reads, shape, walked, after):
            yield page
        return
    if pinned.seek is not None:
        async for page in _set_pages(reads, shape, pinned.seek[0], pinned.seek[1], after):
            yield page
        return
    async for page in _cursor_pages(reads, shape.statement(), None if after is None else tuple(after)):
        yield page


async def keyset_arrow_pages(
    l3: Any,
    select_from: str,
    key: Sequence[str],
    *,
    types: Mapping[str, Any],
    where: Mapping[str, Any] | None = None,
    where_any: Mapping[str, tuple[str, Sequence[Any]]] | None = None,
    page_size: int,
    quote: Callable[[str], str] = quote_identifier,
    mark: Callable[[str, int], str] | None = None,
    after: Sequence[Any] | None = None,
    conditions: Sequence[Fragment] = (),
    lead_array: str | None = None,
    table: str | None = None,
    first_rows: int | None = None,
) -> AsyncGenerator[Any, None]:
    """:func:`keyset_pages`, each page one Arrow table: the same statements, in the same order, its rows never
    Python objects.

    Each statement goes to :func:`~threetears.core.backends.arrow_reply.l3_fetch_arrow`: the rail's proxy answers the
    rows its ``fetch`` would as Arrow typed by ``types``, parsed off the interpreter lock; any other L3's dict rows are
    made the same table. The cursor is the last kept row's key, read off the table, as :func:`keyset_pages` reads it
    off a dict. Needs ``pyarrow``.

    :param l3: the rail's proxy (``fetch_arrow``), or anything with an asyncpg-shaped ``fetch``
    :ptype l3: Any
    :param select_from: ``SELECT <projection> FROM <table>``, as :func:`read_keyset_pages` takes it; the projection is
        the columns of ``types``, in order
    :ptype select_from: str
    :param key: the columns to page on, TRUSTED identifiers, unique within ``where``; each one of ``types``
    :ptype key: Sequence[str]
    :param types: column name -> its Arrow type, every column selected, in order
    :ptype types: Mapping[str, pyarrow.DataType]
    :param where: equality filters naming the rows; every row when None
    :ptype where: Mapping[str, Any] | None
    :param where_any: set filters beside them, as :func:`read_keyset_pages` takes them
    :ptype where_any: Mapping[str, tuple[str, Sequence[Any]]] | None
    :param page_size: rows a page keeps; ``page_size + 1`` must not pass the transport's cap
    :ptype page_size: int
    :param quote: how ``key`` and ``where``'s columns are spelled
    :ptype quote: Callable[[str], str]
    :param mark: the cursor's placeholder for a key column and its number; a plain ``$n`` when None
    :ptype mark: Callable[[str, int], str] | None
    :param after: the key the read starts past (a drain's saved place: the last key a previous read took); the
        first row when None
    :ptype after: Sequence[Any] | None
    :param conditions: filters beside ``where``, each a fragment from ``$1`` (``"due_at" IS NOT NULL``, a partial
        index's own predicate; a range on a key column), so the read goes through that index
    :ptype conditions: Sequence[Fragment]
    :param lead_array: the SQL array type of the key's leading column, as :func:`keyset_pages` takes it
    :ptype lead_array: str | None
    :param table: the table ``select_from`` reads (with no alias), as it names it: where it is a versioned L3 table
        (``TableSchema(row_epoch=row_versions(...))``) every page holds only its keys' newest live versions, so the
        cursor's key is unique among them (:func:`~threetears.interfaces.keyed.keys.newest_relation`); where it is a
        stamped one (``ROW_STAMPED``), only its live rows (:func:`_live_conditions`); None reads every row named (refused
        for a select naming a versioned or stamped L3 table)
    :ptype table: str | None
    :param first_rows: the rows (keys) the first page asks for, when the caller knows a better start than the read's
        own (``page_size``, or a versioned read's first keys); None for that start. Pages after it are sized as
        always, by the bytes a row took (:func:`_next_rows`)
    :ptype first_rows: int | None
    :return: the pages, as they are read, each a ``pyarrow.Table``
    :rtype: AsyncGenerator[pyarrow.Table, None]
    :raises ValueError: when ``page_size`` or ``first_rows`` is under one
    """
    shape = _ReadShape(
        select_from,
        key,
        where,
        where_any,
        page_size,
        quote,
        mark,
        _live_conditions(l3, table, select_from, conditions),
        await _known(l3, _newest(l3, table, select_from)),
        _asked_first(first_rows),
    )
    reads = _ArrowReads(l3, page_size, types)
    pinned = await _pinned_lead(reads.engine, shape, lead_array)
    if pinned.walk is not None:
        async for page in _lead_walk(reads, shape, pinned.walk[0], after, given=pinned.walk[1]):
            yield page
        return
    walked = await _hashed_lead(reads.engine, shape, lead_array)
    if walked is not None:
        async for page in _lead_walk(reads, shape, walked, after):
            yield page
        return
    if pinned.seek is not None:
        async for page in _set_pages(reads, shape, pinned.seek[0], pinned.seek[1], after):
            yield page
        return
    async for page in _cursor_pages(reads, shape.statement(), None if after is None else tuple(after)):
        yield page


async def keyset_scope_pages(
    l3: Any,
    table: str,
    key: Sequence[str],
    *,
    types: Mapping[str, Any],
    scope_column: Annotated[str, DeclaredScope],
    scope_values: Sequence[Any],
    scope_array: str,
    page_size: int,
    after: Sequence[Any] | None = None,
    ranged: bool = False,
    first_rows: int | None = None,
) -> AsyncGenerator[Any, None]:
    """every row of ``table`` whose declared state column holds one of ``scope_values``, as
    :func:`keyset_arrow_pages` pages: one keyset read led by the state column, the states a set filter on it, so each
    page seeks the states' index range (the key when it leads with the state, the table's state index otherwise),
    never the table. The statement is written here from the table's name and columns; no caller writes its SQL.

    Bounded only by a state column the table declares: the enforcement rule judges a call bounded when
    ``scope_column`` flows from a :class:`~threetears.interfaces.keyed.DeclaredScope` source, as it judges
    :func:`~threetears.core.keyed.read_state_arrow`.

    ``ranged`` reads every state from the first of ``scope_values`` to the last (both held), one range of an ordered
    state column (Postgres; a column declared ``ASC``) in place of the set: each page one index range read in key
    order. For a reader that splits a read by runs of the states it holds (:func:`keyset_scope_values`, in the
    database's order): on Postgres 16 a 766k-row table read as six runs took 0.16 s, as six sets of the same states
    0.32 s (2026-11-25). A hashed state column (YugabyteDB's default for a key's first column) reads its sets.

    :param l3: the rail's proxy (``fetch_arrow``), or anything with an asyncpg-shaped ``fetch``
    :ptype l3: Any
    :param table: the table, a TRUSTED identifier
    :ptype table: str
    :param key: the table's key columns, TRUSTED identifiers; the read pages on the state column, then the rest of
        them
    :ptype key: Sequence[str]
    :param types: column name -> its Arrow type, every column selected, in order
    :ptype types: Mapping[str, pyarrow.DataType]
    :param scope_column: the table's declared state column, a TRUSTED identifier
    :ptype scope_column: str
    :param scope_values: the states read, each typed as the column holds it; in the database's order when ``ranged``
    :ptype scope_values: Sequence[Any]
    :param scope_array: the SQL array type the states are sent as (``text[]``)
    :ptype scope_array: str
    :param page_size: rows a page keeps
    :ptype page_size: int
    :param after: the key the read starts past, in its order (the state column, then the rest of ``key``); the first
        row when None
    :ptype after: Sequence[Any] | None
    :param ranged: read the states from the first of ``scope_values`` to the last, not their set
    :ptype ranged: bool
    :param first_rows: the rows the first page asks for, as :func:`keyset_arrow_pages` takes it; None for
        ``page_size``
    :ptype first_rows: int | None
    :return: the pages, as they are read, each a ``pyarrow.Table``; none when ``scope_values`` is empty
    :rtype: AsyncGenerator[pyarrow.Table, None]
    :raises ValueError: when ``page_size`` or ``first_rows`` is under one
    """
    if not scope_values:
        return
    selected = ", ".join(quote_identifier(name) for name in types)
    where_any: dict[str, tuple[str, Sequence[Any]]] | None = {scope_column: (scope_array, scope_values)}
    conditions: tuple[Fragment, ...] = ()
    if ranged:
        quoted, cast = quote_identifier(scope_column), scope_array.removesuffix("[]")
        where_any = None
        conditions = (
            Fragment(
                sql=f"{quoted} >= $1::{cast} AND {quoted} <= $2::{cast}", params=(scope_values[0], scope_values[-1])
            ),
        )
    async for page in keyset_arrow_pages(
        l3,
        f"SELECT {selected} FROM {quote_identifier(table)}",  # noqa: S608 - trusted identifiers
        (scope_column, *(name for name in key if name != scope_column)),
        types=types,
        where_any=where_any,
        page_size=page_size,
        after=after,
        conditions=conditions,
        lead_array=scope_array,
        table=table,
        first_rows=first_rows,
    ):
        yield page


async def keyset_scope_values(
    l3: Any,
    table: str,
    *,
    scope_column: Annotated[str, DeclaredScope],
    scope_type: Any,
    page_size: int,
    after: Any = None,
) -> list[Any]:
    """the distinct states ``table`` holds in its declared state column, from ``after`` on (``after`` itself
    included), in the database's order: ``SELECT DISTINCT`` a page of them a statement, as the walk of a hashed lead
    reads them (the module's "A hashed lead": on YugabyteDB answered from the bucket heads of a key led by the state, a
    row a state; on Postgres from that key's index). The statement is written here from the table's name and column.
    For a reader that splits one read of a table into reads of a part of its states each
    (:func:`keyset_scope_pages`), as the writer's rebuild of a full from L3 does.

    :param l3: the rail's proxy (``fetch_arrow``), or anything with an asyncpg-shaped ``fetch``
    :ptype l3: Any
    :param table: the table, a TRUSTED identifier
    :ptype table: str
    :param scope_column: the table's declared state column, a TRUSTED identifier: in its key, or, for a versioned
        table, declared fixed (:func:`_state_probe`)
    :ptype scope_column: str
    :param scope_type: the column's Arrow type
    :ptype scope_type: pyarrow.DataType
    :param page_size: the states a statement asks for
    :ptype page_size: int
    :param after: the state the values start at (that one included); every state when None
    :ptype after: Any
    :return: the states: few, never one a row
    :rtype: list[Any]
    :raises ValueError: when ``page_size`` is under one
    """
    if page_size < 1:
        raise ValueError("page_size must be at least one")
    quoted = quote_identifier(scope_column)
    shape = _ReadShape(
        f"SELECT {quoted} FROM {quote_identifier(table)}",  # noqa: S608 - trusted identifiers
        (scope_column,),
        None,
        None,
        page_size,
        quote_identifier,
        None,
        (),
    )
    leads = _LeadValues(
        _ArrowReads(l3, page_size, {scope_column: scope_type}), shape, None if after is None else (after,)
    )
    values: list[Any] = []
    while taken := await leads.take(page_size):
        values.extend(taken)
    newest = newest_of(l3, table)
    if newest is None or not values:
        return values
    return await _live_scopes(l3, table, scope_column, scope_type, values, newest)


async def _live_scopes(
    l3: Any, table: str, scope_column: str, scope_type: Any, values: Sequence[Any], newest: VersionedTable
) -> list[Any]:
    """the states of ``values`` a versioned table holds a live newest version of, in their order: a state holding only
    older versions, "gone" markers or rows under a newer run marker holds no row a read sees, so it is no state of the
    table. One statement a page of states, a UNION ALL of one probe a state (:func:`_state_probe`): each key's newest
    version chosen with the state pinned inside the ``DISTINCT ON`` (which walks the state's keys in order), each key
    walked judged against the run markers by one seek of their key (a ``LATERAL ... LIMIT 1``), so the probe stops at
    the state's first live key in work as well as in rows. The state column is in the key or declared fixed; what that
    makes exact, and what is not enforced, is :func:`_state_probe`'s.

    WHY apart from the walk: the walk's ``SELECT DISTINCT`` reads every version's state (YugabyteDB answers it from the
    bucket heads, a row a state); read through the newest relation, it would read the table whole.

    WHY the markers sought and not joined (measured 2026-12-05, a real-size local L3 on YugabyteDB,
    ``lsf_county_projections``, 50 states, 164 run markers a state, bound parameters): joined, each probe planned as a
    batched nested loop anti join that takes 1,024 keys before it answers one and filters each against every marker of
    the state, 167,936 pairs a probe, ~200 ms; the 50-state statement took 6.5-9.3 s, past the hub's 5,000 ms read
    limit, so a writer starting on a full L3 could never rebuild its fulls. Sought, the same 50 states in 69-121 ms
    (custom and generic plans; EXPLAIN ANALYZE 68 ms, 150 storage requests). The root stays one ``SELECT``, which the hub's broker admits (its
    parse refuses no ``LATERAL``; the empty-table probe, ``counts._newest_exists``, reads through it the same way).

    :param l3: the reader
    :ptype l3: Any
    :param table: the table
    :ptype table: str
    :param scope_column: its state column
    :ptype scope_column: str
    :param scope_type: the column's Arrow type
    :ptype scope_type: pyarrow.DataType
    :param values: the states the walk found, in the database's order
    :ptype values: Sequence[Any]
    :param newest: the table's versioned declaration
    :ptype newest: VersionedTable
    :return: the states holding a live row, in that order
    :rtype: list[Any]
    """
    quoted = quote_identifier(scope_column)
    reads = _ArrowReads(l3, len(values), {scope_column: scope_type})
    live: set[Any] = set()
    for start in range(0, len(values), _MOST_LEADS_A_STATEMENT):
        page = list(values[start : start + _MOST_LEADS_A_STATEMENT])
        # each state's probe one keyed read beside the others: a UNION ALL of them, each bound as its column is (a
        # hashed lead seeks no set)
        branches = [_state_probe(newest, table, scope_column, index + 1) for index in range(len(page))]
        # one SELECT over the branches: a page of one state is a bare parenthesised SELECT otherwise, a Subquery root
        # the hub's broker admits no statement as (replay of 2026-11-03, run 2026-11-27: every rebuild of a full split
        # by states failed, "unsupported statement kind: Subquery")
        statement = f"SELECT u.{quoted} FROM ({' UNION ALL '.join(branches)}) AS u"
        live.update(await reads.values(statement, page, scope_column))
    return [value for value in values if value in live]


def _state_probe(table: VersionedTable, read_as: str, scope_column: str, placeholder: int) -> str:
    """one state's live probe: the first key of the state ``$placeholder`` binds whose newest version a read sees, its
    state column alone (none when the state holds no such key). Each key's newest version is chosen as
    :func:`~threetears.interfaces.keyed.keys.newest_relation` chooses it (``DISTINCT ON (key...) ... ORDER BY key...,
    epoch DESC``, the state pinned and the reset floor judged inside, before the newest is chosen), then judged not
    gone and under no newer run marker, the markers by one seek of their key a kept row
    (:func:`~threetears.interfaces.keyed.keys.marker_seek`, ``LEFT JOIN LATERAL ... LIMIT 1``) in place of the join,
    as the empty-table probe composes them (``threetears.core.keyed.counts._newest_exists``).

    WHY the pin inside the ``DISTINCT ON`` is exact: the state column is in the table's key (two states, two keys), or
    the table declares it fixed (every version of a key holds the key's state: decision 27 of
    docs/design-pod-delta-files.md, declared by ``schema_backed._versioned_table``), the same reliance
    ``newest_relation(within=...)`` has for fixed columns. NOT enforced: nothing refuses a key whose state changed
    between versions; for such a key the probe could name an extra state, never miss one.

    WHY written here from the public pieces and not a switch on ``newest_relation``: 0.96.6 is a patch release, and
    core's bound on interfaces (``>=0.96.0,<0.97.0``) admits 0.96.5, which has no such switch; ``marker_seek``,
    ``reset_cut`` and ``quoted_table`` are all in its public surface.

    :param table: the declaration
    :ptype table: VersionedTable
    :param read_as: the table as the read names it (``schema.table`` or bare)
    :ptype read_as: str
    :param scope_column: its state column: in its key, or declared fixed (every version of a key holds its state)
    :ptype scope_column: str
    :param placeholder: the number of the parameter binding the state
    :ptype placeholder: int
    :return: the ``SELECT``, parenthesised, ``LIMIT 1``
    :rtype: str
    """
    quoted = quote_identifier(scope_column)
    key = ", ".join(f"t.{quote_identifier(column)}" for column in table.key)
    epoch = f"t.{quote_identifier(table.epoch)}"
    floor = reset_cut(table, "t", read_as) or "true"
    sought = "" if table.markers is None else f" {marker_seek(table, 'n', read_as)}"
    unmarked = "true" if table.markers is None else "gone_hit.hit IS NULL"
    return (
        f"(SELECT n.{quoted} FROM (SELECT DISTINCT ON ({key}) t.* FROM {quoted_table(read_as)} AS t "
        f"WHERE t.{quoted} = ${placeholder} AND ({floor}) ORDER BY {key}, {epoch} DESC) AS n{sought} "
        f"WHERE NOT n.{quote_identifier(table.gone)} AND ({unmarked}) LIMIT 1)"
    )


@dataclass(frozen=True)
class _Newest:
    """how a keyset read of a versioned L3 table reads each page: the table's newest versions over the page's key range
    (:func:`~threetears.interfaces.keyed.keys.newest_relation`), the caller's projection of them.

    :ivar table: the declaration
    :ivar read_as: the table as ``select_from`` names it
    :ivar projection: ``select_from``'s select list
    :ivar alias: the alias the relation is read by: the table's own bare name, so a projection naming its columns by
        the table still reads them
    :ivar floor: the table's reset floor, read once before the read's first page (:func:`_known`); None where each
        statement reads it (a count cut's, or not known yet)
    :ivar row_seek: each page names its cursor by the row comparison alone (on PostgreSQL, :func:`_known`)
    """

    table: VersionedTable
    read_as: str
    projection: str
    alias: str
    floor: KnownFloor | None = None
    row_seek: bool = False


async def _known(l3: Any, newest: _Newest | None) -> _Newest | None:
    """``newest`` with what its pages need known before the first: the table's reset floor, read once (ONE keyed read
    of the run-marker table, :func:`~threetears.interfaces.keyed.keys.reset_floor_read`), so each page names it as a
    number (:class:`~threetears.interfaces.keyed.keys.KnownFloor`'s why), and on PostgreSQL the cursor named by the row
    comparison alone. None for a plain read; no floor for a read with no one floor to know before (a count cut's).

    WHY the row comparison alone on PostgreSQL (measured 2026-12-13, PostgreSQL 16, one state's 1,800 decisions paged
    200 keys a statement): beside the leading bound, the expansion's ``OR`` cut its estimate of the rows past the cursor
    to a fifth (157 for 801), under the page's ``LIMIT`` once the range had a few pages left, and it then read and
    sorted the whole rest of the prefix each page (805, 606, 407 rows for pages of 200: 3,160 rows for 1,800); by the
    row comparison alone it estimated 771 and walked the key to the page (225 a page: 2,017 rows). YugabyteDB steps
    its cursor down the key, an equality prefix and one range a statement (the module's "On YugabyteDB the cursor
    steps down the key").

    :param l3: the reader
    :ptype l3: Any
    :param newest: the read's newest form, or None
    :ptype newest: _Newest | None
    :return: it, knowing its floor and cursor form
    :rtype: _Newest | None
    """
    if newest is None:
        return None
    yugabyte = await known_on_yugabyte(l3)
    known = replace(newest, row_seek=not yugabyte)
    statement = reset_floor_read(newest.table, newest.read_as)
    if statement is None:
        return known
    # sent as the read's pages are, under its bounds (_sender)
    answered = await newest_sent(l3, newest.table, yugabyte, batch=False).fetch(statement, newest.table.name)
    epoch = answered[0]["floor"] if answered else None
    return replace(known, floor=KnownFloor(None if epoch is None else int(epoch)))


def _source(select_from: str) -> str:
    """the relation ``SELECT <projection> FROM <table>`` reads, unquoted; empty for any other spelling."""
    spelled = select_from.strip()
    cut = spelled.upper().rfind(" FROM ")
    return spelled[cut + len(" FROM ") :].strip().replace('"', "") if cut > 0 else ""


def _live_conditions(
    l3: Any, table: str | None, select_from: str, conditions: Sequence[Fragment]
) -> tuple[Fragment, ...]:
    """a keyset read's filters, with a stamped L3 table's live guard beside them when it names that table
    (``table=``), so every page holds only its live rows, never one its delete marked gone
    (:func:`~threetears.core.keyed._filters.live_only`): the stamped half of the pager's ``table=``, its versioned
    half :func:`_newest`.

    :param l3: the reader
    :ptype l3: Any
    :param table: the table ``select_from`` reads, as it names it; None for a read of every row named
    :ptype table: str | None
    :param select_from: ``SELECT <projection> FROM <table>``
    :ptype select_from: str
    :param conditions: the read's own filters
    :ptype conditions: Sequence[Fragment]
    :return: the filters to read by
    :rtype: tuple[Fragment, ...]
    :raises ValueError: when a read naming a stamped L3 table does not name it (``table=``): it would page its gone rows
    """
    if table is None:
        source = _source(select_from)
        # a read naming a stamped L3 table with no table= would page its gone rows: refused, as a versioned one is
        if source and live_only(l3, source, row=None):
            raise ValueError(
                f"a keyset read of the stamped table {source} names it (table=), so it reads its live rows"
            )
        return tuple(conditions)
    return live_only(l3, table, conditions, row=None)


def _newest(l3: Any, table: str | None, select_from: str) -> _Newest | None:
    """how a keyset read of ``table`` reads a versioned L3 table's pages; None when it names no table, or one not
    versioned.

    :param l3: the reader
    :ptype l3: Any
    :param table: the table ``select_from`` reads, as it names it
    :ptype table: str | None
    :param select_from: ``SELECT <projection> FROM <table>``
    :ptype select_from: str
    :return: the read's newest form, or None
    :rtype: _Newest | None
    :raises ValueError: when ``select_from`` is not ``SELECT <projection> FROM <table>`` of that one table, or selects
        ``*`` (a versioned table's rows carry its epoch and gone flag, never a read's columns)
    """
    spelled = select_from.strip()
    cut = spelled.upper().rfind(" FROM ")
    source = spelled[cut + len(" FROM ") :].strip() if cut > 0 else ""
    if table is None:
        # a read naming a versioned L3 table with no table= would page every version of it: refused, so no caller
        # reads one unknowingly (copy_follower, delta_fold, delta_recreate name theirs)
        if source and newest_of(l3, source.replace('"', "")) is not None:
            raise ValueError(f"a keyset read of the versioned table {source} names it (table=), so it reads its newest")
        return None
    versioned = newest_of(l3, table)
    if versioned is None:
        return None
    if not spelled.upper().startswith("SELECT ") or source.replace('"', "") != table.replace('"', ""):
        raise ValueError(
            f"a keyset read of the versioned table {table} names it as SELECT <projection> FROM <table>, "
            f"not {select_from!r}"
        )
    projection = spelled[len("SELECT ") : cut].strip()
    if projection == "*":
        raise ValueError(f"a keyset read of the versioned table {table} names its columns, never *")
    bare = table.replace('"', "").rsplit(".", 1)[-1]
    return _Newest(versioned, table, projection, quote_identifier(bare))


@dataclass(frozen=True)
class _ReadShape:
    """what one keyset read was asked for, from which each of its statements is built."""

    select_from: str
    key: Sequence[str]
    where: Mapping[str, Any] | None
    where_any: Mapping[str, tuple[str, Sequence[Any]]] | None
    page_size: int
    quote: Callable[[str], str]
    mark: Callable[[str, int], str] | None
    conditions: Sequence[Fragment]
    #: a versioned table's newest form (:func:`_newest`): every page statement reads its newest versions, so the
    #: cursor's key is unique among the rows read; the walk's lead values do not (:class:`_LeadValues`)
    newest: _Newest | None = None
    #: the rows (keys) the read's first page asks for, when its caller knows a better start than the page
    #: (:func:`_first_rows`); None for the read's own start
    first_rows: int | None = None

    def statement(
        self,
        *,
        key: Sequence[str] | None = None,
        conditions: Sequence[Fragment] = (),
        row_seek: bool = False,
        newest: bool = True,
        newest_order: Sequence[str] | None = None,
    ) -> _KeysetStatement:
        """the statement paging ``key`` (the read's own when None), ``conditions`` beside the read's own.

        :param key: the columns this statement pages on
        :ptype key: Sequence[str] | None
        :param conditions: filters beside the read's
        :ptype conditions: Sequence[Fragment]
        :param row_seek: name the cursor by the row comparison alone (:meth:`_KeysetStatement._past`)
        :ptype row_seek: bool
        :param newest: read a versioned table's newest versions (every page statement); False for a walk's lead
            values
        :ptype newest: bool
        :param newest_order: the order the newest read cuts its keys by, when not ``key``: a walk's one pinned lead
            value pages on the key past the lead, and its newest read names the whole key (:class:`_KeysetStatement`)
        :ptype newest_order: Sequence[str] | None
        :return: the statement
        :rtype: _KeysetStatement
        """
        return _KeysetStatement(
            self.select_from,
            self.key if key is None else key,
            where=self.where,
            where_any=self.where_any,
            page_size=self.page_size,
            quote=self.quote,
            mark=self.mark,
            conditions=[*self.conditions, *conditions],
            row_seek=row_seek,
            newest=self.newest if newest else None,
            newest_order=newest_order,
            first_rows=self.first_rows,
        )

    def placeholder(self, column: str, number: int) -> str:
        """the placeholder binding a value of ``column`` as ``$number``, with the write cast it needs.

        :param column: the column
        :ptype column: str
        :param number: the parameter's number
        :ptype number: int
        :return: the placeholder
        :rtype: str
        """
        return self.mark(column, number) if self.mark is not None else f"${number}"


@dataclass(frozen=True)
class _Read:
    """one page read: the rows it keeps, whether more may follow, the rows the next asks for, and the last key it read
    (kept or not: a versioned page steps past keys whose newest version it does not keep); None for no row read.

    :ivar kept: the rows kept
    :ivar more: whether more may follow
    :ivar rows: the rows the next page asks for
    :ivar last: the last key read, or None
    """

    kept: Any
    more: bool
    rows: int
    last: tuple[Any, ...] | None


async def _sender(l3: Any, statement: _KeysetStatement) -> Any:
    """what a page's statement is sent through: a versioned page under its read's bounds
    (:func:`~threetears.core.keyed.newest_sent`), any other as the reader itself."""
    newest = statement.newest
    if newest is None:
        return l3
    return newest_sent(l3, newest.table, await known_on_yugabyte(l3), batch=False)


async def _page_bounds(l3: Any) -> tuple[tuple[str, int], ...]:
    """the bounds a versioned fill page read through a paging transport runs under (``work_mem``:
    :func:`~threetears.interfaces.keyed.keys.newest_settings`), named to it by
    :func:`~threetears.core.backends.read_bounds.bounded_read`: the store sets them on its direct connection, the rail
    names them on the request. WHY here: a transport answering pages (``fetch_page``) is sent the page itself, never
    through :func:`_sender`."""
    return newest_settings(yugabyte=await known_on_yugabyte(l3), batch=False)


def _first_rows(page_size: int, *, shape_newest: _Newest | None, first_rows: int | None = None) -> int:
    """the rows (keys) a read's first page asks for: ``first_rows`` when its caller named it, else its page, or for a
    versioned read as many keys as hold :data:`~threetears.interfaces.keyed.keys._NEWEST_ROWS_A_READ` versions at the
    measured worst (it knows nothing yet of its versions; :data:`~threetears.interfaces.keyed.keys._NEWEST_FIRST_KEYS`)."""
    if first_rows is not None:
        return first_rows
    return page_size if shape_newest is None else next_newest_keys(0, 0, page_size)


def _asked_first(first_rows: int | None) -> int | None:
    """``first_rows`` as a read takes it: None, or at least one row.

    :param first_rows: the rows a caller asks its first page for, or None
    :ptype first_rows: int | None
    :return: it
    :rtype: int | None
    :raises ValueError: when it is under one
    """
    if first_rows is not None and first_rows < 1:
        raise ValueError(f"a keyset read's first page asks for at least one row, got {first_rows}")
    return first_rows


def _next_keys(read: int, versions: int, rows: int, page_size: int) -> int:
    """the rows (keys) a versioned page's next statement asks for: what the transport fits, at most as many keys as
    hold :data:`~threetears.interfaces.keyed.keys._NEWEST_ROWS_A_READ` versions at the versions a key this page read."""
    return min(rows, next_newest_keys(read, versions, page_size))


class _Engine:
    """whether one read's L3 is YugabyteDB, as the read asked it (:func:`_pinned_lead`, :func:`_hashed_lead`:
    :func:`~threetears.core.backends.dialect.known_on_yugabyte`), kept for the read.

    A read whose cursor takes steps (:meth:`_KeysetStatement.steps`: a key of more than one column, its statement not
    named by the row comparison alone) asks once it has a cursor, if it has not already (:func:`_cursor_steps`); the
    answer is the reader's, kept across reads (``known_on_yugabyte``), so a reader is asked once in all. A read whose
    cursor takes no steps (a one-column key) or that never has a cursor (one page) asks nothing
    (``test_a_lead_no_one_names_hashed_or_a_filter_pins_is_never_walked_nor_asked_about``)."""

    def __init__(self, l3: Any) -> None:
        self._l3 = l3
        self._yugabyte: bool | None = None

    async def yugabyte(self) -> bool:
        """whether the read's L3 is YugabyteDB, asked once a read."""
        if self._yugabyte is None:
            self._yugabyte = await known_on_yugabyte(self._l3)
        return self._yugabyte

    @property
    def known(self) -> bool | None:
        """whether the read's L3 is YugabyteDB, if the read asked; None if it did not."""
        return self._yugabyte


async def _cursor_steps(engine: _Engine, statement: _KeysetStatement) -> int | None:
    """the deepest step a cursor past ``statement`` reads first: on YugabyteDB the key columns past those its filters
    pin (:meth:`_KeysetStatement.steps`); None, the cursor's one form, on Postgres, for a statement named by the row
    comparison alone, and for a one-column key.

    A versioned read knows its engine (its newest form's ``row_seek``, :func:`_known`); any other read whose cursor
    takes steps asks it here, once a read (:class:`_Engine`) and once a reader (``known_on_yugabyte``). WHY: a read
    whose filter pins its lead by equality (``where``), or whose lead no one names hashed, never asked to choose its
    walk, so it kept the three forms (:meth:`_KeysetStatement._past`), which YugabyteDB seeks by the leading bound
    alone: each page read the leading value's rows again from their start (owner ruling 2026-12-20; the numbers in
    ``test_keyset_stepped_cursor_live``'s where-pinned change-cost test).

    :param engine: the read's engine
    :ptype engine: _Engine
    :param statement: the statement
    :ptype statement: _KeysetStatement
    :return: the deepest step, or None
    :rtype: int | None
    """
    steps = statement.steps()
    if steps == 0:
        return None
    newest = statement.newest
    yugabyte = (not newest.row_seek) if newest is not None else await engine.yugabyte()
    return steps if yugabyte else None


class _DictReads:
    """one statement's page as dict rows: ``fetch_page`` on a transport that answers pages, else ``fetch``."""

    def __init__(self, l3: Any, page_size: int) -> None:
        self._l3 = l3
        self._page_size = page_size
        # looked up on the class: a mock's instance answers any name it is asked
        self._paged = callable(getattr(type(l3), "fetch_page", None))
        self.engine = _Engine(l3)

    async def steps(self, statement: _KeysetStatement) -> int | None:
        """the deepest step a cursor past ``statement`` reads first (:func:`_cursor_steps`)."""
        return await _cursor_steps(self.engine, statement)

    async def page(
        self, statement: _KeysetStatement, cursor: Sequence[Any] | None, rows: int, depth: int | None = None
    ) -> _Read:
        """the rows a page keeps, whether more may follow, how many rows the next page asks for, and its last key.

        :param statement: the statement
        :ptype statement: _KeysetStatement
        :param cursor: the key the page starts past; the first page when None
        :ptype cursor: Sequence[Any] | None
        :param rows: the rows it asks for (a paged transport's)
        :ptype rows: int
        :param depth: the step past the cursor it reads (:meth:`_KeysetStatement.page`); None for the cursor's one form
        :ptype depth: int | None
        :return: the page read
        :rtype: _Read
        """
        if statement.newest is not None:
            return await self._newest_page(statement, cursor, rows, depth)
        if not self._paged:
            page = await self._l3.fetch(*statement.page(cursor, depth=depth))
            kept = [dict(row) for row in page[: self._page_size]]
            more = len(page) > self._page_size and bool(kept)
            return _Read(kept, more, rows, self.last(kept, statement.key) if kept else None)
        answered = await self._l3.fetch_page(*statement.page(cursor, rows=rows, depth=depth))
        # a page's rows are dicts of its own (L3Page), kept as answered: a copy of each, on the loop, held it 11 ms
        # for a page of 10,000 rows of 49 columns (a 12 MiB reply cap's page; 2026-11-16)
        kept = answered.rows if len(answered.rows) <= rows else answered.rows[:rows]
        # a cut page is the statement's first rows in key order: more may follow its last
        more = (answered.truncated or len(answered.rows) > rows) and bool(kept)
        last = self.last(kept, statement.key) if kept else None
        return _Read(kept, more, _next_rows(answered, len(answered.rows), rows), last)

    async def _newest_page(
        self, statement: _KeysetStatement, cursor: Sequence[Any] | None, rows: int, depth: int | None
    ) -> _Read:
        """a versioned page: every key it read, the kept ones handed over without the page's own columns."""
        if self._paged:
            with bounded_read(await _page_bounds(self._l3)):
                answered = await self._l3.fetch_page(*statement.page(cursor, rows=rows, depth=depth))
            page, fits = answered.rows, _next_rows(answered, len(answered.rows), rows)
            cut = answered.truncated
        else:
            page = await (await _sender(self._l3, statement)).fetch(*statement.page(cursor, rows=rows, depth=depth))
            fits, cut = rows, False
        read = page[:rows]
        more = (cut or len(page) > rows) and bool(read)
        # the running count's largest: the versions read through the page's last key's newest (NEWEST_READ)
        versions = max((int(row[NEWEST_READ]) for row in read), default=0)
        kept = [
            {name: value for name, value in dict(row).items() if name not in (_KEPT, NEWEST_READ)}
            for row in read
            if row[_KEPT]
        ]
        last = tuple(read[-1][column] for column in statement.key) if read else None
        return _Read(kept, more, _next_keys(len(read), versions, fits, self._page_size), last)

    @staticmethod
    def count(kept: Any) -> int:
        """how many rows ``kept`` holds."""
        return len(kept)

    @staticmethod
    def last(kept: Any, key: Sequence[str]) -> tuple[Any, ...]:
        """the last row's ``key``."""
        return tuple(kept[-1][column] for column in key)

    @staticmethod
    def leads(kept: Any, column: str) -> int:
        """how many distinct values of ``column`` ``kept`` holds."""
        return len({row[column] for row in kept})

    async def values(self, query: str, params: Sequence[Any], column: str) -> list[Any]:
        """the one column ``query`` selects, row by row.

        :param query: the SELECT
        :ptype query: str
        :param params: its parameters
        :ptype params: Sequence[Any]
        :param column: the column it selects
        :ptype column: str
        :return: the values
        :rtype: list[Any]
        """
        return [row[column] for row in await self._l3.fetch(query, *params)]


class _ArrowReads:
    """one statement's page as an Arrow table: ``fetch_arrow_page`` on a transport that answers pages, else
    :func:`~threetears.core.backends.arrow_reply.l3_fetch_arrow`."""

    def __init__(self, l3: Any, page_size: int, types: Mapping[str, Any]) -> None:
        self._l3 = l3
        self._page_size = page_size
        self._types = types
        self._paged = callable(getattr(type(l3), "fetch_arrow_page", None))
        self.engine = _Engine(l3)

    async def steps(self, statement: _KeysetStatement) -> int | None:
        """the deepest step a cursor past ``statement`` reads first (:func:`_cursor_steps`)."""
        return await _cursor_steps(self.engine, statement)

    async def page(
        self, statement: _KeysetStatement, cursor: Sequence[Any] | None, rows: int, depth: int | None = None
    ) -> _Read:
        """the rows a page keeps, whether more may follow, how many rows the next page asks for, and its last key.

        :param statement: the statement
        :ptype statement: _KeysetStatement
        :param cursor: the key the page starts past; the first page when None
        :ptype cursor: Sequence[Any] | None
        :param rows: the rows it asks for (a paged transport's)
        :ptype rows: int
        :param depth: the step past the cursor it reads (:meth:`_KeysetStatement.page`); None for the cursor's one form
        :ptype depth: int | None
        :return: the page read
        :rtype: _Read
        """
        if statement.newest is not None:
            return await self._newest_page(statement, cursor, rows, depth)
        if not self._paged:
            page = await l3_fetch_arrow(self._l3, *statement.page(cursor, depth=depth), types=self._types)
            kept = page.slice(0, self._page_size)
            more = page.num_rows > self._page_size and kept.num_rows > 0
            return _Read(kept, more, rows, self.last(kept, statement.key) if kept.num_rows else None)
        answered = await self._l3.fetch_arrow_page(*statement.page(cursor, rows=rows, depth=depth), types=self._types)
        kept = answered.rows.slice(0, rows)
        # a cut page is the statement's first rows in key order: more may follow its last
        more = (answered.truncated or answered.rows.num_rows > rows) and kept.num_rows > 0
        last = self.last(kept, statement.key) if kept.num_rows else None
        return _Read(kept, more, _next_rows(answered, answered.rows.num_rows, rows), last)

    async def _newest_page(
        self, statement: _KeysetStatement, cursor: Sequence[Any] | None, rows: int, depth: int | None
    ) -> _Read:
        """a versioned page: every key it read, the kept ones handed over without the page's own columns (Arrow's
        own filter and max, no row made a Python object)."""
        types = {**self._types, _KEPT: flag_type(), NEWEST_READ: counted_type()}
        if self._paged:
            with bounded_read(await _page_bounds(self._l3)):
                answered = await self._l3.fetch_arrow_page(*statement.page(cursor, rows=rows, depth=depth), types=types)
            page, fits, cut = answered.rows, _next_rows(answered, answered.rows.num_rows, rows), answered.truncated
        else:
            sender = await _sender(self._l3, statement)
            page = await l3_fetch_arrow(sender, *statement.page(cursor, rows=rows, depth=depth), types=types)
            fits, cut = rows, False
        read = page.slice(0, rows)
        more = (cut or page.num_rows > rows) and read.num_rows > 0
        last = self.last(read, statement.key) if read.num_rows else None
        counted, versions = without_running(read, NEWEST_READ)
        kept = counted.filter(counted.column(_KEPT)).drop_columns([_KEPT])
        return _Read(kept, more, _next_keys(read.num_rows, versions, fits, self._page_size), last)

    @staticmethod
    def count(kept: Any) -> int:
        """how many rows ``kept`` holds."""
        return int(kept.num_rows)

    @staticmethod
    def last(kept: Any, key: Sequence[str]) -> tuple[Any, ...]:
        """the last row's ``key``, read off the table."""
        last = kept.slice(kept.num_rows - 1, 1).select(list(key)).to_pylist()[0]
        return tuple(last[column] for column in key)

    @staticmethod
    def leads(kept: Any, column: str) -> int:
        """how many distinct values of ``column`` ``kept`` holds."""
        return len(kept.column(column).unique())

    async def values(self, query: str, params: Sequence[Any], column: str) -> list[Any]:
        """the one column ``query`` selects, row by row (typed as the read's own column).

        :param query: the SELECT
        :ptype query: str
        :param params: its parameters
        :ptype params: Sequence[Any]
        :param column: the column it selects
        :ptype column: str
        :return: the values
        :rtype: list[Any]
        """
        answered = await l3_fetch_arrow(self._l3, query, *params, types={column: self._types[column]})
        return list(answered.column(column).to_pylist())


@dataclass
class _Ask:
    """the rows the next page asks for, carried across the statements of one read: a lead walk's next lead starts
    at what the last page learned of the cap (its bytes a row), never at ``page_size`` again (hub #61: every race
    took two pages, the second costing YugabyteDB its ROW cursor).

    :ivar rows: the rows
    """

    rows: int


async def _cursor_pages(
    reads: _DictReads | _ArrowReads,
    statement: _KeysetStatement,
    cursor: Sequence[Any] | None,
    ask: _Ask | None = None,
) -> AsyncGenerator[Any, None]:
    """every page of one statement past ``cursor``, each handed over as it is read; the last may be empty.

    :param reads: how a page is read
    :ptype reads: _DictReads | _ArrowReads
    :param statement: the statement
    :ptype statement: _KeysetStatement
    :param cursor: the key the read starts past; the first row when None
    :ptype cursor: Sequence[Any] | None
    :param ask: the rows a page asks for, shared with the read's other statements and updated by each page; the
        statement's ``page_size`` when None
    :ptype ask: _Ask | None
    :return: the pages
    :rtype: AsyncGenerator[Any, None]
    """
    asked = (
        ask
        if ask is not None
        else _Ask(_first_rows(statement.page_size, shape_newest=statement.newest, first_rows=statement.first_rows))
    )
    # on YugabyteDB a page past the cursor reads one step of it, the deepest first (_KeysetStatement._stepped); None
    # names the cursor's one form
    depth = None if cursor is None else await reads.steps(statement)
    while True:
        read = await reads.page(statement, cursor, asked.rows, depth)
        asked.rows = read.rows
        if read.more:
            cursor = read.last
            # past a new cursor its deepest step comes first again
            depth = await reads.steps(statement)
            if reads.count(read.kept) == 0:
                # a versioned page whose keys' newest versions it kept none of: no page of its own, the read goes on
                # past its last key
                continue
            yield read.kept
            continue
        if depth is not None and depth > 1:
            # the step is done (its page came back short): the next statement reads the step below it, past the same
            # cursor (the short page's rows share the cursor's columns that step names)
            depth -= 1
            if reads.count(read.kept) > 0:
                yield read.kept
            continue
        yield read.kept
        return


@dataclass(frozen=True)
class _Pinned:
    """how a read whose set filter may pin its key's lead goes: the walk's ``(array type, values)`` when it walks the
    values one by one (YugabyteDB, a hashed lead), or the set's when its pages past the first each pin a window of
    the values (Postgres, :func:`_set_pages`)."""

    walk: tuple[str, Sequence[Any]] | None = None
    seek: tuple[str, Sequence[Any]] | None = None


#: a read no set filter pins the lead of: it pages as it always has
_UNPINNED: Final = _Pinned()


async def _pinned_lead(engine: _Engine, shape: _ReadShape, lead_array: str | None) -> _Pinned:
    """how a read goes whose ``where_any`` names the lead of a key of more than one column (any other read:
    :data:`_UNPINNED`).

    It walks when ``where_any`` names the lead of a key of more than one column, the lead is declared hashed
    (``lead_array``) and the L3 is YugabyteDB. Paged by the cursor there, ``lead = ANY(values)`` reads every row of
    every value on every page and sorts them across values (a hashed lead's buckets come in no order): three pages of
    33,528 rows scanned 33,528 rows each and sorted two on disk. Walked, each value's rows are one bucket read past the
    cursor on the rest of the key: every row scanned once, nothing sorted but a small group's rows. An ordered lead
    pages by the cursor; on Postgres each page past the first pins a window of the set's values and names its cursor
    by the row comparison alone, which Postgres seeks by (the module's "A hashed lead a set filter pins").

    :param engine: the read's L3, asked whether it is YugabyteDB only when a set filter pins the lead (once a
        reader: :func:`~threetears.core.backends.dialect.known_on_yugabyte`)
    :ptype engine: _Engine
    :param shape: the read
    :ptype shape: _ReadShape
    :param lead_array: the lead's array type when its declaration leaves it hashed
    :ptype lead_array: str | None
    :return: the walk, or the cursor's form
    :rtype: _Pinned
    """
    if len(shape.key) < 2 or not shape.where_any:
        return _UNPINNED
    pinned = shape.where_any.get(shape.key[0])
    if pinned is None:
        return _UNPINNED
    if not await engine.yugabyte():
        return _Pinned(seek=pinned)
    return _Pinned(walk=pinned) if lead_array is not None else _UNPINNED


async def _set_pages(
    reads: _DictReads | _ArrowReads,
    shape: _ReadShape,
    array: str,
    values: Sequence[Any],
    after: Sequence[Any] | None,
) -> AsyncGenerator[Any, None]:
    """a read whose set filter pins its key's ordered lead, on Postgres: the first page ``lead = ANY`` the whole set,
    each after it ``lead = ANY`` a window of the values not yet passed (the module's "A hashed lead a set filter
    pins").

    A set that fits a page is that one statement. Past it, the values are put in the database's order a page of them
    at a time, by statements over the values alone (:class:`_GivenLeads`, no table read), from the cursor's lead on;
    each later
    statement names the next window of them, sized by the rows a value held on the page before to about two pages,
    and at most :data:`_MOST_LEADS_A_SEEK` values, so its index scan stays the plan. Paged with the whole set instead,
    Postgres 16 plans a scan of the whole table once its estimate of the rows left falls to a few pages, and the
    rest of the set narrowed to the values not passed did no better (30,000 races, 6,001 values of two rows: 189,008
    rows scanned for 12,012 either way; 300 values a statement read the index, 400 the table). A window is paged by
    the row comparison alone, as long as it has rows; one starting past the cursor's value needs no cursor.

    :param reads: how a page is read
    :ptype reads: _DictReads | _ArrowReads
    :param shape: the read
    :ptype shape: _ReadShape
    :param array: the lead's SQL array type, as the set filter names it
    :ptype array: str
    :param values: the values the set filter pins the lead to
    :ptype values: Sequence[Any]
    :param after: the key the read starts past; the first row when None
    :ptype after: Sequence[Any] | None
    :return: the pages, as they are read; none empty but a read of no rows
    :rtype: AsyncGenerator[Any, None]
    """
    statement = shape.statement(row_seek=True)
    first = _first_rows(statement.page_size, shape_newest=statement.newest, first_rows=statement.first_rows)
    read = await reads.page(statement, None if after is None else tuple(after), first)
    kept = read.kept
    if not read.more or read.last is None:
        yield kept
        return
    lead = shape.key[0]
    quoted = shape.quote(lead)
    # read off the page before it is handed over: a reader may empty it (keyset_pages)
    cursor: tuple[Any, ...] = read.last
    held, filled = reads.leads(kept, lead), reads.count(kept)
    yield kept
    leads = _GivenLeads(reads, shape, array, values, cursor)
    # each window's statement pins the lead itself; the set filter naming it stays on the first statement alone
    windowed = replace(
        shape, where_any={column: held for column, held in (shape.where_any or {}).items() if column != lead} or None
    )
    while window := await leads.take(_window(held, filled, shape.page_size)):
        statement = windowed.statement(
            conditions=[Fragment(sql=f"{quoted} = ANY($1::{array})", params=(list(window),))], row_seek=True
        )
        async for page in _cursor_pages(reads, statement, cursor if window[0] == cursor[0] else None):
            counted = reads.count(page)
            if counted == 0:
                continue
            cursor = reads.last(page, shape.key)
            held, filled = reads.leads(page, lead), counted
            yield page


def _window(values: int, rows: int, page_size: int) -> int:
    """how many of a pinned set's values a statement past the first page names: as many as held about two pages of
    rows on the page before, at most :data:`_MOST_LEADS_A_SEEK`.

    :param values: the lead values the page before held
    :ptype values: int
    :param rows: its rows
    :ptype rows: int
    :param page_size: the rows a page keeps
    :ptype page_size: int
    :return: the window's values, from one to :data:`_MOST_LEADS_A_SEEK`
    :rtype: int
    """
    return max(1, min(-(-2 * values * page_size // max(rows, 1)), _MOST_LEADS_A_SEEK))


async def _hashed_lead(engine: _Engine, shape: _ReadShape, lead_array: str | None) -> str | None:
    """the lead's array type when a read walks its lead value by value: a lead named hashed, of a key of more than one
    column, that no filter pins, read from YugabyteDB; None when it pages by the cursor alone.

    :param engine: the read's L3, asked whether it is YugabyteDB only for a lead named hashed that no filter pins
    :ptype engine: _Engine
    :param shape: the read
    :ptype shape: _ReadShape
    :param lead_array: the lead's array type when its declaration leaves it hashed
    :ptype lead_array: str | None
    :return: the lead's array type, or None
    :rtype: str | None
    """
    if lead_array is None or len(shape.key) < 2:
        return None
    lead = shape.key[0]
    if lead in (shape.where or {}) or lead in (shape.where_any or {}):
        return None
    return lead_array if await engine.yugabyte() else None


async def _lead_walk(
    reads: _DictReads | _ArrowReads,
    shape: _ReadShape,
    lead_array: str,
    after: Sequence[Any] | None,
    *,
    given: Sequence[Any] | None = None,
) -> AsyncGenerator[Any, None]:
    """the read's rows in key order, a lead value's rows at a time (the module's "A hashed lead").

    The lead values come from ``SELECT DISTINCT`` in pages of the read's own size, in the database's order -- or,
    when a set filter pins the lead (``given``), are that filter's values put in the database's order a page
    at a time by statements over the values alone, never the table (:class:`_GivenLeads`); a value whose rows fill a page is read
    on its own, seeking the rest of the key inside its bucket; values whose rows are fewer go together, as many a
    statement as about fill one (``= ANY`` the values, ordered by the whole key). Past :data:`_MOST_LEADS` values the
    read goes on by the cursor alone, from the last key it took.

    :param reads: how a page is read
    :ptype reads: _DictReads | _ArrowReads
    :param shape: the read
    :ptype shape: _ReadShape
    :param lead_array: the lead's SQL array type
    :ptype lead_array: str
    :param after: the key the read starts past; the first row when None
    :ptype after: Sequence[Any] | None
    :param given: the values a set filter pins the lead to; None to read them from the table
    :ptype given: Sequence[Any] | None
    :return: the pages, none empty but a read of no rows
    :rtype: AsyncGenerator[Any, None]
    """
    lead, rest = shape.key[0], list(shape.key[1:])
    quoted = shape.quote(lead)
    leads: _LeadValues | _GivenLeads = (
        _LeadValues(reads, shape, after) if given is None else _GivenLeads(reads, shape, lead_array, given, after)
    )
    # each value's statement pins the lead itself; the set filter naming it stays on the read's own statements
    walk = (
        shape
        if given is None
        else replace(
            shape,
            where_any={column: held for column, held in (shape.where_any or {}).items() if column != lead} or None,
        )
    )
    group = 1
    walked = 0
    last_key: tuple[Any, ...] | None = None if after is None else tuple(after)
    handed = False
    # the rows a page asks for, carried from lead to lead: each lead's statement has the same columns, so the same
    # bytes a row
    ask = _Ask(_first_rows(shape.page_size, shape_newest=shape.newest, first_rows=shape.first_rows))
    while True:
        values = await leads.take(group)
        if not values:
            break
        if walked >= _MOST_LEADS:
            _logger.warning(
                "keyset: a hashed lead's walk took %d values of %s; the rest is read by the cursor", walked, lead
            )
            async for page in _cursor_pages(reads, shape.statement(), last_key, ask):
                yield page
            return
        starts_past = after is not None and walked == 0 and values[0] == after[0]
        if len(values) == 1:
            statement = walk.statement(
                key=rest,
                conditions=[Fragment(sql=f"{quoted} = {shape.placeholder(lead, 1)}", params=(values[0],))],
                # the lead is pinned to one value: the whole key orders the newest read as the rest pages it
                newest_order=shape.key,
            )
            cursor: Sequence[Any] | None = tuple(after[1:]) if after is not None and starts_past else None
        else:
            statement = walk.statement(
                conditions=[Fragment(sql=f"{quoted} = ANY($1::{lead_array})", params=(list(values),))]
            )
            cursor = tuple(after) if after is not None and starts_past else None
        took = 0
        async for page in _cursor_pages(reads, statement, cursor, ask):
            counted = reads.count(page)
            if counted == 0:
                continue
            took += counted
            last_key = (values[0], *reads.last(page, rest)) if len(values) == 1 else reads.last(page, shape.key)
            handed = True
            yield page
        walked += len(values)
        # grouped by the rows a page now holds (the cap-sized ask on a byte-capped rail), not page_size
        group = _next_group(len(values), took, ask.rows)
    if not handed:
        # no rows: the one empty page a read of none hands over
        async for page in _cursor_pages(reads, shape.statement(), None if after is None else tuple(after)):
            yield page


def _next_group(values: int, rows: int, page_size: int) -> int:
    """how many lead values the next statement names: as many as fill :data:`_BUDGET_SHARE` of a page at the rows a
    value held.

    :param values: the values the last statement named
    :ptype values: int
    :param rows: the rows they held
    :ptype rows: int
    :param page_size: the rows a page keeps
    :ptype page_size: int
    :return: the next group's values, from one to :data:`_MOST_LEADS_A_STATEMENT`, at most four times the last
    :rtype: int
    """
    if rows >= page_size:
        return 1
    # sized to a share of the page, as a byte-sized page is: values vary in their rows
    fitting = int(values * page_size * _BUDGET_SHARE / max(rows, 1))
    return max(1, min(fitting, values * 4, _MOST_LEADS_A_STATEMENT))


class _LeadValues:
    """a read's lead values in the database's order, read ``SELECT DISTINCT`` a page at a time as they are taken."""

    def __init__(self, reads: _DictReads | _ArrowReads, shape: _ReadShape, after: Sequence[Any] | None) -> None:
        self._reads = reads
        self._shape = shape
        #: the values read and not yet taken, a page at most; replaced whole
        self._held: tuple[Any, ...] = ()
        self._ended = False
        self._past: Any = None if after is None else after[0]
        self._first = after is not None

    async def take(self, count: int) -> list[Any]:
        """the next ``count`` values (fewer at the end; none once every value is taken).

        :param count: how many
        :ptype count: int
        :return: the values
        :rtype: list[Any]
        """
        while len(self._held) < count and not self._ended:
            await self._read()
        taken, self._held = self._held[:count], self._held[count:]
        return list(taken)

    async def _read(self) -> None:
        shape = self._shape
        lead = shape.key[0]
        quoted = shape.quote(lead)
        # every version's lead, newest or not: a guarded inner is no index's own read, so YugabyteDB could no longer
        # answer the DISTINCT from the bucket heads and would read the table whole. A lead whose rows are all older
        # versions or gone reads as an empty page of its own
        statement = shape.statement(newest=False)
        inner, params = statement.filtered()
        clause = ""
        if self._past is not None:
            params.append(self._past)
            clause = f" WHERE {quoted} {'>=' if self._first else '>'} {shape.placeholder(lead, len(params))}"
        query = (
            f"SELECT DISTINCT {quoted} FROM ({inner}) AS {shape.quote('_leads')}{clause} "  # noqa: S608 - trusted
            f"ORDER BY {quoted} LIMIT {shape.page_size}"
        )
        values = await self._reads.values(query, params, lead)
        self._held = (*self._held, *values)
        self._ended = len(values) < shape.page_size
        if values:
            self._past = values[-1]
            self._first = False


class _GivenLeads:
    """the values a set filter pins a read's lead to, in the database's order, read a page of them at a time by a
    statement over the values alone (``unnest``, no table read; ``ORDER BY ... LIMIT`` the read's page size past the
    last value taken, so no statement sorts more than a page of them); from the cursor's lead value on when the read
    resumes."""

    def __init__(
        self,
        reads: _DictReads | _ArrowReads,
        shape: _ReadShape,
        array: str,
        values: Sequence[Any],
        after: Sequence[Any] | None,
    ) -> None:
        self._reads = reads
        self._shape = shape
        self._array = array
        self._values = list(values)
        #: the values read and not yet taken, a page at most; replaced whole
        self._held: tuple[Any, ...] = ()
        self._ended = not self._values
        self._past: Any = None if after is None else after[0]
        self._first = after is not None

    async def take(self, count: int) -> list[Any]:
        """the next ``count`` values (fewer at the end; none once every value is taken).

        :param count: how many
        :ptype count: int
        :return: the values
        :rtype: list[Any]
        """
        while len(self._held) < count and not self._ended:
            await self._read()
        taken, self._held = self._held[:count], self._held[count:]
        return list(taken)

    async def _read(self) -> None:
        """the next page of the distinct non-NULL values (``= ANY`` never matches a NULL), in the database's order of
        the lead's type."""
        shape = self._shape
        lead = shape.key[0]
        quoted = shape.quote(lead)
        params: list[Any] = [self._values]
        clause = ""
        if self._past is not None:
            params.append(self._past)
            clause = f" AND {quoted} {'>=' if self._first else '>'} {shape.placeholder(lead, 2)}"
        query = (
            f"SELECT DISTINCT {quoted} FROM unnest($1::{self._array}) AS {shape.quote('_leads')}({quoted}) "
            f"WHERE {quoted} IS NOT NULL{clause} ORDER BY {quoted} LIMIT {shape.page_size}"
        )
        values = await self._reads.values(query, params, lead)
        self._held = (*self._held, *values)
        self._ended = len(values) < shape.page_size
        if values:
            self._past = values[-1]
            self._first = False


class _KeysetStatement:
    """the statements one keyset read sends: the first page's, and each next page's past a cursor.

    One builder for :func:`keyset_pages` and :func:`keyset_arrow_pages`, so the two step, stop and spell a
    statement alike.
    """

    def __init__(
        self,
        select_from: str,
        key: Sequence[str],
        *,
        where: Mapping[str, Any] | None,
        where_any: Mapping[str, tuple[str, Sequence[Any]]] | None,
        page_size: int,
        quote: Callable[[str], str],
        mark: Callable[[str, int], str] | None,
        conditions: Sequence[Fragment] = (),
        row_seek: bool = False,
        newest: _Newest | None = None,
        newest_order: Sequence[str] | None = None,
        first_rows: int | None = None,
    ) -> None:
        if page_size < 1:
            raise ValueError(f"a keyset page keeps at least one row, got {page_size}")
        self._select_from = select_from
        self._key = list(key)
        #: the order a versioned page's newest read cuts its keys by: the read's whole key. A hashed lead's walk pages
        #: one lead value at a time on the key past the lead (``key``), the lead pinned by its own condition; its newest
        #: read must still name every key column (``newest_relation`` refuses less), and with the lead pinned to one
        #: value the whole key orders its rows as the rest does. WHY: the walk passed the rest alone, and every rebuild
        #: of a full from an L3 holding rows failed on YugabyteDB (replay of 2026-11-03, run 2026-11-27: "a newest read
        #: of 'latest_results_candidates_by_id' orders by its key ... not (...)", retried every second)
        self._newest_order = list(key) if newest_order is None else [*newest_order]
        self._order = ", ".join(quote(column) for column in key)
        self._page_size = page_size
        self._newest = newest
        #: the columns the equality filters pin (to a value: a NULL pin names no key column's place)
        self._pinned = frozenset(column for column, value in (where or {}).items() if value is not None)
        self._filters, self._values = equality_conditions(where, first=1, quote=quote)
        #: each filter on its own, as a versioned page judges it inside its newest relation or after (VersionedTable.judged_within)
        #: (the equality filters one a column: "col" = $n or "col" IS NULL, joined by AND)
        self._parts: list[str] = self._filters.split(" AND ") if self._filters else []
        for column, (array, values) in (where_any or {}).items():
            condition = f"{quote(column)} = ANY(${len(self._values) + 1}::{array})"
            self._filters = f"{self._filters} AND {condition}" if self._filters else condition
            self._parts.append(condition)
            self._values.append(list(values))
        for fragment in conditions:
            condition = narrowing(fragment, len(self._values))
            self._filters = f"{self._filters} AND {condition}" if self._filters else condition
            self._parts.append(f"({condition})")
            self._values += list(fragment.params)
        self._mark = mark
        self._quoted = [quote(column) for column in key]
        self._row_seek = row_seek
        self._first_rows = first_rows

    def _past(self, before: int, skip: int = 0, *, row_seek: bool = False) -> str:
        """the condition naming the rows past the cursor, its values the parameters after the first ``before``.

        The leading bound, the row comparison and its expansion (the module's "How a page steps past its
        cursor"): the same rows, said so that Postgres and YugabyteDB each seek by one of them. A statement built
        ``row_seek`` (a set-pinned lead read on Postgres) names only the row comparison.

        :param before: how many parameters the filters bind
        :ptype before: int
        :param skip: the leading key columns the filters pin by equality, left out of the comparison (their cursor
            values are not bound)
        :ptype skip: int
        :param row_seek: name only the row comparison, as a statement built ``row_seek`` does (a versioned page on
            PostgreSQL, :func:`_known`)
        :ptype row_seek: bool
        :return: the condition
        :rtype: str
        """
        key, quoted = self._key[skip:], self._quoted[skip:]
        marks = [
            self._mark(column, before + index) if self._mark is not None else f"${before + index}"
            for index, column in enumerate(key, start=1)
        ]
        row = f"({', '.join(quoted)}) > ({', '.join(marks)})"
        if len(key) == 1 or self._row_seek or row_seek:
            return row if len(key) > 1 or not skip else f"{quoted[0]} > {marks[0]}"
        expanded = f"{quoted[-1]} > {marks[-1]}"
        for column, mark in zip(reversed(quoted[:-1]), reversed(marks[:-1]), strict=True):
            expanded = f"{column} > {mark} OR ({column} = {mark} AND ({expanded}))"
        return f"{quoted[0]} >= {marks[0]} AND {row} AND ({expanded})"

    def _stepped(self, before: int, skip: int, depth: int) -> str:
        """the condition naming one step of the rows past the cursor on YugabyteDB, its values the parameters after the
        first ``before``: the ``depth`` key columns after the ``skip`` the filters pin, all but the last equal to the
        cursor's and the last past it (``c1 = $1 AND c2 = $2 AND c3 > $3``; at depth one ``c1 > $1``).

        The steps from the deepest (every column past ``skip``) to depth one name, between them, every row past the
        cursor, each once and in key order: a page reads one step, and a step its page leaves short is done, so the next
        statement names the step below it (:func:`_cursor_pages`). Each is an equality prefix and one range, which
        YugabyteDB seeks inside a hashed bucket and stops at the page's ``LIMIT``. WHY not the three forms
        (:meth:`_past`): YugabyteDB seeks them by the leading bound alone and filters the rest, so each page reads its
        leading value's rows again from their start (``test_fill_reads_each_row_once_at_2m_rows``, 2026-12-20: a state
        of 100,000 rows, ten groups of 10,000, 999 rows a page, read as 645,050 rows; stepped, the change-cost numbers
        in ``test_keyset_stepped_cursor_live``).

        :param before: how many parameters the filters bind
        :ptype before: int
        :param skip: the leading key columns the filters pin by equality, left out (:meth:`_pinned_lead`)
        :ptype skip: int
        :param depth: the key columns past ``skip`` this step names, from one to all of them
        :ptype depth: int
        :return: the condition
        :rtype: str
        """
        key, quoted = self._key[skip : skip + depth], self._quoted[skip : skip + depth]
        marks = [
            self._mark(column, before + index) if self._mark is not None else f"${before + index}"
            for index, column in enumerate(key, start=1)
        ]
        # the shape's one builder, a listing's legs' too: a key column is never NULL, so one range and ties by equality
        (step,) = seek_legs_at(
            len(quoted) - 1,
            lambda index: f"{quoted[index]} = {marks[index]}",
            lambda index: [f"{quoted[index]} > {marks[index]}"],
        )
        return step

    def steps(self) -> int:
        """the steps a cursor past this statement's key takes on YugabyteDB (:meth:`_stepped`): one a key column past
        those the equality filters pin; none for a statement named by the row comparison alone (``row_seek``, a
        Postgres form) or a one-column key, whose cursor is one comparison either way."""
        if len(self._key) < 2 or self._row_seek:
            return 0
        return len(self._key) - self._pinned_lead()

    def _pinned_lead(self) -> int:
        """how many leading key columns the equality filters pin, at most all but the last."""
        pinned = 0
        for column in self._key[:-1]:
            if column not in self._pinned:
                break
            pinned += 1
        return pinned

    @property
    def key(self) -> list[str]:
        """the columns this statement pages on."""
        return self._key

    @property
    def page_size(self) -> int:
        """the rows a page keeps."""
        return self._page_size

    @property
    def newest(self) -> _Newest | None:
        """the versioned table whose newest versions each page reads; None for a plain read."""
        return self._newest

    @property
    def first_rows(self) -> int | None:
        """the rows the read's caller asked its first page for; None for the read's own start."""
        return self._first_rows

    def filtered(self) -> tuple[str, list[Any]]:
        """``select_from`` within the read's filters, with no order, cursor or limit, and its parameters.

        :return: the statement, then its parameters
        :rtype: tuple[str, list[Any]]
        """
        where_sql = f" WHERE {self._filters}" if self._filters else ""
        return f"{self._select_from}{where_sql}", list(self._values)

    def page(
        self, cursor: Sequence[Any] | None, *, rows: int | None = None, depth: int | None = None
    ) -> tuple[Any, ...]:
        """the statement and parameters of the page after ``cursor`` (the first page for None).

        :param cursor: the last kept row's key, or None
        :ptype cursor: Sequence[Any] | None
        :param rows: the rows the page keeps; its ``page_size`` when None. It asks for one more
        :ptype rows: int | None
        :param depth: the step past the cursor the page reads, on YugabyteDB (:meth:`_stepped`, from :meth:`steps`
            down to one); None for the cursor's one form (:meth:`_past`)
        :ptype depth: int | None
        :return: the statement, then its parameters
        :rtype: tuple[Any, ...]
        """
        limit = (self._page_size if rows is None else rows) + 1
        if self._newest is not None:
            return self._newest_page(self._newest, cursor, limit, depth)
        conditions = [self._filters] if self._filters else []
        params = list(self._values)
        if cursor is not None and depth is not None:
            skip = self._pinned_lead()
            conditions.append(self._stepped(len(self._values), skip, depth))
            params += list(cursor)[skip : skip + depth]
        elif cursor is not None and (skip := self._pinned_lead()):
            # an equality pin covers the lead (Postgres; YugabyteDB steps): the row comparison over the columns past
            # it alone, as _newest_page sends. WHY: with the pinned lead inside the comparison (and the three forms'
            # bound and expansion) Postgres 16 estimated a third of the rows left and read the rest of the state with a
            # bitmap scan and a sort each page (test_keyset_stepped_cursor_live, a 6,000-row state, page 2: 5,001 rows
            # read for 1,000, 16,021 in all); past the pin it is an ordered index scan stopping at the LIMIT (1,000
            # rows read for 1,000 at 6,000 and at 30,000; EXPLAIN ANALYZE, 2026-12-20)
            conditions.append(self._past(len(self._values), skip, row_seek=True))
            params += list(cursor)[skip:]
        elif cursor is not None:
            conditions.append(self._past(len(self._values)))
            params += list(cursor)
        where_sql = f" WHERE {' AND '.join(conditions)}" if conditions else ""
        return (f"{self._select_from}{where_sql} ORDER BY {self._order} LIMIT {limit}", *params)

    def _newest_page(
        self, newest: _Newest, cursor: Sequence[Any] | None, limit: int, depth: int | None = None
    ) -> tuple[Any, ...]:
        """a versioned table's page: ``DISTINCT ON (key...) ... ORDER BY key..., epoch DESC LIMIT <limit>`` over the
        page's key range (the filters on the key alone and the cursor inside, so each version of the range is read
        once and the read stops at its ``limit``-th key), every key read answered with whether the page keeps it
        (:data:`_KEPT`: its newest version live, the filters past the key holding of it) and the versions read through
        it (:data:`~threetears.interfaces.keyed.keys.NEWEST_READ`), so the page steps past the last key read, kept or
        not, and the next asks for as many keys as hold the read's budget. The table's reset floor is the one the read
        knows (``newest.floor``), named as a number.

        Rows read a page (measured 2026-12-13, ``test_keep_record_live``: one state's 1,800 decisions of one table, one
        version a key, 999 keys a page): PostgreSQL 16 read 1,800 + 801 rows, YugabyteDB 2026.1 1,800 + 840, for
        1,800. PostgreSQL judged the floor read inside the statement to keep a third of the prefix, under the page's
        ``LIMIT``, so it read and sorted the whole prefix each page (a bitmap scan, then a sort); named as a number it
        walks the key in order and stops at the page (index scan, incremental sort): 1,025 + 801. YugabyteDB walked the
        key in order but counted each key's versions whole, which needs the next key's first row, one row past the
        ``LIMIT``, and that row cost a storage request of up to ``yb_fetch_row_limit`` rows; counted running it reads
        no row past the page: 1,000 + 840 (the 39 the cursor's leading value the page before had read). At 200 keys a
        page both stay a page's rows a statement, PostgreSQL by the row comparison alone past the cursor
        (:func:`_known`): 2,017 and 2,124 rows in all for 1,800 (before: 3,160 on PostgreSQL, its last pages reading
        the whole rest of the prefix each).

        :param newest: the read's newest form
        :ptype newest: _Newest
        :param cursor: the last key read, or None
        :ptype cursor: Sequence[Any] | None
        :param limit: the keys it reads (one past the page)
        :ptype limit: int
        :param depth: the step past the cursor it reads on YugabyteDB (:meth:`_stepped`); None for the cursor's one
            form
        :ptype depth: int | None
        :return: the statement, then its parameters
        :rtype: tuple[Any, ...]
        """
        inside = [part for part in self._parts if newest.table.judged_within(part)]
        outside = [part for part in self._parts if part not in inside]
        params = list(self._values)
        if cursor is not None:
            # the cursor past the leading key columns the filters pin: YugabyteDB seeks by a comparison of the columns
            # after a pinned (hashed) lead, and takes one naming the lead too as a filter over the whole state, read
            # again from its start each page (20,000 versions read as 50,941 in 4 pages, 2026-11-25)
            skip = self._pinned_lead()
            if depth is not None:
                inside.append(self._stepped(len(self._values), skip, depth))
                params += list(cursor)[skip : skip + depth]
            else:
                inside.append(self._past(len(self._values), skip, row_seek=newest.row_seek))
                params += list(cursor)[skip:]
        # the page's own order cuts its keys, the order its cursor steps in: the key's alone skipped keys of a read
        # paging in another (newest_relation's order)
        relation = newest_relation(
            newest.table,
            newest.read_as,
            within=inside,
            limit=str(limit),
            running=True,
            flagged=True,
            order=self._newest_order,
            floor=newest.floor,
        )
        kept = " AND ".join([quote_identifier(NEWEST_LIVE), *outside])
        return (
            f"SELECT {newest.projection}, ({kept}) AS {quote_identifier(_KEPT)}, {quote_identifier(NEWEST_READ)} "
            f"FROM ({relation}) AS {newest.alias} ORDER BY {self._order}",
            *params,
        )
