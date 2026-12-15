"""the rows of one key prefix of an L3 table, optionally only those whose later key column holds one of a set of
values, as Arrow pages: :func:`read_prefix_pages_arrow`.

By key: the prefix pins the key's leading columns (the key's first always), so every statement is a seek of the
table's key inside that prefix; a set (``among``) and pins past the prefix (``pins``) only narrow it further. Rows
touched: the prefix's rows the set and pins name, each key's newest live version on a versioned table, a page at a
time; never the table, never the prefix whole when a set is given.

It pages through :func:`~threetears.core.keyset.keyset_arrow_pages` (its cursor, its newest-version reads, its
byte-sized pages), one page held at a time: the caller writes or folds each page before the next is read.

**The set arrives as Arrow** (the hard line: keys are Arrow end to end; callers hand an Arrow array, never build a
list). It is bound as ONE list parameter (``= ANY($n::bigint[])``), made from the array in one place,
:func:`_set_condition`, whose why-comment says what bounds it and why not the keyed binder's split text (a versioned
read would judge that after choosing each key's newest version).

WHY one helper for this shape: the rebuild's kept read (``delta_fold._kept_pages``: a state's kept runs' rows) and
the keep record's prefix reads (``keep_record.read_cover``, ``read_decisions``) wrote the same select over the same
pager, each by hand; the use-the-helper rule names this the one home, and the no-whole-reads walk judges every call
by its prefix (``threetears.enforcement.no_whole_reads.helpers``).

IO only, on the caller's connection.
"""

from __future__ import annotations

from collections.abc import AsyncGenerator, Mapping, Sequence
from typing import Any

from threetears.core.keyed._filters import binds_native_arrays
from threetears.core.keyset import keyset_arrow_pages
from threetears.core.sql_fragments import quote_identifier
from threetears.interfaces.keyed.filters import Fragment
from threetears.interfaces.keyed.prefix_bounds import among_condition
from threetears.interfaces.keyed.rows import PLAIN_KEYS, KeyBatch

__all__ = ["read_prefix_pages_arrow"]


def read_prefix_pages_arrow(
    conn: Any,
    table: str,
    *,
    key: Sequence[str],
    prefix: KeyBatch,
    types: Mapping[str, Any],
    page_size: int,
    among: KeyBatch | None = None,
    pins: Mapping[str, Any] | None = None,
) -> AsyncGenerator[Any, None]:
    """the rows of ``prefix`` (one key's leading columns), narrowed to those whose ``among`` column holds one of its
    values and whose ``pins`` columns hold their values, in key order, one Arrow page at a time.

    By the key prefix; rows touched: the rows named, each key's newest live version on a versioned table (a stamped
    table's live rows), a page a statement. An empty ``among`` names no row: nothing is read.

    :param conn: the L3 (the rail's proxy, a pool, a connection), anything with an asyncpg-shaped ``fetch``
    :ptype conn: Any
    :param table: the table, a TRUSTED identifier
    :ptype table: str
    :param key: the table's key, in key order, TRUSTED identifiers; every column one of ``types``
    :ptype key: Sequence[str]
    :param prefix: ONE key: its columns the key's leading ones (the first at least), its values theirs
    :ptype prefix: KeyBatch
    :param types: column name -> its Arrow type, every column answered, in order
    :ptype types: Mapping[str, pyarrow.DataType]
    :param page_size: rows a page keeps; ``page_size + 1`` must not pass the transport's cap
    :ptype page_size: int
    :param among: one key column past the prefix and the values it may hold (an Arrow array or a sequence), cast as
        the batch casts it; None for no set
    :ptype among: KeyBatch | None
    :param pins: key columns past the prefix (and past ``among``'s) each pinned to one value; None for none
    :ptype pins: Mapping[str, Any] | None
    :return: the pages, each a ``pyarrow.Table`` of ``types``' columns
    :rtype: AsyncGenerator[pyarrow.Table, None]
    :raises ValueError: when the prefix is not one key of the key's leading columns, or a set or pin names a column
        that is no key column past the prefix, or two name the same one
    """
    where = _prefix_pins(table, key, prefix)
    past = tuple(key[len(prefix.columns) :])
    if among is not None and len(among.columns) != 1:
        raise ValueError(f"a set read of {table!r} names one column, got {among.columns}")
    named = [*(among.columns if among is not None else ()), *(pins or {})]
    outside = [column for column in named if column not in past]
    if outside or len(set(named)) != len(named):
        raise ValueError(
            f"a prefix read of {table!r} narrows only by key columns past its prefix {past}, each once; got {named}"
        )
    conditions: tuple[Fragment, ...] = ()
    if among is not None:
        if len(among) == 0:
            return _nothing()
        conditions = (_set_condition(conn, among),)
    selected = ", ".join(quote_identifier(column) for column in types)
    return keyset_arrow_pages(
        conn,
        f"SELECT {selected} FROM {quote_identifier(table)}",  # noqa: S608 - trusted identifiers
        key,
        types=types,
        where={**where, **(pins or {})},
        conditions=conditions,
        page_size=page_size,
        table=table,
    )


