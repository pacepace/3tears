"""Reading an L3 table's rows by key, a page at a time, for a copy of it in L1.

The L3 rail answers at most a thousand rows a statement and does not say when it cut, so a read that did not page
would be silently short. :func:`read_l3_rows`, :func:`l3_row_pages` and :func:`read_l3_arrow` page by the table's
key, narrowed by the rows' own key prefix (``where``, ``where_any``): a copy reads the rows a change names, never
the whole table. :func:`rail_arrow_types` says how the rail answers each column as Arrow.

:class:`Unsettled` is a writer's record while a write is in progress (``ScopeEpochs.settled``), and
:class:`IncompleteCopyError` what a reader of a copy not known to hold its rows is told. A copy follows its table's
changes by key (:mod:`~threetears.core.collections.copy_follower`); the whole-table copies this module once built,
read and fingerprinted whole on every refresh, are gone.

:func:`committed_bounds` and :func:`unscoped_bound` read an :class:`Unsettled` for the copy that applies finished loads
under a write (design "the copy applies finished loads under a write"): the newest write version whose change file of a
scope is finished, so a copy may apply it while the next load still writes that scope.
"""

from __future__ import annotations

from collections.abc import AsyncGenerator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final

from threetears.observe import get_logger

from threetears.core.backends.protocol import L3_RAIL_ROW_CAP
from threetears.core.collections.schema_backed import rail_arrow_types
from threetears.core.ddl.row_epoch import LANE_MARK_SEPARATOR, LANE_PREFIX
from threetears.core.frozen_state import frozen
from threetears.core.keyset import keyset_arrow_pages, keyset_pages, read_keyset_pages
from threetears.core.sql_fragments import equality_conditions, quote_identifier

try:
    import pyarrow as pa

    _PYARROW = True
except ImportError:  # NOSILENT: the snapshot extra is optional; the Arrow reads refuse without it, saying so
    _PYARROW = False

if TYPE_CHECKING:
    from threetears.core.backends.protocol import L3Reader

__all__ = [
    "DEFAULT_PAGE_SIZE",
    "IncompleteCopyError",
    "Unsettled",
    "committed_bounds",
    "l3_row_pages",
    "rail_arrow_types",
    "read_l3_arrow",
    "read_l3_rows",
    "unscoped_bound",
]

log = get_logger(__name__)

#: rows per page: one under the L3 rail's cap, so a page asks for the row that says more follow
DEFAULT_PAGE_SIZE: Final = L3_RAIL_ROW_CAP - 1


class IncompleteCopyError(RuntimeError):
    """the L1 copy is not proven to hold every row of its table, so nothing may read it."""


def _filtered(where: Mapping[str, Any] | None, first: int) -> tuple[str, list[Any]]:
    """the conditions keeping only ``where``'s rows, their placeholders numbered from ``first``.

    :param where: equality filters, column -> value; columns are TRUSTED identifiers
    :ptype where: Mapping[str, Any] | None
    :param first: the first placeholder's number
    :ptype first: int
    :return: the conditions joined by ``AND`` (empty without filters), and their values
    :rtype: tuple[str, list[Any]]
    """
    return equality_conditions(where, first=first)


def _select_from(table: str, columns: Sequence[str]) -> str:
    """``SELECT <columns> FROM <table>``, quoted: what a whole-table read pages over.

    :param table: the table, a TRUSTED identifier
    :ptype table: str
    :param columns: the columns, TRUSTED identifiers
    :ptype columns: Sequence[str]
    :return: the statement's head
    :rtype: str
    """
    selected = ", ".join(quote_identifier(c) for c in columns)
    return f"SELECT {selected} FROM {quote_identifier(table)}"  # noqa: S608 - trusted identifiers


