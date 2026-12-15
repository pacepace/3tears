"""keyed reads bounded within each prefix of a batch, run: each prefix's last key (:func:`read_prefix_heads_arrow`),
or each prefix's rows inside its own range of the key's next column (:func:`read_prefix_ranges_arrow`), of a versioned
L3 table, each key's newest live version, answered as one Arrow table.

The statements are :mod:`threetears.interfaces.keyed.prefix_bounds`' (one ``LATERAL`` seek a prefix, the primary key
named to the planner on PostgreSQL and YugabyteDB alike). This runs them the way :func:`~threetears.core.keyed.read_keyed_arrow`
runs a keyed batch: the prefixes bound in Arrow where they arrive as Arrow (:func:`~threetears.core.keyed.binding.binder_for`),
their distinct prefixes chunked off the loop (:func:`~threetears.core.keyed.binding.key_chunks_off_loop`), each
statement's answer parsed into Arrow off the interpreter lock (:func:`~threetears.core.backends.arrow_reply.l3_fetch_arrow`),
and an answer the transport cuts (:class:`~threetears.core.backends.protocol.L3AnswerCutError`) read again in halves.

WHY at most :data:`~threetears.core.backends.protocol.L3_RAIL_ROW_CAP` prefixes a statement: a load of G groups then
costs ceil(G / 1,000) statements a read, never one a group, and the heads' answer (one row a prefix at most) fits
under the rail's cap whole.

IO only, on the caller's connection: no prefix and no row is ever a Python object here.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

import pyarrow as pa

from threetears.core.backends.arrow_reply import l3_fetch_arrow
from threetears.core.backends.protocol import L3_RAIL_ROW_CAP
from threetears.core.ddl.row_epoch import primary_key_index_name
from threetears.core.keyed._filters import binds_native_arrays, newest_of, newest_sent, reads_yugabyte
from threetears.core.keyed.binding import binder_for, key_chunks_off_loop
from threetears.core.keyed.rows import _Fit, _read_split
from threetears.interfaces.keyed.keys import VersionedTable
from threetears.interfaces.keyed.prefix_bounds import prefix_heads_statement, prefix_ranges_statement
from threetears.interfaces.keyed.rows import KeyBatch, KeyChunk

__all__ = ["read_prefix_heads_arrow", "read_prefix_ranges_arrow"]


async def read_prefix_heads_arrow(
    conn: Any,
    table: str,
    *,
    prefixes: KeyBatch,
    order_by: Sequence[str],
    types: Mapping[str, Any],
) -> pa.Table:
    """each prefix's head: its last key in ``order_by`` (the key's columns after the prefix), that key's newest
    version, when live; one row a prefix at most. By the key prefix; rows touched a prefix: two index entries (the
    last key's first entry, backward, then its newest version). A prefix with no rows, or whose last key's newest
    version is gone (or under a newer run marker), answers no row: the last key is the head, and no older key is
    sought in its place.

    One statement a chunk of at most :data:`~threetears.core.backends.protocol.L3_RAIL_ROW_CAP` distinct prefixes
    (one fewer on a transport that cuts there, so a chunk's answer never reaches its cap).

    :param conn: the L3 (the rail's proxy, a pool, a connection), anything with an asyncpg-shaped ``fetch``
    :ptype conn: Any
    :param table: the versioned table, a TRUSTED identifier
    :ptype table: str
    :param prefixes: the prefixes, a leading part of the key short of all of it, one array a column
    :ptype prefixes: KeyBatch
    :param order_by: the key's columns after the prefix, in key order
    :ptype order_by: Sequence[str]
    :param types: column name -> its Arrow type, every column answered, in order
    :ptype types: Mapping[str, pyarrow.DataType]
    :return: the heads, ``types``' schema
    :rtype: pyarrow.Table
    :raises ValueError: when ``table`` is no versioned L3 table, or the prefix or the order is not the key's
    """
    newest = _versioned(conn, table)
    binder = binder_for(conn, prefixes)
    natively = binds_native_arrays(conn)
    casts = tuple(prefixes.cast(place) for place in range(len(prefixes.columns)))
    index = primary_key_index_name(table)
    # a fill's bounds (work_mem alone), never a keyed batch's YugabyteDB fetch limit: each seek stops at its own
    # LIMIT 1, pushed down to the storage, and a larger fetch limit would only read further past it where it is not
    sent = newest_sent(conn, newest, False, batch=False)
    cap = _row_cap(conn)
    # one row a prefix at most: a chunk one under the transport's cap never reaches it, so it is never split
    batch = L3_RAIL_ROW_CAP if cap is None else max(1, min(L3_RAIL_ROW_CAP, cap - 1))

    async def fetch(chunk: KeyChunk) -> Any:
        bound = [binder.array(values, cast, natively) for values, cast in zip(chunk, casts, strict=True)]
        sql = prefix_heads_statement(
            newest,
            table,
            prefix=prefixes.columns,
            casts=casts,
            kinds=[kind for _, kind in bound],
            order_by=order_by,
            columns=list(types),
            index=index,
        )
        return await l3_fetch_arrow(sent, sql, *(value for value, _ in bound), types=types)

    return await _answered(fetch, await key_chunks_off_loop(prefixes, batch, binder), cap, table, types)


async def read_prefix_ranges_arrow(
    conn: Any,
    table: str,
    *,
    prefixes: KeyBatch,
    column: str,
    lo: Any,
    hi: Any,
    types: Mapping[str, Any],
) -> pa.Table:
    """for each prefix, its rows whose ``column`` (the key's next column after the prefix) lies between that prefix's
    own ``lo`` and ``hi``, both included, each key's newest live version. By the key prefix and a range of the key's
    next column; rows touched a prefix: the versions of the keys inside its range, nothing past it.

    ``lo`` and ``hi`` are aligned with ``prefixes`` (an Arrow array or a sequence each, as long as the batch): the
    i-th prefix reads between the i-th ``lo`` and the i-th ``hi``. A prefix named twice with the same bounds is read
    once; named with two ranges that overlap, a row inside both is answered for each. One statement a chunk of at most
    :data:`~threetears.core.backends.protocol.L3_RAIL_ROW_CAP` prefixes; an answer that reaches the transport's cap is
    read again in halves, and one prefix's range alone reaching it is refused
    (:class:`~threetears.core.keyed.KeyTooWide`).

    :param conn: the L3 (the rail's proxy, a pool, a connection), anything with an asyncpg-shaped ``fetch``
    :ptype conn: Any
    :param table: the versioned table, a TRUSTED identifier
    :ptype table: str
    :param prefixes: the prefixes, a leading part of the key, one array a column
    :ptype prefixes: KeyBatch
    :param column: the bounded column, the key's next after the prefix; one of ``types``, its Arrow type the bounds'
    :ptype column: str
    :param lo: each prefix's lowest value of ``column``
    :ptype lo: pyarrow.Array | Sequence[Any]
    :param hi: each prefix's highest value of ``column``
    :ptype hi: pyarrow.Array | Sequence[Any]
    :param types: column name -> its Arrow type, every column answered, in order
    :ptype types: Mapping[str, pyarrow.DataType]
    :return: the rows, ``types``' schema
    :rtype: pyarrow.Table
    :raises ValueError: when ``table`` is no versioned L3 table, the prefix or the column is not the key's, or the
        bounds are not aligned with the prefixes
    :raises KeyTooWide: when one prefix's range alone reaches the transport's cap
    """
    newest = _versioned(conn, table)
    if column not in types:
        raise ValueError(f"a range of {table!r} on {column!r} answers that column: name it in types")
    if len(lo) != len(prefixes) or len(hi) != len(prefixes):
        raise ValueError(
            f"a range read of {table!r} bounds each of its {len(prefixes)} prefixes, got {len(lo)} lo and {len(hi)} hi"
        )
    bound_cast = _sql_type(types[column])
    width = len(prefixes.columns)
    # the bounds ride beside the prefix columns as one batch, so a chunk's prefixes and their bounds stay aligned
    # through the distinct and the slicing (zero-copy Arrow slices)
    batch = KeyBatch(
        (*prefixes.columns, "lo", "hi"),
        [*prefixes.keys, lo, hi],
        (*(prefixes.cast(place) for place in range(width)), bound_cast, bound_cast),
    )
    binder = binder_for(conn, batch)
    natively = binds_native_arrays(conn)
    casts = tuple(batch.cast(place) for place in range(width + 2))
    index = primary_key_index_name(table)
    # a keyed batch's bounds: each range is read whole, so YugabyteDB's larger fetch limit only saves requests
    sent = newest_sent(conn, newest, await reads_yugabyte(conn))
    cap = _row_cap(conn)

    async def fetch(chunk: KeyChunk) -> Any:
        bound = [binder.array(values, cast, natively) for values, cast in zip(chunk, casts, strict=True)]
        kinds = [kind for _, kind in bound]
        sql = prefix_ranges_statement(
            newest,
            table,
            prefix=prefixes.columns,
            casts=casts[:width],
            kinds=kinds[:width],
            column=column,
            bound_cast=bound_cast,
            bound_kinds=(kinds[width], kinds[width + 1]),
            columns=list(types),
            index=index,
        )
        return await l3_fetch_arrow(sent, sql, *(value for value, _ in bound), types=types)

    return await _answered(fetch, await key_chunks_off_loop(batch, L3_RAIL_ROW_CAP, binder), cap, table, types)


def _versioned(conn: Any, table: str) -> VersionedTable:
    """``table``'s versioned declaration on ``conn``; refused for anything else (a local copy, an unversioned
    table), whose rows these reads would not judge by their newest version."""
    newest = newest_of(conn, table)
    if newest is None:
        raise ValueError(f"{table!r}: a prefix-bounded read reads a versioned L3 table's newest versions")
    return newest


def _row_cap(conn: Any) -> int | None:
    """the most rows ``conn``'s transport answers a statement (``rows_per_statement``: the rail's 1,000), or None
    for one that states no count (a direct connection, which never cuts; a cut it does say raises
    :class:`~threetears.core.backends.protocol.L3AnswerCutError`, read again in halves either way)."""
    stated = getattr(conn, "rows_per_statement", None)
    return stated if isinstance(stated, int) and not isinstance(stated, bool) and stated > 1 else None


async def _answered(
    fetch: Any, chunks: Sequence[KeyChunk], cap: int | None, table: str, types: Mapping[str, Any]
) -> pa.Table:
    """every chunk's answer, each read whole or in halves (:func:`~threetears.core.keyed.rows._read_split`), as one
    table of ``types``' schema (an empty one for no prefixes)."""
    tables: list[pa.Table] = []
    fit = _Fit()
    for chunk in chunks:
        tables.extend(await _read_split(fetch, lambda answered: int(answered.num_rows), chunk, cap, table, fit))
    schema = pa.schema(list(types.items()))
    # zero-copy: the chunks' record batches side by side, no row copied
    return pa.concat_tables(tables) if tables else schema.empty_table()


def _sql_type(arrow: Any) -> str:
    """the SQL type a bound of Arrow type ``arrow`` is cast to: the bounded column's own, so the range is the
    index's own condition (a bound of another type would compare through a cast and read no index)."""
    if pa.types.is_int64(arrow):
        return "bigint"
    if pa.types.is_int32(arrow):
        return "integer"
    if pa.types.is_int16(arrow):
        return "smallint"
    if pa.types.is_float64(arrow):
        return "double precision"
    if pa.types.is_float32(arrow):
        return "real"
    if pa.types.is_string(arrow) or pa.types.is_large_string(arrow):
        return "text"
    if pa.types.is_date32(arrow):
        return "date"
    if pa.types.is_timestamp(arrow):
        return "timestamptz" if arrow.tz is not None else "timestamp"
    raise ValueError(f"a range bound of Arrow type {arrow} names no SQL type here")