def _prefix_pins(table: str, key: Sequence[str], prefix: KeyBatch) -> dict[str, Any]:
    """the prefix as the read's equality pins, one value a column (one key: a few Python values, never one a row).

    :param table: the table, for the error
    :ptype table: str
    :param key: the table's key
    :ptype key: Sequence[str]
    :param prefix: the prefix
    :ptype prefix: KeyBatch
    :return: column -> value
    :rtype: dict[str, Any]
    :raises ValueError: when the prefix is not one key of the key's leading columns
    """
    width = len(prefix.columns)
    if tuple(key[:width]) != tuple(prefix.columns):
        raise ValueError(f"a prefix of {table!r} is a leading part of its key {tuple(key)}, not {prefix.columns}")
    if len(prefix) != 1:
        raise ValueError(f"a prefix read of {table!r} reads one prefix, got {len(prefix)}")
    pinned: dict[str, Any] = {}
    for column, values in zip(prefix.columns, prefix.keys, strict=True):
        value = values[0]
        pinned[column] = value.as_py() if hasattr(value, "as_py") else value
    return pinned


def _set_condition(conn: Any, among: KeyBatch) -> Fragment:
    """``"<column>" = ANY($1::<type>[])``: the set's distinct values bound as ONE list parameter (the bound list's
    own spelling, natively on asyncpg, as texts cast whole on the rail), from ``$1``.

    WHY a list, made here and nowhere else: a versioned read judges a condition inside its newest relation (before
    each key's newest version is chosen) only when it names the key and binds alone
    (:meth:`~threetears.interfaces.keyed.keys.VersionedTable.judged_within`, ``keys._key_only``). The keyed binder's
    Arrow form, one text split back in SQL (``string_to_array($1::text, chr(44))::bigint[]``), is judged OUTSIDE
    today: ``_key_only`` rejects the words ``string_to_array`` and ``chr`` and the number ``44``, so every version of
    the prefix would be read before the set narrows it (a kept read: the whole state's versions, the 48.6M-row read
    again). Until ``_key_only`` knows that spelling, the values become a list in this one place. What bounds it: the
    set is a state's kept runs of one table (about 150 at run 18's 45,231 kept decisions over six tables and 51
    states), bounded by the keep rule's windows; never one a row.

    :param conn: the L3
    :ptype conn: Any
    :param among: the column and its values (an Arrow array or a sequence)
    :ptype among: KeyBatch
    :return: the condition
    :rtype: Fragment
    """
    values = among.keys[0]
    distinct = values.unique().to_pylist() if hasattr(values, "unique") else list(dict.fromkeys(values))
    cast = among.cast(0)
    bound, kind = PLAIN_KEYS.array(distinct, cast, binds_native_arrays(conn))
    return Fragment(among_condition(quote_identifier(among.columns[0]), 1, cast, kind), (bound,))


async def _nothing() -> AsyncGenerator[Any, None]:
    """no page: an empty set names no row."""
    nothing: tuple[Any, ...] = ()
    for page in nothing:
        yield page