async def read_l3_rows(
    l3: L3Reader,
    table: str,
    columns: Sequence[str],
    key: Sequence[str],
    *,
    where: Mapping[str, Any] | None = None,
    where_any: Mapping[str, tuple[str, Sequence[Any]]] | None = None,
    page_size: int = DEFAULT_PAGE_SIZE,
    lead_array: str | None = None,
) -> list[dict[str, Any]]:
    """every row of an L3 table (or the part ``where`` and ``where_any`` name), in key order, a page at a time.

    The L3 rail answers at most :data:`~threetears.core.backends.protocol.L3_RAIL_ROW_CAP` rows a
    statement and does not say when it cut, so a read that did not page would be silently short:
    this pages through :func:`~threetears.core.keyset.read_keyset_pages`, asking for one row more
    than a page until a page comes back without it.

    **Page in the order an index answers.** Each page is ``ORDER BY`` ``key``. Given the primary key for
    a read filtered on other columns, every page reads and sorts every row the filters leave. A filtered
    read passes :meth:`TableSchema.keyset_order
    <threetears.core.collections.schema_backed.TableSchema.keyset_order>` of its equality-filtered
    columns, the order of the declared index they lead (with the primary key as that index's tail), and
    each page reads about its own rows (:mod:`threetears.core.keyset`).

    :param l3: the L3 backend
    :ptype l3: L3Reader
    :param table: the table, a TRUSTED identifier
    :ptype table: str
    :param columns: the columns to read, TRUSTED identifiers
    :ptype columns: Sequence[str]
    :param key: the columns to page on, TRUSTED identifiers; unique among the rows read, so paging steps past
        no row: the table's key, or ``TableSchema.keyset_order`` of the filtered columns
    :ptype key: Sequence[str]
    :param where: equality filters naming the rows; every row when None
    :ptype where: Mapping[str, Any] | None
    :param where_any: set filters beside them, column -> (its array type, the values it may hold), each
        ``"column" = ANY($n::<array type>)`` with every value bound at once (:func:`~threetears.core.keyset.read_keyset_pages`)
    :ptype where_any: Mapping[str, tuple[str, Sequence[Any]]] | None
    :param page_size: rows per page; under the rail's cap
    :ptype page_size: int
    :param lead_array: the SQL array type of ``key``'s first column, named when the table's declaration leaves it
        hashed on YugabyteDB (:func:`~threetears.core.keyset.keyset_pages`); None pages by the cursor alone
    :ptype lead_array: str | None
    :return: the rows
    :rtype: list[dict[str, Any]]
    :raises ValueError: when ``page_size`` is under one
    """
    read = await read_keyset_pages(
        l3,
        _select_from(table, columns),
        key,
        where=where,
        where_any=where_any,
        page_size=page_size,
        lead_array=lead_array,
        table=table,
    )
    return read.rows


def l3_row_pages(
    l3: L3Reader,
    table: str,
    columns: Sequence[str],
    key: Sequence[str],
    *,
    where: Mapping[str, Any] | None = None,
    page_size: int = DEFAULT_PAGE_SIZE,
    lead_array: str | None = None,
) -> AsyncGenerator[list[dict[str, Any]], None]:
    """the rows :func:`read_l3_rows` reads, handed over a page at a time as each is read.

    For a reader that must not hold every row at once: it keeps what
    it needs of each page before the next is asked for. The same statements as :func:`read_l3_rows`,
    in the same order; the last page may be empty.

    :param l3: the L3 backend
    :ptype l3: L3Reader
    :param table: the table, a TRUSTED identifier
    :ptype table: str
    :param columns: the columns to read, TRUSTED identifiers
    :ptype columns: Sequence[str]
    :param key: the table's key, TRUSTED identifiers; unique, so paging steps past no row
    :ptype key: Sequence[str]
    :param where: equality filters naming the rows; every row when None
    :ptype where: Mapping[str, Any] | None
    :param page_size: rows per page; under the rail's cap
    :ptype page_size: int
    :param lead_array: the SQL array type of ``key``'s first column, named when the table's declaration leaves it
        hashed on YugabyteDB (:func:`~threetears.core.keyset.keyset_pages`); None pages by the cursor alone
    :ptype lead_array: str | None
    :return: the pages, in key order
    :rtype: AsyncGenerator[list[dict[str, Any]], None]
    :raises ValueError: when ``page_size`` is under one (at the first page)
    """
    return keyset_pages(
        l3, _select_from(table, columns), key, where=where, page_size=page_size, lead_array=lead_array, table=table
    )


