"""DuckDB L1 cache backend with thread-local connections and type-aware serialization.

Uses an in-memory DuckDB database. Schema is derived from SQLAlchemy metadata,
with type-aware serialization/deserialization. DuckDB is an optional dependency.

An exact ``NUMERIC(p, s)`` column (``p`` at most 38, DuckDB's widest) is a DuckDB ``DECIMAL(p, s)``,
which answers the ``Decimal`` L3 answers and still sums and compares as a number. One wider, or with
no declared precision and scale, has no exact DuckDB type, and is refused when its table is created
(:class:`~threetears.core.cache.base.UnsupportedL1ColumnError`): never kept as a binary float.
"""

from __future__ import annotations

import enum
import hashlib
import json
import queue
import threading
import time
import weakref
import uuid
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from datetime import time as time_of_day
from decimal import Decimal
from pathlib import Path
from types import MappingProxyType
from typing import Annotated, Any, Final, Literal, Protocol, get_args

from sqlalchemy import Boolean, Date, DateTime, Float, Integer, LargeBinary, String, Text, Time
from sqlalchemy.dialects.postgresql import JSONB, TIMESTAMP, TSVECTOR, UUID
from sqlalchemy.sql.sqltypes import ARRAY
from sqlalchemy.sql.sqltypes import UUID as UuidType  # noqa: N811

from threetears.interfaces.keyed.rows import DeclaredKey, KeyColumn, KeyColumns
from threetears.core.backends.schema_sql import PGVECTOR_TYPES, json_default
from threetears.core.cache.duckdb_binds import KEYS, run_bound, run_joined
from threetears.core.declared import whole_read
from threetears.core.cache.base import (
    build_select_clause,
    bulk_columns,
    exact_decimal_type,
    stored_decimal,
    stored_date,
    stored_instant,
    stored_instant_text,
    stored_time,
)
from threetears.core.sql_fragments import quote_identifier
from threetears.core.utils.cpu_quota import effective_cpu_count
from threetears.observe import contain, get_logger, slow_path

__all__ = [
    "STAGE_PREFIX",
    "WholeKind",
    "DuckDBBackend",
    "PartitionReplacement",
    "StagedChange",
    "arrow_rows",
    "fetch_arrow",
    "fetch_arrow_sized",
    "query_arrow",
    "read_arrow",
    "ArrowRead",
]

try:
    import duckdb

    from threetears.core.utils.duckdb_module import release_default_threads

    release_default_threads()

    _HAS_DUCKDB = True
except ImportError:
    _HAS_DUCKDB = False

try:
    from uuid_utils import UUID as _UuidUtilsUUID

    _UUID_TYPES: tuple[type, ...] = (uuid.UUID, _UuidUtilsUUID)
except ImportError:
    _UUID_TYPES = (uuid.UUID,)

try:
    import pyarrow as pa
    import pyarrow.compute as pc

    _PYARROW = True
except ImportError:  # NOSILENT: the snapshot extra is optional; bulk writes bind value by value without it, said once
    _PYARROW = False

if _PYARROW:
    # 3tears' own module, outside the try: a failure to import it is a failure, never "no Arrow here"
    from threetears.core.arrow_keys import last_rows, zoned_instant_texts


log = get_logger(__name__)


@dataclass(frozen=True)
class PartitionReplacement:
    """everything one scope of a table is to hold: its rows, or an Arrow table of them.

    The scope is the rows whose ``column`` equals ``value`` (``IS NULL`` for ``None``). Give
    ``arrow`` (an Arrow table, as :meth:`DuckDBBackend.export_partition` writes one) or ``rows``
    (mappings, written as :meth:`DuckDBBackend.upsert_many` writes them, which needs the
    ``primary_key``); neither, or an empty one, leaves the scope empty. With ``append`` the scope
    keeps what it holds and the rows are added after it, in the same transaction as every other
    replacement: for a table rows are only ever added to.

    :ivar table: a table the backend created
    :ivar column: the scope column
    :ivar value: the scope's value
    :ivar rows: the scope's rows as mappings
    :ivar arrow: the scope's rows as an Arrow table
    :ivar primary_key: the table's key, for ``rows``
    :ivar append: add the rows to what the scope holds rather than replace it
    """

    table: str
    column: str
    value: Any
    rows: Sequence[Mapping[str, Any]] | None = None
    arrow: Any = None
    primary_key: KeyColumn | KeyColumns = "id"
    append: bool = False


#: what every staging table's name begins with (:meth:`DuckDBBackend.stage_rows`): never a table a caller declares
STAGE_PREFIX: Final = "__stage__"

#: the one-row table :meth:`DuckDBBackend.apply_staged` writes its ``mark`` to, in the change's own transaction: a
#: reader reads it from its own snapshot (:meth:`DuckDBBackend.staged_mark`), so the mark it reads is exactly the
#: change its snapshot holds
_STAGE_MARK_TABLE: Final = "__staged_mark__"


#: the declared whole reads (:func:`threetears.core.declared.whole_read`) a whole change is staged under: a table read
#: whole at a cold start (a first start, from L3 or a checkpoint, or an operator's reset), a schema change, or a writer
#: older than a rolling upgrade's whole record, or a running copy's reload of one table from the writer's full on the
#: delta-files volume (a recovery: Pace 2026-11-26). The change carries the kind that staged it, so its apply empties
#: the table under the same declaration (:meth:`DuckDBBackend.apply_staged`)
WholeKind = Literal["cold_start", "schema_change", "rolling_upgrade", "recovery"]

#: :data:`WholeKind`'s values, for the run-time check
_WHOLE_KINDS: Final[frozenset[str]] = frozenset(get_args(WholeKind))


@dataclass(frozen=True, slots=True)
class StagedChange:
    """one table's part of a change applied in one transaction (:meth:`DuckDBBackend.apply_staged`).

    The rows of the keys in ``keys`` (a staging table of the key's columns, :meth:`DuckDBBackend.stage_keys`) leave
    the table, or every row when ``whole`` (``keys`` is then only dropped); then the rows in ``rows`` (a staging
    table, :meth:`DuckDBBackend.stage_rows`) go in. A row that changed is a key named and a row staged; one deleted is
    a key named and no row.

    :ivar table: a table the backend created
    :ivar key: the table's key columns, in order
    :ivar keys: the staging table of the keys whose rows leave; None for none
    :ivar rows: the staging table of the rows that go in; None for none
    :ivar whole: every row of the table leaves first (a table read whole again)
    :ivar whole_kind: for a whole change, the declared whole read that staged it (:data:`WholeKind`); None otherwise
    :raises ValueError: when a whole change names no declared kind, or a change that is not whole names one
    """

    table: str
    key: KeyColumns
    keys: str | None = None
    rows: str | None = None
    whole: bool = False
    whole_kind: WholeKind | None = None

    def __post_init__(self) -> None:
        if self.whole and self.whole_kind not in _WHOLE_KINDS:
            raise ValueError(
                f"a whole change of {self.table!r} names the declared whole read that staged it, one of "
                f"{sorted(_WHOLE_KINDS)}; it named {self.whole_kind!r}"
            )
        if not self.whole and self.whole_kind is not None:
            raise ValueError(f"a change of {self.table!r} that is not whole names no whole kind")


#: whether this process has said pyarrow is missing (once is enough)
_ARROW_MISSING_SAID = False

#: the slow-path site (:func:`threetears.observe.slow_path`) of values bound through ``unnest(?)`` or value by value
#: because they are not one Arrow table (:func:`_as_arrow`), counted with the rows
_SLOW_VALUES_BOUND: Final = "duckdb.values_bound"

#: the name of a compressed backend's checkpointer thread
_CHECKPOINTER_THREAD: Final = "duckdb-l1-checkpointer"

#: the in-memory catalog a compressed backend's tables live in (``DuckDBBackend(compressed=True)``)
_COMPRESSED_CATALOG: Final = "l1"

#: the most rows one Arrow batch of a result is sized for: DuckDB's own default
_ARROW_BATCH_ROWS = 1_000_000

#: the database settings every backend opens with. ``allocator_background_threads``: DuckDB's
#: allocator (jemalloc, on Linux x86_64) gives freed pages back to the OS from a thread of its own;
#: without it an arena gives them back only when its thread allocates again, so the memory a rebuild
#: or a load touched once stays resident for the life of a process that then sits idle. DuckDB has
#: the setting from 1.1 (1.0 refuses the key, so every connect would fail): the floor the `duckdb`
#: and `snapshot` extras declare.
_DATABASE_CONFIG: Mapping[str, Any] = MappingProxyType({"allocator_background_threads": True})


def fetch_arrow(result: Any, rows: int) -> Any:
    """a DuckDB result as one Arrow table, its buffers sized for the ``rows`` it holds at most.

    DuckDB sizes each Arrow batch's buffers for the rows a batch is asked for, a million by
    default, and the table holds them for as long as it is held: an export of a thousand rows
    carried ten times its data that way, and a rebuild holding a scope's pages held all of it.
    So a batch is asked for at most ``rows`` rows (and never more than DuckDB's default).

    Public for a backend that exports its own statements: a :class:`DuckDBBackend` subclass's
    export (bluelabsio/14-eng-ai-bot-agent-reports' ``RetainingDuckDB.export_rows``) sizes its
    result through this, as this module's own exports do.

    :param result: an executed DuckDB statement (a connection or cursor after ``execute``)
    :ptype result: duckdb.DuckDBPyConnection
    :param rows: the most rows the result holds
    :ptype rows: int
    :return: the rows
    :rtype: pyarrow.Table
    """
    # ``to_arrow_table`` replaced ``fetch_arrow_table`` (deprecated in 1.4); older releases have only the latter
    fetch = getattr(result, "to_arrow_table", None) or result.fetch_arrow_table
    return fetch(min(max(int(rows), 1), _ARROW_BATCH_ROWS))


#: the rows one piece of :func:`_fetch_arrow_pieces` asks DuckDB for: its vector size, so a piece's buffers hold at
#: most one vector's rows more than the result has
_ARROW_PIECE_ROWS: Final = 2048


def _fetch_arrow_pieces(result: Any) -> Any:
    """a DuckDB result as one Arrow table read a vector's rows a piece, for a result whose size is not known.

    :func:`fetch_arrow` sizes each batch for the rows it is told the result holds, which a caller would have to count
    first; asked for one vector a piece, DuckDB's buffers never hold more than a piece's spare rows past the result.

    :param result: an executed DuckDB statement (a connection or cursor after ``execute``)
    :ptype result: duckdb.DuckDBPyConnection
    :return: the rows
    :rtype: pyarrow.Table
    """
    # ``to_arrow_reader`` replaced ``fetch_record_batch`` (deprecated in 1.4); older releases have only the latter
    read = getattr(result, "to_arrow_reader", None) or result.fetch_record_batch
    reader = read(_ARROW_PIECE_ROWS)
    return pa.Table.from_batches(list(reader), schema=reader.schema)


def fetch_arrow_sized(result: Any) -> Any:
    """a DuckDB result, or relation, as one Arrow table whose buffers are sized by its rows: the one reader every
    DuckDB answer of unknown size made one Arrow table goes through (:func:`fetch_arrow` where the rows are known).

    DuckDB sizes every column's buffers of an Arrow batch for the rows the batch is asked for and fills only the rows
    the answer has. One batch of a million rows (its default) held 21.6 MB of glibc heap for a 50-row answer whose
    Arrow ``nbytes`` said 1,325 (22.7 MB a kept answer, whatever its rows, for every unsized form), invisible to
    anything bounding Arrow bytes; a report's page memo and an LSF load worker keeping such answers held 5-16 GiB of
    it (Linux aarch64, DuckDB 1.5.5, memray, 2026-12-06). Keeping any piece of such a batch (``cast``, ``select``,
    ``slice``, a column) keeps all of it.

    So the result is fetched exactly as before, :data:`_ARROW_BATCH_ROWS` a batch: a large result costs what it
    always did (2,000,000 rows, nothing copied: 0.144-0.148 s and 226 MiB peak against 0.132-0.162 s and 226-231 MiB;
    50 rows: 285-303 us a call against 271-292 us; macOS, fresh processes), and its chunks keep their row boundaries. Only a batch at most half
    full is copied, once, into buffers sized by its rows from Arrow's own pool (``concat_arrays`` a column: a copy
    sharing no buffer with the batch, where ``combine_chunks`` of one chunk hands back the batch's own buffers), and
    the batch is let go at once. A fuller batch's spare room is under its own size, and copying it would cost the
    time and the peak the large reads cannot spare: read a vector a piece and joined into million-row chunks, a
    2,000,000-row read took 0.157 s against 0.135 s and peaked 63 MiB higher (macOS, 2026-12-06).

    :param result: an executed DuckDB statement (a connection or cursor after ``execute``), or a relation
    :ptype result: duckdb.DuckDBPyConnection | duckdb.DuckDBPyRelation
    :return: the rows
    :rtype: pyarrow.Table
    """
    fetched = fetch_arrow(result, _ARROW_BATCH_ROWS)
    batches = fetched.to_batches()
    if not any(batch.num_rows * 2 <= _ARROW_BATCH_ROWS for batch in batches):
        return fetched
    schema = fetched.schema
    del fetched
    for at, batch in enumerate(batches):
        if batch.num_rows * 2 <= _ARROW_BATCH_ROWS:
            # the copy replaces the batch in the list, so the oversized batch is let go as soon as its copy is made
            batches[at] = pa.RecordBatch.from_arrays(
                [pa.concat_arrays([column]) for column in batch.columns], schema=schema
            )
        del batch
    return pa.Table.from_batches(batches, schema=schema)


#: the field metadata key :meth:`DuckDBBackend.execute_arrow` names each column's DuckDB type under
_DUCKDB_TYPE_KEY: Final = b"duckdb_type"

#: the rows one piece of :func:`arrow_rows` makes Python objects of: one short hold of the interpreter lock each
_ROWS_PIECE: Final = 256

#: DuckDB's 128-bit integers, which its Arrow answers as ``decimal128(38, 0)`` where ``fetchall`` answers an ``int``
_WIDE_INTEGERS: Final = {"HUGEINT": "int64", "UHUGEINT": "uint64"}

#: the DuckDB types whose Arrow form is not the Python value ``fetchall`` answers, made so value by value
#: (:func:`arrow_rows`): a UUID (Arrow text), an interval (Arrow month-day-nano), a map (Arrow pairs)
_UNLIKE_IN_ARROW: Final = ("UUID", "INTERVAL", "MAP(")


