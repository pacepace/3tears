"""An ``l3.tx.copy`` request's rows as one Arrow IPC stream, behind the request's JSON envelope.

The rail's copy request carries its rows as JSON (:meth:`~threetears.core.backends.nats_proxy._ProxyConnection.copy_records_to_table`):
every value converted in Python (``transport_param``) and the whole request encoded by ``json``, then decoded
again value by value at the hub. A copy of 12 MB spent more on that than its ``COPY`` took. Sent as Arrow, a
column of text or numbers is laid out by Arrow in C, and the hub encodes its ``COPY`` straight from the columns.

**The wire.** the magic (``L3COPYA1``), the envelope's length (four bytes, big-endian), the envelope (the
request's JSON fields but its rows, its proof among them), then the rows' IPC stream. The envelope names the
stream's SHA-256 (:data:`ROWS_DIGEST_FIELD`), so a proof over the envelope covers the rows, and the columns sent as
JSON text (:data:`JSON_COLUMNS_FIELD`).

**The same values as JSON.** A column is sent as Arrow only where Arrow holds every value exactly as the JSON
request's parse gives it: all text (``string``), all integers that fit 64 bits (``int64``), all floats
(``float64``, NaN, infinities and the sign of a zero kept), all booleans (``bool``), each with ``None`` as null. A
UUID, datetime, Decimal or bytes column is converted as the JSON request converts it (``transport_param``) and is
then text. Any other column (an array, a JSON object, a mix of kinds, an integer past 64 bits) is sent as each
value's JSON text, encoded as the JSON request encodes it, and the hub parses it as it parses that request.

**Rolling.** A hub announces it reads this form in its ``tx.begin`` reply (:data:`COPY_ARROW_FIELD`); a client
sends it only to a hub that did, and JSON otherwise.

Needs ``pyarrow`` (``3tears[snapshot]``); without it every copy is sent as JSON.

``distinct_scopes`` moved to :mod:`threetears.core.arrow_distinct` (0.97.0): it is pure Arrow and touches no backend.
This module re-exports it under the same name (the same object); import it from its new home.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import itertools
import json
import operator
import struct
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any, Final

from threetears.core.arrow_distinct import distinct_scopes
from threetears.core.backends.schema_sql import encode_jsonb, encode_vector, json_default, transport_param
from threetears.core.loop_turns import LoopTurns as _Turns
from threetears.interfaces.errors import PicklesWhole
from threetears.observe import slow_path

try:
    import pyarrow as pa
    import pyarrow.compute as pc
    import pyarrow.ipc as pa_ipc

    _PYARROW = True
except ImportError:  # NOSILENT: the snapshot extra is optional; without it a copy is sent as JSON, as before
    _PYARROW = False

if _PYARROW:
    #: the pool every Arrow buffer of the build is allocated from: the system allocator, never pyarrow's default
    #: (mimalloc in our images). Under mimalloc a quarter of a 12 MB copy's builds held the lock one stretch of 5-15 ms
    #: of the build's CPU, inside a slice's conversion or a column's join, where every other stretch ran under 1 ms;
    #: under the system allocator 20 of 20 builds ran every stretch under 0.71 ms (first build in a fresh process,
    #: Linux container on Apple silicon, pyarrow 25, the pools alternated build by build). A serving process's Arrow
    #: work belongs on the system allocator in any case (:mod:`threetears.core.arrow_pool`)
    _POOL: Final[Any] = pa.system_memory_pool()

    # pyarrow looks for pandas at its first conversion of Python values: an import searched along sys.path, holding
    # the interpreter lock 1-4 ms with no turn. And its first conversion of text sets its converter up: 0.7-1.6 ms of
    # CPU against 0.01-0.04 ms for the next (same container). Both done here, at import, for every kind a column is
    # sent as, never in a process's first copy's build beside the caller's event loop
    pa.array((), pa.int64())
    for _value, _kind in (("a", pa.string()), (1, pa.int64()), (0.5, pa.float64()), (True, pa.bool_())):
        pa.array([_value, None], _kind, memory_pool=_POOL)
    del _value, _kind

__all__ = [
    "CONFLICT_COLUMNS_FIELD",
    "COPY_ARROW_FIELD",
    "APPEND_FIELD",
    "DELETE_FIELD",
    "JSON_COLUMNS_FIELD",
    "NO_JSON_VECTOR_DOOR",
    "ON_CONFLICT_FIELD",
    "ROWS_DIGEST_FIELD",
    "UPDATE_COLUMNS_FIELD",
    "WRITE_ARROW_FIELD",
    "WRITE_ARROW_JSON_VECTOR_FIELD",
    "ArrowCopyRows",
    "ArrowWriteDoorClosedError",
    "arrow_copy_available",
    "arrow_python_columns",
    "arrow_python_rows",
    "column_max",
    "column_min",
    "distinct_scopes",
    "copy_rows_arrow",
    "first_request_rows",
    "framed_copy_request",
    "planned_write_table",
    "rows_digest",
    "split_copy_request",
    "text_cast_type",
    "with_constant_columns",
    "with_time_filled",
    "with_typed_constants",
    "write_request_rows",
    "write_type",
]

#: the first bytes of an ``l3.tx.copy`` request whose rows are Arrow; a JSON request starts ``{``
_COPY_ARROW_MAGIC: Final = b"L3COPYA1"

#: the ``tx.begin`` reply's field by which a hub announces it reads Arrow copy requests
COPY_ARROW_FIELD: Final = "copy_arrow"

#: the ``tx.begin`` reply's field by which a hub announces it reads an Arrow ``l3.tx.copy`` that upserts or deletes its
#: rows (:data:`ON_CONFLICT_FIELD`, :data:`DELETE_FIELD`) and Arrow columns typed ``decimal128``, ``timestamp[us, UTC]``,
#: ``timestamp[us]`` and ``date32`` (:func:`write_type`). Never send either to a hub without it: one that ignored the
#: fields would insert the rows meant for an upsert or a delete
WRITE_ARROW_FIELD: Final = "write_arrow"

#: the ``tx.begin`` reply's field by which a hub announces that any Arrow ``l3.tx.copy`` (a copy, an append, an upsert,
#: a delete) may carry json, jsonb and vector columns, each an Arrow ``string`` holding the text today's ``INSERT`` binds
#: for its value (:func:`_text_cast_array`), never among :data:`JSON_COLUMNS_FIELD`. Missing means false: such a table's
#: rows then go as statements. The hub casts the text to the column's catalog type, the input function today's
#: ``$n::jsonb`` / ``$n::text::public.vector`` reach, so a row lands or is refused exactly as the ``INSERT``'s
WRITE_ARROW_JSON_VECTOR_FIELD: Final = "write_arrow_json_vector"

#: why a write of a table with a jsonb or vector column is not sent through the Arrow door: the hub holding the
#: transaction did not announce :data:`WRITE_ARROW_JSON_VECTOR_FIELD` (an older hub). Its own reason, so a slow-path
#: count tells it from every other
NO_JSON_VECTOR_DOOR: Final = "a jsonb or vector column, and the hub announced no write_arrow_json_vector"

#: the column types (``Column.column_type``) an Arrow write sends as their text for the hub to cast
#: (:data:`WRITE_ARROW_JSON_VECTOR_FIELD`)
_JSONB: Final = "jsonb"
_VECTOR: Final = "vector"

#: the envelope's field making its rows an upsert: ``"update"``, with :data:`CONFLICT_COLUMNS_FIELD` and
#: :data:`UPDATE_COLUMNS_FIELD`; absent for new rows
ON_CONFLICT_FIELD: Final = "on_conflict"

#: an upsert's conflict target, the table's primary key, each among the request's columns
CONFLICT_COLUMNS_FIELD: Final = "conflict_columns"

#: the columns an upsert's ``DO UPDATE`` sets from ``EXCLUDED``; none makes it ``DO NOTHING``
UPDATE_COLUMNS_FIELD: Final = "update_columns"

#: the envelope's field making its rows keys to delete: the request's columns are exactly the table's primary key
DELETE_FIELD: Final = "delete"

#: the envelope's field making its rows a versioned table's appended versions (or "gone" markers): inserted with no
#: conflict clause, as a copy is, but noted a row each as the upsert they replace was, never as a bulk copy's one
#: whole-table note. Never with :data:`ON_CONFLICT_FIELD` or :data:`DELETE_FIELD`
APPEND_FIELD: Final = "append"

#: the envelope's field naming the rows' IPC stream's SHA-256, base64url without padding (:func:`rows_digest`)
ROWS_DIGEST_FIELD: Final = "rows_sha256"

#: the envelope's field listing the columns (by position) whose values are each one's JSON text
JSON_COLUMNS_FIELD: Final = "json_columns"

#: the envelope's length, after the magic
_LENGTH: Final = struct.Struct(">I")

_NONE: Final = type(None)


class ArrowWriteDoorClosedError(PicklesWhole, ValueError):
    """the rows were not sent through the hub's Arrow write door, and nothing was sent: the hub holding the transaction
    announced no door (:data:`WRITE_ARROW_FIELD`), this process has no pyarrow, or the rows' Arrow does not fit one
    request. The caller writes them another way (an upsert's ``INSERT``); a ``ValueError``, as the refusal it replaces.

    :ivar reason: why, short, for the caller's slow-path count
    :ivar past_budget: the door is open and only these rows' Arrow is past one request: fewer of them may fit
    """

    def __init__(self, message: str, *, reason: str, past_budget: bool = False) -> None:
        super().__init__(message)
        self.reason = reason
        self.past_budget = past_budget


def arrow_copy_available() -> bool:
    """whether this process can send a copy's rows as Arrow (``pyarrow`` is installed).

    :return: whether it can
    :rtype: bool
    """
    return _PYARROW


class ArrowCopyRows:
    """a copy's rows as an IPC stream, and what the request's envelope says of them.

    :ivar ipc: the stream
    :ivar digest: its :func:`rows_digest`
    :ivar json_columns: the columns sent as JSON text, by position
    """

    __slots__ = ("digest", "ipc", "json_columns")

    def __init__(self, ipc: bytes, digest: str, json_columns: list[int]) -> None:
        self.ipc = ipc
        self.digest = digest
        self.json_columns = json_columns


def rows_digest(ipc: Any) -> str:
    """the SHA-256 of a request's rows, as its envelope names it.

    :param ipc: the rows' IPC stream, any buffer
    :ptype ipc: bytes | memoryview | pyarrow.Buffer
    :return: the digest, base64url without padding
    :rtype: str
    """
    digest = hashlib.sha256(ipc).digest()
    return str(base64.urlsafe_b64encode(digest).rstrip(b"="), "ascii")


#: the values read or converted in Python between two of the build's turns: few enough that no stretch nears
#: :data:`~threetears.core.loop_turns._HOLD_SECONDS` (4096 held the caller's loop a whole switch interval, 5 ms, on a loaded host; 256 still ran
#: 0.6 ms a slice on an oversubscribed test host)
_SLICE_VALUES: Final = 128

#: the stream's bytes copied out of Arrow's buffer at a time, with the build's turns between: one copy of a 12 MB stream
#: into bytes held the interpreter lock for its length (3.6 ms on a Linux container). Under the C allocator's 128 KiB
#: threshold for mapping fresh pages: a 1 MiB piece was a fresh mapping each time, 256 page faults taken with the lock
#: held (up to 4 ms of the kernel's time on a loaded host)
_PIECE_BYTES: Final = 1 << 16


def _converted(convert: Any, values: Sequence[Any], turns: _Turns) -> list[Any]:
    """``convert`` of each value, a slice at a time with the build's turns between.

    :param convert: the conversion
    :ptype convert: Callable[[Any], Any]
    :param values: the values
    :ptype values: Sequence[Any]
    :param turns: the build's turns
    :ptype turns: _Turns
    :return: the converted values
    :rtype: list[Any]
    """
    converted: list[Any] = []
    for start in range(0, len(values), _SLICE_VALUES):
        converted.extend(map(convert, values[start : start + _SLICE_VALUES]))
        turns.take()
    return converted


def _json_value(value: Any) -> str | None:
    """one value's JSON text, as the JSON request encodes it; ``None`` as null.

    :param value: the value, already as the rail carries it
    :ptype value: Any
    :return: the text
    :rtype: str | None
    """
    return None if value is None else json.dumps(value, default=json_default)


def _json_text(values: Sequence[Any], turns: _Turns) -> Any:
    """a column as each value's JSON text, as the JSON request encodes it; ``None`` as null.

    :param values: the values, already as the rail carries them
    :ptype values: Sequence[Any]
    :param turns: the build's turns
    :ptype turns: _Turns
    :return: the column
    :rtype: pyarrow.Array
    """
    return _sliced_array(_converted(_json_value, values, turns), pa.string(), turns)


def _sliced_array(values: Sequence[Any], arrow_type: Any, turns: _Turns) -> Any:
    """``values`` as one Arrow array of ``arrow_type``, converted a slice at a time with the build's turns between: one
    call over a whole column of text held the caller's loop for its length. Allocated from :data:`_POOL`.

    :param values: the values
    :ptype values: Sequence[Any]
    :param arrow_type: the type
    :ptype arrow_type: pyarrow.DataType
    :param turns: the build's turns
    :ptype turns: _Turns
    :return: the array
    :rtype: pyarrow.Array
    :raises OverflowError: for an integer the type cannot hold
    :raises UnicodeEncodeError: for a string UTF-8 cannot hold
    :raises pyarrow.ArrowException: for a value the type cannot hold
    """
    slices = []
    for start in range(0, len(values), _SLICE_VALUES):
        slices.append(pa.array(values[start : start + _SLICE_VALUES], arrow_type, memory_pool=_POOL))
        turns.take()
    return pa.concat_arrays(slices, memory_pool=_POOL) if slices else pa.array([], arrow_type, memory_pool=_POOL)


#: the Arrow type a column of one kind of value is sent as
_ARROW_KINDS: Final[dict[type, Any]] = (
    {str: pa.string(), int: pa.int64(), float: pa.float64(), bool: pa.bool_()} if _PYARROW else {}
)


def _kinds(values: Sequence[Any], turns: _Turns) -> set[type]:
    """the types of a column's values, ``None``'s left out, read a slice at a time with the build's turns between.

    :param values: the values
    :ptype values: Sequence[Any]
    :param turns: the build's turns
    :ptype turns: _Turns
    :return: the types
    :rtype: set[type]
    """
    kinds: set[type] = set()
    for start in range(0, len(values), _SLICE_VALUES):
        kinds.update(map(type, values[start : start + _SLICE_VALUES]))
        turns.take()
    kinds.discard(_NONE)
    return kinds


def _column_of(records: Sequence[Sequence[Any]], position: int, turns: _Turns) -> list[Any]:
    """one column of the rows, read a slice of rows at a time with the build's turns between.

    :param records: the rows
    :ptype records: Sequence[Sequence[Any]]
    :param position: the column's position in each row
    :ptype position: int
    :param turns: the build's turns
    :ptype turns: _Turns
    :return: the column's values
    :rtype: list[Any]
    """
    taken = operator.itemgetter(position)
    values: list[Any] = []
    for start in range(0, len(records), _SLICE_VALUES):
        values.extend(map(taken, records[start : start + _SLICE_VALUES]))
        turns.take()
    return values


def _one_object(values: Sequence[Any], turns: _Turns) -> bool:
    """whether every value of a column is one and the same object, never ``None``, read a slice at a time with the
    build's turns between: the identity alone, so no value is compared or converted.

    :param values: the values
    :ptype values: Sequence[Any]
    :param turns: the build's turns
    :ptype turns: _Turns
    :return: whether they are
    :rtype: bool
    """
    first = values[0] if values else None
    same = first is not None
    for start in range(0, len(values), _SLICE_VALUES):
        if not same:
            break
        same = all(map(operator.is_, values[start : start + _SLICE_VALUES], itertools.repeat(first)))
        turns.take()
    return same


def _kind_names(kinds: set[type]) -> str:
    """the kinds of value a column held, by name, sorted: a slow path's detail (``"UUID"``, ``"int,str"``).

    :param kinds: the kinds
    :ptype kinds: set[type]
    :return: their names, joined by commas
    :rtype: str
    """
    return ",".join(sorted(kind.__name__ for kind in kinds))


def _arrow_column(values: Sequence[Any], turns: _Turns, *, table: str = "", column: str = "") -> tuple[Any, bool]:
    """one column of a copy's rows as an Arrow array, and whether it is sent as JSON text.

    **One object in every row** (never ``None``) is converted once, as the JSON request converts it
    (``transport_param``), and laid out as that one value repeated: one Arrow value, or its JSON text where Arrow has
    no kind for it. WHY: ``save_rows`` stamps every row with one datetime object (``date_created``, ``date_updated``:
    the write's time), and this converted it once a row, counted as a slow path. Cobalt dev, 2026-12-10: one 4-row
    ``save_rows`` per writer holding (the reports pod's ``state_fingerprints``) took ``arrow_copy.converted_column``
    for its two stamp columns once per load. One object converts to one text, so the column is the one the conversion
    a row gave, value for value and type for type (``test_arrow_copy``), on every hub: the hub casts it as before,
    whichever engine it writes to. The identity is read only for a column bound for the slow path, so a column Arrow
    lays out as it is costs nothing more.

    :param values: the column's values, as the caller gave them
    :ptype values: Sequence[Any]
    :param turns: the build's turns
    :ptype turns: _Turns
    :param table: the table copied into, named in a slow path's log line; empty where the caller has none
    :ptype table: str
    :param column: the column, named in a slow path's log line
    :ptype column: str
    :return: the array, and whether its values are their JSON text
    :rtype: tuple[pyarrow.Array, bool]
    """
    kinds = _kinds(values, turns)
    slow = not kinds <= _ARROW_KINDS.keys() or len(kinds) > 1
    one = slow and _one_object(values, turns)
    count = len(values)
    if one:
        values = [transport_param(values[0])]
        kinds = {type(values[0])}
    elif slow:
        # converted as the JSON request converts them; a UUID, datetime, Decimal or bytes column is then text
        slow_path(
            _CONVERTED,
            count,
            "a column of mixed kinds or no arrow kind",
            detail={"table": table, "column": column, "kinds": _kind_names(kinds)},
        )
        values = _converted(transport_param, values, turns)
        kinds = _kinds(values, turns)
    kind = next(iter(kinds)) if len(kinds) == 1 else str if not kinds else None
    detail = {"table": table, "column": column, "kinds": _kind_names(kinds)}
    array: Any = None
    if kind in _ARROW_KINDS:
        try:
            array = (
                pa.repeat(pa.scalar(values[0], _ARROW_KINDS[kind]), count, memory_pool=_POOL)
                if one
                else _sliced_array(values, _ARROW_KINDS[kind], turns)
            )
        except OverflowError, UnicodeEncodeError, pa.ArrowException:
            # an integer past 64 bits, a string UTF-8 cannot hold: sent as its JSON text instead
            slow_path("arrow_copy.json_column", count, "arrow refused the column's values", detail=detail)
            array = None
    elif not one:
        slow_path("arrow_copy.json_column", count, "no arrow kind for the column after conversion", detail=detail)
    # every column sent as JSON text was counted above, but one object's: its one text is laid out repeated
    return (
        (array, False)
        if array is not None
        else (pa.repeat(pa.scalar(_json_value(values[0]), pa.string()), count, memory_pool=_POOL), True)
        if one
        else (_json_text(values, turns), True)
    )


#: the slow-path site of a column converted value by value in Python before it is Arrow (:func:`_arrow_column`,
#: :func:`_text_cast_array`)
_CONVERTED: Final = "arrow_copy.converted_column"


def _encoded_jsonb_text(value: Any) -> str | None:
    """a jsonb value's JSON text as today's ``INSERT`` binds it, from the value
    :func:`~threetears.core.backends.schema_sql.normalize_write_value` left (``encode_jsonb``'s): ``None`` for SQL NULL,
    never the text ``null``. Never ``encode_jsonb`` again: a JSON string scalar it decoded would be decoded twice.

    :param value: the value as bound
    :ptype value: Any
    :return: the text, or None
    :rtype: str | None
    """
    return None if value is None else json.dumps(transport_param(value), default=json_default)


def _jsonb_text(value: Any) -> str | None:
    """a caller's jsonb value as the JSON text today's ``INSERT`` binds:
    ``json.dumps(transport_param(encode_jsonb(v)), default=json_default)``; ``None`` where ``encode_jsonb`` gives
    ``None`` (a null, and the text ``"null"``), so it lands SQL NULL as it does today.

    :param value: the caller's value: dict, list, JSON text or None
    :ptype value: Any
    :return: the text, or None
    :rtype: str | None
    :raises TypeError: for a value ``encode_jsonb`` refuses
    :raises ValueError: for text that is not JSON
    """
    return _encoded_jsonb_text(encode_jsonb(value))


def _texts(convert: Any, values: Sequence[Any], turns: _Turns) -> list[str | None]:
    """``convert`` of each value, a turn looked at after every one: one value may be a thousand floats.

    :param convert: the conversion
    :ptype convert: Callable[[Any], str | None]
    :param values: the values
    :ptype values: Sequence[Any]
    :param turns: the build's turns
    :ptype turns: _Turns
    :return: the texts
    :rtype: list[str | None]
    """
    texts: list[str | None] = []
    for value in values:
        texts.append(convert(value))
        turns.take()
    return texts


def _text_cast_values(values: Sequence[Any], kind: str, turns: _Turns) -> Any:
    """a jsonb or vector column of a copy's rows (the values as bound, :func:`_encoded_jsonb_text`) as the Arrow
    ``string`` the hub casts (:data:`WRITE_ARROW_JSON_VECTOR_FIELD`), never JSON text among the request's
    ``json_columns``.

    A jsonb value is a Python dict or list here: its JSON text is a ``json.dumps`` a value, which no Arrow kernel
    makes, so it is counted (:data:`_CONVERTED`). Measured: the whole Arrow build of 1,000 rows of a key and a jsonb
    value of ~250 bytes, 6.6 ms of CPU, against 6.2 ms for the same rows sent as a JSON column before (Apple M-series,
    CPython 3.14, 2026-12-03); the ``INSERT`` it replaces encoded the same values for its request. A vector is already
    its text (``encode_vector`` ran as the value was bound) and is laid out by Arrow as it is: 28 ms for 1,000 rows
    of vector(1024) text, no value converted.

    :param values: the column's values, as bound
    :ptype values: Sequence[Any]
    :param kind: ``"jsonb"`` or ``"vector"``
    :ptype kind: str
    :param turns: the build's turns
    :ptype turns: _Turns
    :return: the column
    :rtype: pyarrow.Array
    """
    kinds = _kinds(values, turns)
    if kinds <= {str} and kind == _VECTOR:
        return _sliced_array(values, pa.string(), turns)
    if kinds:
        slow_path(_CONVERTED, len(values), f"a {kind} column's values as the text the hub casts")
    convert = _encoded_jsonb_text if kind == _JSONB else encode_vector
    return _sliced_array(_texts(convert, values, turns), pa.string(), turns)


def copy_rows_arrow(
    columns: Sequence[str],
    records: Sequence[Sequence[Any]],
    *,
    loop: asyncio.AbstractEventLoop | None = None,
    text_cast: Mapping[str, str] | None = None,
    table: str = "",
) -> ArrowCopyRows:
    """a copy's rows as an Arrow IPC stream, one column per copied column, named as they are.

    Blocking, and CPU for as long as the rows are many: run it on a thread, as the JSON request is encoded. The rows
    are the caller's Python objects, so reading them holds the interpreter lock wherever it runs (handing them to a
    process would hold it as long, to pickle them); the build takes turns with the caller's event loop instead
    (:class:`~threetears.core.loop_turns.LoopTurns`), holding the lock at most a few milliseconds at a time.

    :param columns: the columns each row supplies, in order
    :ptype columns: Sequence[str]
    :param records: the rows' values, each in the order of ``columns``
    :ptype records: Sequence[Sequence[Any]]
    :param loop: the caller's event loop, handed each of the build's turns; None for a build off any loop
    :ptype loop: asyncio.AbstractEventLoop | None
    :param text_cast: the jsonb and vector columns, by name, each to its type tag (``"jsonb"``, ``"vector"``): sent as
        the Arrow ``string`` the hub casts (:data:`WRITE_ARROW_JSON_VECTOR_FIELD`, :func:`_text_cast_values`), never
        among the JSON columns; only to a hub that announced it
    :ptype text_cast: Mapping[str, str] | None
    :param table: the table copied into, for the log line of a column that takes a slow path (never a metric label);
        empty where the caller has none
    :ptype table: str
    :return: the stream, its digest and its JSON columns
    :rtype: ArrowCopyRows
    :raises ImportError: without pyarrow
    :raises ValueError: when a row is not as wide as ``columns``
    """
    if not _PYARROW:
        raise ImportError("a copy's rows as Arrow need pyarrow: install 3tears[snapshot]")
    turns = _Turns(loop)
    cast = text_cast or {}
    width = len(columns)
    for start in range(0, len(records), _SLICE_VALUES):
        if any(len(record) != width for record in records[start : start + _SLICE_VALUES]):
            raise ValueError(f"a row has other than {width} values, one for each column")
        turns.take()
    arrays = []
    json_columns = []
    for position in range(width):
        # one column at a time, never the whole transposition in one call: each call holds the interpreter lock
        # for its length, and the caller's event loop runs between them
        values = _column_of(records, position, turns)
        kind = cast.get(columns[position])
        array, as_json = (
            (_text_cast_values(values, kind, turns), False)
            if kind is not None
            else _arrow_column(values, turns, table=table, column=columns[position])
        )
        turns.take()
        arrays.append(array)
        if as_json:
            json_columns.append(position)
    table = pa.Table.from_arrays(arrays, names=list(columns))
    turns.take()
    ipc = _stream_bytes(_ipc_stream(table, turns), turns)
    return ArrowCopyRows(ipc, rows_digest(ipc), json_columns)


def _ipc_stream(table: Any, turns: _Turns) -> Any:
    """the rows' IPC stream, written by Arrow with the interpreter lock released, then a turn: the build's hold counts
    from there.

    :param table: the rows
    :ptype table: pyarrow.Table
    :param turns: the build's turns
    :ptype turns: _Turns
    :return: the stream's buffer
    :rtype: pyarrow.Buffer
    """
    sink = pa.BufferOutputStream(memory_pool=_POOL)
    with pa_ipc.new_stream(sink, table.schema) as writer:
        writer.write_table(table)
    turns.hand()
    return sink.getvalue()


def _stream_bytes(stream: Any, turns: _Turns) -> bytes:
    """an IPC stream's buffer as bytes, copied out :data:`_PIECE_BYTES` at a time with the build's turns between.

    CPython's ``bytes.join`` copies with the interpreter lock released once its result passes 1 MB and every part is
    ``bytes`` (never a ``memoryview``), so the pieces are joined, and the request framed from these bytes
    (:func:`framed_copy_request`), without holding the caller's loop.

    :param stream: the stream's buffer
    :ptype stream: pyarrow.Buffer
    :param turns: the build's turns
    :ptype turns: _Turns
    :return: the stream
    :rtype: bytes
    """
    pieces: list[bytes] = []
    for start in range(0, stream.size, _PIECE_BYTES):
        pieces.append(stream.slice(start, min(_PIECE_BYTES, stream.size - start)).to_pybytes())
        turns.take()
    return b"".join(pieces)


def framed_copy_request(envelope: bytes, ipc: bytes) -> bytes:
    """the wire bytes of an Arrow copy request: the magic, the envelope's length, the envelope, the rows.

    :param envelope: the envelope, as the request's JSON is encoded (its proof included)
    :ptype envelope: bytes
    :param ipc: the rows' IPC stream
    :ptype ipc: bytes
    :return: the request
    :rtype: bytes
    """
    return b"".join((_COPY_ARROW_MAGIC, _LENGTH.pack(len(envelope)), envelope, ipc))


def split_copy_request(data: bytes | memoryview) -> tuple[memoryview, int] | None:
    """an Arrow copy request's envelope and where its rows start; ``None`` for a request that is not one.

    :param data: the request's bytes
    :ptype data: bytes | memoryview
    :return: the envelope (a view of ``data``) and the offset of the rows' IPC stream
    :rtype: tuple[memoryview, int] | None
    :raises ValueError: when the request starts as one but its envelope runs past its end
    """
    view = memoryview(data)
    found: tuple[memoryview, int] | None = None
    if bytes(view[: len(_COPY_ARROW_MAGIC)]) == _COPY_ARROW_MAGIC:
        start = len(_COPY_ARROW_MAGIC) + _LENGTH.size
        if len(view) < start:
            raise ValueError("an Arrow copy request cut short before its envelope")
        (size,) = _LENGTH.unpack_from(view, len(_COPY_ARROW_MAGIC))
        if start + size > len(view):
            raise ValueError("an Arrow copy request's envelope runs past its end")
        found = view[start : start + size], start + size
    return found


# ── the write door (WRITE_ARROW_FIELD): a caller's Arrow table upserted, copied or deleted as it is ──────────────────

#: the values one :func:`arrow_python_rows` / :func:`arrow_python_columns` call turns into Python objects: one
#: ``to_pylist`` holds the interpreter lock for its whole length, so a table is read a slice at a time and the caller's
#: event loop runs between them (8,192 values, ~1 ms)
_PYTHON_VALUES: Final = 8192

#: the timestamp units a timestamp column is widened from to microseconds, losing nothing (``ns`` would: refused)
_WIDENED_UNITS: Final = frozenset({"s", "ms", "us"})


def write_type(arrow_type: Any, *, as_utc: bool = False) -> Any:
    """the Arrow type the write door carries a column of ``arrow_type`` as, the cast losing nothing; ``None`` when it
    carries no such column (the caller writes the rows as Python values instead).

    The door reads ``string``, ``int64``, ``float64``, ``bool``, ``decimal128``, ``timestamp[us, UTC]``,
    ``timestamp[us]`` and ``date32`` (``WIRE.md`` section 4), each landing what its values sent as JSON land. So text
    of any layout is ``string``; any signed integer and an unsigned one under 64 bits ``int64``; any float
    ``float64``; a decimal of 38 digits or fewer ``decimal128``; a timestamp in seconds to microseconds is in
    microseconds, at UTC when it carries a zone (the instant kept) and naive when not; ``date64`` is ``date32``; a
    dictionary is its values'; a column of nulls only is ``string``. ``uint64`` (past ``int64``), a timestamp in
    nanoseconds (finer than the door), binary, nested and every other type are carried by none.

    :param arrow_type: the column's type
    :ptype arrow_type: pyarrow.DataType
    :param as_utc: the table's column is ``timestamptz``: a naive timestamp is read as UTC, as
        :func:`~threetears.core.backends.schema_sql.coerce_datetime_for_write_tz` reads a naive datetime
    :ptype as_utc: bool
    :return: the type carried, or None
    :rtype: pyarrow.DataType | None
    """
    types = pa.types
    if types.is_dictionary(arrow_type):
        arrow_type = arrow_type.value_type
    carried: Any = None
    if types.is_string(arrow_type) or types.is_large_string(arrow_type) or types.is_string_view(arrow_type):
        carried = pa.string()
    elif types.is_null(arrow_type):
        carried = pa.string()
    elif types.is_boolean(arrow_type):
        carried = pa.bool_()
    elif types.is_signed_integer(arrow_type) or (types.is_unsigned_integer(arrow_type) and arrow_type.bit_width < 64):
        carried = pa.int64()
    elif types.is_floating(arrow_type):
        carried = pa.float64()
    elif types.is_decimal(arrow_type) and arrow_type.precision <= 38:
        carried = pa.decimal128(arrow_type.precision, arrow_type.scale)
    elif types.is_timestamp(arrow_type) and arrow_type.unit in _WIDENED_UNITS:
        carried = pa.timestamp("us", tz="UTC") if arrow_type.tz is not None or as_utc else pa.timestamp("us")
    elif types.is_date(arrow_type):
        carried = pa.date32()
    return carried


def with_typed_constants(table: Any, values: Mapping[str, tuple[Any, Any]]) -> Any:
    """``table`` with each of ``values`` as a column holding one value in every row, of the Arrow type named with it:
    replacing a column of that name, else added after the rest. Laid out by Arrow, never a Python value a row, and
    never a type inferred from the value. A versioned table's "gone" markers (the scope, the epoch, the flag).

    :param table: the rows
    :ptype table: pyarrow.Table
    :param values: each column's one value and its Arrow type
    :ptype values: Mapping[str, tuple[Any, pyarrow.DataType]]
    :return: the rows with them
    :rtype: pyarrow.Table
    """
    for name, (value, kind) in values.items():
        column = pa.repeat(pa.scalar(value, kind), table.num_rows, memory_pool=_POOL)
        position = table.schema.get_field_index(name)
        table = table.set_column(position, name, column) if position >= 0 else table.append_column(name, column)
    return table


def with_constant_columns(table: Any, values: Mapping[str, datetime | int | bool]) -> Any:
    """``table`` with each of ``values`` as a column holding it in every row: replacing a column of that name, else
    added after the rest. Laid out by Arrow, never a Python value a row. A write's stamps: its times (``date_created``,
    ``date_updated``), aware datetimes, as ``timestamp[us, UTC]``; its epoch (``epoch``), an int, as ``int64``; a
    stamped table's ``gone`` flag, a bool, as ``bool``.

    :param table: the rows
    :ptype table: pyarrow.Table
    :param values: each column's one value, an aware datetime, an int or a bool
    :ptype values: Mapping[str, datetime | int | bool]
    :return: the rows with them
    :rtype: pyarrow.Table
    """
    for name, value in values.items():
        # a bool before an int: Python's bool is an int
        kind = (
            pa.bool_()
            if isinstance(value, bool)
            else pa.int64()
            if isinstance(value, int)
            else pa.timestamp("us", tz="UTC")
        )
        column = pa.repeat(pa.scalar(value, kind), table.num_rows, memory_pool=_POOL)
        position = table.schema.get_field_index(name)
        table = table.set_column(position, name, column) if position >= 0 else table.append_column(name, column)
    return table


def with_time_filled(table: Any, name: str, value: datetime) -> Any:
    """``table`` with its column ``name`` as ``timestamp[us, UTC]``, each row's own time kept and ``value`` in every
    row that has none. Laid out by Arrow, never a Python value a row. A versioned table's new version keeps the
    ``date_created`` its writer carried forward from the key's first version, and a row with none (a new key) is
    stamped with the write's time (``SchemaBackedCollection.save_arrow``).

    :param table: the rows, holding the column
    :ptype table: pyarrow.Table
    :param name: the column
    :ptype name: str
    :param value: the time a row with none is given, an aware datetime
    :ptype value: datetime
    :return: the rows with it
    :rtype: pyarrow.Table
    """
    kind = pa.timestamp("us", tz="UTC")
    position = table.schema.get_field_index(name)
    column = pc.fill_null(pc.cast(table.column(position), kind), pa.scalar(value, kind))
    return table.set_column(position, name, column)


def column_min(table: Any, name: str) -> Any:
    """the least value of one column of an Arrow table, read by Arrow (never a Python value a row): None for a table of
    no rows or a column all null. How a write reads its rows' lowest row epoch, the stamp its request names.

    :param table: the rows
    :ptype table: pyarrow.Table
    :param name: the column
    :ptype name: str
    :return: the least value, as Python, or None
    :rtype: Any
    """
    return pc.min(table.column(name), memory_pool=_POOL).as_py()


def column_max(table: Any, name: str) -> Any:
    """:func:`column_min`'s greatest value: a write's highest row epoch, what its transaction touches its scopes with.

    :param table: the rows
    :ptype table: pyarrow.Table
    :param name: the column
    :ptype name: str
    :return: the greatest value, as Python, or None
    :rtype: Any
    """
    return pc.max(table.column(name), memory_pool=_POOL).as_py()


#: the values of a nested column (a vector given as a list of floats) read into Python between two of the build's turns:
#: 8 vectors of 1,024 floats are about 8,000 Python floats, ~0.3 ms
_NESTED_SLICE_VALUES: Final = 8

#: float32's greatest finite value: a float64 past it is past what pgvector's ``strtof`` stores (it refuses it, or rounds
#: it down to this), so a vector holding one keeps today's text (:func:`_vector_list_text`)
_FLOAT32_MAX: Final = 3.4028234663852886e38

#: the vectors one Arrow call turns to text at a time (:func:`_vector_list_text`): 2,048 vectors of 1,024 floats are
#: ~25 MB of text, well inside a ``string`` array's 2 GiB of offsets however many rows the column holds
_VECTOR_TEXT_ROWS: Final = 2048


def _vector_list_text(column: Any) -> Any | None:
    """a vector column given as a list of float32 or float64 as the Arrow ``string`` the hub casts, by Arrow alone (no
    value read into Python); None where it is not such a column, or holds a value only today's text is sure to be
    refused for exactly as today (:func:`_text_cast_array` then builds that text).

    Each value is ``[`` + Arrow's cast of each float to text, joined by ``,``, + ``]``, a null vector a null. Not
    today's text character for character (``1e-7`` for ``1e-07``, ``-0`` for ``-0.0``, ``1`` for ``1.0``, no space
    after a comma), but the float4 pgvector stores for each number is the same: its ``vector_in`` reads each number
    with ``strtof`` (decimal straight to float32, rounded to nearest) and skips whitespace around it; Arrow's float to
    text is double-conversion's shortest round-trip text, closest to the value (``ToShortest`` for a float64,
    ``ToShortestSingle`` for a float32), the same decimal value Python's ``repr`` gives a float64, and for a float32
    a text whose nearest float32 is the value itself, as the float64 ``repr`` of that float32 is. Proven over the
    awkward values and random ones by ``tests/unit/backends/test_vector_text_float4.py``.

    Kept on today's text: a null inside a vector (``binary_join`` would make the whole vector null, where today sends
    ``null`` and the database refuses the text), a NaN or an infinity (today's ``NaN``/``Infinity``), and a float64
    past :data:`_FLOAT32_MAX` (refused out of range, the message quoting today's text): each such write is refused,
    with the very text and message it is refused with today.

    :param column: the column
    :ptype column: pyarrow.Array | pyarrow.ChunkedArray
    :return: the column as text, or None
    :rtype: pyarrow.ChunkedArray | None
    """
    types = pa.types
    arrow_type = column.type
    large = types.is_large_list(arrow_type)
    if not (types.is_list(arrow_type) or large or types.is_fixed_size_list(arrow_type)):
        return None
    value_type = arrow_type.value_type
    if not (types.is_float32(value_type) or types.is_float64(value_type)):
        return None
    values = pc.list_flatten(column, memory_pool=_POOL)
    usable = pc.is_finite(values, memory_pool=_POOL)
    if types.is_float64(value_type):
        within = pc.less_equal(pc.abs(values, memory_pool=_POOL), _FLOAT32_MAX, memory_pool=_POOL)
        usable = pc.and_(usable, within, memory_pool=_POOL)
    if values.null_count or not pc.all(usable, min_count=0, memory_pool=_POOL).as_py():
        return None
    texts = pa.large_list(pa.string()) if large else pa.list_(pa.string())
    chunks: list[Any] = []
    for start in range(0, len(column), _VECTOR_TEXT_ROWS):
        joined = pc.binary_join(
            pc.cast(column.slice(start, _VECTOR_TEXT_ROWS), texts, memory_pool=_POOL), ",", memory_pool=_POOL
        )
        framed = pc.binary_join_element_wise("[", joined, "]", "", memory_pool=_POOL)
        chunks.extend(framed.chunks if isinstance(framed, pa.ChunkedArray) else [framed])
    return pa.chunked_array(chunks, pa.string())


def text_cast_type() -> Any:
    """the Arrow type a jsonb or vector column is carried as (:data:`WRITE_ARROW_JSON_VECTOR_FIELD`): ``string``, never
    ``large_string`` (the hub refuses it for these columns).

    :return: the type
    :rtype: pyarrow.DataType
    """
    return pa.string()


def _text_cast_array(column: Any, kind: str, loop: asyncio.AbstractEventLoop | None = None) -> Any:
    """a caller's Arrow column of a jsonb or vector column as the Arrow ``string`` the hub casts
    (:data:`WRITE_ARROW_JSON_VECTOR_FIELD`): each value the text today's ``INSERT`` binds for the value
    :func:`arrow_python_rows` reads from it (jsonb: :func:`_jsonb_text`; vector: ``encode_vector``), a null where that
    is ``None``. Blocking: run it on the build thread.

    By Arrow alone, no value read into Python: a column of nulls only; a vector given as text (``string``,
    ``large_string``, ``string_view``, a dictionary of them), whose ``encode_vector`` is the text itself; a vector
    given as a list of float32 or float64, whose text is Arrow's and stores the float4 today's does
    (:func:`_vector_list_text`). Measured per 1,000 vectors of 1,024 float32, CPU (``process_time``), median of 7,
    back to back on a busy machine (load 9-12; Apple M4, CPython 3.14, pyarrow 25, 2026-12-03): 124-130 ms, against
    660 ms for the ``to_pylist`` and ``json.dumps`` of each it replaced; 61 ms at load 3.

    Every other column is read into Python and converted a value at a time, counted (:data:`_CONVERTED`), because no
    Arrow kernel gives the same text:

    - jsonb as text: today's ``INSERT`` binds ``json.dumps`` of ``json.loads`` of the text, which rewrites it
      (``{"k":1}`` is sent ``{"k": 1}``, ``0.10000000000000000001`` is sent ``0.1``, the text ``null`` is SQL NULL)
      and refuses text that is not JSON on the pod. Measured 8.9 ms of CPU per 1,000 values of ~250 bytes (this
      function, Apple M-series, CPython 3.14, 2026-12-03).
    - jsonb as a struct, list or map: the dict or list ``to_pylist`` gives, as ``save_rows`` sends it. Measured 6.3 ms
      per 1,000 such values.
    - vector as a list of floats holding a null, a NaN or an infinity, or of a float64 past float32's range, or of
      another number type: ``json.dumps`` of the floats, Python's ``repr`` of each, as today's ``save_rows`` sends it,
      so the database refuses it as it does today.

    :param column: the column
    :ptype column: pyarrow.Array | pyarrow.ChunkedArray
    :param kind: ``"jsonb"`` or ``"vector"``
    :ptype kind: str
    :param loop: the caller's event loop, handed the build's turns; None off any loop
    :ptype loop: asyncio.AbstractEventLoop | None
    :return: the column as text
    :rtype: pyarrow.Array | pyarrow.ChunkedArray
    :raises TypeError: for a jsonb value ``encode_jsonb`` refuses
    :raises ValueError: for jsonb text that is not JSON
    """
    types = pa.types
    if types.is_dictionary(column.type):
        column = pc.cast(column, column.type.value_type, memory_pool=_POOL)
    arrow_type = column.type
    if types.is_null(arrow_type):
        return pa.nulls(len(column), pa.string(), memory_pool=_POOL)
    if kind == _VECTOR and (
        types.is_string(arrow_type) or types.is_large_string(arrow_type) or types.is_string_view(arrow_type)
    ):
        return column if types.is_string(arrow_type) else pc.cast(column, pa.string(), memory_pool=_POOL)
    if kind == _VECTOR:
        text = _vector_list_text(column)
        if text is not None:
            return text
    turns = _Turns(loop)
    slow_path(_CONVERTED, len(column), f"a {kind} column given as {arrow_type} read and converted a value at a time")
    nested = types.is_list(arrow_type) or types.is_large_list(arrow_type) or types.is_fixed_size_list(arrow_type)
    step = _NESTED_SLICE_VALUES if nested else _SLICE_VALUES
    values: list[Any] = []
    for start in range(0, len(column), step):
        values.extend(column.slice(start, step).to_pylist())
        turns.take()
    return _sliced_array(_texts(_jsonb_text if kind == _JSONB else encode_vector, values, turns), pa.string(), turns)


def planned_write_table(
    table: Any,
    columns: Sequence[tuple[str, str | None, Any]],
    *,
    sort_by: Sequence[str] = (),
    text_cast: Mapping[str, str] | None = None,
    loop: asyncio.AbstractEventLoop | None = None,
) -> Any:
    """the request's table: each of ``columns`` cast to the type the door carries it as, or all nulls where the rows
    supply none, in that order; ordered by ``sort_by`` (a copy's key, the order a bulk load into YugabyteDB wants).

    :param table: the rows
    :ptype table: pyarrow.Table
    :param columns: each column sent: its name, the rows' column it is read from (None: nulls) and its type
        (:func:`write_type`; None with no column read: text)
    :ptype columns: Sequence[tuple[str, str | None, pyarrow.DataType | None]]
    :param sort_by: the columns the rows are ordered by, ascending; none keeps the rows' order
    :ptype sort_by: Sequence[str]
    :param text_cast: the jsonb and vector columns sent, by name, each to its type tag: sent as the text the hub casts
        (:func:`_text_cast_array`)
    :ptype text_cast: Mapping[str, str] | None
    :param loop: the caller's event loop, handed the turns of a column converted a value at a time; None off any loop
    :ptype loop: asyncio.AbstractEventLoop | None
    :return: the table
    :rtype: pyarrow.Table
    :raises pyarrow.ArrowInvalid: for a value its type cannot hold
    """
    cast = text_cast or {}
    arrays = []
    for name, source, carried in columns:
        if source is None:
            # text nulls: a null lands NULL whatever the table's column, as a JSON null does
            arrays.append(pa.nulls(table.num_rows, carried or pa.string(), memory_pool=_POOL))
        elif name in cast:
            arrays.append(_text_cast_array(table.column(source), cast[name], loop))
        else:
            column = table.column(source)
            if pa.types.is_dictionary(column.type):
                column = pc.cast(column, column.type.value_type, memory_pool=_POOL)
            arrays.append(column if column.type == carried else pc.cast(column, carried, memory_pool=_POOL))
    planned = pa.Table.from_arrays(arrays, names=[name for name, _source, _carried in columns])
    if sort_by and planned.num_rows > 1:
        order = pc.sort_indices(planned, sort_keys=[(name, "ascending") for name in sort_by], memory_pool=_POOL)
        planned = pc.take(planned, order, memory_pool=_POOL)
    return planned


def first_request_rows(table: Any, limit: int) -> int:
    """how many rows the first request of ``table`` tries: all of them when Arrow's layout of them fits ``limit``,
    else their share of it, a tenth spare for what the stream adds (its schema, each buffer's padding).

    :param table: the rows
    :ptype table: pyarrow.Table
    :param limit: the bytes one request's rows may come to
    :ptype limit: int
    :return: the rows, at least one
    :rtype: int
    """
    size = int(table.nbytes)
    rows = int(table.num_rows)
    return rows if size <= limit else max(1, rows * limit * 9 // (10 * size))


def write_request_rows(
    table: Any, start: int, rows: int, limit: int, loop: asyncio.AbstractEventLoop | None = None
) -> tuple[ArrowCopyRows, int]:
    """one request's rows of ``table`` from ``start``: ``rows`` of them, fewer while their IPC stream is past
    ``limit`` bytes. A statement cut by Arrow slices, never a Python value a row.

    Blocking: run it on the copy build thread. The stream is written by Arrow and copied out with the build's turns
    with the caller's loop (:func:`_ipc_stream`, :func:`_stream_bytes`).

    :param table: the rows, every column as the door carries it (:func:`planned_write_table`)
    :ptype table: pyarrow.Table
    :param start: the first row
    :ptype start: int
    :param rows: the rows to try, at least one
    :ptype rows: int
    :param limit: the bytes one request's rows may come to
    :ptype limit: int
    :param loop: the caller's event loop, handed the build's turns; None off any loop
    :ptype loop: asyncio.AbstractEventLoop | None
    :return: the request's rows, and how many rows of ``table`` they are
    :rtype: tuple[ArrowCopyRows, int]
    :raises ImportError: without pyarrow
    :raises ValueError: when one row alone is past ``limit``
    """
    if not _PYARROW:
        raise ImportError("an Arrow write needs pyarrow: install 3tears[snapshot]")
    turns = _Turns(loop)
    while True:
        piece = table.slice(start, rows)
        stream = _ipc_stream(piece, turns)
        if stream.size <= limit:
            break
        if piece.num_rows <= 1:
            raise ValueError(f"one row's Arrow stream is {stream.size} bytes, past the request's {limit}")
        rows = max(1, min(piece.num_rows - 1, piece.num_rows * limit * 9 // (10 * stream.size)))
    ipc = _stream_bytes(stream, turns)
    return ArrowCopyRows(ipc, rows_digest(ipc), []), int(piece.num_rows)


def arrow_python_columns(table: Any, names: Sequence[str], turns: _Turns | None = None) -> list[list[Any]]:
    """the values of ``names`` in ``table`` as Python objects, a column each, read a slice at a time
    (:data:`_PYTHON_VALUES`) so the caller's loop runs between them. Run it on a thread.

    :param table: the rows
    :ptype table: pyarrow.Table
    :param names: the columns
    :ptype names: Sequence[str]
    :param turns: the thread's turns with the caller's loop, handed one between slices; None to let the switch
        interval share the lock
    :ptype turns: LoopTurns | None
    :return: each column's values, in row order
    :rtype: list[list[Any]]
    """
    columns: list[list[Any]] = []
    for name in names:
        column = table.column(name)
        values: list[Any] = []
        for start in range(0, len(column), _PYTHON_VALUES):
            values.extend(column.slice(start, _PYTHON_VALUES).to_pylist())
            if turns is not None:
                turns.take()
        columns.append(values)
    return columns


def arrow_python_rows(table: Any) -> list[dict[str, Any]]:
    """``table``'s rows as Python dicts (``to_pylist``), read a slice of rows at a time so the caller's loop runs
    between them. Run it on a thread.

    :param table: the rows
    :ptype table: pyarrow.Table
    :return: the rows
    :rtype: list[dict[str, Any]]
    """
    step = max(1, _PYTHON_VALUES // max(1, table.num_columns))
    rows: list[dict[str, Any]] = []
    for start in range(0, table.num_rows, step):
        rows.extend(table.slice(start, step).to_pylist())
    return rows