async def read_l3_arrow(
    l3: Any,
    table: str,
    columns: Sequence[Any],
    key: Sequence[str],
    *,
    where: Mapping[str, Any] | None = None,
    where_any: Mapping[str, tuple[str, Sequence[Any]]] | None = None,
    page_size: int = DEFAULT_PAGE_SIZE,
    lead_array: str | None = None,
) -> Any:
    """:func:`read_l3_rows` as one Arrow table: the same statements, a page at a time, the rows never Python objects.

    For a reader that hands the rows on as columns (a worker process, a DuckDB table): each page is parsed by
    Arrow from the rail's reply, off the interpreter lock (:meth:`~threetears.core.backends.nats_proxy.NatsProxyL3Backend.fetch_arrow`),
    and the pages are joined without a copy. ``read_l3_arrow(...).to_pylist()`` equals :func:`read_l3_rows`'s rows
    on the rail. Any other L3's dict rows are made the same table, value by value
    (:func:`~threetears.core.backends.arrow_reply.rail_arrow_table`). Needs ``pyarrow``.

    :param l3: the L3 backend: the rail's proxy, or anything with ``fetch``
    :ptype l3: Any
    :param table: the table, a TRUSTED identifier
    :ptype table: str
    :param columns: the columns to read, each with ``name`` and ``column_type``, TRUSTED identifiers (:func:`rail_arrow_types`)
    :ptype columns: Sequence[Column]
    :param key: the table's key, TRUSTED identifiers; unique, so paging steps past no row
    :ptype key: Sequence[str]
    :param where: equality filters naming the rows; every row when None
    :ptype where: Mapping[str, Any] | None
    :param where_any: set filters beside them, column -> (its array type, the values it may hold), each
        ``"column" = ANY($n::<array type>)`` with every value bound at once (:func:`~threetears.core.keyset.read_keyset_pages`)
    :ptype where_any: Mapping[str, tuple[str, Sequence[Any]]] | None
    :param page_size: rows per page; under the rail's cap
    :ptype page_size: int
    :param lead_array: the SQL array type of ``key``'s first column, named when the table's declaration leaves it
        hashed on YugabyteDB (:func:`~threetears.core.keyset.keyset_pages`); None pages by the cursor alone
    :ptype lead_array: str | None
    :return: the rows, in key order
    :rtype: pyarrow.Table
    :raises ValueError: when ``page_size`` is under one, or a column has no rail Arrow type
    """
    pages = [
        page
        async for page in _l3_arrow_pages(
            l3, table, columns, key, where=where, where_any=where_any, page_size=page_size, lead_array=lead_array
        )
    ]
    return pa.concat_tables(pages)


def _l3_arrow_pages(
    l3: Any,
    table: str,
    columns: Sequence[Any],
    key: Sequence[str],
    *,
    where: Mapping[str, Any] | None = None,
    where_any: Mapping[str, tuple[str, Sequence[Any]]] | None = None,
    page_size: int = DEFAULT_PAGE_SIZE,
    lead_array: str | None = None,
) -> AsyncGenerator[Any, None]:
    """the pages :func:`read_l3_arrow` reads, handed over as each is read: :func:`l3_row_pages` as Arrow tables.

    :param l3: the L3 backend: the rail's proxy, or anything with ``fetch``
    :ptype l3: Any
    :param table: the table, a TRUSTED identifier
    :ptype table: str
    :param columns: the columns to read, each with ``name`` and ``column_type``
    :ptype columns: Sequence[Column]
    :param key: the table's key, TRUSTED identifiers
    :ptype key: Sequence[str]
    :param where: equality filters naming the rows; every row when None
    :ptype where: Mapping[str, Any] | None
    :param where_any: set filters beside them, column -> (its array type, the values it may hold), each
        ``"column" = ANY($n::<array type>)`` with every value bound at once (:func:`~threetears.core.keyset.read_keyset_pages`)
    :ptype where_any: Mapping[str, tuple[str, Sequence[Any]]] | None
    :param page_size: rows per page; under the rail's cap
    :ptype page_size: int
    :param lead_array: the SQL array type of ``key``'s first column, named when the table's declaration leaves it
        hashed on YugabyteDB (:func:`~threetears.core.keyset.keyset_pages`); None pages by the cursor alone
    :ptype lead_array: str | None
    :return: the pages, in key order, each a ``pyarrow.Table``; the last may be empty
    :rtype: AsyncGenerator[pyarrow.Table, None]
    :raises ValueError: when a column has no rail Arrow type
    """
    types = rail_arrow_types(columns)
    return keyset_arrow_pages(
        l3,
        _select_from(table, list(types)),
        key,
        types=types,
        where=where,
        where_any=where_any,
        page_size=page_size,
        lead_array=lead_array,
        table=table,
    )


