"""keyed reads bounded within each prefix of a batch: each prefix's last key, or each prefix's rows inside its own
range of the key's next column. Every prefix carries its own bound, and a batch of prefixes is ONE statement.

Both read a versioned L3 table (:class:`~threetears.interfaces.keyed.keys.VersionedTable`): each key's newest version,
judged live as every newest read judges it (not a gone marker, no newer run marker, nothing older than the table's
newest reset marker: :func:`~threetears.interfaces.keyed.keys.newest_lateral`).

- :func:`prefix_heads_statement`, by the prefix: per prefix, a backward seek of the primary key finds its last key
  (``ORDER BY <rest> DESC LIMIT 1``, the key's columns alone), then a seek of that key finds its newest version
  (``ORDER BY epoch DESC LIMIT 1``), judged live. Rows touched a prefix: two index entries (the last key's oldest
  version, then its newest). A prefix whose last key's newest version is not live answers no row: the last key is
  the head, and no older key is sought in its place (an insert-only record, the keep decisions, holds none).
- :func:`prefix_ranges_statement`, by the prefix and the key's next column: per prefix, one range of the primary key
  (``prefix = k AND column BETWEEN k.lo AND k.hi``), each key's newest version by ``DISTINCT ON`` the rest of the key
  in the index's own order. Rows touched a prefix: the versions of the keys inside its range, nothing past it.

WHY a ``LATERAL`` seek a prefix on PostgreSQL AND YugabyteDB (where a keyed batch of whole keys reads by a batched
``DISTINCT ON`` instead, :func:`~threetears.interfaces.keyed.keys.newest_relation`): a prefix's head is a ``LIMIT 1``
of its own and a prefix's range has bounds of its own, and YugabyteDB's batched nested loop joins by equality alone,
so neither batches there; each prefix is one bounded seek of the key, one storage request on YugabyteDB. A statement
carries at most the rail's row cap of prefixes (``threetears.core.keyed.prefix_bounds``), so G prefixes cost
ceil(G / 1,000) statements.

Both name the primary key to the planner (:func:`~threetears.interfaces.keyed.keys.index_scan_hint`) for every read
of the table: on YugabyteDB a near-tie plan picked another index and read a whole table (2026-12-08); PostgreSQL reads
the hint as pg_hint_plan does, or as a comment.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Final

from threetears.interfaces.keyed.filters import quote_identifier, quoted_table
from threetears.interfaces.keyed.keys import VersionedTable, index_scan_hint, newest_lateral, reset_cut
from threetears.interfaces.keyed.rows import BindKind, _typed_array

__all__ = ["among_condition", "prefix_heads_statement", "prefix_ranges_statement"]

#: the alias the heads' first seek (the prefix's last key) reads the table by
_HEAD: Final = "h"

#: the alias each newest seek reads the table by (:func:`~threetears.interfaces.keyed.keys.newest_lateral`'s)
_NEWEST: Final = "t"


def prefix_heads_statement(
    table: VersionedTable,
    read_as: str,
    *,
    prefix: Sequence[str],
    casts: Sequence[str],
    kinds: Sequence[BindKind],
    order_by: Sequence[str],
    columns: Sequence[str],
    index: str,
) -> str:
    """the statement answering each bound prefix's head: its last key in the key's order (``order_by``, the key's
    columns after the prefix), that key's newest version, when live. By the key prefix; rows touched a prefix: two
    index entries.

    Binds ``$1`` to ``$n``: one array a prefix column, in ``prefix``'s order, aligned (the i-th prefix is each array's
    i-th value).

    :param table: the table's versioned declaration
    :ptype table: VersionedTable
    :param read_as: the table as the read names it (``schema.table`` or bare), a TRUSTED identifier
    :ptype read_as: str
    :param prefix: the prefix's columns, a leading part of the key, TRUSTED identifiers
    :ptype prefix: Sequence[str]
    :param casts: each prefix column's SQL type
    :ptype casts: Sequence[str]
    :param kinds: how each prefix column's array is bound
    :ptype kinds: Sequence[BindKind]
    :param order_by: the order the head is last in: the key's columns after the prefix, in key order
    :ptype order_by: Sequence[str]
    :param columns: the columns answered, TRUSTED identifiers
    :ptype columns: Sequence[str]
    :param index: the table's primary key index, a plain identifier (named to the planner for both seeks)
    :ptype index: str
    :return: the statement
    :rtype: str
    :raises ValueError: when ``prefix`` is no leading part of the key short of all of it, or ``order_by`` is not the
        rest of the key
    """
    width = _leading(table, prefix, casts, kinds)
    rest = table.key[width:]
    if not rest or tuple(order_by) != rest:
        raise ValueError(
            f"the head of a prefix of {table.name!r} is its last key: order by the key's columns after the prefix "
            f"{rest}, not {tuple(order_by)}"
        )
    keys = _keys_relation(casts, kinds, ())
    pinned = [f"{_HEAD}.{quote_identifier(column)} = k.k{place}" for place, column in enumerate(prefix)]
    # the reset floor inside the first seek too: a key whose every version a reset hides is no head, so the seek
    # steps back to the last key with a version above it (newest_lateral judges the same floor on the second seek)
    floor = reset_cut(table, _HEAD, read_as)
    where = " AND ".join([*pinned, *([floor] if floor is not None else [])])
    head = ", ".join(f"{_HEAD}.{quote_identifier(column)}" for column in rest)
    # WHY two seeks and not one ``ORDER BY <rest> DESC, epoch DESC LIMIT 1``: the key is stored ``(<rest>, epoch
    # DESC)``, so that order is backward on the rest and forward on the epoch, no single index direction; the
    # planner reads every version of the last key and sorts them (an incremental sort), and YugabyteDB, the LIMIT no
    # longer pushed down to its storage, fetches up to a request's rows. The key's columns alone are a backward scan
    # that stops at its first entry; the newest version is then a forward seek of the whole key that stops at its
    # first. Each LIMIT 1 sits right over its index scan, so YugabyteDB pushes it down too
    last = (
        f"{keys} CROSS JOIN LATERAL (SELECT {head} FROM {quoted_table(read_as)} AS {_HEAD} WHERE {where} "
        f"ORDER BY {', '.join(f'{_HEAD}.{quote_identifier(column)} DESC' for column in rest)} LIMIT 1) AS l"
    )
    joined = [
        *((column, f"k.k{place}") for place, column in enumerate(prefix)),
        *((column, f"l.{quote_identifier(column)}") for column in rest),
    ]
    newest = newest_lateral(table, read_as, keys=last, joined=joined, alias=_NEWEST)
    return _answered(newest, columns, (index_scan_hint(index, _HEAD), index_scan_hint(index, _NEWEST)))


def prefix_ranges_statement(
    table: VersionedTable,
    read_as: str,
    *,
    prefix: Sequence[str],
    casts: Sequence[str],
    kinds: Sequence[BindKind],
    column: str,
    bound_cast: str,
    bound_kinds: tuple[BindKind, BindKind],
    columns: Sequence[str],
    index: str,
) -> str:
    """the statement answering, for each bound prefix, its rows whose ``column`` (the key's next column after the
    prefix) lies between that prefix's own ``lo`` and ``hi`` (both included), each key's newest live version. By the key
    prefix and a range of the key's next column; rows touched a prefix: the versions of the keys in its range.

    Binds ``$1`` to ``$n``: one array a prefix column, in ``prefix``'s order, then ``lo``'s array and ``hi``'s, all
    aligned (the i-th prefix reads between the i-th ``lo`` and the i-th ``hi``).

    :param table: the table's versioned declaration
    :ptype table: VersionedTable
    :param read_as: the table as the read names it (``schema.table`` or bare), a TRUSTED identifier
    :ptype read_as: str
    :param prefix: the prefix's columns, a leading part of the key, TRUSTED identifiers
    :ptype prefix: Sequence[str]
    :param casts: each prefix column's SQL type
    :ptype casts: Sequence[str]
    :param kinds: how each prefix column's array is bound
    :ptype kinds: Sequence[BindKind]
    :param column: the bounded column, the key's next after the prefix
    :ptype column: str
    :param bound_cast: ``column``'s SQL type, the type ``lo`` and ``hi`` are cast to
    :ptype bound_cast: str
    :param bound_kinds: how ``lo``'s and ``hi``'s arrays are bound
    :ptype bound_kinds: tuple[BindKind, BindKind]
    :param columns: the columns answered, TRUSTED identifiers
    :ptype columns: Sequence[str]
    :param index: the table's primary key index, a plain identifier (named to the planner for the seek)
    :ptype index: str
    :return: the statement
    :rtype: str
    :raises ValueError: when ``prefix`` is no leading part of the key or ``column`` is not the key's next column
    """
    width = _leading(table, prefix, casts, kinds)
    if width >= len(table.key) or table.key[width] != column:
        following = table.key[width] if width < len(table.key) else None
        raise ValueError(
            f"a range within a prefix of {table.name!r} bounds the key's next column {following!r}, not {column!r}"
        )
    keys = _keys_relation(casts, kinds, ((bound_cast, bound_kinds[0], "lo"), (bound_cast, bound_kinds[1], "hi")))
    joined = [(name, f"k.k{place}") for place, name in enumerate(prefix)]
    # the range on the key's next column, judged inside the seek: with the prefix pinned it is the index's own range
    # condition, so the seek starts at lo and stops past hi, never reading the prefix's other keys
    within = [f"{_NEWEST}.{quote_identifier(column)} BETWEEN k.lo AND k.hi"]
    newest = newest_lateral(table, read_as, keys=keys, joined=joined, within=within, alias=_NEWEST)
    return _answered(newest, columns, (index_scan_hint(index, _NEWEST),))


def _leading(table: VersionedTable, prefix: Sequence[str], casts: Sequence[str], kinds: Sequence[BindKind]) -> int:
    """the prefix's width, refused unless it is a leading part of the key with a cast and a bind a column."""
    width = len(prefix)
    if not width or table.key[:width] != tuple(prefix):
        raise ValueError(f"a prefix of {table.name!r} is a leading part of its key {table.key}, not {tuple(prefix)}")
    if len(casts) != width or len(kinds) != width:
        raise ValueError(f"each of the {width} prefix columns of {table.name!r} has its cast and its bind")
    return width