def _like_fetchall(value: Any, code: str) -> Any:
    """one value of a column as ``fetchall`` answers it, from its Arrow form (:data:`_UNLIKE_IN_ARROW`).

    :param value: the value, as Arrow's ``to_pylist`` makes it
    :ptype value: Any
    :param code: the column's DuckDB type
    :ptype code: str
    :return: the value as ``fetchall`` makes it
    :rtype: Any
    """
    result: Any = value
    if value is None:
        result = None
    elif code == "UUID":
        result = uuid.UUID(value)
    elif code == "INTERVAL":
        # fetchall's: a month is thirty days
        result = timedelta(days=value.months * 30 + value.days, microseconds=value.nanoseconds // 1000)
    elif code.startswith("MAP("):
        result = dict(value)
    elif code in _WIDE_INTEGERS:
        result = int(value)
    return result


def arrow_rows(table: Any) -> list[dict[str, Any]]:
    """an answer of :meth:`DuckDBBackend.execute_arrow` as the rows :meth:`DuckDBBackend.execute_query` answers, a
    piece at a time.

    Arrow's ``to_pylist`` makes every row in one call, holding the interpreter lock for all of them (840 ms for 400k
    rows on a laptop, the event loop waiting the whole time); made :data:`_ROWS_PIECE` rows a call, no hold is long.
    Each value is the one ``fetchall`` answers: a 128-bit integer an ``int``, a UUID a ``uuid.UUID``, an interval a
    ``timedelta`` (a month thirty days), a map a ``dict``.

    :param table: the answer
    :ptype table: pyarrow.Table
    :return: the rows, by column name
    :rtype: list[dict[str, Any]]
    :raises ValueError: for a UUID, interval, map or 128-bit integer nested in a list or a struct, which only
        ``execute_query`` answers as ``fetchall`` does
    """
    unlike: dict[str, str] = {}
    for field_ in table.schema:
        code = (field_.metadata or {}).get(_DUCKDB_TYPE_KEY, b"").decode()
        top = code in ("UUID", "INTERVAL") or code.startswith("MAP(")
        top = top or (code in _WIDE_INTEGERS and pa.types.is_decimal(field_.type))
        settled = top or code in _WIDE_INTEGERS or code.endswith("HUGEINT[]")
        if not settled and any(word in code for word in (*_UNLIKE_IN_ARROW, "HUGEINT")):
            raise ValueError(
                f"column {field_.name!r} ({code}): nested in Arrow otherwise than fetchall; use execute_query"
            )
        if top:
            unlike[field_.name] = code
    rows: list[dict[str, Any]] = []
    for batch in table.to_batches(max_chunksize=_ROWS_PIECE):
        piece = batch.to_pylist()
        if unlike:
            for row in piece:
                for name, code in unlike.items():
                    row[name] = _like_fetchall(row[name], code)
        rows.extend(piece)
    return rows


def query_arrow(connection: Any, sql: str, params: Sequence[Any] = ()) -> Any:
    """:meth:`DuckDBBackend.execute_arrow` on any DuckDB connection or cursor: a read transaction's cursor
    (:meth:`DuckDBBackend.read_snapshot`), whose caller holds it alone.

    :param connection: the connection or cursor to run the query on
    :ptype connection: duckdb.DuckDBPyConnection
    :param sql: the query
    :ptype sql: str
    :param params: its parameters
    :ptype params: Sequence[Any]
    :return: the rows, each column naming its DuckDB type (:data:`_DUCKDB_TYPE_KEY`)
    :rtype: pyarrow.Table
    """
    return run_bound(connection, sql, params, _typed_arrow)


class ArrowRead(Protocol):
    """a read that answers a statement as one Arrow table: :class:`DuckDBBackend`, and any read over one (a memo, a
    read answering each statement once) that answers as it does."""

    def execute_arrow(self, sql: str, params: tuple[Any, ...] = ()) -> Any:
        """the statement's rows as one Arrow table (:meth:`DuckDBBackend.execute_arrow`).

        :param sql: the query
        :ptype sql: str
        :param params: its parameters
        :ptype params: tuple[Any, ...]
        :return: the rows
        :rtype: pyarrow.Table
        """
        ...


def read_arrow(read: ArrowRead, sql: str, params: tuple[Any, ...] = ()) -> Any:
    """a statement's answer as Arrow from any read that answers so (:class:`ArrowRead`): its own ``execute_arrow``,
    DuckDB writing the rows without the interpreter lock, no row ever a Python object.

    No fallback to ``execute_query``: a read with no Arrow of its own is refused (``AttributeError``), never answered
    with its rows made Python dicts and back into Arrow. Typed ``Any`` as :func:`query_arrow` is: ``pyarrow`` is
    optional in this module.

    :param read: the read
    :ptype read: ArrowRead
    :param sql: the query
    :ptype sql: str
    :param params: its parameters
    :ptype params: tuple[Any, ...]
    :return: the rows, as the read's ``execute_arrow`` answers them
    :rtype: pyarrow.Table
    """
    return read.execute_arrow(sql, params)


def _typed_arrow(result: Any) -> Any:
    described = [(str(column[0]), str(column[1])) for column in result.description]
    # buffers sized by the answer's rows, never a million-row batch's (fetch_arrow_sized)
    return _typed_answer(fetch_arrow_sized(result), described)


def _described_rows(result: Any) -> tuple[list[str], list[tuple[Any, ...]]]:
    return [desc[0] for desc in result.description], result.fetchall()


def _typed_answer(table: Any, described: Sequence[tuple[str, str]]) -> Any:
    """a DuckDB answer's Arrow, each column named with its DuckDB type, a 128-bit integer column an ``int64``
    (``uint64``) where every value fits, as ``fetchall`` answers an ``int``.

    :param table: the answer, as DuckDB's Arrow export gives it
    :ptype table: pyarrow.Table
    :param described: each column's name and DuckDB type, in order (the result's ``description``)
    :ptype described: Sequence[tuple[str, str]]
    :return: the answer
    :rtype: pyarrow.Table
    """
    columns: list[Any] = []
    fields: list[Any] = []
    for index, (_name, code) in enumerate(described):
        field_ = table.schema.field(index)
        column = table.column(index)
        wide = _WIDE_INTEGERS.get(code)
        if wide is not None and pa.types.is_decimal(field_.type):
            try:
                column = pc.cast(column, wide)
                field_ = field_.with_type(column.type)
            except pa.ArrowInvalid, OverflowError:
                # NOSILENT: past 64 bits stays decimal, and arrow_rows makes each value the int fetchall answers
                pass
        elif (
            code.endswith("HUGEINT[]") and pa.types.is_list(field_.type) and pa.types.is_decimal(field_.type.value_type)
        ):
            column = pc.cast(column, pa.list_(pa.int64() if code == "HUGEINT[]" else pa.uint64()))
            field_ = field_.with_type(column.type)
        columns.append(column)
        fields.append(field_.with_metadata({_DUCKDB_TYPE_KEY: code.encode()}))
    return pa.Table.from_arrays(columns, schema=pa.schema(fields))


#: DuckDB's widest exact ``DECIMAL``
_DUCKDB_MAX_DECIMAL_PRECISION = 38


def _decimal_code_scale(code: str) -> int | None:
    """the scale an exact ``NUMERIC`` column's ``DECIMAL(p,s)`` code declares, or ``None`` for any other code.

    :param code: the type code (:meth:`DuckDBBackend.column_types`)
    :ptype code: str
    :return: the column's scale, or ``None``
    :rtype: int | None
    """
    is_decimal = code.startswith("DECIMAL(") and code.endswith(")")
    return int(code[len("DECIMAL(") : -1].split(",")[1]) if is_decimal else None


#: the stored types :meth:`DuckDBBackend.deserialize_field` converts a value of; a value of any other (but a
#: ``DECIMAL`` code, :func:`_decimal_code_scale`) is answered as DuckDB read it
_CONVERTED_TYPES = frozenset(
    {
        "VARCHAR_UUID",
        "VARCHAR_JSON",
        "VARCHAR_ARRAY",
        "VARCHAR_VECTOR",
        "BOOLEAN",
        "VARCHAR_DATETIME",
        "VARCHAR_DATE",
        "VARCHAR_TIME",
        "VARCHAR_TIMETZ",
        "VARCHAR_BYTEA",
    }
)


def _converts(code: str) -> bool:
    """whether :meth:`DuckDBBackend.deserialize_field` converts a value stored as ``code``.

    :param code: the type code (:meth:`DuckDBBackend.column_types`)
    :ptype code: str
    :return: True for :data:`_CONVERTED_TYPES` and every ``DECIMAL`` code
    :rtype: bool
    """
    return code in _CONVERTED_TYPES or _decimal_code_scale(code) is not None


def stored_value(value: Any, col_type: str) -> Any:
    """a Python value as a DuckDB L1 stores it in a column of ``col_type`` (:meth:`DuckDBBackend.serialize_value`).

    The one conversion the L1 writes every value through, so a value compared with what it holds (a scoped
    snapshot's diff, matching L3's answer to its copy's rows) is compared as it is stored: a UUID as its text, an
    instant as its ISO text, a decimal at its column's scale, a JSON value as its text.

    :param value: the value
    :ptype value: Any
    :param col_type: the column's type code (:meth:`DuckDBBackend.column_types`)
    :ptype col_type: str
    :return: the value as stored
    :rtype: Any
    """
    if value is None:
        return None

    result: Any = value
    scale = _decimal_code_scale(col_type)

    if scale is not None and not isinstance(value, bool):
        result = stored_decimal(value, scale)
    elif isinstance(value, enum.Enum):
        result = value.value
    elif isinstance(value, dict):
        result = json.dumps(value, default=json_default)
    elif isinstance(value, _UUID_TYPES):
        result = str(value)
    elif isinstance(value, date) and col_type.endswith("_DATE"):
        result = stored_date(value)
    elif isinstance(value, datetime):
        result = stored_instant(value)
    elif isinstance(value, str) and col_type.endswith("_DATETIME"):
        # a key named by text (a change record's, a row message's) or an instant a reply answers as text: kept and
        # matched in the one spelling a datetime is, so a row is found whichever form names it
        result = stored_instant_text(value)
    elif isinstance(value, time_of_day):
        result = stored_time(value, zoned=col_type.endswith("_TIMETZ"))
    elif isinstance(value, date):
        result = value.isoformat()
    elif isinstance(value, bool):
        result = value  # DuckDB has native BOOLEAN
    elif isinstance(value, Decimal):
        result = float(value)
    elif isinstance(value, (tuple, list)):
        result = json.dumps(list(value), default=json_default)
    elif isinstance(value, bytes):
        result = value.hex()

    return result


def _canonical_instants(values: Any) -> Any:
    """an Arrow column of zoned instants, or of ISO text carrying offsets, as the text
    :func:`~threetears.core.cache.base.stored_instant` keeps each as; None for a column it cannot make in Arrow.

    :param values: the column
    :ptype values: pyarrow.ChunkedArray | pyarrow.Array
    :return: the column as text, or None
    :rtype: pyarrow.ChunkedArray | pyarrow.Array | None
    """
    kind = values.type
    textual = pa.types.is_string(kind) or pa.types.is_large_string(kind)
    if not textual and not (pa.types.is_timestamp(kind) and kind.tz is not None):
        return None
    try:
        return zoned_instant_texts(values)
    except pa.ArrowInvalid, pa.ArrowNotImplementedError:
        # the caller stores the column value by value, as a dict row's values are
        slow_path("duckdb.instants_by_value", len(values), "arrow could not cast the instants")
        return None


def _parquet_select(column: str, file_type: str, code: str) -> str:
    """the expression :meth:`DuckDBBackend.load_parquet` reads a file's column with, into a column of ``code``.

    A file's timestamp going into an instant kept as text is written in the spelling
    :func:`~threetears.core.cache.base.stored_instant` gives it, never DuckDB's own cast to text, so a key read
    from a file is found by the text a change record names it in. Any other column is read as it is.

    :param column: the column
    :ptype column: str
    :param file_type: its type in the file, as ``DESCRIBE`` names it, upper case
    :ptype file_type: str
    :param code: the table column's type code
    :ptype code: str
    :return: the expression
    :rtype: str
    """
    quoted = quote_identifier(column)
    if not (code.endswith("_DATETIME") and _ddl_type(code) == "VARCHAR" and file_type.startswith("TIMESTAMP")):
        return quoted
    if file_type == "TIMESTAMP WITH TIME ZONE":
        return f"strftime(timezone('UTC', {quoted}), '%Y-%m-%dT%H:%M:%S.%f+00:00')"
    return f"strftime(CAST({quoted} AS TIMESTAMP), '%Y-%m-%dT%H:%M:%S.%f')"


def _ddl_type(code: str) -> str:
    """the SQL type of a column's type code: ``VARCHAR_UUID`` is a VARCHAR column, for one.

    :param code: the type code (:meth:`DuckDBBackend.column_types`)
    :ptype code: str
    :return: the SQL type
    :rtype: str
    """
    return code.split("_")[0] if "_" in code else code


def _as_arrow(target: str, lists: Sequence[list[Any]]) -> Any:
    """columns of values as one Arrow table, its columns ``c0``, ``c1``, ...; None when it cannot be one.

    Binding Python lists as parameters converts every value through DuckDB's Python layer, which for
    each one tries to import ``pandas`` (to recognise its types); where pandas is not installed that
    is a search of the whole import path per value -- seconds for a few thousand rows, and far longer
    on a starved host. One Arrow table is one conversion. Without pyarrow, or for a column whose values
    Arrow cannot type as one (mixed kinds), the caller binds the lists instead.

    :param target: what the values are for, named in the log line when they cannot be one table
    :ptype target: str
    :param lists: each column's values, serialized to its storage form
    :ptype lists: Sequence[list[Any]]
    :return: the table, or None
    :rtype: pyarrow.Table | None
    """
    global _ARROW_MISSING_SAID  # noqa: PLW0603 -- said once per process, not per write
    arrow: Any = None
    rows = len(lists[0]) if lists else 0
    if not _PYARROW:
        slow_path(_SLOW_VALUES_BOUND, rows, "pyarrow is not installed")
        if not _ARROW_MISSING_SAID:
            _ARROW_MISSING_SAID = True
            log.warning(
                "pyarrow is not installed: DuckDB bulk writes bind every value through DuckDB's Python "
                "layer, which is slow (install 3tears[snapshot])"
            )
    if _PYARROW:
        try:
            arrow = pa.table({f"c{i}": values for i, values in enumerate(lists)})
        except (pa.ArrowInvalid, pa.ArrowTypeError, OverflowError) as exc:
            # the caller binds the lists value by value
            slow_path(_SLOW_VALUES_BOUND, rows, "the values do not type as one Arrow column")
            log.info(
                "a bulk write's values do not type as one Arrow column; binding them one by one (slow)",
                extra={"extra_data": {"target": target, "error": f"{type(exc).__name__}: {exc}"}},
            )
    return arrow


def _insert_through_arrow(connection: Any, target: str, columns: Sequence[str], lists: Sequence[list[Any]]) -> bool:
    """insert or replace rows given as one list per column, through one Arrow table (:func:`_as_arrow`); False
    when it cannot.

    :param connection: the connection to write on, its lock held by the caller
    :ptype connection: Any
    :param target: the quoted table and column list
    :ptype target: str
    :param columns: the columns, in order
    :ptype columns: Sequence[str]
    :param lists: each column's values, serialized to its storage form
    :ptype lists: Sequence[list[Any]]
    :return: whether the rows were inserted
    :rtype: bool
    """
    arrow = _as_arrow(target, lists)
    if arrow is not None:
        names = ", ".join(f"c{i}" for i in range(len(columns)))
        connection.register("_bulk_rows", arrow)
        try:
            connection.execute(f"INSERT OR REPLACE INTO {target} SELECT {names} FROM _bulk_rows")  # noqa: S608
        finally:
            connection.unregister("_bulk_rows")
    return arrow is not None


class _Checkpointer:
    """a compressed backend's checkpointer: a thread that checkpoints once per wake, after writes ask. It holds the
    backend weakly, so a backend dropped without :meth:`DuckDBBackend.reset` is collected and its thread ends.

    :param backend: the backend
    :ptype backend: DuckDBBackend
    """

    def __init__(self, backend: DuckDBBackend) -> None:
        #: the wakes: a ``SimpleQueue``, not an Event, because the backend's finalizer wakes the thread to end, and a
        #: finalizer runs inside whatever its collection interrupted: an ``Event.set`` there took the Event's plain
        #: lock, which this thread holds in its own ``wait`` and ``clear``, so a collection of the backend on this
        #: thread waited on itself for ever. ``put`` takes no lock (the hang an L1 file's finalizer had, 2026-11-16)
        self._wanted: queue.SimpleQueue[None] = queue.SimpleQueue()
        #: a request's wake is queued and not yet taken: any number of requests before the thread takes it queue one,
        #: as an Event's sets made one wake
        self._asked = False
        self._stopping = False
        held = weakref.ref(backend)
        self._thread = threading.Thread(
            target=_checkpoint_when_asked,
            args=(held, self._wanted, self._taken, lambda: self._stopping),
            name=_CHECKPOINTER_THREAD,
            daemon=True,
        )
        weakref.finalize(backend, self._wake_to_end)
        self._thread.start()

    def ask(self) -> None:
        """ask for a checkpoint.

        :return: nothing
        :rtype: None
        """
        if not self._asked:
            self._asked = True
            self._wanted.put(None)

    def _taken(self) -> None:
        # before the checkpoint it starts: a request whose wake this was not queued is still covered by it
        self._asked = False

    def stop(self) -> None:
        """end the thread, after any checkpoint it is running.

        :return: nothing
        :rtype: None
        """
        self._wake_to_end()
        self._thread.join()

    def _wake_to_end(self) -> None:
        self._stopping = True
        self._wanted.put(None)


def _checkpoint_when_asked(
    backend: Callable[[], DuckDBBackend | None],
    wanted: queue.SimpleQueue[None],
    taken: Callable[[], None],
    stopping: Callable[[], bool],
) -> None:
    """a compressed backend's checkpointer thread (:meth:`DuckDBBackend.request_checkpoint`): wait to be asked, then
    checkpoint once for every wake queued by then. The wakes are taken before the stop is read, and a stop is set
    before its wake is queued, so a stop set at any moment is seen before the next wait; and the backend is held only
    while it checkpoints, so one dropped without a reset is collected and the thread ends.

    :param backend: the backend, or None once it is gone (a weak reference)
    :ptype backend: Callable[[], DuckDBBackend | None]
    :param wanted: a wake queued by each request (and by a stop)
    :ptype wanted: queue.SimpleQueue[None]
    :param taken: called as a wake is taken, before the checkpoint it starts (the next request queues a wake again)
    :ptype taken: Callable[[], None]
    :param stopping: whether the thread is to end
    :ptype stopping: Callable[[], bool]
    :return: nothing
    :rtype: None
    """
    while True:
        wanted.get()
        taken()
        _take_queued(wanted)
        if stopping():
            return
        held = backend()
        if held is None:
            return
        held.checkpoint()
        del held


def _take_queued(wanted: queue.SimpleQueue[None]) -> None:
    """take every wake queued: one checkpoint answers them all.

    :param wanted: the wakes
    :ptype wanted: queue.SimpleQueue[None]
    :return: nothing
    :rtype: None
    """
    while True:
        try:
            wanted.get_nowait()
        except queue.Empty:  # NOSILENT: none left is the end of the taking
            return


class DuckDBBackend:
    """L1 cache backend using DuckDB in-memory database.

    Instance-based so multiple backends can coexist. Each instance manages
    its own in-memory database, thread-local connections, and schema registry.

    DuckDB is an optional dependency. If not installed, instantiation raises
    ImportError with installation instructions.

    **Key-less tables.** DuckDB never reclaims a deleted row of a table with an index: its row ids are the
    index's, so a keyed table whose rows are deleted as often as they are written grows by every row it
    ever held, and the primary-key index itself is neither compressed nor freed. A table named in
    ``keyless`` is created with no primary key (its key columns still ``NOT NULL``), and this backend keeps
    its key instead: every write replaces the rows of the keys it names (:meth:`upsert_many`, a
    replacement's ``rows``), and rows added as Arrow (:meth:`replace_partitions`)
    are refused when they name a key the table holds, or one key twice, as the key would refuse them.
    Once checkpointed, such a table gives back what was deleted and holds what is kept compressed.
    :meth:`load_parquet` refuses one (DuckDB's ``INSERT OR REPLACE`` needs the key).

    **Compressed.** DuckDB keeps an in-memory database's tables uncompressed, however often it is checkpointed. With
    ``compressed`` the tables live in an in-memory catalog attached with DuckDB's ``COMPRESS`` option, which a
    checkpoint compresses as a file-backed database is (real election tables: a quarter of the memory). Every write
    that commits asks for a checkpoint on a thread of this backend's own (:meth:`request_checkpoint`), off the write's
    path: what a write added is held uncompressed until that checkpoint runs, and the next write waits for a
    checkpoint in progress. For a copy that is only written here and read elsewhere (a published shared-memory
    version, :mod:`threetears.core.shared_arrow`): DuckDB reads compressed tables slower.

    :param keyless: the tables to create with no primary key, by name; each must declare one
    :ptype keyless: Collection[str]
    :param compressed: hold the tables compressed (above)
    :ptype compressed: bool
    :param scope_keys: the keys the caller declares for its tables' scopes beyond each primary key, by table name, a
        ``"*"`` entry for every other table (a copy's declared keys, such as the reports pod's ``COPY_KEYS``): a
        scope column is the lead of one of these or of the table's primary key (:meth:`scope_key`)
    :ptype scope_keys: Mapping[str, Sequence[Sequence[str]]]
    """

    def __init__(
        self,
        *,
        keyless: Collection[str] = (),
        compressed: bool = False,
        scope_keys: Mapping[str, Sequence[Sequence[str]]] | None = None,
    ) -> None:
        if not _HAS_DUCKDB:
            raise ImportError("DuckDB backend requires the 'duckdb' package. Install with: pip install 3tears[duckdb]")
        self._keyless_names: frozenset[str] = frozenset(keyless)
        #: the declared scope keys beyond each table's primary key (``"*"``: every other table's)
        self._scope_keys: dict[str, tuple[tuple[str, ...], ...]] = {
            name: tuple(tuple(key) for key in keys) for name, keys in (scope_keys or {}).items()
        }
        #: every table created, with its primary key's columns in key order (a key-less table's, the key kept for it)
        self._primary_keys: Mapping[str, tuple[str, ...]] = MappingProxyType({})
        #: every key-less table created, with the key this backend keeps for it
        self._keyless: Mapping[str, KeyColumns] = MappingProxyType({})
        #: every table created, with the columns it holds NOT NULL (its primary key's)
        self._not_null: Mapping[str, frozenset[str]] = MappingProxyType({})
        self._db: Any = None  # duckdb.DuckDBPyConnection
        self._initialized: bool = False
        #: per table, each replaced whole (under ``_db_lock``) as tables are created
        self._schema_info: Mapping[str, Mapping[str, str]] = MappingProxyType({})
        self._local: threading.local = threading.local()
        self._pool_lock: threading.Lock = threading.Lock()
        #: one per thread that asked; replaced whole under the pool lock
        self._pooled_connections: tuple[Any, ...] = ()
        self._db_lock: threading.Lock = threading.Lock()
        # the connection read cursors are opened from, apart from the one writes hold `_db_lock` on
        # across their transaction, so opening a read never waits for a write to commit
        self._reader: Any = None
        self._reader_lock: threading.Lock = threading.Lock()
        self._compressed = compressed
        #: the thread that checkpoints the compressed tables after writes, once one asks (:meth:`request_checkpoint`)
        self._checkpointer: _Checkpointer | None = None
        #: checkpoints run by the checkpointer thread, the seconds they took, and the ones that failed (each logged)
        self._background_checkpoints = 0
        self._background_checkpoint_seconds = 0.0
        self._background_checkpoints_failed = 0

    @property
    def background_checkpoints(self) -> int:
        """checkpoints run, on the checkpointer thread or by checkpoint: a diagnostic, written only by this object under its write lock.

        :return: the count
        :rtype: int
        """
        return self._background_checkpoints

    @property
    def background_checkpoint_seconds(self) -> float:
        """seconds they took: a diagnostic, written only by this object under its write lock.

        :return: the seconds
        :rtype: float
        """
        return self._background_checkpoint_seconds

    @property
    def background_checkpoints_failed(self) -> int:
        """checkpoints that failed: a diagnostic, written only by this object under its write lock.

        :return: the count
        :rtype: int
        """
        return self._background_checkpoints_failed

    @property
    def compressed(self) -> bool:
        """whether the tables are held compressed.

        :return: the flag
        :rtype: bool
        """
        return self._compressed

    def _cursor(self, source: Any) -> Any:
        """a new cursor of ``source``, reading and writing the tables' catalog (a cursor starts in the default one).

        :param source: a connection or cursor
        :ptype source: duckdb.DuckDBPyConnection
        :return: the cursor
        :rtype: duckdb.DuckDBPyConnection
        """
        cursor = source.cursor()
        if self._compressed:
            cursor.execute(f"USE {_COMPRESSED_CATALOG}")
        return cursor

    def request_checkpoint(self) -> None:
        """ask the checkpointer thread to checkpoint the compressed tables once the writes in progress are done; any
        number of requests before it runs make one checkpoint. Nothing when the tables are not compressed, or after
        :meth:`reset`.

        :return: nothing
        :rtype: None
        """
        if not self._compressed:
            return
        with self._pool_lock:
            if not self._initialized:
                return
            if self._checkpointer is None:
                self._checkpointer = _Checkpointer(self)
            checkpointer = self._checkpointer
        checkpointer.ask()

    def checkpoint(self) -> None:
        """checkpoint the tables now, under the write lock, counted (``background_checkpoints``); a failure is logged
        and counted, never raised (only memory waits for the next one). What the checkpointer thread runs.

        :return: nothing
        :rtype: None
        """
        with self._db_lock:
            if self._db is None:
                return
            started = time.monotonic()
            try:
                self._run_checkpoint()
            except Exception as exc:  # noqa: BLE001 - only memory waits for the next one
                self._background_checkpoints_failed += 1
                contain(exc, log=log, what="the compressed L1 could not be checkpointed; the next write asks again")
                return
            self._background_checkpoints += 1
            self._background_checkpoint_seconds += time.monotonic() - started

    def _run_checkpoint(self) -> None:
        """checkpoint the tables; the caller holds the write lock. A subclass that must commit something first (DuckDB
        compresses nothing when a checkpoint follows an append to a keyed table straight away) overrides it.

        :return: nothing
        :rtype: None
        """
        self._db.execute("CHECKPOINT")

    def _make_connection(self) -> Any:
        """Create a new cursor/connection from the shared database."""
        conn = self._cursor(self._db)
        with self._pool_lock:
            self._pooled_connections = (*self._pooled_connections, conn)
        return conn

    def initialize(self, sa_metadata: Any) -> None:
        """Initialize DuckDB with schema from SQLAlchemy metadata.

        Additive across calls, as :class:`~threetears.core.cache.sqlite.SQLiteBackend`'s is: the first
        call opens the database, and every call creates the tables in ``sa_metadata`` this backend has
        not seen yet and leaves the others untouched, so a collection that declares its own table on a
        shared backend gets it whenever it is built.

        :raises UnsupportedL1ColumnError: when a column is one this L1 cannot hold exactly
        """
        # a column this L1 cannot hold exactly refuses the whole call before anything is created
        for table in sa_metadata.tables.values():
            for column in table.columns:
                self._column_code(table.name, column)
            if table.name in self._keyless_names and not any(col.primary_key for col in table.columns):
                raise ValueError(f"key-less table {table.name!r} declares no primary key for this backend to keep")
        new_tables = 0
        with self._db_lock:
            if not self._initialized:
                # ``threads`` on the CPU quota, not the machine's cores: DuckDB's default is one thread
                # per core, 32 on a large node, which throttles a pod limited to a few CPUs for most of
                # every period (:mod:`threetears.core.utils.cpu_quota`)
                self._db = duckdb.connect(":memory:", config={**_DATABASE_CONFIG, "threads": effective_cpu_count()})
                if self._compressed:
                    self._db.execute(f"ATTACH ':memory:' AS {_COMPRESSED_CATALOG} (COMPRESS)")
                    self._db.execute(f"USE {_COMPRESSED_CATALOG}")
            for table in sa_metadata.tables.values():
                if table.name in self._schema_info:
                    log.debug(f"DuckDB table already registered, skipping: {table.name}")
                    continue
                self._db.execute(self._generate_create_table(table))
                codes = MappingProxyType({col.name: self._column_code(table.name, col) for col in table.columns})
                self._schema_info = MappingProxyType({**self._schema_info, table.name: codes})
                self._not_null = MappingProxyType(
                    {**self._not_null, table.name: frozenset(col.name for col in table.columns if col.primary_key)}
                )
                self._primary_keys = MappingProxyType(
                    {**self._primary_keys, table.name: tuple(col.name for col in table.primary_key.columns)}
                )
                if table.name in self._keyless_names:
                    self._keyless = MappingProxyType(
                        {**self._keyless, table.name: tuple(col.name for col in table.columns if col.primary_key)}
                    )
                new_tables += 1
                log.debug(f"Created DuckDB table: {table.name}")
            if not self._initialized:
                self._reader = self._cursor(self._db)
                self._initialized = True
        log.debug(
            "DuckDB L1 cache initialized",
            extra={"extra_data": {"table_count": len(self._schema_info), "new_tables": new_tables}},
        )

    def get_connection(self) -> Any:
        """Get a thread-local connection (cursor) to the DuckDB database."""
        if not self._initialized:
            raise RuntimeError("DuckDB not initialized - call initialize() first")
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = self._make_connection()
            self._local.conn = conn
        return conn

    @staticmethod
    def _pk_columns(primary_key: KeyColumn | KeyColumns) -> KeyColumns:
        """normalize pk argument to tuple of column names."""
        if isinstance(primary_key, tuple):
            return primary_key
        return (primary_key,)

    @staticmethod
    def _pk_values(entity_id: Any, pk_cols: tuple[str, ...]) -> tuple[Any, ...]:
        """normalize entity_id argument to tuple of pk values.

        :raises ValueError: if tuple length does not match ``pk_cols``
        """
        if isinstance(entity_id, tuple):
            values = entity_id
        else:
            values = (entity_id,)
        if len(values) != len(pk_cols):
            raise ValueError(
                f"primary key arity mismatch: got {len(values)} value(s) for {len(pk_cols)} column(s) {pk_cols}"
            )
        return values

    def _stored_pk_values(self, table: str, entity_id: Any, pk_cols: tuple[str, ...]) -> list[Any]:
        """a key's values as ``table`` stores them, to bind where a lookup or delete names the row.

        Through :meth:`serialize_value`, as a row's are written: a timestamp key named by a datetime or by text in any
        ISO spelling (a change record's) binds as the text it is kept as, so the row is found whichever names it.

        :param table: the table
        :ptype table: str
        :param entity_id: pk value or tuple of pk values in declared order
        :ptype entity_id: Any
        :param pk_cols: the key's columns
        :ptype pk_cols: tuple[str, ...]
        :return: the values, in key order
        :rtype: list[Any]
        :raises ValueError: if the values do not match ``pk_cols`` in number
        """
        schema = self._schema_info.get(table, {})
        return [
            self.serialize_value(value, schema.get(col, "VARCHAR"))
            for col, value in zip(pk_cols, self._pk_values(entity_id, pk_cols), strict=True)
        ]

    def upsert(self, table: str, data: dict[str, Any], primary_key: KeyColumn | KeyColumns = "id") -> None:
        """insert or update row.

        duckdb supports ``INSERT OR REPLACE INTO`` for tables with
        primary keys; the statement honours whatever primary key (single
        or composite) was declared on the table, so no conflict column
        list is needed in the SQL.

        :param table: destination table name
        :ptype table: str
        :param data: row data keyed by column name
        :ptype data: dict[str, Any]
        :param primary_key: pk column name or tuple of pk column names
        :ptype primary_key: KeyColumn | KeyColumns
        :return: nothing
        :rtype: None
        """
        self.upsert_many(table, [data], primary_key)

    def upsert_many(
        self, table: str, rows: Sequence[Mapping[str, Any]], primary_key: KeyColumn | KeyColumns = "id"
    ) -> int:
        """insert or update many rows in one columnar statement, as ``upsert`` would one by one.

        each column travels as one list and is unnested in the insert, which is
        roughly twenty times faster than DuckDB's ``executemany`` (measured on a
        168-column table: 2.6 s against 54 s for 20,000 rows).

        :param table: destination table name
        :ptype table: str
        :param rows: the rows, each keyed by column name, every pk column present
        :ptype rows: Sequence[Mapping[str, Any]]
        :param primary_key: pk column name or tuple of pk column names
        :ptype primary_key: KeyColumn | KeyColumns
        :return: how many rows were written
        :rtype: int
        :raises ValueError: when the rows do not all name the same columns
        """
        with self._db_lock:
            if table in self._keyless:
                # a key-less table's write is a delete and an insert: one transaction, so a reader never sees between
                with self._transaction():
                    self._insert_rows(self._db, table, rows, primary_key)
            else:
                self._insert_rows(self._db, table, rows, primary_key)
        self.request_checkpoint()
        return len(rows)

    @contextmanager
    def _transaction(self) -> Iterator[None]:
        """one transaction on the write connection, committed when the block ends and rolled back when it raises;
        the caller holds the lock.

        :return: a context
        :rtype: Iterator[None]
        """
        committed = False
        self._db.execute("BEGIN TRANSACTION")
        try:
            yield
            self._db.execute("COMMIT")
            committed = True
        finally:
            if not committed:
                self._db.execute("ROLLBACK")

    def _serialized(
        self, table: str, rows: Sequence[Mapping[str, Any]], primary_key: KeyColumn | KeyColumns
    ) -> tuple[list[str], list[list[Any]]]:
        """the columns ``rows`` name, and each one's values in its storage form, the last row of each key kept.

        :param table: the table
        :ptype table: str
        :param rows: the rows, each keyed by column name, every pk column present
        :ptype rows: Sequence[Mapping[str, Any]]
        :param primary_key: pk column name or tuple of pk column names
        :ptype primary_key: KeyColumn | KeyColumns
        :return: the columns, and one list of values per column (empty lists for no rows)
        :rtype: tuple[list[str], list[list[Any]]]
        :raises ValueError: when the rows do not all name the same columns
        """
        pk_cols = self._pk_columns(primary_key)
        schema = self._schema_info.get(table, {})
        # Only the table's own columns are written: the collection's pull-through
        # may inject keys (``date_created`` and the like) this backend declares no
        # column for. An unregistered table (no schema) writes every key named.
        columns = bulk_columns(rows, schema)
        # DuckDB refuses to touch one key twice in a statement; one by one, the last
        # write of a key is the one that stays, so the batch keeps only that. keys are
        # compared as stored, so a UUID and its text are the same key, as they are in L1.
        latest = list(
            {
                tuple(self.serialize_value(row[c], schema.get(c, "VARCHAR")) for c in pk_cols): row for row in rows
            }.values()
        )
        return columns, [[self.serialize_value(row[c], schema.get(c, "VARCHAR")) for row in latest] for c in columns]

    def _insert_rows(
        self, connection: Any, table: str, rows: Sequence[Mapping[str, Any]], primary_key: KeyColumn | KeyColumns
    ) -> None:
        """insert or replace ``rows`` in one columnar statement on ``connection``; the caller holds the lock.

        :param connection: the connection to write on
        :ptype connection: Any
        :param table: destination table name
        :ptype table: str
        :param rows: the rows, each keyed by column name, every pk column present
        :ptype rows: Sequence[Mapping[str, Any]]
        :param primary_key: pk column name or tuple of pk column names
        :ptype primary_key: KeyColumn | KeyColumns
        :return: nothing
        :rtype: None
        :raises ValueError: when the rows do not all name the same columns
        """
        columns, lists = self._serialized(table, rows, primary_key)
        if lists and lists[0] and table in self._keyless:
            self._replace_keyless_rows(connection, table, columns, lists)
        elif lists and lists[0]:
            # values are already serialized to each column's storage form, so the insert's own
            # conversion types them; the registry's names are logical (VARCHAR_UUID), not SQL
            target = f"{quote_identifier(table)} ({', '.join(quote_identifier(c) for c in columns)})"
            if not _insert_through_arrow(connection, target, columns, lists):
                select = ", ".join(f"unnest(${i}) AS {quote_identifier(c)}" for i, c in enumerate(columns, 1))
                connection.execute(f"INSERT OR REPLACE INTO {target} SELECT {select}", lists)  # noqa: S608

    def _replace_keyless_rows(
        self, connection: Any, table: str, columns: Sequence[str], lists: Sequence[list[Any]]
    ) -> None:
        """write serialized rows to a key-less table: the rows of the keys they name deleted, then they inserted;
        the caller holds the lock and the transaction.

        :param connection: the connection to write on
        :ptype connection: Any
        :param table: a key-less table this backend created
        :ptype table: str
        :param columns: the columns, in order, every key column among them
        :ptype columns: Sequence[str]
        :param lists: each column's values, serialized to its storage form, one row per key
        :ptype lists: Sequence[list[Any]]
        :return: nothing
        :rtype: None
        """
        quoted = quote_identifier(table)
        position = {name: index for index, name in enumerate(columns)}
        arrow = _as_arrow(quoted, lists)
        pk_join = " AND ".join(f"held.{quote_identifier(k)} = given.c{position[k]}" for k in self._keyless[table])
        names = ", ".join(quote_identifier(c) for c in columns)
        given = ", ".join(f"c{index}" for index in range(len(columns)))
        if arrow is None:
            # values Arrow cannot type as one column: each list bound and unnested, twice (once a statement)
            unnested = ", ".join(f"unnest(?) AS c{index}" for index in range(len(lists)))
            bound = list(lists)
            connection.execute(
                f"DELETE FROM {quoted} AS held USING (SELECT {unnested}) AS given WHERE {pk_join}",  # noqa: S608
                bound,
            )
            connection.execute(f"INSERT INTO {quoted} ({names}) SELECT {given} FROM (SELECT {unnested})", bound)  # noqa: S608
            return
        connection.register("_bulk_rows", arrow)
        try:
            connection.execute(f"DELETE FROM {quoted} AS held USING _bulk_rows AS given WHERE {pk_join}")  # noqa: S608
            connection.execute(f"INSERT INTO {quoted} ({names}) SELECT {given} FROM _bulk_rows")  # noqa: S608
        finally:
            connection.unregister("_bulk_rows")

    def _refuse_held_keys(self, table: str) -> None:
        """refuse rows about to be added to a key-less table (registered as ``_partition_chunk``) that name a key the
        table holds, or one key twice, as the table's key would; the caller holds the lock.

        Each is a probe for one such row, read by the rows' own keys: nothing is counted.

        :param table: a key-less table this backend created
        :ptype table: str
        :return: nothing
        :rtype: None
        :raises duckdb.ConstraintException: naming the table and which way a row repeats a key
        """
        key = self._keyless[table]
        keys = ", ".join(quote_identifier(k) for k in key)
        pk_join = " AND ".join(f"held.{quote_identifier(k)} = given.{quote_identifier(k)}" for k in key)
        held = self._db.execute(
            f"SELECT 1 FROM {quote_identifier(table)} AS held JOIN _partition_chunk AS given ON {pk_join} LIMIT 1"  # noqa: S608
        ).fetchone()
        repeated = self._db.execute(
            f"SELECT 1 FROM _partition_chunk GROUP BY {keys} HAVING count(*) > 1 LIMIT 1"  # noqa: S608
        ).fetchone()
        if held is not None or repeated is not None:
            raise duckdb.ConstraintException(
                f"Duplicate key in key-less table {table!r}: "
                + ("the rows name a key it holds" if held is not None else "the rows repeat a key among themselves")
            )

    def load_parquet(
        self,
        table: str,
        path: str | Path,
        *,
        row_number_column: str | None = None,
        computed: Mapping[str, str] | None = None,
        replace: bool = True,
    ) -> int:
        """load a Parquet file into a table this backend created, in one statement.

        DuckDB reads Parquet natively, so this is the fast path for an analytic
        table filled from a file: the file's columns that the table declares are
        loaded and the rest are ignored; table columns the file lacks stay null. A file
        repeating a key is refused by DuckDB (one statement cannot write a key twice),
        unlike ``upsert_many``, which keeps a batch's last row per key. The count
        returned is the INSERT's own: the file is read once.

        :param table: the destination table
        :ptype table: str
        :param path: the Parquet file
        :ptype path: str | Path
        :param row_number_column: a table column to fill with each row's position
            (from 0), as a key for files that carry none
        :ptype row_number_column: str | None
        :param computed: table columns read by the caller's own SQL expression over the
            file's columns instead of as the file holds them (a column the file lacks, a
            constant, a value rewritten as it is read), each written by the same one INSERT
        :ptype computed: Mapping[str, str] | None
        :param replace: a row whose key the table holds replaces it (``INSERT OR REPLACE``); False writes a plain
            ``INSERT`` for a table being filled fresh (no key is looked up to replace: about a third cheaper),
            refusing a key the table already holds; a key-less table (``keyless``, no index to build) is filled
            only so, its key held unique by the file (``row_number_column``) or by the caller
        :ptype replace: bool
        :return: how many rows the file held
        :rtype: int
        :raises ValueError: when the table is not one this backend created, or is key-less and ``replace``,
            or ``computed`` names a column the table does not declare or the row number column
        """
        schema = self._schema_info.get(table)
        if schema is None:
            raise ValueError(f"unknown table {table!r}: load_parquet fills tables this backend created")
        if table in self._keyless and replace:
            raise ValueError(f"key-less table {table!r}: load_parquet replaces rows by the table's own key")
        computed = dict(computed or {})
        undeclared = sorted(set(computed) - set(schema))
        if undeclared:
            raise ValueError(f"table {table!r} does not declare computed column(s) {undeclared}")
        if row_number_column is not None and row_number_column in computed:
            raise ValueError(f"{row_number_column!r} is the row number column: load_parquet fills it")
        with self._db_lock:
            in_file = {
                row[0]: str(row[1]).upper()
                for row in self._db.execute("DESCRIBE SELECT * FROM read_parquet(?)", [str(path)]).fetchall()
            }
            columns = [c for c in schema if (c in in_file or c in computed) and c != row_number_column]
            selects = [
                f"{computed[c]} AS {quote_identifier(c)}"
                if c in computed
                else _parquet_select(c, in_file[c], schema[c])
                for c in columns
            ]
            if row_number_column is not None:
                columns.insert(0, row_number_column)
                selects.insert(0, "row_number() OVER () - 1")
            inserted = self._db.execute(
                f"INSERT{' OR REPLACE' if replace else ''} INTO {quote_identifier(table)} ({', '.join(quote_identifier(c) for c in columns)}) "
                f"SELECT {', '.join(selects)} FROM read_parquet(?)",
                [str(path)],
            ).fetchone()
            count = 0 if inserted is None else inserted[0]
        self.request_checkpoint()
        log.info(
            "loaded a Parquet file into an L1 table",
            extra={"extra_data": {"table": table, "rows": count, "columns": len(columns)}},
        )
        return int(count)

    def _partition_filter(self, table: str, column: str, value: Any) -> tuple[str, list[Any]]:
        """the condition naming one scope of a table, and its parameter.

        :param table: the table
        :ptype table: str
        :param column: the scope column
        :ptype column: str
        :param value: the scope's value; ``None`` is the rows where the column is null
        :ptype value: Any
        :return: the condition and its parameters
        :rtype: tuple[str, list[Any]]
        :raises ValueError: when the table is not one this backend created, or has no such column
        """
        schema = self._schema_info.get(table)
        if schema is None or column not in schema:
            raise ValueError(
                f"unknown table or column {table!r}.{column!r}: partitions are of tables this backend created"
            )
        if value is None:
            return f"{quote_identifier(column)} IS NULL", []
        return f"{quote_identifier(column)} = ?", [self.serialize_value(value, schema[column])]

    def scope_key(self, table: str, column: str) -> KeyColumn:
        """``column`` as the key ``table``'s scopes are read by: the lead of the table's primary key, or of a scope key
        its caller declared (``scope_keys``, its ``"*"`` entry for a table it does not name). The one way a scope's
        column becomes a key, so every scope read (:meth:`export_partition`, :meth:`held_keys`,
        :meth:`replace_partitions`) binds a declared key's lead and never a column the declarations do not name.

        :param table: a table this backend created
        :ptype table: str
        :param column: the scope column
        :ptype column: str
        :return: the column, a declared key's lead
        :rtype: KeyColumn
        :raises ValueError: when the table is unknown, or the column is none of its columns or leads none of its declared
            keys
        """
        primary = self._primary_keys.get(table)
        if primary is None:
            raise ValueError(f"unknown table {table!r}: partitions are of tables this backend created")
        declared = (primary, *self._scope_keys.get(table, self._scope_keys.get("*", ())))
        if column not in self._schema_info[table] or not any(key and key[0] == column for key in declared):
            raise ValueError(
                f"{table}.{column} leads no key the table declares ({[list(key) for key in declared if key]}): a "
                "scope is read by a declared key's lead (DuckDBBackend(scope_keys=...))"
            )
        return column

    def _scope_value(self, table: str, column: KeyColumn, value: Any) -> list[Any]:
        """a scope's value as its statement binds it: none for ``None`` (the statement pins the key ``IS NULL``).

        :param table: the table
        :ptype table: str
        :param column: its scope key (:meth:`scope_key`)
        :ptype column: KeyColumn
        :param value: the scope's value
        :ptype value: Any
        :return: the parameters
        :rtype: list[Any]
        """
        return [] if value is None else [self.serialize_value(value, self._schema_info[table][column])]

    def export_partition(self, table: str, column: str, value: Any, *, order_by: Sequence[str]) -> Any:
        """one scope of a table as an Arrow table, its rows in ``order_by`` order.

        In key order, so the same rows always encode to the same bytes. Needs ``pyarrow``
        (``3tears[snapshot]``).

        :param table: a table this backend created
        :ptype table: str
        :param column: the scope column
        :ptype column: str
        :param value: the scope's value; ``None`` for the rows where the column is null
        :ptype value: Any
        :param order_by: the columns ordering the rows, the table's key
        :ptype order_by: Sequence[str]
        :return: the rows
        :rtype: pyarrow.Table
        :raises ValueError: when the table or column is unknown
        """
        # the scope is read by a declared key's lead (scope_key), pinned in the statement itself
        scope = self.scope_key(table, column)
        params = self._scope_value(table, scope, value)
        order = ", ".join(quote_identifier(c) for c in order_by)
        if value is None:
            sql = f"SELECT * FROM {quote_identifier(table)} WHERE {quote_identifier(scope)} IS NULL"  # noqa: S608
        else:
            sql = f"SELECT * FROM {quote_identifier(table)} WHERE {quote_identifier(scope)} = ?"  # noqa: S608
        if order:
            sql = f"{sql} ORDER BY {order}"
        with self._db_lock:
            # read a piece at a time, so the export's buffers fit the scope without counting it first
            return _fetch_arrow_pieces(self._db.execute(sql, params))

    def storage_arrow(
        self, table: str, rows: Any, primary_key: KeyColumn | KeyColumns, *, unique_keys: bool = False
    ) -> tuple[list[str], Any]:
        """an Arrow table's rows in ``table``'s storage forms, the last row of each key kept: what
        :meth:`export_rows` makes of dict rows, never making a row a Python object where the column
        allows.

        For a writer whose rows already are Arrow (an export read straight into Arrow), and for a
        subclass whose own export types rows: the columns are those of the table the rows name (all
        the rows name, for a table this backend did not create), as dict rows give them. A column
        whose Arrow type an insert's cast stores exactly as its stored form (integers, floats,
        booleans, strings, dates; a decimal at the column's own scale; a zoned timestamp into a zoned
        timestamp column) is kept as it is; any other is stored value by value as
        :meth:`serialize_value` stores a dict row's, so either form of the same rows is stored alike.

        :param table: the table whose columns type them
        :ptype table: str
        :param rows: the rows
        :ptype rows: pyarrow.Table
        :param primary_key: the table's key, as :meth:`upsert_many` takes it
        :ptype primary_key: KeyColumn | KeyColumns
        :param unique_keys: the rows hold each key once already (read from a table keyed by it), so the last row of
            each key is every row and none is looked for
        :ptype unique_keys: bool
        :return: the columns written, and the rows in them, in that order
        :rtype: tuple[list[str], pyarrow.Table]
        :raises KeyError: when a key column is not among the rows' columns, as a dict row lacking it is refused
        """
        schema = self._schema_info.get(table, {})
        named = set(rows.column_names)
        columns = [c for c in schema if c in named] if schema else sorted(named)
        key = list(self._pk_columns(primary_key))
        # a key column every row lacks, as a dict row lacking it is refused (no rows: nothing to key)
        absent = [c for c in key if c not in named] if rows.num_rows else []
        if absent:
            raise KeyError(absent[0])
        if rows.num_rows and key and not unique_keys:
            # the last row of each key, as a batch of dict rows keeps it: by Arrow's hash kernels, never an Acero
            # group_by, whose DeclarationToTable can answer a null table with an OK status (a reports loop_timing run, 2026-11-18;
            # threetears.core.arrow_keys has the account)
            last = last_rows(rows, key)
            if len(last) != rows.num_rows:
                rows = rows.take(pa.array(last, pa.int64()))
        stored = [self._stored_column(rows.column(c), schema.get(c, "VARCHAR")) for c in columns]
        return columns, pa.table(dict(zip(columns, stored, strict=True))) if columns else pa.table({})

    def _stored_column(self, values: Any, code: str) -> Any:
        """one Arrow column in its storage form for a column of type ``code``.

        :param values: the column
        :ptype values: pyarrow.ChunkedArray
        :param code: the column's type code
        :ptype code: str
        :return: the column as an insert's cast stores it exactly
        :rtype: pyarrow.ChunkedArray | pyarrow.Array
        """
        kind = values.type
        ddl = _ddl_type(code).upper()
        scale = _decimal_code_scale(code)
        if scale is not None and (pa.types.is_string(kind) or pa.types.is_large_string(kind)):
            # a NUMERIC's digits as the rail answers them: cast in Arrow where that is exact (a value at the column's
            # scale or fewer places); one the cast refuses (more places, rounded; NaN, refused) goes value by value
            try:
                return pc.cast(values, pa.decimal128(_DUCKDB_MAX_DECIMAL_PRECISION, scale))
            except pa.ArrowInvalid, pa.ArrowNotImplementedError:
                # stored value by value below, as serialize_value stores a dict row's
                slow_path("duckdb.decimals_by_value", len(values), "arrow refused the decimal cast")
        if scale is not None:
            as_is = pa.types.is_decimal(kind) and kind.scale == scale
        elif code.endswith("_DATETIME") and ddl == "VARCHAR":
            # an instant kept as text, in the one spelling (:func:`~threetears.core.cache.base.stored_instant`) a key
            # naming it is matched in: made in Arrow from zoned instants, or ISO text that carries its offset (the
            # rail's); any other (a naive instant, text without an offset) value by value, as a dict row's is
            canonical = _canonical_instants(values)
            if canonical is not None:
                return canonical
            as_is = False
        elif pa.types.is_timestamp(kind):
            # an instant into an instant column; a naive one is read in another zone by the cast than by
            # its isoformat text, so it is stored as a dict row's is
            as_is = kind.tz is not None and ddl in ("TIMESTAMPTZ", "TIMESTAMP WITH TIME ZONE")
        else:
            as_is = (
                pa.types.is_null(kind)
                or pa.types.is_integer(kind)
                or pa.types.is_floating(kind)
                or pa.types.is_boolean(kind)
                or pa.types.is_string(kind)
                or pa.types.is_large_string(kind)
                or pa.types.is_date(kind)
            )
        if as_is:
            return values
        # one column made Python values, only where its Arrow type is not its stored form
        slow_path("duckdb.column_by_value", len(values), f"{kind} is not the stored form of {code}")
        return pa.array([self.serialize_value(v, code) for v in values.to_pylist()])

    def export_rows(
        self,
        table: str,
        column: str,
        value: Any,
        rows: Sequence[Mapping[str, Any]] | Any,
        *,
        primary_key: KeyColumn | KeyColumns,
        order_by: Sequence[str],
    ) -> Any:
        """the Arrow table one scope WOULD hold with ``rows``, as :meth:`export_partition` would
        write it after a replacement, changing nothing.

        For a writer that encodes a scope's next content before it may show it, and for a rebuild that
        types a scope's rows a page at a time: the rows are typed and ordered by this backend's own
        columns, so the export equals the one taken after :meth:`replace_partitions` with the same rows.
        They are typed beside the table, never in it, so no reader ever sees them, and an export costs
        what its rows do whatever the scope holds. Needs ``pyarrow``.

        :param table: a table this backend created
        :ptype table: str
        :param column: the scope column
        :ptype column: str
        :param value: the scope's value; ``None`` for the rows where the column is null
        :ptype value: Any
        :param rows: every row the scope would hold: each keyed by column name, or one Arrow table, which is
            typed alike (:meth:`storage_arrow`) and gives the same export as the same rows as dicts
        :ptype rows: Sequence[Mapping[str, Any]] | pyarrow.Table
        :param primary_key: the table's key, as :meth:`upsert_many` takes it
        :ptype primary_key: KeyColumn | KeyColumns
        :param order_by: the columns ordering the rows, the table's key
        :ptype order_by: Sequence[str]
        :return: the rows
        :rtype: pyarrow.Table
        :raises ValueError: when the table or column is unknown
        :raises KeyError: when an Arrow table lacks a key column
        :raises duckdb.ConstraintException: when a row's key column is null where the table holds it NOT NULL, as the
            table refuses it
        """
        condition, params = self._partition_filter(table, column, value)
        schema = self._schema_info[table]
        arrow: Any = None
        if _PYARROW and isinstance(rows, pa.Table):
            columns, stored = self.storage_arrow(table, rows, primary_key)
            nulls = {name: stored.column(name).null_count > 0 for name in columns}
            arrow = stored.rename_columns([f"c{index}" for index in range(len(columns))]) if rows.num_rows else None
            lists: list[list[Any]] = []
        else:
            columns, lists = self._serialized(table, rows, primary_key)
            nulls = {name: None in lists[index] for index, name in enumerate(columns)}
            arrow = _as_arrow(f"an export of {table}", lists) if rows else None
        # the table refuses a NULL only in a column it holds NOT NULL (its own key's): a key given here may name a
        # column it holds nullable (a NULL in it read as its own group)
        refused = self._not_null.get(table, frozenset(self._pk_columns(primary_key)))
        for key in self._pk_columns(primary_key):
            if nulls.get(key) and key in refused:
                raise duckdb.ConstraintException(f"NOT NULL constraint failed: {table}.{key}")
        order = ", ".join(quote_identifier(c) for c in order_by)
        given = {name: f"c{index}" for index, name in enumerate(columns)}
        # every column of the table, in its order, cast to its type as an insert would; one the rows
        # do not name is null, as the table would hold it
        typed = ", ".join(
            f"CAST({given.get(name, 'NULL')} AS {_ddl_type(code)}) AS {quote_identifier(name)}"
            for name, code in schema.items()
        )
        bound: list[Any] = []
        ordered = f" ORDER BY {order}" if order else ""
        if not rows:
            # the table's own columns and types, and no row
            sql = f"SELECT * FROM {quote_identifier(table)} WHERE FALSE"  # noqa: S608
        elif arrow is None:
            # values Arrow cannot type as one column: each list bound and unnested
            unnested = ", ".join(f"unnest(?) AS c{index}" for index in range(len(lists)))
            bound = list(lists)
            sql = f"SELECT * FROM (SELECT {typed} FROM (SELECT {unnested})) WHERE {condition}{ordered}"  # noqa: S608
        else:
            sql = f"SELECT * FROM (SELECT {typed} FROM _export_rows) WHERE {condition}{ordered}"  # noqa: S608
        with self._db_lock:
            if arrow is not None:
                self._db.register("_export_rows", arrow)
            try:
                exported = fetch_arrow(self._db.execute(sql, [*bound, *params] if rows else []), len(rows))
            finally:
                if arrow is not None:
                    self._db.unregister("_export_rows")
        return exported

    def held_keys(
        self, table: str, column: str, value: Any, arrow: Any, *, key: Annotated[Sequence[str], DeclaredKey]
    ) -> int:
        """how many of ``arrow``'s rows have a key one scope of ``table`` already holds.

        For a writer about to add rows to a table rows are only ever added to: a row whose key is held
        is not an addition. Read on its own snapshot, so it never waits for a write.

        :param table: a table this backend created
        :ptype table: str
        :param column: the scope column
        :ptype column: str
        :param value: the scope's value
        :ptype value: Any
        :param arrow: the rows, as :meth:`export_rows` types them
        :ptype arrow: pyarrow.Table
        :param key: the table's key columns
        :ptype key: Annotated[Sequence[str], DeclaredKey]
        :return: how many are held
        :rtype: int
        :raises ValueError: when the table or column is unknown
        """
        if arrow.num_rows == 0:
            return 0
        # the scope is read by a declared key's lead (scope_key), pinned in the statement itself
        scope = self.scope_key(table, column)
        params = self._scope_value(table, scope, value)
        columns = ", ".join(quote_identifier(c) for c in key)
        joined = " AND ".join(f"held.{quote_identifier(c)} = probe.{quote_identifier(c)}" for c in key)
        if value is None:
            sql = (
                f"SELECT count(*) FROM (SELECT {columns} FROM {quote_identifier(table)} "  # noqa: S608
                f"WHERE {quote_identifier(scope)} IS NULL) AS held JOIN _held_probe AS probe ON {joined}"
            )
        else:
            sql = (
                f"SELECT count(*) FROM (SELECT {columns} FROM {quote_identifier(table)} "  # noqa: S608
                f"WHERE {quote_identifier(scope)} = ?) AS held JOIN _held_probe AS probe ON {joined}"
            )
        with self.read_snapshot() as cursor:
            cursor.register("_held_probe", arrow)
            try:
                return int(cursor.execute(sql, params).fetchone()[0])
            finally:
                cursor.unregister("_held_probe")

    def replace_partitions(self, replacements: Sequence[PartitionReplacement]) -> int:
        """make each named scope hold exactly what its replacement gives, all in ONE transaction.

        A replacement marked ``append`` adds its rows to what the scope holds instead.

        A reader on another cursor (:meth:`read_snapshot`) sees every scope as it was until the
        commit and every one as it is after, never part of the change. A failure rolls back, so
        every table keeps what it held.

        :param replacements: the scopes and what each is to hold
        :ptype replacements: Sequence[PartitionReplacement]
        :return: how many rows were written
        :rtype: int
        :raises ValueError: when a table or column is unknown; nothing changes
        """
        # every scope is read by a declared key's lead (scope_key), all checked before anything changes
        for replacement in replacements:
            self.scope_key(replacement.table, replacement.column)
        written = 0
        with self._db_lock:
            committed = False
            self._db.execute("BEGIN TRANSACTION")
            try:
                for replacement in replacements:
                    table = quote_identifier(replacement.table)
                    scope = self.scope_key(replacement.table, replacement.column)
                    if not replacement.append and replacement.value is None:
                        self._db.execute(f"DELETE FROM {table} WHERE {quote_identifier(scope)} IS NULL")  # noqa: S608
                    elif not replacement.append:
                        self._db.execute(
                            f"DELETE FROM {table} WHERE {quote_identifier(scope)} = ?",  # noqa: S608
                            self._scope_value(replacement.table, scope, replacement.value),
                        )
                    if replacement.arrow is not None and replacement.arrow.num_rows:
                        self._db.register("_partition_chunk", replacement.arrow)
                        try:
                            if replacement.table in self._keyless:
                                self._refuse_held_keys(replacement.table)
                            self._db.execute(f"INSERT INTO {table} BY NAME SELECT * FROM _partition_chunk")  # noqa: S608
                        finally:
                            self._db.unregister("_partition_chunk")
                        written += replacement.arrow.num_rows
                    elif replacement.rows:
                        self._insert_rows(self._db, replacement.table, replacement.rows, replacement.primary_key)
                        written += len(replacement.rows)
                self._db.execute("COMMIT")
                committed = True
            finally:
                if not committed:
                    self._db.execute("ROLLBACK")
        self.request_checkpoint()
        return written

    def _stage_name(self, stage: str) -> str:
        """``stage`` checked to be a staging table's name, quoted.

        :param stage: the name
        :ptype stage: str
        :return: the quoted name
        :rtype: str
        :raises ValueError: when it does not begin with :data:`STAGE_PREFIX`
        """
        if not stage.startswith(STAGE_PREFIX):
            raise ValueError(f"a staging table's name begins with {STAGE_PREFIX!r}, not {stage!r}")
        return quote_identifier(stage)

    def _stage_rest(self, stage: str) -> str:
        """the part of a staging table's name after :data:`STAGE_PREFIX`, escaped to sit inside a quoted name: a
        statement reading a stage spells it ``"{STAGE_PREFIX}{rest}"``, so its text names a stage, never a table.

        :param stage: the name
        :ptype stage: str
        :return: the rest of the name, any double quote doubled
        :rtype: str
        :raises ValueError: when it does not begin with :data:`STAGE_PREFIX`
        """
        self._stage_name(stage)
        return stage[len(STAGE_PREFIX) :].replace('"', '""')

    def stage_rows(
        self,
        stage: str,
        table: str,
        rows: Any,
        key: Annotated[Sequence[str], DeclaredKey],
        *,
        unique_keys: bool = False,
    ) -> int:
        """add rows to the staging table ``stage``, shaped as ``table`` and made on first use: rows no reader of
        ``table`` sees until :meth:`apply_staged` moves them in.

        For a copy built beside the one readers hold and swapped in whole: a page at a time is staged as it is read,
        so what this process holds of a change is a page, and the change lands in one transaction. The rows are
        stored as :meth:`storage_arrow` stores them, the last of each key kept.

        :param stage: the staging table, named with :data:`STAGE_PREFIX`
        :ptype stage: str
        :param table: the table the rows are for
        :ptype table: str
        :param rows: the rows
        :ptype rows: pyarrow.Table
        :param key: the table's key columns
        :ptype key: Annotated[Sequence[str], DeclaredKey]
        :param unique_keys: the rows hold each key once already (a checkpoint's part, written from the copy's own
            table, keyed by its primary key): no last row of each key is looked for (:meth:`storage_arrow`). A
            duplicate that got in anyway is refused by the table's primary key when the stage is applied
        :ptype unique_keys: bool
        :return: the rows staged
        :rtype: int
        :raises ValueError: when ``table`` is unknown or ``stage`` is not a staging table's name
        """
        quoted = self._stage_name(stage)
        if table not in self._schema_info:
            raise ValueError(f"unknown table {table!r}")
        if rows.num_rows == 0:
            with self._db_lock:
                self._db.execute(
                    f"CREATE TABLE IF NOT EXISTS {quoted} AS SELECT * FROM {quote_identifier(table)} WHERE FALSE"
                )  # noqa: S608
            return 0
        _, stored = self.storage_arrow(table, rows, tuple(key), unique_keys=unique_keys)
        with self._db_lock:
            self._db.execute(
                f"CREATE TABLE IF NOT EXISTS {quoted} AS SELECT * FROM {quote_identifier(table)} WHERE FALSE"
            )  # noqa: S608
            self._db.register("_staged_chunk", stored)
            try:
                self._db.execute(f"INSERT INTO {quoted} BY NAME SELECT * FROM _staged_chunk")  # noqa: S608
            finally:
                self._db.unregister("_staged_chunk")
        return int(stored.num_rows)

    def stage_keys(
        self,
        stage: str,
        table: str,
        key: Annotated[Sequence[str], DeclaredKey],
        keys: Any,
        *,
        rows_stage: str | None = None,
    ) -> int:
        """add keys to the staging table ``stage``: ``table``'s key columns, typed as the table types them, made on
        first use. The keys may be given as text (a change record names a key's values as strings); each is cast to
        its column's type as it is stored. With ``rows_stage``, the rows that staging table holds of these keys leave
        it in the same step: a key named again is read again, and a row staged for it earlier, or a row since deleted,
        is not kept.

        :param stage: the staging table, named with :data:`STAGE_PREFIX`
        :ptype stage: str
        :param table: the table the keys are of
        :ptype table: str
        :param key: the key columns, in order
        :ptype key: Annotated[Sequence[str], DeclaredKey]
        :param keys: the keys, one column per key column, named as they are
        :ptype keys: pyarrow.Table
        :param rows_stage: a staging table of ``table``'s rows to take these keys' rows out of; None for none
        :ptype rows_stage: str | None
        :return: the keys staged
        :rtype: int
        :raises ValueError: when ``table`` is unknown or a stage is not a staging table's name
        """
        quoted = self._stage_name(stage)
        rows_quoted = None if rows_stage is None else self._stage_name(rows_stage)
        if table not in self._schema_info:
            raise ValueError(f"unknown table {table!r}")
        names = ", ".join(quote_identifier(column) for column in key)
        source = quote_identifier(table)
        chunk = self._stage_name(f"{stage}__chunk")
        with self._db_lock:
            self._db.execute(f"CREATE TABLE IF NOT EXISTS {quoted} AS SELECT {names} FROM {source} WHERE FALSE")  # noqa: S608
            if keys.num_rows == 0:
                return 0
            # the chunk is made only for the rows stage's delete: without one it was three statements a call (made,
            # filled, dropped) that nothing read, 52 a reload landed state by state (2026-12-14)
            if rows_quoted is not None:
                self._db.execute(f"CREATE OR REPLACE TABLE {chunk} AS SELECT {names} FROM {source} WHERE FALSE")  # noqa: S608
            # an instant's key named in any ISO spelling is staged in the one its row is stored in
            codes = self._schema_info[table]
            staged = pa.table(
                {
                    column: self._stored_column(keys.column(column), codes[column])
                    if codes.get(column, "").endswith("_DATETIME")
                    else keys.column(column)
                    for column in key
                }
            )
            self._db.register("_staged_keys", staged)
            try:
                if rows_quoted is not None:
                    self._db.execute(f"INSERT INTO {chunk} BY NAME SELECT * FROM _staged_keys")  # noqa: S608
                # the keys given, typed by the stage's own columns as they were by the chunk's
                self._db.execute(f"INSERT INTO {quoted} BY NAME SELECT * FROM _staged_keys")  # noqa: S608
            finally:
                self._db.unregister("_staged_keys")
            if rows_quoted is not None:
                self._db.execute(f"CREATE TABLE IF NOT EXISTS {rows_quoted} AS SELECT * FROM {source} WHERE FALSE")  # noqa: S608
                pk_join = " AND ".join(
                    f"{rows_quoted}.{quote_identifier(c)} = {chunk}.{quote_identifier(c)}" for c in key
                )
                self._db.execute(f"DELETE FROM {rows_quoted} USING {chunk} WHERE {pk_join}")  # noqa: S608
                self._db.execute(f"DROP TABLE {chunk}")
        return int(keys.num_rows)

    def _key_chunk(self, chunk: str, table: str, key: Sequence[str], keys: Any) -> None:
        """make staging table ``chunk`` hold ``keys``, typed by ``table``'s own key columns as :meth:`stage_keys` types
        them, for a statement to join a stage on; the caller holds the lock and drops it.

        :param chunk: the staging table made, quoted
        :ptype chunk: str
        :param table: the table the keys are of
        :ptype table: str
        :param key: the key columns, in order
        :ptype key: Sequence[str]
        :param keys: the keys, one column per key column (as text, or typed)
        :ptype keys: pyarrow.Table
        :return: nothing
        :rtype: None
        """
        names = ", ".join(quote_identifier(column) for column in key)
        codes = self._schema_info[table]
        given = pa.table(
            {
                column: self._stored_column(keys.column(column), codes[column])
                if codes.get(column, "").endswith("_DATETIME")
                else keys.column(column)
                for column in key
            }
        )
        self._db.execute(
            f"CREATE OR REPLACE TABLE {chunk} AS SELECT {names} FROM {quote_identifier(table)} WHERE FALSE"  # noqa: S608
        )
        self._db.register("_chunk_keys", given)
        try:
            self._db.execute(f"INSERT INTO {chunk} BY NAME SELECT * FROM _chunk_keys")  # noqa: S608
        finally:
            self._db.unregister("_chunk_keys")

    def unstage_keys(
        self,
        stages: Sequence[str],
        table: str,
        key: Annotated[Sequence[str], DeclaredKey],
        keys: Any,
    ) -> int:
        """take some keys out of staging tables of ``table``: each stage's rows of those keys (a key stage's keys, a
        row stage's rows) leave it, and the rest of each stage stays as it was. A follower leaves out of a change the
        keys of a scope that moved while it read, applies the rest, and reads those keys again
        (:meth:`~threetears.core.collections.copy_follower.CopyFollower._still`). A stage that does not exist is
        skipped.

        :param stages: the staging tables, each holding ``table``'s key columns
        :ptype stages: Sequence[str]
        :param table: the table the stages are of
        :ptype table: str
        :param key: the key columns, in order
        :ptype key: Annotated[Sequence[str], DeclaredKey]
        :param keys: the keys, one column per key column, named as they are (as text, or typed)
        :ptype keys: pyarrow.Table
        :return: the keys given
        :rtype: int
        :raises ValueError: when ``table`` is unknown or a stage is not a staging table's name
        """
        quoted = [self._stage_name(stage) for stage in stages]
        if table not in self._schema_info:
            raise ValueError(f"unknown table {table!r}")
        if keys.num_rows == 0 or not quoted:
            return 0
        chunk = self._stage_name(f"{stages[0]}__unstage")
        with self._db_lock:
            held = {
                str(row[0])
                for row in self._db.execute(
                    "SELECT table_name FROM duckdb_tables() WHERE starts_with(table_name, ?)", [STAGE_PREFIX]
                ).fetchall()
            }
            self._key_chunk(chunk, table, key, keys)
            try:
                for stage, name in zip(stages, quoted, strict=True):
                    if stage not in held:
                        continue
                    pk_join = " AND ".join(f"{name}.{quote_identifier(c)} = {chunk}.{quote_identifier(c)}" for c in key)
                    self._db.execute(f"DELETE FROM {name} USING {chunk} WHERE {pk_join}")  # noqa: S608
            finally:
                self._db.execute(f"DROP TABLE {chunk}")
        return int(keys.num_rows)

    def copy_stage_keys(
        self,
        source: str,
        into: str,
        table: str,
        key: Annotated[Sequence[str], DeclaredKey],
        keys: Any,
        others: Any,
    ) -> int:
        """make staging table ``into`` hold ``source``'s rows of ``keys`` alone (replacing what ``into`` held); a
        ``source`` that does not exist leaves ``into`` dropped. A follower keeps the keys of a scope left out of a
        change beside the copy this way, to apply them by a later change without reading them again
        (:meth:`~threetears.core.collections.copy_follower.CopyFollower._leave_out`).

        **Why keyed, and why ``others`` is unused here.** The in-process copy copies rows, so it copies only the keys
        kept: one join of ``source`` on a chunk of ``keys``, as :meth:`unstage_keys` joins, never ``source`` whole
        (``SELECT *`` of the stage, then a delete of the keys applied, was a whole read of it: no_whole_reads). The
        shared copy holds a stage as page references and copies no row, so it keeps the same keys by naming the
        others (``copy_stages.SharedCopyStages.copy_stage_keys``); both take both, so the follower has one call.

        :param source: the staging table copied from
        :ptype source: str
        :param into: the staging table made
        :ptype into: str
        :param table: the table the stages are of
        :ptype table: str
        :param key: the key columns, in order
        :ptype key: Annotated[Sequence[str], DeclaredKey]
        :param keys: the keys ``into`` keeps, one column per key column (as text, or typed)
        :ptype keys: pyarrow.Table
        :param others: ``source``'s other keys (the shared copy's way to the same stage); unused here
        :ptype others: pyarrow.Table
        :return: the keys given
        :rtype: int
        :raises ValueError: when ``table`` is unknown or a name is not a staging table's
        """
        self._stage_name(source)
        made = self._stage_name(into)
        if table not in self._schema_info:
            raise ValueError(f"unknown table {table!r}")
        chunk = self._stage_name(f"{source}__kept_keys")
        with self._db_lock:
            held = self._db.execute("SELECT count(*) FROM duckdb_tables() WHERE table_name = ?", [source]).fetchone()
            self._db.execute(f"DROP TABLE IF EXISTS {made}")
            if held is None or not int(held[0]):
                return 0
            self._key_chunk(chunk, table, key, keys)
            try:
                # each relation spelled as the stage it is (its text names a stage, never a table: _stage_rest)
                rest, given = self._stage_rest(source), self._stage_rest(f"{source}__kept_keys")
                pk_join = " AND ".join(f"kept.{quote_identifier(c)} = given.{quote_identifier(c)}" for c in key)
                self._db.execute(
                    f'CREATE TABLE {made} AS SELECT kept.* FROM "{STAGE_PREFIX}{rest}" AS kept WHERE EXISTS '  # noqa: S608
                    f'(SELECT 1 FROM "{STAGE_PREFIX}{given}" AS given WHERE {pk_join})'
                )
            finally:
                self._db.execute(f"DROP TABLE {chunk}")
        return int(keys.num_rows)

    def stage_rows_of_keys(
        self,
        stage: str,
        table: str,
        columns: Annotated[Sequence[str], DeclaredKey],
        keys: Any,
        out: Sequence[str],
    ) -> Any:
        """the rows staging table ``stage`` holds of some keys, or key prefixes: the rows whose ``columns`` (a leading
        part of ``table``'s key, in key order) equal a row of ``keys``, of the columns ``out`` alone. Only those rows
        reach Arrow. A follower folds the changes a table heard after its full onto that full, staged and not yet
        applied, by reading the full's rows of the changed keys here (``CopyFollower._held_from_full``).

        **Why a hash join of the stage's key columns, not an index** (owner's decision of 2026-12-14, measured alone
        that day: 2,000,000 staged rows in random order, 5 keys asked). The stage has no key index, so DuckDB answers
        by one hash join that scans the stage's key columns, the join every in-process apply already runs on its stages
        (``DELETE ... USING`` in :meth:`apply_staged`): about 2.2 ms a read, the stage staged in 0.07 s. With a
        primary key on the stage the read took about 2.5 ms (DuckDB still scans) and the staging 0.95 s, about 14
        times as long; rows in key order read in 0.7-0.9 ms either way. The read is made once per landing of a reload
        that reads the full once anyway, never once per change, so the scan of key columns is accepted here and
        nowhere else; its cost test bounds the rows that reach Arrow to the keys asked
        (``test_copy_fold_onto_staged_full.py``).

        :param stage: the staging table, named with :data:`STAGE_PREFIX`
        :ptype stage: str
        :param table: the table the stage is of
        :ptype table: str
        :param columns: the key columns asked by, a leading part of the key in key order
        :ptype columns: Annotated[Sequence[str], DeclaredKey]
        :param keys: the keys or prefixes, one column per asked column (as text, or typed)
        :ptype keys: pyarrow.Table
        :param out: the columns answered, in order
        :ptype out: Sequence[str]
        :return: the rows, each once
        :rtype: pyarrow.Table
        :raises ValueError: when ``table`` is unknown or ``stage`` is not a staging table's name
        :raises LookupError: when the stage is not held (never read around: the caller reads its change again)
        """
        self._stage_name(stage)
        if table not in self._schema_info:
            raise ValueError(f"unknown table {table!r}")
        chunk = self._stage_name(f"{stage}__asked_keys")
        picked = ", ".join(f"held.{quote_identifier(column)}" for column in out)
        # each relation spelled as the stage it is (its text names a stage, never a table: _stage_rest)
        rest, given = self._stage_rest(stage), self._stage_rest(f"{stage}__asked_keys")
        with self._db_lock:
            found = self._db.execute("SELECT count(*) FROM duckdb_tables() WHERE table_name = ?", [stage]).fetchone()
            if found is None or not int(found[0]):
                raise LookupError(f"stage {stage!r} of {table!r} is not held")
            if not keys.num_rows:
                # the stage's columns alone: no row is read
                empty = self._db.execute(f'SELECT {picked} FROM "{STAGE_PREFIX}{rest}" AS held LIMIT 0')  # noqa: S608
                return fetch_arrow(empty, 1)
            self._key_chunk(chunk, table, columns, keys)
            try:
                # a semi join: a row is answered once however many asked rows name it
                on = " AND ".join(f"held.{quote_identifier(c)} = given.{quote_identifier(c)}" for c in columns)
                result = self._db.execute(
                    f'SELECT {picked} FROM "{STAGE_PREFIX}{rest}" AS held WHERE EXISTS '  # noqa: S608
                    f'(SELECT 1 FROM "{STAGE_PREFIX}{given}" AS given WHERE {on})'
                )
                # buffers sized by the rows answered, never DuckDB's million-row batch (fetch_arrow_sized's why)
                return fetch_arrow_sized(result)
            finally:
                self._db.execute(f"DROP TABLE {chunk}")

    def move_stage(self, source: str, into: str) -> None:
        """make staging table ``source`` the staging table ``into`` (replacing what ``into`` held), by its name alone:
        no row is read or copied. A ``source`` that does not exist leaves ``into`` dropped. The follower's kept stage
        becomes its table's stage again this way once the change applied
        (:meth:`~threetears.core.collections.copy_follower.CopyFollower._keep_left_out`).

        :param source: the staging table moved
        :ptype source: str
        :param into: its new name
        :ptype into: str
        :return: nothing
        :rtype: None
        :raises ValueError: when a name is not a staging table's
        """
        quoted, made = self._stage_name(source), self._stage_name(into)
        with self._db_lock:
            held = self._db.execute("SELECT count(*) FROM duckdb_tables() WHERE table_name = ?", [source]).fetchone()
            self._db.execute(f"DROP TABLE IF EXISTS {made}")
            if held is not None and int(held[0]):
                self._db.execute(f"ALTER TABLE {quoted} RENAME TO {made}")

    def drop_stage(self, *stages: str) -> None:
        """drop staging tables; one that does not exist is no error.

        :param stages: the staging tables
        :ptype stages: str
        :return: nothing
        :rtype: None
        """
        quoted = [self._stage_name(stage) for stage in stages]
        with self._db_lock:
            for name in quoted:
                self._db.execute(f"DROP TABLE IF EXISTS {name}")

    def staged_stages(self) -> list[str]:
        """the staging tables this backend holds now: what a change left behind if it never reached
        :meth:`apply_staged` (dropped by whoever stages next).

        :return: their names
        :rtype: list[str]
        """
        with self._db_lock:
            found = self._db.execute(
                "SELECT table_name FROM duckdb_tables() WHERE starts_with(table_name, ?)", [STAGE_PREFIX]
            ).fetchall()
        return sorted(str(row[0]) for row in found)

    def apply_staged(self, changes: Sequence[StagedChange], *, mark: int | None = None) -> int:
        """apply every table's staged change in ONE transaction, then drop the staging tables.

        With ``mark``, :data:`_STAGE_MARK_TABLE` holds it from the same commit: a reader's :meth:`staged_mark` names
        the change its snapshot holds.

        A reader on another cursor (:meth:`read_snapshot`) sees every table as it was until the commit and as it is
        after, never part of the change. A failure rolls back, so every table keeps what it held, and the staging
        tables are kept for the caller to try again or drop.

        :param changes: each table's change
        :ptype changes: Sequence[StagedChange]
        :param mark: what :meth:`staged_mark` reads after the commit; None leaves it as it was
        :ptype mark: int | None
        :return: the rows that went in
        :rtype: int
        :raises ValueError: when a table is unknown; nothing changes
        """
        for change in changes:
            if change.table not in self._schema_info:
                raise ValueError(f"unknown table {change.table!r}")
        # each statement, or a table to empty whole under the declared kind its change carries (None for a statement)
        statements: list[tuple[str | None, str]] = []
        stages: list[str] = []
        for change in changes:
            table = quote_identifier(change.table)
            if change.whole:
                statements.append((change.whole_kind, table))
                if change.keys is not None:
                    stages.append(change.keys)
            elif change.keys is not None:
                keys = self._stage_name(change.keys)
                pk_join = " AND ".join(
                    f"{table}.{quote_identifier(c)} = {keys}.{quote_identifier(c)}" for c in change.key
                )
                statements.append((None, f"DELETE FROM {table} USING {keys} WHERE {pk_join}"))  # noqa: S608
                stages.append(change.keys)
            if change.rows is not None:
                rest = self._stage_rest(change.rows)
                statements.append((None, f'INSERT INTO {table} BY NAME SELECT * FROM "{STAGE_PREFIX}{rest}"'))  # noqa: S608
                stages.append(change.rows)
        written = 0
        with self._db_lock:
            if mark is not None:
                self._db.execute(f"CREATE TABLE IF NOT EXISTS {quote_identifier(_STAGE_MARK_TABLE)} (mark BIGINT)")
            committed = False
            self._db.execute("BEGIN TRANSACTION")
            try:
                for whole_kind, statement in statements:
                    # a whole change's table is emptied before its complete rows go in: the in-process L1 copy is
                    # replaced by what a cold start, a schema change, an older writer's whole record or a recovery's
                    # reload from the volume's full read (no keyed
                    # form of "replace everything" exists). It is declared under the kind that staged the change,
                    # which a StagedChange must carry to be whole (__post_init__); each kind is set only where the
                    # follower or the checkpoint declares that whole read (the proof below)
                    if whole_kind == "cold_start":
                        whole_read(
                            self._db.execute(f"DELETE FROM {statement}"),  # noqa: S608
                            kind="cold_start",
                            reason="a cold start's complete rows replace the in-process copy, so the table is emptied first",
                            ruling="Pace 2026-11-12: the one full load is a true no-data cold start; coordinator 2026-11-14: its apply empties the L1 table under the same kind",
                            proof="packages/core/tests/unit/collections/test_copy_follower.py::test_a_whole_change_carries_the_declared_kind_that_staged_it",
                            speed="packages/core/tests/integration/test_copy_follower_whole_reads_live.py::test_stage_whole_speed_at_real_size",
                        )
                        continue
                    if whole_kind == "schema_change":
                        whole_read(
                            self._db.execute(f"DELETE FROM {statement}"),  # noqa: S608
                            kind="schema_change",
                            reason="a schema change's complete rows replace the in-process copy, so the table is emptied first",
                            ruling="Pace 2026-11-12: a schema change reads whole; coordinator 2026-11-14: its apply empties the L1 table under the same kind",
                            proof="packages/core/tests/unit/collections/test_copy_follower.py::test_a_whole_change_carries_the_declared_kind_that_staged_it",
                            speed="packages/core/tests/integration/test_copy_follower_whole_reads_live.py::test_stage_whole_speed_at_real_size",
                        )
                        continue
                    if whole_kind == "rolling_upgrade":
                        whole_read(
                            self._db.execute(f"DELETE FROM {statement}"),  # noqa: S608
                            kind="rolling_upgrade",
                            reason="an older writer's whole record read mid-roll replaces the in-process copy, so the table is emptied first",
                            until="0.98.0",
                            ruling="Pace 2026-11-12: rolling_upgrade until 0.98.0 (moved from 0.96.0 to 0.97.0 by Pace 2026-11-30: 0.96.0 was an emergency minor for public API; to 0.98.0 by Pace 2026-12-02: a hub on 3tears older than 0.96.4 still records a migration this way mid-roll; kept in 0.97.0, derived 2026-12-03 from the 2026-11-12 rolling_upgrade ruling: a 0.97.0 copy reads what a 0.96.3 hub announces); coordinator 2026-11-14: its apply empties the L1 table under the same kind",
                            proof="packages/core/tests/unit/collections/test_copy_follower.py::test_a_whole_change_carries_the_declared_kind_that_staged_it",
                            speed="packages/core/tests/integration/test_copy_follower_whole_reads_live.py::test_stage_whole_speed_at_real_size",
                        )
                        continue
                    if whole_kind == "recovery":
                        whole_read(
                            self._db.execute(f"DELETE FROM {statement}"),  # noqa: S608
                            kind="recovery",
                            reason="a running copy's reload of one table from the writer's full on the volume replaces the in-process copy, so the table is emptied first",
                            ruling="Pace 2026-11-26: recovery reloads stay, but are never silent; the reload's apply empties the L1 table under the same kind",
                            proof="packages/core/tests/unit/collections/test_copy_follower_reset_from_volume.py::test_a_reload_from_the_volume_is_reached_only_while_a_table_waits_for_its_full",
                            speed="packages/core/tests/unit/collections/test_copy_follower_reset_from_volume.py::test_a_reload_from_the_volume_keeps_its_budget",
                        )
                        continue
                    result = self._db.execute(statement)
                    if statement.startswith("INSERT"):
                        written += int(result.fetchone()[0])
                if mark is not None:
                    self._db.execute(f"DELETE FROM {quote_identifier(_STAGE_MARK_TABLE)}")  # noqa: S608
                    self._db.execute(f"INSERT INTO {quote_identifier(_STAGE_MARK_TABLE)} VALUES (?)", [int(mark)])  # noqa: S608
                self._db.execute("COMMIT")
                committed = True
            finally:
                if not committed:
                    self._db.execute("ROLLBACK")
            for stage in stages:
                self._db.execute(f"DROP TABLE IF EXISTS {self._stage_name(stage)}")
        self.request_checkpoint()
        return written

    @staticmethod
    def staged_mark(cursor: Any) -> int | None:
        """the mark of the change a read holds (:meth:`apply_staged`'s ``mark``), read on its own cursor: from the
        table :meth:`apply_staged` writes, or from a view of that name, as a copy that publishes its versions as views
        over shared files publishes it (each version's mark beside its tables).

        :param cursor: a cursor of :meth:`read_snapshot`, or of a published version
        :ptype cursor: duckdb.DuckDBPyConnection
        :return: the mark; None when no change with one was applied
        :rtype: int | None
        """
        # information_schema.tables lists views too
        found = cursor.execute(
            "SELECT count(*) FROM information_schema.tables WHERE table_name = ?", [_STAGE_MARK_TABLE]
        ).fetchone()
        if not found or not found[0]:
            return None
        row = cursor.execute(f"SELECT mark FROM {quote_identifier(_STAGE_MARK_TABLE)}").fetchone()  # noqa: S608
        return None if row is None else int(row[0])

    @contextmanager
    def read_snapshot(self) -> Iterator[Any]:
        """a cursor reading one state of every table, held still until the block ends.

        Every query on it reads the database as it stood when the block began, whatever
        :meth:`replace_partitions` commits meanwhile, so several queries answering one request
        agree with each other. Read-only by use; it holds no lock, so writers are not kept waiting,
        and it is opened from a connection no write holds, so it never waits for a write either.

        :return: the cursor, inside a read transaction
        :rtype: Iterator[duckdb.DuckDBPyConnection]
        :raises RuntimeError: before :meth:`initialize`
        """
        if not self._initialized:
            raise RuntimeError("DuckDB not initialized - call initialize() first")
        with self._reader_lock:
            cursor = self._cursor(self._reader)
        try:
            cursor.execute("BEGIN TRANSACTION")
            # DuckDB starts a transaction's snapshot at its first statement that reads, not at BEGIN:
            # read the catalog now, so the block reads the database as it stood when it began
            cursor.execute("SELECT count(*) FROM duckdb_tables()").fetchall()
            try:
                yield cursor
            finally:
                cursor.execute("ROLLBACK")
        finally:
            cursor.close()

    def schema_digest(self, table: str) -> str:
        """a digest of a table's columns and their type codes, in declaration order.

        Two backends whose tables give the same digest read and write the same columns the same
        way, so an Arrow export of one loads into the other.

        :param table: the table
        :ptype table: str
        :return: the hex digest
        :rtype: str
        :raises ValueError: when the table is not one this backend created
        """
        schema = self._schema_info.get(table)
        if schema is None:
            raise ValueError(f"unknown table {table!r}")
        text = "\n".join(f"{name}:{code}" for name, code in schema.items())
        return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]

    def column_types(self, table: str) -> Mapping[str, str]:
        """the type codes this backend reads and writes a table's columns by, by column name.

        codes, not SQL types: ``VARCHAR_JSON`` is a VARCHAR column holding JSON, for one.

        :param table: the table
        :ptype table: str
        :return: each column's type code (empty for a table it does not know)
        :rtype: Mapping[str, str]
        """
        return MappingProxyType(dict(self._schema_info.get(table, {})))

    def select_by_id(
        self,
        table: str,
        entity_id: Any,
        primary_key: KeyColumn | KeyColumns = "id",
        columns: Sequence[str] | None = None,
    ) -> dict[str, Any] | None:
        """select single row by primary key with type deserialization.

        :param table: target table name
        :ptype table: str
        :param entity_id: pk value or tuple of pk values in declared order
        :ptype entity_id: Any
        :param primary_key: pk column name or tuple of pk column names
        :ptype primary_key: KeyColumn | KeyColumns
        :param columns: columns to select and deserialize; ``None``
            selects every column. Exactly the named columns come back --
            pk columns are NOT implicitly added.
        :ptype columns: Sequence[str] | None
        :return: row dict on hit, ``None`` on miss
        :rtype: dict[str, Any] | None
        :raises ValueError: if ``columns`` is empty, or names a column
            the table's registered schema does not have
        """
        pk_cols = self._pk_columns(primary_key)
        pk_vals = self._stored_pk_values(table, entity_id, pk_cols)
        select_clause = build_select_clause(self._schema_info.get(table), table, columns)
        pk_where = " AND ".join(f"{quote_identifier(c)} = ?" for c in pk_cols)
        sql = f"SELECT {select_clause} FROM {quote_identifier(table)} WHERE {pk_where}"
        with self._db_lock:
            result = self._db.execute(sql, list(pk_vals))
            result_columns = [desc[0] for desc in result.description]
            row = result.fetchone()
        if row is not None:
            row_dict = dict(zip(result_columns, row))
            return self._deserialize_row(table, row_dict)
        return None

    def select_batch(
        self,
        table: str,
        entity_ids: list[Any],
        primary_key: KeyColumn | KeyColumns = "id",
        columns: Sequence[str] | None = None,
    ) -> list[dict[str, Any]]:
        """select multiple rows by primary key with type deserialization.

        :param table: target table name
        :ptype table: str
        :param entity_ids: list of pk values or list of tuples
        :ptype entity_ids: list[Any]
        :param primary_key: pk column name or tuple of pk column names
        :ptype primary_key: KeyColumn | KeyColumns
        :param columns: columns to select and deserialize; ``None``
            selects every column. Exactly the named columns come back --
            pk columns are NOT implicitly added.
        :ptype columns: Sequence[str] | None
        :return: list of row dicts
        :rtype: list[dict[str, Any]]
        :raises ValueError: if ``columns`` is empty, or names a column
            the table's registered schema does not have
        """
        if not entity_ids:
            return []
        select_clause = build_select_clause(self._schema_info.get(table), table, columns)
        pk_cols = self._pk_columns(primary_key)
        # one list a key column, bound through Arrow by run_bound: a placeholder a value cost DuckDB's per-value
        # pandas probes (100 ids ~27 ms, 1,000 ~320 ms on 200k rows, against ~2 and ~4.5 ms), and an OR a
        # composite key ~100x that of the semi-join. A composite key's columns are one Arrow table the statement
        # semi-joins (run_joined), as a table DuckDB holds: no variable set and reset around it
        stored = [self._stored_pk_values(table, eid, pk_cols) for eid in entity_ids]
        lists: list[Any] = [[values[n] for values in stored] for n in range(len(pk_cols))]
        with self._db_lock:
            if len(pk_cols) == 1:
                sql = f"SELECT {select_clause} FROM {quote_identifier(table)} WHERE {quote_identifier(pk_cols[0])} = ANY(?)"  # noqa: S608
                result_columns, rows = run_bound(self._db, sql, lists, _described_rows)
            else:
                pk_names = ", ".join(quote_identifier(c) for c in pk_cols)
                sql = f"SELECT {select_clause} FROM {quote_identifier(table)} WHERE ({pk_names}) IN ({KEYS})"  # noqa: S608
                result_columns, rows = run_joined(self._db, sql, lists, _described_rows)
        return self._deserialized_rows(table, result_columns, rows)

    def delete_by_id(
        self,
        table: str,
        entity_id: Any,
        primary_key: KeyColumn | KeyColumns = "id",
    ) -> None:
        """delete single row by primary key.

        :param table: target table name
        :ptype table: str
        :param entity_id: pk value or tuple of pk values in declared order
        :ptype entity_id: Any
        :param primary_key: pk column name or tuple of pk column names
        :ptype primary_key: KeyColumn | KeyColumns
        :return: nothing
        :rtype: None
        """
        pk_cols = self._pk_columns(primary_key)
        pk_vals = self._stored_pk_values(table, entity_id, pk_cols)
        pk_where = " AND ".join(f"{quote_identifier(c)} = ?" for c in pk_cols)
        sql = f"DELETE FROM {quote_identifier(table)} WHERE {pk_where}"
        with self._db_lock:
            self._db.execute(sql, list(pk_vals))
        self.request_checkpoint()

    def delete_many_by_id(
        self,
        table: str,
        entity_ids: Sequence[Any],
        primary_key: KeyColumn | KeyColumns = "id",
    ) -> None:
        """delete many rows by primary key, through ``delete_by_id`` a row at a time.

        Through it and not around it: a subclass that keeps something in step with each
        delete stays in step for these too. Not atomic: a failure partway leaves the rows
        before it deleted, and raises unchanged.

        :param table: target table name
        :ptype table: str
        :param entity_ids: pk values or tuples of pk values in declared order
        :ptype entity_ids: Sequence[Any]
        :param primary_key: pk column name or tuple of pk column names
        :ptype primary_key: KeyColumn | KeyColumns
        :return: nothing
        :rtype: None
        """
        for entity_id in entity_ids:
            self.delete_by_id(table, entity_id, primary_key)

    def delete_many_by_id_across(self, deletes: Sequence[tuple[str, Sequence[Any], KeyColumn | KeyColumns]]) -> None:
        """delete many rows by primary key from several tables, through :meth:`delete_many_by_id` table by table.

        Not atomic, as :meth:`delete_many_by_id` is not: a failure partway leaves the rows before it deleted, and
        raises unchanged.

        :param deletes: each table, its pk values (or tuples of them in declared column order) and its pk column or
            columns; a table naming nothing deletes nothing
        :ptype deletes: Sequence[tuple[str, Sequence[Any], KeyColumn | KeyColumns]]
        :return: nothing
        :rtype: None
        """
        for table, entity_ids, primary_key in deletes:
            self.delete_many_by_id(table, entity_ids, primary_key)

    def execute_arrow(self, sql: str, params: tuple[Any, ...] = ()) -> Any:
        """run a query and answer its rows as one Arrow table, never one Python object a row.

        DuckDB runs the query and writes its Arrow without the interpreter lock, so neither the event loop nor any
        other thread waits on it, however many rows it answers (400k rows: 10 ms, where ``fetchall`` made Python
        objects for 1.4 s). Each column carries its DuckDB type in its field metadata (:data:`_DUCKDB_TYPE_KEY`), and
        a 128-bit integer (a ``SUM`` of integers) is an ``int64`` where every value fits, the number
        :meth:`execute_query` answers. For a caller that needs dict rows from it, :func:`arrow_rows` makes them a
        piece at a time, each as :meth:`execute_query` answers it. Needs ``pyarrow``.

        :param sql: the query
        :ptype sql: str
        :param params: its parameters
        :ptype params: tuple[Any, ...]
        :return: the rows
        :rtype: pyarrow.Table
        """
        with self._db_lock:
            return query_arrow(self._db, sql, params)

    def execute_query(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        """Execute a generic SELECT query, returning list of row dicts."""
        with self._db_lock:
            columns, rows = run_bound(self._db, sql, params, _described_rows)
        return [dict(zip(columns, row)) for row in rows]

    def serialize_value(self, value: Any, col_type: str) -> Any:
        """Serialize a Python value for DuckDB storage based on column type (:func:`stored_value`).

        JSON values encode with the storage handler every tier shares
        (:func:`~threetears.core.backends.schema_sql.json_default`), as the SQLite L1 does: a
        nested UUID, Decimal or datetime is cached as the string the other tiers store, where a
        bare ``json.dumps`` raised on it.
        """
        return stored_value(value, col_type)

    def deserialize_field(self, value: Any, col_type: str) -> Any:
        """Deserialize a single DuckDB value back to the correct Python type."""
        if value is None or not _converts(col_type):
            return value

        result: Any = value
        scale = _decimal_code_scale(col_type)
        if scale is not None:
            result = stored_decimal(value, scale)
        elif col_type == "VARCHAR_UUID":
            result = uuid.UUID(value) if value else None
        elif col_type in ("VARCHAR_JSON", "VARCHAR_ARRAY", "VARCHAR_VECTOR"):
            if value and isinstance(value, str):
                try:
                    result = json.loads(value)
                except json.JSONDecodeError, ValueError:
                    result = value if col_type == "VARCHAR_JSON" else (value or [])
            elif col_type in ("VARCHAR_ARRAY", "VARCHAR_VECTOR"):
                result = value or []
        elif col_type == "BOOLEAN":
            result = bool(value) if value is not None else None
        elif col_type == "VARCHAR_DATETIME":
            if isinstance(value, str):
                result = datetime.fromisoformat(value)
            elif isinstance(value, datetime):
                result = value
            else:
                result = datetime.fromisoformat(str(value)) if value else None
        elif col_type == "VARCHAR_DATE":
            result = date.fromisoformat(str(value)) if value else None
        elif col_type in ("VARCHAR_TIME", "VARCHAR_TIMETZ"):
            result = time_of_day.fromisoformat(str(value)) if value else None
        elif col_type == "VARCHAR_BYTEA":
            result = bytes.fromhex(value) if value else None
        return result

    def _deserialized_rows(
        self, table: str, columns: Sequence[str], rows: Sequence[Sequence[Any]]
    ) -> list[dict[str, Any]]:
        """``rows`` (of ``columns``) as :meth:`_deserialize_row` makes each, with only the columns whose stored type
        :meth:`deserialize_field` converts passed through it (every column, where a subclass converts its own way).

        :param table: the table the rows are of
        :ptype table: str
        :param columns: the rows' columns, in order
        :ptype columns: Sequence[str]
        :param rows: the rows
        :ptype rows: Sequence[Sequence[Any]]
        :return: a dict a row
        :rtype: list[dict[str, Any]]
        """
        if type(self).deserialize_field is not DuckDBBackend.deserialize_field:
            return [self._deserialize_row(table, dict(zip(columns, row, strict=True))) for row in rows]
        schema = self._schema_info.get(table, {})
        converted = [
            (n, name, schema.get(name, "VARCHAR"))
            for n, name in enumerate(columns)
            if _converts(schema.get(name, "VARCHAR"))
        ]
        made: list[dict[str, Any]] = []
        for row in rows:
            answer = dict(zip(columns, row, strict=True))
            for n, name, col_type in converted:
                answer[name] = self.deserialize_field(row[n], col_type)
            made.append(answer)
        return made

    def _deserialize_row(self, table: str, row: dict[str, Any]) -> dict[str, Any]:
        """Deserialize a DuckDB row back to Python types using schema registry."""
        schema = self._schema_info.get(table, {})
        return {
            col_name: self.deserialize_field(value, schema.get(col_name, "VARCHAR")) for col_name, value in row.items()
        }

    def reset(self) -> None:
        """Close all connections and clear state."""
        with self._pool_lock:
            checkpointer, self._checkpointer = self._checkpointer, None
            # no request after this starts another: request_checkpoint sees the backend uninitialized
            self._initialized = False
        if checkpointer is not None:
            checkpointer.stop()
        with self._pool_lock:
            for conn in self._pooled_connections:
                try:
                    conn.close()
                # NOSILENT: teardown best-effort; a connection that will not close is already gone
                except Exception as exc:  # noqa: BLE001
                    contain(exc, log=log, what="duckdb L1 backend close: a connection did not close")
            self._pooled_connections = ()
        self._local = threading.local()
        if self._reader is not None:
            try:
                self._reader.close()
            # NOSILENT: teardown best-effort; a connection that will not close is already gone
            except Exception as exc:  # noqa: BLE001
                contain(exc, log=log, what="duckdb L1 backend close: a connection did not close")
            self._reader = None
        if self._db is not None:
            try:
                self._db.close()
            # NOSILENT: teardown best-effort; a connection that will not close is already gone
            except Exception as exc:  # noqa: BLE001
                contain(exc, log=log, what="duckdb L1 backend close: a connection did not close")
        self._db = None
        self._initialized = False
        self._schema_info = MappingProxyType({})

    def is_initialized(self) -> bool:
        """Return True if the backend has been initialized."""
        return self._initialized

    def not_null_columns(self, table: str) -> frozenset[str]:
        """the columns of a table this backend holds NOT NULL: its primary key's; every other may hold NULL.

        :param table: the table
        :ptype table: str
        :return: the columns (empty for a table it does not know)
        :rtype: frozenset[str]
        """
        return self._not_null.get(table, frozenset())

    def has_table(self, table: str) -> bool:
        """Return True if ``table`` was registered via ``initialize()`` (see
        :meth:`~threetears.core.cache.base.L1Backend.has_table`)."""
        return table in self._schema_info

    def _generate_create_table(self, table: Any) -> str:
        """Generate DuckDB CREATE TABLE from SQLAlchemy table; a key-less one's has no primary key."""
        keyless = table.name in self._keyless_names
        pk_cols = [col.name for col in table.columns if col.primary_key]
        is_composite_pk = len(pk_cols) > 1 and not keyless

        columns = []
        for column in table.columns:
            col_type = self._column_code(table.name, column)
            # Strip serialization hint suffix for DDL (VARCHAR_UUID -> VARCHAR, etc.)
            ddl_type = _ddl_type(col_type)
            nullable = ""
            primary = ""
            if column.primary_key:
                nullable = " NOT NULL"
                if not is_composite_pk and not keyless:
                    primary = " PRIMARY KEY"
            columns.append(f"{quote_identifier(column.name)} {ddl_type}{nullable}{primary}")

        if is_composite_pk:
            pk_clause = ", ".join(quote_identifier(c) for c in pk_cols)
            columns.append(f"PRIMARY KEY ({pk_clause})")

        columns_sql = ", ".join(columns)
        return f"CREATE TABLE IF NOT EXISTS {quote_identifier(table.name)} ({columns_sql})"

    def _column_code(self, table: str, column: Any) -> str:
        """the type code a column of ``table`` is kept by, refusing one this L1 cannot hold exactly.

        :param table: the table
        :ptype table: str
        :param column: the SQLAlchemy column
        :ptype column: Any
        :return: the type code
        :rtype: str
        :raises UnsupportedL1ColumnError: for an exact ``NUMERIC`` with no declared precision and
            scale, or wider than 38 digits
        """
        exact = exact_decimal_type(
            column.type,
            table=table,
            column=column.name,
            max_precision=_DUCKDB_MAX_DECIMAL_PRECISION,
            backend="DuckDB",
        )
        return self._map_sqlalchemy_type(column.type) if exact is None else f"DECIMAL({exact[0]},{exact[1]})"

    @staticmethod
    def _map_sqlalchemy_type(sa_type: Any) -> str:
        """Map SQLAlchemy type to DuckDB equivalent with serialization hints."""
        if isinstance(sa_type, PGVECTOR_TYPES):
            return "VARCHAR_VECTOR"

        if isinstance(sa_type, (UUID, UuidType)):
            return "VARCHAR_UUID"
        if isinstance(sa_type, JSONB):
            return "VARCHAR_JSON"
        if isinstance(sa_type, Boolean):
            return "BOOLEAN"
        if isinstance(sa_type, Float):
            return "DOUBLE"
        if isinstance(sa_type, Integer):
            return "BIGINT"
        if isinstance(sa_type, (DateTime, TIMESTAMP)):
            return "VARCHAR_DATETIME"
        # a Date or Time column is its ISO text, as a DateTime column is
        # (:func:`~threetears.core.cache.base.stored_time`)
        if isinstance(sa_type, Date):
            return "VARCHAR_DATE"
        if isinstance(sa_type, Time):
            return "VARCHAR_TIMETZ" if sa_type.timezone else "VARCHAR_TIME"
        if isinstance(sa_type, (String, Text)):
            return "VARCHAR"
        # Generic LargeBinary covers both sqlalchemy.LargeBinary and the
        # postgresql BYTEA dialect type (PgBYTEA subclasses LargeBinary).
        if isinstance(sa_type, LargeBinary):
            return "VARCHAR_BYTEA"

        # PostgreSQL-only types

        if isinstance(sa_type, TSVECTOR):
            return "VARCHAR"
        if isinstance(sa_type, ARRAY):
            return "VARCHAR_ARRAY"

        log.warning(f"Unknown SQLAlchemy type {type(sa_type)}, defaulting to VARCHAR")
        return "VARCHAR"