@dataclass(frozen=True)
class Unsettled:
    """the writer's record while a write is in progress: no stamp to build against, and why.

    A writer that records the parts of the data its write has touched names them, with every part's
    version as last committed: a reader may then read a part the write has not touched, and keep what it
    read only when that part is still untouched, at the same version, once it has read it.

    The rows holding each part pending, each lane's own commit epochs and the writes in progress come with it, so a
    reader can tell which writes have finished a part the write in progress holds (:func:`committed_bounds`,
    :func:`unscoped_bound`): all of them are rows the writer's record was read from, kept rather than dropped.

    :ivar reason: what the writer says of the write (which one, how long it has run)
    :ivar epochs: each part's version as last committed, when the writer records touches; ``None`` when it does not
    :ivar pending: the parts the write in progress has touched (its rows there may be committed part way)
    :ivar version: the last committed write's version, when the writer names it
    :ivar holders: every row holding a part pending, by its key, its ``pending``: a part's own row, or a lane's mark
        ``*lane:<name>|<part>`` (``ScopeEpochs``' "Lanes"); a negative ``pending`` is a withhold, the version negated
    :ivar lane_epochs: each lane row's epoch, by its key: a mark's is its lane's last commit epoch of the part it names,
        a lane's record ``*lane:<name>`` its lane's last commit epoch (0 before its first)
    :ivar writes: each write in progress, by lane (None the default lane's): its version
    :ivar laned: whether the writer's table records lanes
    :ivar withheld: of ``pending``, the parts only withheld: every row holding the part withholds it (a write that died
        part way, or a commit, withheld it) and no write has touched it since (``ScopeEpochs``' ``EpochSnapshot.withheld``)
    """

    reason: str
    epochs: Mapping[str, int] | None = None
    pending: frozenset[str] = frozenset()
    #: the last committed write's version, when the writer's record names it
    version: int | None = None
    holders: Mapping[str, int] = field(default_factory=frozen)
    lane_epochs: Mapping[str, int] = field(default_factory=frozen)
    writes: Mapping[str | None, int] = field(default_factory=frozen)
    laned: bool = False
    withheld: frozenset[str] = frozenset()


def _held_part(key: str) -> tuple[str, bool]:
    """the part a pending row holds, and whether the row is a lane's mark (else the part's own row).

    :param key: the row's key: a part, or a lane's mark ``*lane:<name>|<part>``
    :ptype key: str
    :return: (the part, whether a mark)
    :rtype: tuple[str, bool]
    """
    if key.startswith(LANE_PREFIX):
        _, mark, part = key.removeprefix(LANE_PREFIX).partition(LANE_MARK_SEPARATOR)
        if mark:
            return part, True
    return key, False