def among_condition(column: str, place: int, cast: str, kind: BindKind) -> str:
    """``<column> = ANY(<placeholder's array>)``: a later key column held to a bound set of its values.

    The array is spelled by the keyed binder's own rule for ``kind`` (natively, a text array cast whole, or one text
    split in SQL), so a prefix read's set condition and the batch relations here cannot drift apart.

    :param column: the column, already quoted
    :ptype column: str
    :param place: the placeholder's number
    :ptype place: int
    :param cast: the column's SQL type
    :ptype cast: str
    :param kind: how its values are bound
    :ptype kind: BindKind
    :return: the condition's SQL
    :rtype: str
    """
    return f"{column} = ANY({_typed_array(place, cast, kind)})"


def _keys_relation(casts: Sequence[str], kinds: Sequence[BindKind], bounds: Sequence[tuple[str, BindKind, str]]) -> str:
    """the batch as rows ``k``: each prefix column's array unnested as ``k0``, ``k1``..., then each bound's under its
    own name, zipped (PostgreSQL's and DuckDB's spelling alike), from ``$1`` in that order."""
    unnested = [
        f"unnest({_typed_array(place + 1, cast, kind)}) AS k{place}"
        for place, (cast, kind) in enumerate(zip(casts, kinds, strict=True))
    ]
    first = len(casts) + 1
    unnested += [
        f"unnest({_typed_array(first + place, cast, kind)}) AS {name}"
        for place, (cast, kind, name) in enumerate(bounds)
    ]
    return f"(SELECT {', '.join(unnested)}) AS k"


def _answered(newest: str, columns: Sequence[str], hints: Sequence[str]) -> str:
    """the columns answered from the newest relation, the hints as the statement's first comment (pg_hint_plan reads
    a statement's first hint comment alone)."""
    selected = ", ".join(f"r.{quote_identifier(column)}" for column in columns)
    return f"/*+ {' '.join(hints)} */ SELECT {selected} FROM ({newest}) AS r"
