"""a copy follower's held rows typed as the L3 rail answers them (:func:`rail_typed`), run on every delta-file merge's
held rows (``CopyFollower._held_arrow``): each column made in Arrow's kernels for the types the reports tables carry,
value by value only for a type no kernel makes so, and that path counted (:func:`threetears.observe.slow_path`).

Its own module (2026-11-28) so its one public entry is what the copy follower calls and what its tests drive.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from decimal import Decimal
from typing import Any

from threetears.observe import slow_path

from threetears.core.collections.epoch_change import key_text

try:
    import pyarrow as pa
    import pyarrow.compute as pc
except ImportError:  # NOSILENT: the snapshot extra is optional; a copy follower says so when built
    pa = None

if pa is not None:
    # 3tears' own module, outside the try: a failure to import it is a failure, never "no Arrow here"
    from threetears.core.arrow_keys import _instant_texts, decimal_texts, zoned_instant_texts

__all__ = ["rail_typed"]


def _rail_column(column: Any, kind: Any) -> Any:
    """a column the copy holds as the L3 rail answers it (:func:`_rail_python`): kept when already of its type, else
    made in Arrow's kernels, each value exactly as :func:`_rail_python` makes it; a type no kernel makes so goes value by
    value, logged.

    Why in Arrow (2026-11-28): every delta-file merge types the held rows of its keys so, and a ``NUMERIC`` or an
    instant held as its own type went value by value in Python: 100k decimals 1196 ms, Arrow's cast 19 ms, the same
    text.

    :param column: the copy's column
    :ptype column: pyarrow.ChunkedArray
    :param kind: the column's Arrow type as the rail answers it
    :ptype kind: pyarrow.DataType
    :return: the column, typed
    :rtype: pyarrow.Array
    """
    column = column.combine_chunks()
    given = column.type
    if given == kind:
        return column
    made = _rail_arrow(column, kind)
    if made is not None:
        return made
    # counted, never silent: no Arrow kernel makes this type exactly as the rail answers it
    slow_path("copy_rail._rail_column", len(column), f"no Arrow kernel makes {given} as the rail's {kind}")
    return pa.array([_rail_python(value, kind) for value in column.to_pylist()], kind)


def _rail_arrow(column: Any, kind: Any) -> Any:
    """``column`` as the rail answers it, made in Arrow's kernels exactly as :func:`_rail_python` makes each value;
    None for a type made otherwise.

    - text, an integer, a date: Arrow's cast (``str`` of each);
    - a decimal: its digits at its scale, ``format(value, "f")`` (:func:`~threetears.core.arrow_keys.decimal_texts`);
    - a zoned timestamp (to the microsecond): its stored text in UTC
      (:func:`~threetears.core.arrow_keys.zoned_instant_texts`, :func:`key_text`'s);
    - a naive timestamp: its ``str``, six places only off a whole second;
    - a boolean: ``True`` or ``False``;
    - into an instant: ISO text carrying its offset, or none (a naive time is UTC, as ``pa.array`` takes one), and a
      timestamp of another unit or zone, by Arrow's cast. A nanosecond timestamp (cut to the microsecond as a Python
      value) is left to the caller.

    :param column: the copy's column
    :ptype column: pyarrow.Array
    :param kind: the column's Arrow type as the rail answers it
    :ptype kind: pyarrow.DataType
    :return: the column, typed, or None
    :rtype: pyarrow.Array | None
    """
    given = column.type
    textual = pa.types.is_string(given) or pa.types.is_large_string(given)
    exact_instant = pa.types.is_timestamp(given) and given.unit != "ns"
    if pa.types.is_string(kind):
        if textual or pa.types.is_integer(given) or pa.types.is_date32(given):
            return column.cast(kind)
        if pa.types.is_decimal(given):
            return decimal_texts(column)
        if exact_instant and given.tz is not None:
            return zoned_instant_texts(column)
        if exact_instant:
            text = _instant_texts(pc.cast(column, pa.timestamp("us")), separator=" ")
            return pc.if_else(pc.ends_with(text, ".000000"), pc.utf8_slice_codeunits(text, 0, 19), text)
        if pa.types.is_boolean(given):
            return pc.if_else(column, "True", "False")
        return None
    if pa.types.is_timestamp(kind) and textual:
        for parsed in (kind, pa.timestamp(kind.unit)):
            try:
                return pc.cast(pc.cast(column, parsed), kind)
            except pa.ArrowInvalid, pa.ArrowNotImplementedError:
                pass  # NOSILENT: not every value is of this spelling; the next spelling is tried
        return None
    if pa.types.is_timestamp(kind) and exact_instant:
        return pc.cast(column, kind)
    return None


def _rail_python(value: Any, kind: Any) -> Any:
    """a value the copy holds as the L3 rail answers its column (``rail_arrow_types``): text where the rail answers
    text (a ``NUMERIC``'s digits, an instant in its key spelling, a UUID), an instant where it answers an instant (the
    copy may keep one as its ISO text), else as it is.

    Why: a row merged from a delta file takes the file's values, typed as the rail answers them, beside the copy's own
    of every column its write left out, and the stage takes one type a column, as it takes an L3 read's.

    :param value: the copy's value
    :ptype value: Any
    :param kind: the column's Arrow type as the rail answers it
    :ptype kind: pyarrow.DataType
    :return: the value as the rail answers it
    :rtype: Any
    """
    if value is None:
        return value
    if pa.types.is_timestamp(kind) and isinstance(value, str):
        return datetime.fromisoformat(value)
    if not pa.types.is_string(kind) or isinstance(value, str):
        return value
    if isinstance(value, Decimal):
        return format(value, "f")
    return key_text(value)


def rail_typed(rows: Any, types: Mapping[str, Any], schema: Any) -> Any:
    """the copy's rows, every column typed as the L3 rail answers it (:func:`_rail_column`). Blocking: run it on a
    thread.

    :param rows: the copy's rows
    :ptype rows: pyarrow.Table
    :param types: each column's Arrow type as the rail answers it
    :ptype types: Mapping[str, pyarrow.DataType]
    :param schema: those types, as a schema
    :ptype schema: pyarrow.Schema
    :return: the rows, typed
    :rtype: pyarrow.Table
    """
    return pa.table([_rail_column(rows.column(name), kind) for name, kind in types.items()], schema=schema)