def committed_bounds(stamp: Unsettled) -> Any:
    """each part's committed bound under a write in progress: the newest write version whose change of the part has
    finished, so a copy may apply a change file of version ``V`` for part ``S`` exactly when ``V <= bound(S)``.

    The copy applies finished loads under a write (design "the copy applies finished loads under a write", 2.1)::

        bound(S) = min(epochs[S], for every row holding S pending: min(that row's own commit epoch, |pending| - 1))

    where a lane's mark's own commit epoch is its lane's last commit of ``S`` (:attr:`Unsettled.lane_epochs`) and a part's
    own row's is ``epochs[S]``. WHY each lane's own commit epoch, never the part's newest epoch: with lanes, another
    lane's commit moves ``epochs[S]`` past a write still running on ``S`` (reports' AP lane commits a state while its
    LSF lane's next load writes it), so the part's epoch would pass the running write's half-written file. The lane's
    own last commit of ``S`` came before that write began (a commit of the lane after its begin is its own, or fenced),
    so the running write, and any of the lane's writes it superseded, stay above the bound. ``|pending| - 1`` keeps
    below a withheld version (a commit's withhold, an abandoned write begun withheld, a late load) the same way.

    No version applies (the bound null: today's rule, the part waits for the commit that moves it) where a part's own
    row is pending in a table that records lanes (a default-lane write beside lanes commits at an epoch not its own),
    or where a part is pending and no row the stamp names holds it. A stamp naming no parts (``epochs`` None) answers
    no part: a part absent from the answer has no version that applies.

    Valid only for change files whose record was heard before the stamp was read: a transaction touches its parts in
    the transaction that writes its rows, so only then does the stamp hold every write that wrote the file. Pure:
    reads nothing, the stamp alone. Needs ``pyarrow``.

    :param stamp: the writer's record while a write is in progress
    :ptype stamp: Unsettled
    :return: one row a part, in part order: ``scope`` (string), ``bound`` (int64, null where no version applies)
    :rtype: pyarrow.Table
    """
    if stamp.epochs is None:
        return pa.table({"scope": pa.array([], pa.string()), "bound": pa.array([], pa.int64())})
    # function-local, one entry a part (a state), handed back as Arrow columns
    bounds: dict[str, int] = dict(stamp.epochs)
    held: set[str] = set()
    nothing: set[str] = set()
    for key, pending in stamp.holders.items():
        part, mark = _held_part(key)
        held.add(part)
        if not mark and stamp.laned:
            nothing.add(part)
            continue
        # a part only touched has no epoch yet: 0, so no version of it applies
        own = stamp.lane_epochs.get(key, 0) if mark else stamp.epochs.get(part, 0)
        bounds[part] = min(bounds.get(part, 0), own, abs(pending) - 1)
    # a part the stamp says is pending with no row holding it: nothing tells which writes finished it
    nothing |= set(stamp.pending) - held
    parts = sorted(bounds.keys() | nothing)
    return pa.table(
        {
            "scope": pa.array(parts, pa.string()),
            "bound": pa.array([None if part in nothing else bounds[part] for part in parts], pa.int64()),
        }
    )


def unscoped_bound(stamp: Unsettled) -> int | None:
    """the committed bound of a table with no parts under a write in progress: the newest write version whose change
    of it has finished, so a copy may apply its change file of version ``V`` exactly when ``V <= bound``.

    The same bound as :func:`committed_bounds`, per write in progress rather than per part (design "the copy applies
    finished loads under a write", 2.1)::

        bound = min(version, for every lane with a write in progress: min(the lane's last commit epoch, writes[L] - 1))

    The default lane's last commit epoch is ``version`` itself. None (no version applies, today's rule) when a
    default-lane write runs beside lanes, or the stamp names no version or no write. Valid only for change files whose
    record was heard before the stamp was read. Pure: reads nothing, the stamp alone.

    :param stamp: the writer's record while a write is in progress
    :ptype stamp: Unsettled
    :return: the bound, or None when no version applies
    :rtype: int | None
    """
    if stamp.version is None or not stamp.writes or (stamp.laned and None in stamp.writes):
        return None
    bound = stamp.version
    for lane, writing in stamp.writes.items():
        own = stamp.version if lane is None else stamp.lane_epochs.get(f"{LANE_PREFIX}{lane}", 0)
        bound = min(bound, own, writing - 1)
    return bound
