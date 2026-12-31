"""Schema-aware SQL generation + per-column codec for :class:`SqlL3Backend`.

These are the SQL builders and value-coercion functions that used to live on
:class:`~threetears.core.collections.schema_backed.SchemaBackedCollection`. They are
relocated here as **pure functions** so the durable SQL backend
(:class:`~threetears.core.backends.sql.SqlL3Backend`) can route the standard CRUD
lifecycle through the :class:`~threetears.core.backends.protocol.DurableStore` seam while
emitting **byte-identical** SQL to the hand-rolled collection path.

``TableSchema`` / ``Column`` are imported only under ``TYPE_CHECKING``: every function
here reads the schema/column through its duck-typed surface
(``schema.columns`` / ``schema.name`` / ``schema.pk_columns`` / ``schema.cas_column`` /
``schema.cas_null_safe`` / ``schema.on_conflict`` / ``schema.mutable_columns()`` /
``schema.column(name)`` /
``column.column_type`` / ``column.name`` / ``column.nullable`` / ``column.server_default``),
so there is **no runtime ``backends → collections`` import** (which would be a cycle —
``collections`` imports ``backends``).
"""

from __future__ import annotations

import base64
import json
import math
import re
from collections.abc import Callable, Collection, Mapping, Sequence
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from typing import Annotated, Any, Final, Literal, TYPE_CHECKING
from uuid import UUID

from threetears.interfaces.keyed.filters import quote_identifier
from threetears.interfaces.keyed.keys import newest_relation, versioned_table
from threetears.interfaces.keyed.rows import DeclaredKey, KeyColumn, KeyColumns
from threetears.core.ddl.row_epoch import EPOCH_COLUMN, GONE_COLUMN, rising_epoch_assignment
from threetears.core.ddl.tenant_moves import (
    MoveRecord,
    moved_assignments,
    moved_columns,
    moved_returning,
    with_moves_appended,
)
from threetears.core.loop_turns import LoopTurns
from threetears.core.serialization import json_datetime
from threetears.core.sql_fragments import as_written, equality_conditions

try:
    from pgvector.sqlalchemy import Vector

    #: pgvector's SQLAlchemy column type when the pgvector extra is installed, else empty: the one probe the L1
    #: backends and ``TableSchema`` read
    PGVECTOR_TYPES: tuple[type, ...] = (Vector,)
except ImportError:  # NOSILENT: the pgvector extra is optional; no column is a vector without it
    PGVECTOR_TYPES = ()

if TYPE_CHECKING:
    from threetears.core.collections.schema_backed import Column, TableSchema

__all__ = [
    "MAX_STATEMENT_PARAMS",
    "PGVECTOR_TYPES",
    "build_bulk_insert_sql",
    "returning_rows_sql",
    "build_cas_params",
    "build_cas_update_sql",
    "build_cas_upsert_params",
    "build_cas_upsert_sql",
    "build_delete_sql",
    "build_fetch_sql",
    "build_insert_params",
    "build_insert_sql",
    "build_key_led_delete_sql",
    "build_led_by_select_sql",
    "build_ordered_upsert_sql",
    "build_prefix_delete_sql",
    "build_select_column_list",
    "build_where_pk",
    "build_whole_key_delete_sql",
    "build_whole_key_select_sql",
    "bulk_batches",
    "bulk_insert_batches",
    "bulk_insert_row_sql",
    "bulk_update_columns",
    "cas_mutable_columns_for_data",
    "cas_upsert_columns",
    "coerce_datetime_for_read_tz",
    "coerce_datetime_for_write_tz",
    "coerce_row",
    "coerce_uuid",
    "copy_writes",
    "decode_jsonb",
    "decode_l2_value",
    "decode_vector",
    "default_literal",
    "default_value",
    "encode_jsonb",
    "encode_vector",
    "insert_columns_for_data",
    "json_default",
    "key_array_type",
    "moving_columns",
    "moving_returning",
    "with_moves_returning",
    "normalize_read_value",
    "normalize_write_value",
    "ordered_upsert_columns",
    "pull_value",
    "read_string_list",
    "render_param",
    "sql_cast",
    "transport_param",
    "upsert_set_columns",
    "upsert_shape",
    "transport_params_bytes",
    "versioned_write_set",
]

#: the three statements a schema-registered upsert is written as (:func:`upsert_shape`)
type UpsertShape = Literal["fenced_update", "cas_upsert", "insert"]

# column type tags (string-duplicated here so this module stays import-cycle-free;
# the canonical definitions live in ``schema_backed`` and these mirror them verbatim).
_UUID_TYPE = "uuid"
_STRING_TYPE = "string"
_ENUM_TYPE = "enum"
_DATETIMETZ_TYPE = "datetimetz"
_JSONB_TYPE = "jsonb"
_BYTES_TYPE = "bytes"
_INT_TYPE = "int"
_BIGINT_TYPE = "bigint"
_BOOL_TYPE = "bool"
_NUMERIC_TYPE = "numeric"
_VECTOR_TYPE = "vector"
_TSVECTOR_TYPE = "tsvector"
_DATE_TYPE = "date"
_FLOAT_TYPE = "float"
_STRING_LIST_TYPE = "string_list"

#: the SQL type a column's value is cast to where a statement binds it in an array, or twice in one statement, by its
#: type tag; ``text`` for every tag not here. Here, not in ``schema_backed`` (which re-exports it), so the statement
#: builders below reach it without an import cycle
_SQL_CASTS: Final[Mapping[str, str]] = {
    _UUID_TYPE: "uuid",
    _INT_TYPE: "bigint",
    _BIGINT_TYPE: "bigint",
    _BOOL_TYPE: "boolean",
    _NUMERIC_TYPE: "numeric",
    _DATETIMETZ_TYPE: "timestamptz",
    _DATE_TYPE: "date",
    # one word, not ``double precision``: the SQLite store strips a cast as one word
    _FLOAT_TYPE: "float8",
    # the column's own type: a string list is bound whole, never as one member of an array
    _STRING_LIST_TYPE: "text[]",
}


def sql_cast(column_type: str) -> str:
    """the SQL type a value of a column of ``column_type`` is cast to where a statement binds it in an array.

    :param column_type: the column's type tag
    :ptype column_type: str
    :return: the SQL type (``uuid``, ``bigint``, ``timestamptz``, ``date``, ``float8``, ``text[]`` for a string
        list; ``text`` for a string and every other tag)
    :rtype: str
    """
    return _SQL_CASTS.get(column_type, "text")


# ── codec (verbatim from schema_backed) ──────────────────────────────────────────


def coerce_uuid(value: Any) -> UUID | None:
    """coerce a value to a stdlib :class:`UUID`.

    asyncpg returns ``asyncpg.pgproto.pgproto.UUID`` for UUID columns,
    which is a subclass of stdlib UUID. SQLite's parameter binder
    rejects the subclass (it special-cases stdlib UUID only), so every
    read coerces to stdlib UUID unconditionally.

    :param value: UUID-shaped input (stdlib UUID, pgproto UUID, or str)
    :ptype value: Any
    :return: stdlib UUID or ``None`` pass-through
    :rtype: UUID | None
    """
    if value is None:
        result: UUID | None = None
    elif type(value) is UUID:  # noqa: E721 -- exact type match, see docstring
        result = value
    elif isinstance(value, UUID):  # pgproto subclass
        result = UUID(str(value))
    else:
        result = UUID(str(value))
    return result


def coerce_datetime_for_write_tz(value: Any) -> datetime | None:
    """coerce a datetime to aware-UTC form for TIMESTAMPTZ column writes.

    asyncpg's TIMESTAMPTZ codec runs ``obj.astimezone(utc)`` on every
    bound parameter. for a naive input the call interprets the wall-
    clock value as the **client's local timezone**, so a naive value
    that semantically represents UTC gets shifted by the host's local
    offset before it reaches the database. this coercion eliminates the
    ambiguity: naive inputs are interpreted as UTC; aware inputs are
    normalized via ``astimezone(UTC)``. ``None`` pass-through.

    An instant's ISO 8601 text is parsed and held to the same rule, so
    every store takes the same values: one engine binds text to a
    timestamp column and another refuses it. Text that names a calendar
    date and no time is refused, as is any value of another type: a date
    is not an instant, and which instant was meant depends on a zone.

    :param value: a datetime (aware / naive), its ISO 8601 text, or ``None``
    :ptype value: Any
    :return: aware-UTC datetime or ``None``
    :rtype: datetime | None
    :raises ValueError: when text is not the ISO 8601 text of an instant
    :raises TypeError: when the value is of no type an instant is read from
    """
    if value is None:
        result: datetime | None = None
    elif isinstance(value, str):
        result = coerce_datetime_for_write_tz(_instant_from_text(value))
    elif not isinstance(value, datetime):
        raise TypeError(
            f"an instant is written from a datetime or its ISO 8601 text; got {type(value).__name__}",
        )
    elif value.tzinfo is None:
        result = value.replace(tzinfo=UTC)
    else:
        result = value.astimezone(UTC)
    return result


def _instant_from_text(text: str) -> datetime:
    """parse the ISO 8601 text of an instant.

    :param text: the text
    :ptype text: str
    :return: the instant, naive when the text holds no offset
    :rtype: datetime
    :raises ValueError: when the text is not ISO 8601, or names a date and no time
    """
    try:
        date.fromisoformat(text)
    except ValueError:
        named_a_date = False
    else:
        named_a_date = True
    if named_a_date:
        raise ValueError(
            f"{text!r} names a calendar date and not an instant: pass the time and the offset that are meant",
        )
    try:
        return datetime.fromisoformat(text)
    except ValueError as err:
        raise ValueError(f"{text!r} is not the ISO 8601 text of an instant") from err


def coerce_datetime_for_read_tz(value: Any) -> datetime | None:
    """coerce a TIMESTAMPTZ read value to aware-UTC form.

    asyncpg's TIMESTAMPTZ decoder already returns aware-UTC datetimes,
    so the typical path is a passthrough. naive values (from a
    non-asyncpg source) are wrapped with ``UTC``; aware values are
    normalized to UTC tzinfo so equality comparisons are byte-stable.
    ``None`` pass-through.

    :param value: datetime input (aware / naive) or ``None``
    :ptype value: Any
    :return: aware-UTC datetime or ``None``
    :rtype: datetime | None
    """
    if value is None:
        result: datetime | None = None
    elif not isinstance(value, datetime):
        result = value
    elif value.tzinfo is None:
        result = value.replace(tzinfo=UTC)
    else:
        result = value.astimezone(UTC)
    return result


def _date_for_write(column_name: str, value: Any) -> date | None:
    """coerce a value to the calendar date a ``date`` column stores.

    A ``date`` is kept and its ISO text (``YYYY-MM-DD``) is parsed. A ``datetime`` is refused: the
    day an instant falls on depends on a zone, and the column holds none.

    :param column_name: the column, named in a refusal
    :ptype column_name: str
    :param value: a ``date``, ISO text, or ``None``
    :ptype value: Any
    :return: the date, or ``None``
    :rtype: date | None
    :raises TypeError: when the value is a ``datetime`` or of no type a date is read from
    :raises ValueError: when text is not an ISO date
    """
    if value is None:
        result: date | None = None
    elif isinstance(value, datetime):
        raise TypeError(
            f"column {column_name!r} holds a calendar date and was given an instant ({value!r}): pass the date it "
            f"falls on in the zone that is meant",
        )
    elif isinstance(value, date):
        result = value
    elif isinstance(value, str):
        result = date.fromisoformat(value)
    else:
        raise TypeError(f"column {column_name!r} holds a calendar date; got {type(value).__name__}")
    return result


def _date_for_read(value: Any) -> Any:
    """coerce what a tier answered for a ``date`` column to a ``date``.

    A store answers a ``date`` (Postgres, BigQuery) or its ISO text (SQLite, L2, the rail). A
    transport that decides by a column's name rather than its type (the rail reads any text in a
    ``date_`` column as an instant) hands over a ``datetime`` made of that text; it is narrowed to
    its date here, the one place that knows the column's type.

    :param value: a ``date``, ISO text, a ``datetime``, or ``None``
    :ptype value: Any
    :return: the date; any other value unchanged
    :rtype: Any
    """
    if isinstance(value, datetime):
        result: Any = value.date()
    elif isinstance(value, str) and value:
        result = date.fromisoformat(value)
    else:
        result = value
    return result


def _float_for_write(column_name: str, value: Any) -> float | None:
    """coerce a value to the float a ``float`` column stores.

    :param column_name: the column, named in a refusal
    :ptype column_name: str
    :param value: a ``float``, ``int`` or ``Decimal``, or ``None``
    :ptype value: Any
    :return: the float, or ``None``
    :rtype: float | None
    :raises TypeError: when the value is a ``bool`` or of no numeric type
    :raises ValueError: when the value is not a finite number (``nan``, ``inf``, ``-inf``)
    """
    if value is None:
        result: float | None = None
    elif isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        raise TypeError(f"column {column_name!r} holds a float; got {type(value).__name__}")
    else:
        result = float(value)
        if not math.isfinite(result):
            # the stores disagree on these: the SQLite store reads a NaN it was sent back as NULL
            raise ValueError(f"column {column_name!r} holds a finite float; got {result!r}")
    return result


def _string_list_for_write(column_name: str, value: Any) -> list[str] | None:
    """coerce a value to the list a ``string_list`` column stores.

    :param column_name: the column, named in a refusal
    :ptype column_name: str
    :param value: a list or tuple of strings, or ``None``
    :ptype value: Any
    :return: the list, in the order given, or ``None``
    :rtype: list[str] | None
    :raises TypeError: when the value is no list or tuple (a bare string would be stored as its characters), or
        holds a member that is no string
    """
    if value is None:
        return None
    if not isinstance(value, (list, tuple)):
        raise TypeError(f"column {column_name!r} holds a list of strings; got {type(value).__name__}")
    for member in value:
        if not isinstance(member, str):
            raise TypeError(f"column {column_name!r} holds a list of strings; one member is a {type(member).__name__}")
    return list(value)


def encode_vector(value: Any) -> str | None:
    """encode a vector for pgvector's ``::vector`` cast.

    asyncpg has no native pgvector codec; values must be passed as the
    literal bracketed textual representation (``"[1.0, 2.0, ...]"``).
    list inputs get JSON-encoded at the WRITE boundary. already-encoded
    strings pass through. ``None`` pass-through.

    :param value: list of floats, pre-encoded string, or ``None``
    :ptype value: Any
    :return: textual vector, passthrough string, or ``None``
    :rtype: str | None
    """
    if value is None:
        result: str | None = None
    elif isinstance(value, str):
        result = value
    elif isinstance(value, list):
        result = json.dumps(value)
    else:
        result = str(value)
    return result


def decode_vector(value: Any) -> list[float] | None:
    """decode a pgvector textual vector back to ``list[float]``.

    :param value: textual vector (e.g. ``"[1.0,2.0]"``), list passthrough,
        or ``None``
    :ptype value: Any
    :return: list of floats or ``None``
    :rtype: list[float] | None
    """
    if value is None:
        result: list[float] | None = None
    elif isinstance(value, list):
        result = [float(v) for v in value]
    elif isinstance(value, str):
        parsed = json.loads(value)
        result = [float(v) for v in parsed] if isinstance(parsed, list) else None
    else:
        result = None
    return result


def encode_jsonb(value: Any) -> Any:
    """validate / pass through a JSONB column value for asyncpg.

    public canonical encoder: every collection that writes a JSONB column --
    including hand-rolled custom-SQL upserts in sibling packages -- binds the
    value through this function as a NATIVE python object (``$N``, no
    ``::text::jsonb`` cast) and lets the registered codec apply the single
    ``json.dumps``. this is the one jsonb-encode step in the platform; a
    second ``json.dumps`` (or a ``::text::jsonb`` cast over a pre-encoded
    string) is the double-encode bug this centralization removes.

    so this function is a typed pass-through: dict/list/None flow through to
    the codec; pre-encoded strings are decoded back into structures so the
    codec receives a single Python value to encode. anything else fails fast.

    **one stored form at every depth.** a dict or list's platform values (bytes, datetimes,
    UUIDs, Decimals, dates) are given the storage handler's form here (:func:`json_default`:
    bytes base64, a datetime :func:`json_datetime`'s, a naive one refused), at every depth, before
    any transport sees the value (:func:`_stored_json_forms`). WHY: on the L3 rail a statement
    parameter crosses as :func:`transport_param`'s form, which recurses into lists: a jsonb LIST's
    own elements went as ``\\x`` hex and ``isoformat()`` while the same values nested in a dict went
    as base64 and ``json_datetime``, and a hub that stores a jsonb parameter exactly as sent (hub
    0.6.0) stored both spellings. made safe here, the statement path, the Arrow write door
    (``arrow_copy._encoded_jsonb_text``) and the direct pool's codec all store one text.

    :param value: dict, list, pre-encoded JSON string, or ``None``
    :ptype value: Any
    :return: dict / list / ``None`` ready for asyncpg's jsonb codec, holding JSON values only
    :rtype: Any
    :raises TypeError: when ``value`` is not dict / list / str / None, or holds a value
        :func:`json_default` does not cover
    :raises ValueError: when ``value`` holds a naive datetime (:func:`json_datetime`)
    """
    if value is None:
        result: Any = None
    elif isinstance(value, (dict, list)):
        result = _stored_json_forms(value)
    elif isinstance(value, str):
        # legacy callers (e.g. test fixtures) handing a pre-encoded
        # JSON string; decode back to a structure so the codec applies
        # exactly one encoding step. malformed input surfaces as a
        # clean ValueError from json.loads rather than as silent
        # double-encoding deep in the write path.
        result = json.loads(value)
    else:
        raise TypeError(
            f"JSONB column requires dict / list / str / None; got {type(value).__name__}",
        )
    return result


def _stored_json_forms(value: Any) -> Any:
    """``value`` with every platform value in it, at every depth, in the storage handler's form (:func:`json_default`),
    a tuple as a list: what ``json.loads(json.dumps(value, default=json_default))`` gives, without the text. A dict or
    list with nothing to convert is ``value`` itself, never copied; one that has is a new one, the caller's left as it
    was. Dict keys are left as they are (``json.dumps`` spells them).

    WHY a walk and not that round trip, measured (Apple M-series, CPython 3.14, 2026-12-03, per 1,000 values): plain
    JSON values of ~200 bytes 1.1 ms (round trip 4.9 ms), values holding a datetime, a UUID and a Decimal each 3.5 ms
    (7.0 ms); the final ``json.dumps`` of the same values costs 3.2 and 5.6 ms. A bulk write runs it on its build
    thread (``_bulk_params``), never on the loop.

    :param value: a jsonb value, or a part of one
    :ptype value: Any
    :return: the value holding JSON values only
    :rtype: Any
    :raises TypeError: for a value :func:`json_default` does not cover
    :raises ValueError: for a naive datetime
    """
    kind = type(value)
    if kind is str or kind is int or kind is float or kind is bool or value is None:
        return value
    if kind is dict:
        copied: Any = None
        for key, part in value.items():
            stored = _stored_json_forms(part)
            if stored is not part and copied is None:
                copied = dict(value)
            if copied is not None:
                copied[key] = stored
        return value if copied is None else copied
    if kind is list:
        copied = None
        for at, part in enumerate(value):
            stored = _stored_json_forms(part)
            if stored is not part and copied is None:
                copied = list(value)
            if copied is not None:
                copied[at] = stored
        return value if copied is None else copied
    if isinstance(value, tuple):
        return [_stored_json_forms(part) for part in value]
    if isinstance(value, dict):
        return {key: _stored_json_forms(part) for key, part in value.items()}
    if isinstance(value, list):
        return [_stored_json_forms(part) for part in value]
    if isinstance(value, (str, int, float)):
        # a subclass json.dumps writes as its base (an enum of str or int, a bool)
        return value
    return json_default(value)


def decode_jsonb(value: Any) -> Any:
    """decode a JSONB column value into a Python dict / list.

    asyncpg returns JSONB as a string unless a codec is registered;
    callers downstream expect the decoded structure. malformed payload
    surfaces as the raw string so the corruption is visible rather than
    silently swallowed.

    :param value: JSON string, decoded object, or ``None``
    :ptype value: Any
    :return: decoded structure (typically ``dict``), passthrough, or
        ``None``
    :rtype: Any
    """
    if value is None:
        result: Any = None
    elif isinstance(value, str) and value:
        try:
            result = json.loads(value)
        except ValueError, TypeError:
            result = value
    else:
        result = value
    return result


def json_default(obj: object) -> Any:
    """default handler for :func:`json.dumps` covering platform types, for storage.

    The handler every tier's storage encoder shares: L3's jsonb codec, the L2 payload encoder,
    and L1's caches. A datetime is written in
    :func:`~threetears.core.serialization.json_datetime`'s one form, so a nested datetime stores
    the same string whichever tier wrote it.

    :param obj: value that :func:`json.dumps` cannot encode natively
    :ptype obj: object
    :return: JSON-compatible representation
    :rtype: Any
    :raises TypeError: when ``obj`` type is not covered
    """
    if isinstance(obj, UUID):
        result: Any = str(obj)
    elif isinstance(obj, datetime):
        result = json_datetime(obj)
    elif isinstance(obj, date):
        # a calendar date, not an instant: ``2026-10-01``, the string ``default=str`` gave L3
        # before this handler did, so a stored date reads the same either side of the change.
        result = obj.isoformat()
    elif isinstance(obj, bytes):
        result = base64.b64encode(obj).decode("ascii")
    elif isinstance(obj, Decimal):
        # NUMERIC columns carry Decimal; emit the exact decimal string so
        # ``decode_l2_value`` rehydrates it losslessly (str avoids the
        # float-rounding a JSON number would introduce).
        result = str(obj)
    else:
        raise TypeError(f"Object of type {type(obj).__name__} is not JSON serializable")
    return result


def read_string_list(value: Any) -> list[str]:
    """a string-list column's value as every tier reads it: its list, or the empty list for a row holding none.

    WHY the empty list: BigQuery stores no null array, so it is the one answer every store can give. The one rule
    for each place a row is read or kept: a store's read (:func:`normalize_read_value`), an L2 payload
    (:func:`decode_l2_value`), and a row a write keeps in L1 (``SchemaBackedCollection``), so a process that saved
    a row reads it as every other does.

    :param value: the list held, or None
    :ptype value: Any
    :return: the list, a new one
    :rtype: list[str]
    """
    return [] if value is None else list(value)


#: a constant ``server_default`` as Postgres writes it: a quoted literal or a number, with an optional cast
_LITERAL_DEFAULT: Final = re.compile(
    r"\s*(?:'((?:[^']|'')*)'|(-?\d+(?:\.\d+)?))\s*(?:::\s*[A-Za-z_][A-Za-z0-9_. ]*(?:\(\s*\d+(?:\s*,\s*\d+)?\s*\))?"
    r"(?:\s*\[\s*\])?)?\s*"
)
#: the empty array as Postgres writes it with a constructor (``ARRAY[]::text[]``)
_EMPTY_ARRAY_DEFAULT: Final = re.compile(
    r"\s*ARRAY\s*\[\s*\]\s*::\s*[A-Za-z_][A-Za-z0-9_. ]*\s*\[\s*\]\s*", re.IGNORECASE
)
#: the texts Postgres reads as a boolean
_BOOLEAN_TEXTS: Final[Mapping[str, bool]] = {
    **dict.fromkeys(("t", "true", "y", "yes", "on", "1"), True),
    **dict.fromkeys(("f", "false", "n", "no", "off", "0"), False),
}


def default_literal(expression: str) -> str | None:
    """the constant a ``server_default`` names, as text: a quoted literal unquoted, a number as written; None when
    the default is an expression of another kind (``now()``, ``gen_random_uuid()``, ``nextval(...)``).

    The empty array a constructor writes (``ARRAY[]::text[]``) is its literal text, ``{}``.

    :param expression: the default, a Postgres expression
    :ptype expression: str
    :return: the constant's text, or None
    :rtype: str | None
    """
    if _EMPTY_ARRAY_DEFAULT.fullmatch(expression) is not None:
        return "{}"
    matched = _LITERAL_DEFAULT.fullmatch(expression)
    if matched is None:
        return None
    quoted, number = matched.group(1), matched.group(2)
    return number if quoted is None else quoted.replace("''", "'")


def default_value(column: Column, text: str) -> Any:
    """the value of ``column``'s type that a constant default's text (:func:`default_literal`) names, as Postgres
    reads that text for the column.

    A store that keeps a value in its own form spells the default from this value, through the store's own write
    of it, so a row the default fills reads back as one written with the value. A string list takes only the
    empty list: every store answers it for a row holding none, and a non-empty array has no default every store
    keeps (BigQuery keeps none on an array).

    :param column: the column
    :ptype column: Column
    :param text: the constant's text
    :ptype text: str
    :return: the value
    :rtype: Any
    :raises ValueError: when the text is no value of the column's type, or a string list's is not the empty one
    """
    kind = column.column_type
    try:
        if kind == _STRING_LIST_TYPE:
            if text.strip() != "{}":
                raise ValueError("a string-list column's default can only be the empty list, '{}'")
            result: Any = []
        elif kind == _DATE_TYPE:
            result = date.fromisoformat(text.strip())
        elif kind == _DATETIMETZ_TYPE:
            parsed = datetime.fromisoformat(text.strip())
            result = parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)
        elif kind == _UUID_TYPE:
            result = UUID(text.strip())
        elif kind == _BOOL_TYPE:
            result = _BOOLEAN_TEXTS[text.strip().lower()]
        elif kind == _NUMERIC_TYPE:
            result = Decimal(text.strip())
        elif kind in (_INT_TYPE, _BIGINT_TYPE):
            result = int(text.strip())
        elif kind == _FLOAT_TYPE:
            result = float(text.strip())
        elif kind in (_JSONB_TYPE, _VECTOR_TYPE):
            result = json.loads(text)
        elif kind == _BYTES_TYPE:
            if not text.startswith("\\x"):
                raise ValueError("a bytes default is written in hex, '\\x...'")
            result = bytes.fromhex(text[2:])
        else:
            result = text
    except (KeyError, InvalidOperation, json.JSONDecodeError) as exc:
        raise ValueError(f"{text!r} is no {kind} value") from exc
    return result


def decode_l2_value(column: Column, value: Any) -> Any:
    """decode a single field from the L2 JSON payload back to native type.

    :param column: column descriptor controlling the coercion rule
    :ptype column: Column
    :param value: JSON-decoded raw value
    :ptype value: Any
    :return: value coerced to the column's native Python type
    :rtype: Any
    """
    if column.column_type == _STRING_LIST_TYPE:
        result: Any = read_string_list(value)
    elif value is None:
        result = None
    elif column.column_type == _UUID_TYPE and isinstance(value, str):
        result = UUID(value)
    elif column.column_type == _DATETIMETZ_TYPE and isinstance(value, str):
        # isoformat strings carrying ``+00:00`` round-trip to aware UTC
        # naturally; strings without an offset (legacy L2 payloads from
        # before this column type existed) are interpreted as UTC.
        parsed = datetime.fromisoformat(value)
        result = parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)
    elif column.column_type == _BYTES_TYPE and isinstance(value, str):
        result = base64.b64decode(value.encode("ascii"))
    elif column.column_type == _BOOL_TYPE and isinstance(value, (bool, int)):
        result = bool(value)
    elif column.column_type in (_INT_TYPE, _BIGINT_TYPE) and isinstance(value, (int, float)):
        result = int(value)
    elif column.column_type == _NUMERIC_TYPE and isinstance(value, (str, int, float)):
        # NUMERIC round-trips as the exact decimal string json_default emits;
        # tolerate int/float too (legacy L2 payloads, hand-built rows).
        result = Decimal(str(value))
    elif column.column_type == _DATE_TYPE and isinstance(value, str):
        # json_default writes a calendar date as its ISO text
        result = date.fromisoformat(value)
    elif column.column_type == _FLOAT_TYPE and isinstance(value, (int, float)) and not isinstance(value, bool):
        # JSON writes a whole float as it writes an int
        result = float(value)
    elif column.column_type == _VECTOR_TYPE:
        result = decode_vector(value)
    elif column.column_type == _JSONB_TYPE:
        # JSONB round-trips through JSON natively; value is already the
        # decoded structure
        result = value
    else:
        result = value
    return result


# ── value normalization ──────────────────────────────────────────────────────────


def normalize_write_value(column: Column, value: Any) -> Any:
    """apply the column's write-boundary coercion.

    :param column: column descriptor
    :ptype column: Column
    :param value: raw value from the caller's data dict
    :ptype value: Any
    :return: coerced value ready to pass to asyncpg
    :rtype: Any
    :raises TypeError: when a ``date`` column is given an instant, a ``date`` or ``float`` column a value of no
        type it is read from, or a ``string_list`` column a value that is no list of strings
    :raises ValueError: when a ``date`` column is given text that is not an ISO date
    """
    if value is None:
        result: Any = None
    elif column.column_type == _UUID_TYPE:
        result = coerce_uuid(value)
    elif column.column_type == _DATETIMETZ_TYPE:
        result = coerce_datetime_for_write_tz(value)
    elif column.column_type == _JSONB_TYPE:
        result = encode_jsonb(value)
    elif column.column_type == _VECTOR_TYPE:
        result = encode_vector(value)
    elif column.column_type == _DATE_TYPE:
        result = _date_for_write(column.name, value)
    elif column.column_type == _FLOAT_TYPE:
        result = _float_for_write(column.name, value)
    elif column.column_type == _STRING_LIST_TYPE:
        result = _string_list_for_write(column.name, value)
    else:
        result = value
    return result


def normalize_read_value(column: Column, value: Any) -> Any:
    """apply the column's read-boundary coercion.

    :param column: column descriptor
    :ptype column: Column
    :param value: raw value from asyncpg
    :ptype value: Any
    :return: coerced value ready to hand back to callers
    :rtype: Any
    """
    if column.column_type == _STRING_LIST_TYPE:
        result: Any = read_string_list(value)
    elif value is None:
        result = None
    elif column.column_type == _UUID_TYPE:
        # always coerce to stdlib UUID -- pgproto UUID is a subclass
        # that SQLite's binder rejects
        result = coerce_uuid(value)
    elif column.column_type == _DATETIMETZ_TYPE:
        result = coerce_datetime_for_read_tz(value)
    elif column.column_type == _JSONB_TYPE:
        result = decode_jsonb(value)
    elif column.column_type == _VECTOR_TYPE:
        result = decode_vector(value)
    elif column.column_type == _DATE_TYPE:
        result = _date_for_read(value)
    elif column.column_type == _FLOAT_TYPE and isinstance(value, (int, float, Decimal)) and not isinstance(value, bool):
        result = float(value)
    else:
        result = value
    return result


def coerce_row(schema: TableSchema, row: dict[str, Any]) -> dict[str, Any]:
    """apply read-boundary coercion to every known column in a row.

    columns not declared in the schema pass through untouched so
    ad-hoc joined projections still round-trip cleanly.

    :param schema: table schema describing the declared columns
    :ptype schema: TableSchema
    :param row: row dict as returned by asyncpg
    :ptype row: dict[str, Any]
    :return: same-shape dict with coerced values
    :rtype: dict[str, Any]
    """
    result: dict[str, Any] = {}
    for key, value in row.items():
        col = schema.get_column(key)
        if col is None:
            result[key] = value
        else:
            result[key] = normalize_read_value(col, value)
    return result


def pull_value(schema: TableSchema, data: dict[str, Any], column: Column) -> Any:
    """read a column's value from the caller's data dict.

    :param schema: table schema (used for the error message only)
    :ptype schema: TableSchema
    :param data: row dict keyed by column name
    :ptype data: dict[str, Any]
    :param column: column descriptor
    :ptype column: Column
    :return: raw value from the dict
    :rtype: Any
    :raises KeyError: when the column is required (``nullable=False``)
        and the key is missing from ``data``
    """
    if column.name in data:
        result: Any = data[column.name]
    elif column.nullable:
        result = None
    else:
        raise KeyError(
            f"{schema.name}.save_to_store: required column {column.name!r} missing from data",
        )
    return result


# ── SQL generation ───────────────────────────────────────────────────────────────


def build_where_pk(schema: TableSchema, start: int = 1) -> tuple[Annotated[str, DeclaredKey], tuple[str, ...]]:
    """build ``WHERE pk...`` fragment for fetch / delete / CAS.

    :param schema: table schema
    :ptype schema: TableSchema
    :param start: first positional-parameter index
    :ptype start: int
    :return: (where clause fragment, tuple of pk column names in
        declared order)
    :rtype: tuple[str, tuple[str, ...]]
    """
    pk_cols = schema.pk_columns
    where, _ = equality_conditions(dict.fromkeys(pk_cols), first=start, quote=as_written)
    return where, pk_cols


def render_param(column: Column, idx: int) -> str:
    """render ``$N`` with optional ``::jsonb`` / ``::text::public.vector`` cast.

    :param column: column descriptor
    :ptype column: Column
    :param idx: positional-parameter index (1-based)
    :ptype idx: int
    :return: placeholder string ready for SQL interpolation
    :rtype: str
    """
    if column.column_type == _JSONB_TYPE:
        result = f"${idx}::jsonb"
    elif column.column_type == _VECTOR_TYPE:
        # schema-qualify ``public.vector`` (not bare ``vector``): a Collection
        # accessed through the agent L3 proxy runs under a search_path scoped
        # to the per-agent schema (``agent_<hex>``), which does not include the
        # ``public`` schema where the pgvector type lives -- bare ``::vector``
        # fails to parse with ``type "vector" does not exist``. the ``::text``
        # pin encodes the bracketed-text value as text so a pool without the
        # pgvector codec registered can bind it and let Postgres cast
        # text -> vector server-side (the documented YB write pattern).
        result = f"${idx}::text::public.vector"
    else:
        result = f"${idx}"
    return result


def _typed_param(column: Column, rendered: str) -> str:
    """``rendered`` (:func:`render_param`) with an explicit type, so every place a statement binds it deduces the same
    one: its enum's type for an enum, :func:`sql_cast` for every other bare ``$N``; a placeholder already cast
    (``::jsonb``, ``::vector``) as it is.

    :param column: column descriptor
    :ptype column: Column
    :param rendered: the placeholder :func:`render_param` rendered for it
    :ptype rendered: str
    :return: the typed placeholder
    :rtype: str
    """
    if "::" in rendered:
        return rendered
    if column.column_type == _ENUM_TYPE and column.enum_name is not None:
        return f"{rendered}::{column.enum_name}"
    return f"{rendered}::{sql_cast(column.column_type)}"


def copy_writes(column: Column) -> bool:
    """whether a ``COPY`` can write ``column`` from the value an insert would bind for it.

    Every type but two. asyncpg copies records in the binary format only, and a 3tears pool binds
    ``jsonb`` through a text-format codec (:mod:`~threetears.core.collections.asyncpg_init`), so it
    has no binary encoder for one; and an insert binds a vector's text with a
    ``::text::public.vector`` cast (:func:`render_param`), which a copy has no place to give.

    :param column: column descriptor
    :ptype column: Column
    :return: ``True`` when a copy writes the column as an insert would
    :rtype: bool
    """
    return column.column_type not in (_JSONB_TYPE, _VECTOR_TYPE)


def insert_columns_for_data(schema: TableSchema, data: dict[str, Any]) -> list[Column]:
    """select the column list to emit in INSERT SQL + params.

    columns with a declared ``server_default`` are OMITTED from the
    INSERT when the caller did not supply a value, so the server-side
    default applies.

    :param schema: table schema
    :ptype schema: TableSchema
    :param data: row dict keyed by column name
    :ptype data: dict[str, Any]
    :return: ordered list of columns to emit; subset of
        ``schema.columns`` preserving declared order
    :rtype: list[Column]
    """
    included: list[Column] = []
    for col in schema.columns:
        if col.server_default is not None and col.name not in data:
            # let Postgres apply the server-side default
            continue
        included.append(col)
    return included


def build_insert_sql(schema: TableSchema, data: dict[str, Any] | None = None) -> str:
    """build INSERT SQL with the conflict clause selected by schema.

    column order matches ``schema.columns`` exactly, FILTERED to the
    subset selected by :func:`insert_columns_for_data`: columns with a
    declared ``server_default`` that the caller omitted are dropped from
    the column list AND the parameter list so the server-side default
    applies.

    branches on ``schema.on_conflict``:

    * ``"raise"``: plain INSERT with no ON CONFLICT clause
    * ``"ignore"``: ``INSERT ... ON CONFLICT (pk) DO NOTHING``
    * ``"update"`` (default): ``INSERT ... ON CONFLICT (pk) DO UPDATE SET
      <mutable>``, the mutable columns ``data`` names (:func:`_update_set_clause`):
      a column it leaves out keeps its stored value, and is written ``NULL``
      only into a new row. falls back to ``DO NOTHING`` when every non-pk
      column is immutable so existing rows are not clobbered.

    :param schema: table schema
    :ptype schema: TableSchema
    :param data: row dict to drive column selection. ``None`` is treated
        as an empty dict (every server-default column omitted) whose update
        sets every mutable column emitted.
    :ptype data: dict[str, Any] | None
    :return: parameterized INSERT SQL
    :rtype: str
    """
    cols = insert_columns_for_data(schema, data or {})
    col_names = ", ".join(c.name for c in cols)
    placeholders = ", ".join(render_param(c, i + 1) for i, c in enumerate(cols))
    return _with_conflict_clause(
        schema, cols, f"INSERT INTO {schema.name} ({col_names}) VALUES ({placeholders})", named=data
    )


def _update_set_clause(schema: TableSchema, mutable: Sequence[Column], named: Collection[str] | None) -> str:
    """the ``SET`` list of an upsert's ``DO UPDATE``: the mutable columns the row names, from ``EXCLUDED``.

    An update rewrites only the columns the row names, so a column it leaves out keeps its stored
    value. The INSERT still names such a column, and writes ``NULL`` into a new row, which is the
    default a nullable column with no ``server_default`` takes. When the row names none of
    ``mutable``, the first of them is set to its stored value: the conflicting row is still updated
    (one row affected), and nothing in it changes.

    :param schema: table schema
    :ptype schema: TableSchema
    :param mutable: the mutable columns the INSERT emits, in declared order; at least one
    :ptype mutable: Sequence[Column]
    :param named: the columns the row names; ``None`` sets every one of ``mutable`` (a bulk
        statement, whose rows share one column list and replace what they write)
    :ptype named: Collection[str] | None
    :return: the comma-joined ``col = EXCLUDED.col`` list
    :rtype: str
    """
    chosen = _named_set(mutable, named)
    rising = _rises_epoch(schema)
    if chosen:
        target = _conflict_target_ref(schema)
        # a stamped table's epoch never goes back, whichever process's clock stamped the write (row_epoch)
        terms = [
            rising_epoch_assignment(target) if rising and c.name == EPOCH_COLUMN else f"{c.name} = EXCLUDED.{c.name}"
            for c in chosen
        ]
        # a moveable column the row sets records the tenant the row leaves, in this same statement (tenant_moves); its
        # move's epoch is the row's new one, as rising_epoch_assignment sets it
        moveable = _moveable(schema)
        new_epoch = f"GREATEST({target}.{EPOCH_COLUMN} + 1, EXCLUDED.{EPOCH_COLUMN})"
        terms.extend(
            moved_assignments(c.name, f"EXCLUDED.{c.name}", new_epoch, target=target)
            for c in chosen
            if c.name in moveable
        )
        result = ", ".join(terms)
    else:
        first = mutable[0].name
        result = f"{first} = {_conflict_target_ref(schema)}.{first}"
    return result


def _moveable(schema: TableSchema) -> tuple[str, ...]:
    """the columns a write may move ``schema``'s row between tenants by (``TableSchema.moveable``,
    :mod:`~threetears.core.ddl.tenant_moves`), read duck-typed as this module reads a schema.

    :param schema: table schema
    :ptype schema: TableSchema
    :return: them; none for most tables
    :rtype: tuple[str, ...]
    """
    return tuple(getattr(schema, "moveable", ()) or ())


def moving_columns(schema: TableSchema, data: Mapping[str, Any], *, fenced: bool = False) -> list[str]:
    """the moveable columns (``TableSchema.moveable``) a single-row write of ``data`` sets in a row L3 holds: those whose
    move the statement records (:func:`_update_set_clause`, :func:`build_cas_update_sql`) and returns
    (:func:`moving_returning`). Empty for a table with none, or a write that sets none of them.

    :param schema: table schema
    :ptype schema: TableSchema
    :param data: the row as written
    :ptype data: Mapping[str, Any]
    :param fenced: the write is the fenced ``UPDATE`` (:func:`upsert_set_columns`' ``fenced``)
    :ptype fenced: bool
    :return: the columns, in declared order
    :rtype: list[str]
    """
    moveable = _moveable(schema)
    if not moveable:
        return []
    return [name for name in upsert_set_columns(schema, data, fenced=fenced) if name in moveable]


def moving_returning(columns: Sequence[str]) -> str:
    """the ``RETURNING`` clause a single-row write that sets the moveable ``columns`` ends with (:func:`moving_columns`):
    the row's epoch and each column's ``moved_from`` and ``moved_epoch``, so the writer learns from the statement
    itself whether, and from which tenant, the row moved (:func:`~threetears.core.ddl.tenant_moves.moves_returned`).

    :param columns: the moveable columns the write sets
    :ptype columns: Sequence[str]
    :return: the clause, with its leading space
    :rtype: str
    """
    return moved_returning(columns)


def with_moves_returning(sql: str, record: MoveRecord, columns: Sequence[str]) -> str:
    """a single-row write that sets the moveable ``columns`` (:func:`moving_columns`) as one statement that also
    appends its move to the moves table (:func:`~threetears.core.ddl.tenant_moves.with_moves_appended`), answering
    what :func:`moving_returning` answers: the row's epoch and each column's ``moved_from`` and ``moved_epoch``.

    :param sql: the write, without a ``RETURNING``
    :ptype sql: str
    :param record: the table's moves (``TableSchema.move_record``)
    :ptype record: MoveRecord
    :param columns: the moveable columns the write sets
    :ptype columns: Sequence[str]
    :return: the statement
    :rtype: str
    """
    answered = [EPOCH_COLUMN, *(name for column in columns for name in moved_columns(column))]
    returned = tuple(dict.fromkeys((*record.returned, *answered)))
    statement = f"{sql} RETURNING {', '.join(quote_identifier(name) for name in returned)}"
    return with_moves_appended(statement, record, [quote_identifier(name) for name in answered])


def _bulk_moves(schema: TableSchema, cols: Sequence[Column]) -> MoveRecord | None:
    """the moves a bulk upsert of ``cols`` (:func:`build_bulk_insert_sql`) may make: the table's moves record when its
    ``DO UPDATE`` sets a moveable column a record carries; None otherwise.

    :param schema: table schema
    :ptype schema: TableSchema
    :param cols: the columns every row supplies
    :ptype cols: Sequence[Column]
    :return: the record, or None
    :rtype: MoveRecord | None
    """
    record: MoveRecord | None = getattr(schema, "move_record", None)
    if record is None:
        return None
    updated = bulk_update_columns(schema, cols) or []
    return record if set(updated) & set(record.moved) else None


def _rises_epoch(schema: TableSchema) -> bool:
    """whether ``schema`` is a stamped table (``ROW_STAMPED``: one row a key, updated in place, carrying its last write's
    epoch), whose update sets the epoch to ``GREATEST(epoch + 1, <new>)`` rather than the new stamp alone: each
    writing process keeps its own clock (:mod:`~threetears.core.ddl.row_epoch`), so the new stamp may be behind the
    row's.

    :param schema: table schema
    :ptype schema: TableSchema
    :return: whether its epoch rises on update
    :rtype: bool
    """
    return bool(getattr(schema, "stamps_epoch", False)) and not getattr(schema, "versioned", False)


def _named_set(mutable: Sequence[Column], named: Collection[str] | None) -> list[Column]:
    """the columns of ``mutable`` an upsert's ``DO UPDATE`` sets: those the row names, or every one for a bulk
    statement (``named`` None). The one rule :func:`_update_set_clause` writes the ``SET`` list by and
    :func:`upsert_set_columns` reports it by, so the two never differ.

    :param mutable: the mutable columns the INSERT emits, in declared order
    :ptype mutable: Sequence[Column]
    :param named: the columns the row names; None for every one of ``mutable``
    :ptype named: Collection[str] | None
    :return: the columns set, in declared order
    :rtype: list[Column]
    """
    return [c for c in mutable if named is None or c.name in named]


def upsert_set_columns(schema: TableSchema, data: Mapping[str, Any], *, fenced: bool = False) -> list[str]:
    """the columns a single-row write of ``data`` sets in a row L3 already holds: every other keeps its held value.

    What a delta file records for each row of a table that keeps no versions
    (:mod:`~threetears.core.collections.delta_files`), so a copy applies the write as L3 merged it; a versioned table's
    file records every column (:func:`versioned_write_set`). Read off the statements themselves: a single-row
    upsert's ``DO UPDATE SET`` (:func:`build_insert_sql`, :func:`build_cas_upsert_sql`,
    :func:`build_ordered_upsert_sql`: the mutable columns the row names) and the fenced ``UPDATE`` (``fenced``:
    :func:`cas_mutable_columns_for_data`). A bulk statement's
    is :func:`bulk_update_columns` (every mutable column emitted, named by the row or not). A key or immutable column
    (``date_created``) is never set; a table that ignores conflicts, or raises on them, sets none in a held row.

    :param schema: table schema
    :ptype schema: TableSchema
    :param data: the row as written, keyed by column
    :ptype data: Mapping[str, Any]
    :param fenced: the write is the fenced ``UPDATE`` of a row the caller read (a ``cas_column`` and a fence value)
    :ptype fenced: bool
    :return: the columns set, in declared order
    :rtype: list[str]
    """
    if schema.on_conflict != "update":
        return []
    row = dict(data)
    if fenced:
        return [c.name for c in cas_mutable_columns_for_data(schema, row)]
    mutable = _mutable_emitted(schema, insert_columns_for_data(schema, row))
    return [c.name for c in _named_set(mutable, row)]


def versioned_write_set(schema: TableSchema) -> list[str] | None:
    """the columns a delta file records as written by any write of a versioned table (``TableSchema.versioned``): every
    one of its columns, in declared order. None for any other table, whose file records what its statement sets
    (:func:`upsert_set_columns`, :func:`bulk_update_columns`). The one rule every writer of a delta file asks: a single
    row (``SchemaBackedCollection._record_one``), a bulk or copied write (``_bulk_written``), an Arrow write
    (``save_arrow``) and a load from files (``_save_load_delta``).

    Why (owner's ruling, 2026-12-05): every write of a versioned table is a plain ``INSERT`` of the key's whole new
    version (:func:`_with_conflict_clause`: no conflict clause, never an update in place), so L3's newest row of the key
    holds, in every column, what that ``INSERT`` stored: the value the write sent, NULL for a nullable column it left
    out, the fixed default for a ``server_default`` column it left out (a default the database computes is refused
    where the table opts in, ``TableSchema._refuse_undecided``), the ``date_created`` and ``epoch`` it was sent with,
    the gone flag false. Nothing carries the earlier version's values forward. The file's row already holds those same
    values (the row as sent; a column left out is its fixed default or null, ``delta_files._rows_table`` and
    ``_typed``), so it records every column as written, and a copy or the fold applying it over a held row ends with
    L3's row. A set read off ``mutable_columns()`` (as upserts record) left out the key, ``date_created``, ``epoch``,
    the gone flag and, for a single row, every column the row did not name, so the copy kept the held row's values
    there while L3 held NULL, the default or the new ``date_created`` (reports design-delta-save-overlaps-the-copy.md,
    "Diagnosis: on a versioned table a write's file can say less than L3 stored").

    **What it costs.** Nothing a row: a row names its set by an int32 index into the file's distinct sets, one set a
    kind of write, listed once in the file's metadata. A versioned table's writes now share this one set, so a file
    lists one set of every column's name where it listed one or more sets of most of them; a load's file lists it in
    place of the empty set.

    :param schema: table schema
    :ptype schema: TableSchema
    :return: every column's name, or None for a table that keeps no versions
    :rtype: list[str] | None
    """
    if not getattr(schema, "versioned", False):
        return None
    return [column.name for column in schema.columns]


def _mutable_emitted(schema: TableSchema, cols: Sequence[Column]) -> list[Column]:
    """the mutable columns an upsert's ``DO UPDATE SET`` may reference: those the INSERT emits, in declared order. An
    ``EXCLUDED`` reference to a column not in the column list would be an SQL error.

    :param schema: table schema
    :ptype schema: TableSchema
    :param cols: the columns the INSERT emits
    :ptype cols: Sequence[Column]
    :return: the columns
    :rtype: list[Column]
    """
    emitted = {c.name for c in cols}
    return [c for c in schema.mutable_columns() if c.name in emitted]


def bulk_update_columns(schema: TableSchema, cols: Sequence[Column]) -> list[str] | None:
    """the columns a bulk upsert of ``cols`` sets in its ``DO UPDATE`` (:func:`build_bulk_insert_sql`'s ``SET`` list,
    every mutable column emitted): empty where it does nothing on a conflict (``on_conflict="ignore"``, or no mutable
    column emitted); None where it has no conflict clause (``on_conflict="raise"``). The list an Arrow upsert names
    (``update_columns``), so it writes what the statement with ``VALUES`` writes.

    :param schema: table schema
    :ptype schema: TableSchema
    :param cols: the columns every row supplies (:func:`insert_columns_for_data`)
    :ptype cols: Sequence[Column]
    :return: the columns' names, or None
    :rtype: list[str] | None
    """
    if schema.on_conflict == "raise":
        return None
    if schema.on_conflict == "ignore":
        return []
    return [c.name for c in _mutable_emitted(schema, cols)]


def _with_conflict_clause(
    schema: TableSchema, cols: list[Column], sql: str, *, named: Collection[str] | None = None
) -> str:
    """an INSERT with the conflict clause ``schema.on_conflict`` selects (see :func:`build_insert_sql`).

    :param schema: table schema
    :ptype schema: TableSchema
    :param cols: the columns the INSERT emits
    :ptype cols: list[Column]
    :param sql: the INSERT without a conflict clause
    :ptype sql: str
    :param named: the columns the row names, which are all a ``DO UPDATE`` rewrites
        (:func:`_update_set_clause`); ``None`` rewrites every mutable column emitted
    :ptype named: Collection[str] | None
    :return: the INSERT with it
    :rtype: str
    """
    pk_cols = ", ".join(schema.pk_columns)
    if schema.on_conflict == "raise" or getattr(schema, "versioned", False):
        # a versioned table is append-only (row_epoch.row_versions): a write appends the key's new version at its own
        # epoch, which no older version holds, so it never conflicts and is never an upsert. WHY (append-only L3,
        # chunk 2): an upsert into a table with a row trigger runs a read and a flush a row on YugabyteDB (its ON
        # CONFLICT batching is off for such tables), 1.58 ms a row against 0.09 for a COPY
        result = sql
    elif schema.on_conflict == "ignore":
        result = f"{sql} ON CONFLICT ({pk_cols}) DO NOTHING"
    else:
        mutable_emitted = _mutable_emitted(schema, cols)
        if mutable_emitted:
            set_clause = _update_set_clause(schema, mutable_emitted, named)
            result = f"{sql} ON CONFLICT ({pk_cols}) DO UPDATE SET {set_clause}"
        else:
            # pk-only table or every non-pk column is immutable or
            # omitted-via-server-default: emit DO NOTHING so
            # existing rows are not clobbered.
            result = f"{sql} ON CONFLICT ({pk_cols}) DO NOTHING"
    return result


def cas_mutable_columns_for_data(schema: TableSchema, data: dict[str, Any]) -> list[Column]:
    """select the mutable column list to emit in CAS UPDATE SQL + params.

    the CAS UPDATE rewrites only the mutable columns the row names: a column
    the caller's payload leaves out keeps its stored value, and so does a
    ``None`` on a NOT NULL server-default column ("use existing DB value").
    An explicit ``None`` on any other column writes ``NULL``.

    :param schema: table schema
    :ptype schema: TableSchema
    :param data: row dict keyed by column name
    :ptype data: dict[str, Any]
    :return: ordered list of mutable columns to emit
    :rtype: list[Column]
    """
    included: list[Column] = []
    for col in schema.mutable_columns():
        if col.name not in data:
            # an update rewrites only the columns the row names; one it leaves out keeps its
            # stored value
            continue
        if col.server_default is not None and not col.nullable and col.name in data and data[col.name] is None:
            # L1 round-trip surfaced a None on a NOT NULL
            # server-default column. Preserve existing DB value.
            continue
        included.append(col)
    return included


def build_cas_update_sql(schema: TableSchema, data: dict[str, Any] | None = None) -> str:
    """build UPDATE SQL for the CAS (optimistic-concurrency) path.

    parameter ordering: pk values ($1..$Npk), then mutable columns
    (filtered by :func:`cas_mutable_columns_for_data`) in declared order,
    then the CAS fence value as the last parameter.

    :param schema: table schema
    :ptype schema: TableSchema
    :param data: row dict to drive column selection. ``None`` is treated
        as an empty dict.
    :ptype data: dict[str, Any] | None
    :return: parameterized UPDATE SQL
    :rtype: str
    :raises RuntimeError: when the schema has no ``cas_column``
    """
    if schema.cas_column is None:
        raise RuntimeError(
            f"TableSchema(name={schema.name!r}): CAS UPDATE requires cas_column to be set",
        )
    pk_cols = schema.pk_columns
    mutable = cas_mutable_columns_for_data(schema, data or {})
    # $1..$Npk are pk values; $Npk+1..$Npk+Nmut are mutable values
    pk_where = " AND ".join(f"{col} = ${i + 1}" for i, col in enumerate(pk_cols))
    set_parts: list[str] = []
    next_idx = len(pk_cols) + 1
    rising = _rises_epoch(schema)
    values: dict[str, str] = {}
    moveable = _moveable(schema)
    moves = bool(moveable) and EPOCH_COLUMN in {col.name for col in mutable}
    for col in mutable:
        value = render_param(col, next_idx)
        if moves and col.name in moveable:
            # the move's terms bind the value a second time, in an IS DISTINCT FROM (moved_assignments). Bare, the
            # SET deduces the parameter as the L3 column's own type and the comparison as that type's operator's, which
            # differ for a varchar (text): Postgres refuses the statement ("inconsistent types deduced for parameter").
            # One explicit type for both, as stamped_values' keyed update binds it
            value = _typed_param(col, value)
        values[col.name] = value
        # a stamped table's epoch never goes back (row_epoch): GREATEST(epoch + 1, the new stamp)
        set_parts.append(
            f"{col.name} = GREATEST({col.name} + 1, {value})"
            if rising and col.name == EPOCH_COLUMN
            else f"{col.name} = {value}"
        )
        next_idx += 1
    if moves:
        # a moveable column the row sets records the tenant the row leaves, in this same statement (tenant_moves): the
        # right-hand sides read the row as it was. Its move's epoch is the row's new one, as the epoch's term sets it
        new_epoch = f"GREATEST({EPOCH_COLUMN} + 1, {values[EPOCH_COLUMN]})"
        set_parts.extend(
            moved_assignments(col.name, values[col.name], new_epoch) for col in mutable if col.name in moveable
        )
    # final $ is the CAS fence value
    cas_idx = next_idx
    if not set_parts:
        # the row names no mutable column: the fenced write still matches (or misses) the row,
        # and changes nothing in it
        set_parts.append(f"{schema.cas_column} = {schema.cas_column}")
    set_clause = ", ".join(set_parts)
    result = f"UPDATE {schema.name} SET {set_clause} WHERE {pk_where} AND {schema.cas_column} = ${cas_idx}"
    return result


#: the most parameters one statement may bind: the Postgres wire protocol counts them in 16 bits,
#: and asyncpg refuses above 32767
MAX_STATEMENT_PARAMS: int = 32767


def build_bulk_insert_sql(schema: TableSchema, *, rows: int, columns: list[Column] | None = None) -> str:
    """build one INSERT of ``rows`` rows with the schema's conflict clause.

    The multi-row form of :func:`build_insert_sql`: ``VALUES ($1, ..., $n), ($n+1, ...)``, each
    row's parameters in the order of ``columns``, and one ``ON CONFLICT`` clause for all of them.
    ``columns`` is :func:`insert_columns_for_data` of the rows, the same list
    :func:`build_insert_params` builds each row's parameters from, so the two always agree.

    :param schema: table schema
    :ptype schema: TableSchema
    :param rows: how many rows the statement inserts; at least one
    :ptype rows: int
    :param columns: the columns every row supplies (:func:`insert_columns_for_data`); every
        column of the schema when None
    :ptype columns: list[Column] | None
    :return: parameterized INSERT SQL
    :rtype: str
    :raises ValueError: when ``rows`` is under one
    """
    if rows < 1:
        raise ValueError(f"a bulk INSERT needs at least one row, got {rows}")
    cols = list(schema.columns) if columns is None else list(columns)
    values = ", ".join(bulk_insert_row_sql(cols, row) for row in range(rows))
    return _bulk_insert_sql(schema, cols, values)


def bulk_insert_row_sql(columns: Sequence[Column], position: int) -> str:
    """one row's placeholders in a bulk INSERT: ``($k, ..., $k+n-1)`` for the row at ``position`` (0 first).

    :param columns: the columns every row supplies
    :ptype columns: Sequence[Column]
    :param position: the row's place in the statement
    :ptype position: int
    :return: the row's parenthesised placeholders, each cast as its column needs
    :rtype: str
    """
    width = len(columns)
    return "(" + ", ".join(render_param(c, position * width + i + 1) for i, c in enumerate(columns)) + ")"


def _bulk_insert_sql(schema: TableSchema, cols: list[Column], values: str) -> str:
    """a bulk INSERT around its rows' placeholders, with the schema's conflict clause.

    :param schema: table schema
    :ptype schema: TableSchema
    :param cols: the columns every row supplies
    :ptype cols: list[Column]
    :param values: the rows' placeholders, joined by ``", "``; empty for the statement's text alone
    :ptype values: str
    :return: the INSERT
    :rtype: str
    """
    col_names = ", ".join(c.name for c in cols)
    sql = _with_conflict_clause(schema, cols, f"INSERT INTO {schema.name} ({col_names}) VALUES {values}")
    record = _bulk_moves(schema, cols)
    if record is not None:
        # a row the upsert moves between tenants appends its move to the moves table in this same statement
        # (tenant_moves); the statement answers how many rows it wrote
        returned = ", ".join(quote_identifier(name) for name in record.returned)
        sql = with_moves_appended(f"{sql} RETURNING {returned}", record, ["count(*) AS count"])
    return sql


#: column type tag -> the Postgres type of an array of its values, for a key-led ``= ANY($1::t[])``.
#: A tag missing here (jsonb, vector, tsvector, float) has no array form a key would be named by: a float compares
#: inexactly and prints differently on each engine, so it is a value column only.
_ARRAY_TYPES: dict[str, str] = {
    _STRING_TYPE: "text[]",
    _UUID_TYPE: "uuid[]",
    _INT_TYPE: "integer[]",
    _BIGINT_TYPE: "bigint[]",
    _BOOL_TYPE: "boolean[]",
    _NUMERIC_TYPE: "numeric[]",
    _DATETIMETZ_TYPE: "timestamptz[]",
    _BYTES_TYPE: "bytea[]",
    _DATE_TYPE: "date[]",
}


def key_array_type(schema: TableSchema, column: str) -> str | None:
    """the Postgres array type a key-led statement casts its ``$1`` of ``column``'s values to.

    :param schema: table schema
    :ptype schema: TableSchema
    :param column: one of its columns
    :ptype column: str
    :return: the array type, ``text[]`` for a string column, ``<enum_name>[]`` for an enum; None
        for a type with no array form a key is named by (jsonb, vector, tsvector, float)
    :rtype: str | None
    """
    col = schema.column(column)
    if col.column_type == _ENUM_TYPE and col.enum_name is not None:
        return f"{col.enum_name}[]"
    return _ARRAY_TYPES.get(col.column_type)


def _required_array_type(schema: TableSchema, column: str) -> str:
    """:func:`key_array_type`, or a refusal naming the table and the column.

    :param schema: table schema
    :ptype schema: TableSchema
    :param column: one of its columns
    :ptype column: str
    :return: the array type
    :rtype: str
    :raises ValueError: when the column's type has no array form
    """
    cast = key_array_type(schema, column)
    if cast is None:
        kind = schema.column(column).column_type
        raise ValueError(f"{schema.name}.{column} is {kind}, which no key-led statement names as an array")
    return cast


def build_key_led_delete_sql(schema: TableSchema, *, varying: KeyColumn) -> str:
    """build one DELETE of the rows whose key is ``varying`` in an array and the rest of the key as given.

    ``DELETE FROM t WHERE <varying> = ANY($1::<type>[]) AND <k2> = $2 ...``: ``$1`` is the varying
    column's values, and every other key column, in the key's order, takes the next parameter with
    its write cast (:func:`render_param`, so a jsonb key column binds ``$n::jsonb``). The key is
    named whole, a column an array and the rest single values, so the statement is led by the key
    on any primary key: a hash-sharded table (YugabyteDB hashes the leading key column) is looked
    up at each named key, never read whole.

    :param schema: table schema
    :ptype schema: TableSchema
    :param varying: the key column whose values the array carries
    :ptype varying: str
    :return: parameterized DELETE SQL
    :rtype: str
    :raises ValueError: when ``varying`` is not a key column, or its type has no array form
    """
    if varying not in schema.pk_columns:
        raise ValueError(f"{schema.name}: {varying!r} is not a key column of {schema.pk_columns}")
    pk_where = [f"{as_written(varying)} = ANY($1::{_required_array_type(schema, varying)})"]
    fixed = [schema.column(name) for name in schema.pk_columns if name != varying]
    pk_where += [f"{as_written(col.name)} = {render_param(col, index)}" for index, col in enumerate(fixed, start=2)]
    return f"DELETE FROM {schema.name} WHERE {' AND '.join(pk_where)}"


def build_whole_key_delete_sql(schema: TableSchema) -> str:
    """build one DELETE of the rows named by whole keys, one array a key column, each key looked up.

    ``DELETE /*+ YbBatchedNL(named doomed) */ FROM t AS doomed WHERE (<k1>, <k2>, ...) IN (SELECT * FROM
    unnest($1::<t1>[], $2::<t2>[], ...) AS named)``: ``$n`` is the n-th key column's values, the i-th of each
    array one key. For keys that share no key-column value, where :func:`build_key_led_delete_sql` would need a
    statement a key.

    On YugabyteDB the hint asks for a batched nested loop: the keys go to the table in one request as
    ``ROW(<k1>, <k2>, ...) = ANY(ARRAY[...])`` on its primary key, and the statement reads the rows it deletes and
    no other (YugabyteDB's docs, "Table join methodologies in YSQL", batched nested loop join; hints through its
    bundled pg_hint_plan). Left to itself the planner hash-joined the keys against a scan of every row their
    leading values hold: deleting a 5,000-row table's rows in batches of 1,000 read the whole table each batch.
    The leading ``<k1> = ANY($1)`` this statement once carried made that worse, a storage filter of every key's
    leading value over every row (2.4 times one keyed delete of as many rows, 1.0 times without it and with the
    hint). Postgres reads the hint as a comment.

    :param schema: table schema; its key has more than one column, each with an array form
    :ptype schema: TableSchema
    :return: parameterized DELETE SQL
    :rtype: str
    :raises ValueError: when the key has one column, or a key column has no array form
    """
    if len(schema.pk_columns) < 2:
        raise ValueError(f"{schema.name}: a one-column key is deleted by build_key_led_delete_sql")
    arrays = [
        f"${index}::{_required_array_type(schema, name)}" for index, name in enumerate(schema.pk_columns, start=1)
    ]
    key = ", ".join(as_written(name) for name in schema.pk_columns)
    return (
        f"DELETE /*+ YbBatchedNL(named doomed) */ FROM {schema.name} AS doomed "
        f"WHERE ({key}) IN (SELECT * FROM unnest({', '.join(arrays)}) AS named)"
    )


def build_prefix_delete_sql(schema: TableSchema, columns: KeyColumns, *, last_as_array: bool) -> str:
    """build one DELETE of every row whose key leads with ``columns`` at the values given: a key-prefix range.

    ``DELETE FROM t WHERE <k1> = $1 AND <k2> = $2 ...``, each column with its write cast (:func:`render_param`), and,
    with ``last_as_array``, the last as ``<kn> = ANY($n::<type>[])``: several prefixes that differ only in their last
    column (a state's runs) in one statement. Led by the key, so a hash-sharded table (YugabyteDB hashes the leading
    key column) is looked up at the prefix's leading value and reads the prefix's range alone, never the table. The
    statement's cost is the rows it deletes; nothing is returned.

    :param schema: table schema
    :ptype schema: TableSchema
    :param columns: the prefix's columns, the key's leading ones in key order
    :ptype columns: KeyColumns
    :param last_as_array: whether the last column binds an array of values
    :ptype last_as_array: bool
    :return: parameterized DELETE SQL
    :rtype: str
    :raises ValueError: when ``columns`` is empty or is not the key's leading columns, or the last column has no array
        form and ``last_as_array`` is asked
    """
    if not columns or tuple(columns) != tuple(schema.pk_columns[: len(columns)]):
        raise ValueError(f"{schema.name}: {list(columns)} is not a leading part of the key {list(schema.pk_columns)}")
    fixed: KeyColumns = columns[:-1] if last_as_array else columns
    pk_where = [
        f"{as_written(name)} = {render_param(schema.column(name), index)}" for index, name in enumerate(fixed, start=1)
    ]
    if last_as_array:
        last: KeyColumn = columns[-1]
        pk_where.append(f"{as_written(last)} = ANY(${len(fixed) + 1}::{_required_array_type(schema, last)})")
    return f"DELETE FROM {schema.name} WHERE {' AND '.join(pk_where)}"


def returning_rows_sql(schema: TableSchema, delete_sql: str) -> str:
    """``delete_sql`` returning each row it deletes, its columns as :func:`build_whole_key_select_sql` reads them.

    :param schema: table schema
    :ptype schema: TableSchema
    :param delete_sql: a DELETE of the table built here
    :ptype delete_sql: str
    :return: the DELETE with its ``RETURNING`` clause
    :rtype: str
    """
    return f"{delete_sql} RETURNING {build_select_column_list(schema)}"


def build_whole_key_select_sql(schema: TableSchema) -> str:
    """build one SELECT of the rows named by whole keys, as :func:`build_fetch_sql` reads one: one array a key column.

    ``SELECT <columns> FROM t WHERE <k1> = ANY($1::<t1>[])``, and for a key of more columns
    ``AND (<k1>, <k2>, ...) IN (SELECT * FROM unnest($1::<t1>[], $2::<t2>[], ...))``, as
    :func:`build_whole_key_delete_sql` names its rows: led by the key, so a hash-sharded table is looked up
    at each key and never read whole.

    :param schema: table schema; each key column with an array form
    :ptype schema: TableSchema
    :return: parameterized SELECT SQL
    :rtype: str
    :raises ValueError: when a key column has no array form
    """
    arrays = [
        f"${index}::{_required_array_type(schema, name)}" for index, name in enumerate(schema.pk_columns, start=1)
    ]
    lead_key = as_written(schema.pk_columns[0])
    pk_where = f"{lead_key} = ANY({arrays[0]})"
    if len(arrays) > 1:
        key = ", ".join(as_written(name) for name in schema.pk_columns)
        pk_where += f" AND ({key}) IN (SELECT * FROM unnest({', '.join(arrays)}))"
    # a versioned table's batch names its keys inside its newest relation: no planner pushes a join's keys into it
    return (
        f"SELECT {build_select_column_list(schema)} FROM {_newest_source(schema, pk_where)} "
        f"WHERE {pk_where}{_live_condition(schema)}"
    )


def _versioned(schema: TableSchema) -> bool:
    """whether ``schema`` declares a versioned table (``row_epoch=row_versions(...)``); a stand-in schema with no
    declaration is not one."""
    declared = getattr(schema, "row_epoch", None)
    return declared is not None and declared.versions


def _newest_source(schema: TableSchema, within: str | None = None) -> str:
    """what an L3 read of ``schema``'s rows names in its ``FROM``: the table, or for a versioned table its newest live
    versions (:func:`~threetears.interfaces.keyed.keys.newest_relation`, read under the table's own bare name), so the
    read answers only each key's newest version, never an older one, a key whose newest version is a "gone" marker,
    or a key under a newer run marker.

    :param schema: table schema
    :ptype schema: TableSchema
    :param within: the read's own condition on the key (its batch, its lead), placed inside the relation too, where the
        planner would not push it; None for a read whose plain conditions it pushes itself
    :ptype within: str | None
    :return: the ``FROM`` item
    :rtype: str
    """
    versioned = versioned_table(schema.name, l3=True) if _versioned(schema) else None
    if versioned is None:
        return schema.name
    relation = newest_relation(versioned, schema.name, within=() if within is None else (within,))
    return f"({relation}) AS {quote_identifier(schema.name.replace(chr(34), '').rsplit('.', 1)[-1])}"


def _stamped(schema: TableSchema) -> bool:
    """whether ``schema`` declares a stamped table (``row_epoch=ROW_STAMPED``: one row a key, updated in place, a
    delete marking it gone); a stand-in schema with no declaration is not one."""
    declared = getattr(schema, "row_epoch", None)
    return declared is not None and not declared.versions


def _live_condition(schema: TableSchema) -> str:
    """the condition (`` AND ...``) an L3 read of a stamped table's rows by its key adds, so it answers only live rows,
    never one a delete marked gone (``TableSchema``: a stamped delete is an update in place setting the flag, so a
    restore hears it). Empty for any other table. The stamped half of an L3 read of a schema's rows: its versioned
    half is :func:`_newest_source`, the relation the read names (a table is one or the other, never both).

    :param schema: table schema, read as ``FROM <schema.name>`` with no alias
    :ptype schema: TableSchema
    :return: the condition with its leading `` AND ``, or the empty string
    :rtype: str
    """
    return f" AND NOT {as_written(GONE_COLUMN)}" if _stamped(schema) else ""


def build_led_by_select_sql(schema: TableSchema, columns: Sequence[str]) -> str:
    """build one SELECT of ``columns`` from the rows whose leading key column is one of ``$1``.

    ``SELECT ... FROM t WHERE <lead> = ANY($1::<type>[])``: led by the key, so a hash-sharded
    table is looked up at each value rather than read whole.

    :param schema: table schema
    :ptype schema: TableSchema
    :param columns: the columns to read, each declared
    :ptype columns: Sequence[str]
    :return: parameterized SELECT SQL
    :rtype: str
    :raises ValueError: when the leading key column's type has no array form
    """
    lead_key = schema.pk_columns[0]
    led = f"{as_written(lead_key)} = ANY($1::{_required_array_type(schema, lead_key)})"
    return (
        f"SELECT {build_select_column_list(schema, columns)} FROM {_newest_source(schema, led)} "
        f"WHERE {led}{_live_condition(schema)}"
    )


def transport_param(value: Any) -> Any:
    """convert one statement parameter to the form it crosses the L3 rail in.

    The one owner of that form: :class:`~threetears.core.backends.nats_proxy.NatsProxyL3Backend`
    sends every parameter through it, and :func:`transport_params_bytes` sizes a statement by it,
    so what is measured is what is sent. A UUID, datetime or Decimal becomes its string and bytes
    become ``\\x``-prefixed hex, two characters a byte. A list or tuple is an array parameter
    (``= ANY($1::uuid[])``, ``unnest($1::timestamptz[])``) and is converted element by element, at
    every depth, into a list, so the broker can restore each element as it restores a scalar.
    Other types pass through unchanged.

    :param value: parameter value to convert
    :ptype value: Any
    :return: the value as the rail carries it, ready for JSON
    :rtype: Any
    """
    if isinstance(value, (list, tuple)):
        result: Any = [transport_param(element) for element in value]
    elif isinstance(value, UUID):
        result = str(value)
    elif isinstance(value, datetime):
        result = value.isoformat()
    elif isinstance(value, Decimal):
        result = str(value)
    elif isinstance(value, bytes):
        result = "\\x" + value.hex()
    else:
        result = value
    return result


def transport_params_bytes(params: Sequence[Any]) -> int:
    """the bytes a statement's parameters occupy in an L3 rail request.

    The parameters as the rail sends them: each through :func:`transport_param`, then the list
    as JSON with the storage handler (:func:`json_default`) for what is nested in a jsonb value.

    :param params: one statement's parameters, in order
    :ptype params: Sequence[Any]
    :return: the size of the request's ``params`` value, in bytes
    :rtype: int
    """
    return len(json.dumps([transport_param(value) for value in params], default=json_default).encode("utf-8"))


def bulk_batches(
    rows: list[list[Any]],
    *,
    max_rows: int,
    max_bytes: int,
    max_params: int = MAX_STATEMENT_PARAMS,
    base_bytes: int = 0,
    position_bytes: Callable[[int], int] | None = None,
    turns: LoopTurns | None = None,
) -> list[list[list[Any]]]:
    """split rows' parameters into consecutive batches, each one statement's worth.

    A batch holds at most ``max_rows`` rows (what one statement may write inside the database's
    statement timeout), at most ``max_params`` parameters, and at most ``max_bytes`` (what one
    statement may carry over the bus). A batch's size is ``base_bytes`` plus, for each row, its
    parameters as the L3 rail sends them (:func:`transport_params_bytes`) and
    ``position_bytes`` of its place in the batch (0 first): what a statement adds for a row
    besides its values, such as its placeholders in the SQL text. With neither, a batch's size is
    its rows' parameters alone. A row larger than ``max_bytes`` alone is a batch of its own rather
    than dropped.

    :param rows: each row's parameters, in order
    :ptype rows: list[list[Any]]
    :param max_rows: the most rows in one batch
    :ptype max_rows: int
    :param max_bytes: the most bytes one batch's statement may come to
    :ptype max_bytes: int
    :param max_params: the most parameters in one batch
    :ptype max_params: int
    :param base_bytes: what a statement comes to before any row
    :ptype base_bytes: int
    :param position_bytes: what a row adds besides its parameters, by its place in its batch
    :ptype position_bytes: Callable[[int], int] | None
    :param turns: the building thread's turns with the caller's loop, taken a row at a time; None on the loop
    :ptype turns: LoopTurns | None
    :return: the batches, in order, covering every row once
    :rtype: list[list[list[Any]]]
    """
    batches: list[list[list[Any]]] = []
    batch: list[list[Any]] = []
    size = base_bytes
    params = 0
    for row in rows:
        if turns is not None:
            turns.take()
        values = transport_params_bytes(row)
        row_bytes = values + (position_bytes(len(batch)) if position_bytes is not None else 0)
        if batch and (len(batch) >= max_rows or size + row_bytes > max_bytes or params + len(row) > max_params):
            batches.append(batch)
            batch, size, params = [], base_bytes, 0
            row_bytes = values + (position_bytes(0) if position_bytes is not None else 0)
        batch.append(row)
        size += row_bytes
        params += len(row)
    if batch:
        batches.append(batch)
    return batches


def bulk_insert_batches(
    schema: TableSchema,
    columns: list[Column],
    rows: list[list[Any]],
    *,
    max_rows: int,
    max_bytes: int,
    request_bytes: Callable[[str, list[Any]], int | None] | None = None,
    turns: LoopTurns | None = None,
) -> list[list[list[Any]]]:
    """split rows into :func:`build_bulk_insert_sql` statements whose whole request fits ``max_bytes``.

    A statement's request is its SQL text, its parameters and what the transport sends around
    them, and all three are counted. ``request_bytes`` is the transport's own measure of the
    message it sends for a statement (``NatsProxyL3Backend.statement_request_bytes`` and its
    connection's), asked once, of the statement with no row; each row then adds its placeholders
    to the text and its values to the parameters, both as JSON, so the sum is the size of the
    message to the byte. With no ``request_bytes`` (a transport with no bus around it) the
    statement's text and parameters are counted alone, as they are when it answers no count.

    :param schema: table schema
    :ptype schema: TableSchema
    :param columns: the columns every row supplies, as :func:`build_bulk_insert_sql` takes them
    :ptype columns: list[Column]
    :param rows: each row's parameters, in the order of ``columns``
    :ptype rows: list[list[Any]]
    :param max_rows: the most rows one statement writes
    :ptype max_rows: int
    :param max_bytes: the most bytes one statement's request may come to
    :ptype max_bytes: int
    :param request_bytes: the transport's size of the request for a statement and its parameters
    :ptype request_bytes: Callable[[str, list[Any]], int | None] | None
    :param turns: the building thread's turns with the caller's loop (:func:`bulk_batches`); None on the loop
    :ptype turns: LoopTurns | None
    :return: the batches, in order, covering every row once
    :rtype: list[list[list[Any]]]
    """
    shell = _bulk_insert_sql(schema, columns, "")
    measured = request_bytes(shell, []) if request_bytes is not None else None
    base = measured if measured is not None else _json_text_bytes(shell) + len("[]")

    def position_bytes(position: int) -> int:
        # the row's placeholders in the text, after ", " when a row precedes it; its values in the
        # parameter list, after ", " too, where the first row's values replace the empty list's
        # brackets that transport_params_bytes counts
        placeholders = _json_text_bytes(bulk_insert_row_sql(columns, position))
        return placeholders + 2 if position else placeholders - 2

    return bulk_batches(
        rows,
        max_rows=max_rows,
        max_bytes=max_bytes,
        max_params=MAX_STATEMENT_PARAMS,
        base_bytes=base,
        position_bytes=position_bytes,
        turns=turns,
    )


def _json_text_bytes(text: str) -> int:
    """the bytes ``text`` occupies inside a JSON string, quotes excluded.

    :param text: the text
    :ptype text: str
    :return: its encoded size
    :rtype: int
    """
    return len(json.dumps(text).encode("utf-8")) - 2


def _conflict_target_ref(schema: TableSchema) -> str:
    """render the name the ``ON CONFLICT DO UPDATE ... WHERE`` clause uses for the target row.

    inside that clause the pre-update row is addressed through the INSERT
    target's relation name, NOT through a schema-qualified name, so a schema
    declaring ``name="analytics.counters"`` must fence on ``counters.<col>``.
    a bare table name (every schema in the family today) is returned
    unchanged.

    :param schema: table schema
    :ptype schema: TableSchema
    :return: unqualified relation name usable as a column qualifier
    :rtype: str
    """
    return schema.name.rsplit(".", 1)[-1]


def build_cas_upsert_sql(schema: TableSchema, data: dict[str, Any] | None = None) -> str:
    """build the NULL-safe CAS upsert for a ``cas_null_safe=True`` schema.

    ONE statement covers both the create and the update, because a derived
    (non-random) primary key makes them the same race::

        INSERT INTO t (...) VALUES (...)
        ON CONFLICT (pk) DO UPDATE SET <mutable> = EXCLUDED.<mutable>
        WHERE t.<cas_column> IS NOT DISTINCT FROM $N

    * **no conflicting row**: the plain INSERT applies, the fence is never
      evaluated, the row is created and one row is affected. the fence
      cannot block a genuine creation.
    * **conflicting row, fence matches**: ``DO UPDATE`` applies to the
      columns the row names (:func:`_update_set_clause`) and one row is
      affected. ``IS NOT DISTINCT FROM`` is Postgres's NULL-safe
      equality, so an expected value of ``NULL`` matches a stored ``NULL``
      -- which plain ``=`` never can, and which is exactly the "no row
      existed when i read" case.
    * **conflicting row, fence does not match**: ``DO UPDATE`` is skipped,
      ZERO rows are affected, nothing is written. the caller reads that 0 as
      "another writer got there first, re-read and retry".

    parameter ordering is the INSERT's own (declared column order, filtered
    by :func:`insert_columns_for_data`) with the fence value appended last,
    so :func:`build_cas_upsert_params` stays positionally aligned.

    :param schema: table schema, which must declare ``cas_null_safe=True``
        (validated by ``TableSchema.__post_init__``, not re-checked here)
    :ptype schema: TableSchema
    :param data: row dict to drive column selection. ``None`` is treated as
        an empty dict.
    :ptype data: dict[str, Any] | None
    :return: parameterized INSERT ... ON CONFLICT ... WHERE SQL
    :rtype: str
    :raises RuntimeError: when the schema has no ``cas_column``, when
        ``on_conflict`` is not ``"update"``, when the ``cas_column`` is
        not among the emitted INSERT columns (which would leave the fence
        referencing a column the statement never writes), or when ``data``
        does not name the ``cas_column`` (an update would not advance it)
    """
    cols = cas_upsert_columns(schema, data)
    emitted = {c.name for c in cols}
    col_names = ", ".join(c.name for c in cols)
    placeholders = ", ".join(render_param(c, i + 1) for i, c in enumerate(cols))
    pk_cols = ", ".join(schema.pk_columns)
    # the cas_column is mutable + non-pk + emitted (schema validation plus
    # cas_upsert_columns' guards), so this list is never empty and the statement can
    # never degrade to the ``DO NOTHING`` fallback build_insert_sql uses --
    # which would be an unfenced no-op reporting the same 0 rows a lost
    # race reports.
    mutable_emitted = [c for c in schema.mutable_columns() if c.name in emitted]
    set_clause = _update_set_clause(schema, mutable_emitted, data)
    cas_idx = len(cols) + 1
    target = _conflict_target_ref(schema)
    return (
        f"INSERT INTO {schema.name} ({col_names}) VALUES ({placeholders}) "
        f"ON CONFLICT ({pk_cols}) DO UPDATE SET {set_clause} "
        f"WHERE {target}.{schema.cas_column} IS NOT DISTINCT FROM ${cas_idx}"
    )


def cas_upsert_columns(schema: TableSchema, data: dict[str, Any] | None = None) -> list[Column]:
    """the columns a NULL-safe CAS upsert of ``data`` inserts, refusing a write that would not be fenced.

    The refusals of :func:`build_cas_upsert_sql`, for a store that writes the same upsert in another dialect.

    :param schema: table schema, which must declare ``cas_null_safe=True``
    :ptype schema: TableSchema
    :param data: row dict to drive column selection. ``None`` is treated as an empty dict.
    :ptype data: dict[str, Any] | None
    :return: the columns the insert emits (:func:`insert_columns_for_data`)
    :rtype: list[Column]
    :raises RuntimeError: when the schema has no ``cas_column``, when ``on_conflict`` is not ``"update"``, when the
        ``cas_column`` is not among the emitted INSERT columns, or when ``data`` does not name the ``cas_column``
    """
    if schema.cas_column is None:
        raise RuntimeError(
            f"TableSchema(name={schema.name!r}): NULL-safe CAS upsert requires cas_column to be set",
        )
    if schema.on_conflict != "update":
        raise RuntimeError(
            f"TableSchema(name={schema.name!r}): NULL-safe CAS upsert requires "
            f"on_conflict='update', got {schema.on_conflict!r}",
        )
    cols = insert_columns_for_data(schema, data or {})
    emitted = {c.name for c in cols}
    if schema.cas_column not in emitted:
        raise RuntimeError(
            f"TableSchema(name={schema.name!r}): NULL-safe CAS upsert requires the "
            f"cas_column {schema.cas_column!r} in the emitted INSERT columns; it was "
            f"dropped from this statement, so the write would proceed unfenced",
        )
    if data is not None and schema.cas_column not in data:
        # the DO UPDATE rewrites only the columns the row names, so a row that leaves the fence
        # out would update a stored row without advancing it, and the next writer's stale
        # expectation would still match
        raise RuntimeError(
            f"TableSchema(name={schema.name!r}): NULL-safe CAS upsert requires the row to name the "
            f"cas_column {schema.cas_column!r}; an update leaving it out would not advance the fence",
        )
    return cols


#: the compare-and-swap order columns, mirrored from ``threetears.core.collections.l2_order`` for
#: the same reason the type tags are: importing it would import ``collections``, a cycle.
_L2_EPOCH_COLUMN = "l2_epoch"
_L2_REVISION_COLUMN = "l2_revision"


def build_ordered_upsert_sql(schema: TableSchema, data: dict[str, Any] | None = None) -> str:
    """build the upsert that lands only over a row holding an older compare-and-swap order::

        INSERT INTO t (...) VALUES (...)
        ON CONFLICT (pk) DO UPDATE SET <mutable> = EXCLUDED.<mutable>
        WHERE (COALESCE(t.l2_epoch, '-infinity'), COALESCE(t.l2_revision, -1))
            < (EXCLUDED.l2_epoch, EXCLUDED.l2_revision)

    * **no conflicting row**: the INSERT applies and one row is affected.
    * **stored order strictly older**: ``DO UPDATE`` applies and one row is affected.
    * **stored order newer or equal**: ``DO UPDATE`` is skipped and ZERO rows are affected --
      the stored row came from a later compare-and-swap, which built on this one.

    The ``COALESCE`` puts a row holding no order (written before the columns existed, or by a
    path that won no swap) below every order, since a row comparison with a ``NULL`` in it is
    neither true nor false and would otherwise refuse every swap forever. Parameters are the
    INSERT's own, in declared column order (:func:`build_insert_params`).

    :param schema: table schema declaring the ``l2_epoch`` / ``l2_revision`` columns
    :ptype schema: TableSchema
    :param data: the row, order columns included. ``None`` is treated as an empty dict
    :ptype data: dict[str, Any] | None
    :return: parameterized INSERT ... ON CONFLICT ... WHERE SQL
    :rtype: str
    :raises RuntimeError: when the schema does not declare both order columns as mutable, or
        the row carries no order -- either would make the fence compare against nothing
    """
    row = data or {}
    cols = ordered_upsert_columns(schema, row)
    emitted = {c.name for c in cols}
    col_names = ", ".join(c.name for c in cols)
    placeholders = ", ".join(render_param(c, i + 1) for i, c in enumerate(cols))
    pk_cols = ", ".join(schema.pk_columns)
    set_clause = _update_set_clause(schema, [c for c in schema.mutable_columns() if c.name in emitted], row)
    target = _conflict_target_ref(schema)
    return (
        f"INSERT INTO {schema.name} ({col_names}) VALUES ({placeholders}) "
        f"ON CONFLICT ({pk_cols}) DO UPDATE SET {set_clause} "
        f"WHERE (COALESCE({target}.{_L2_EPOCH_COLUMN}, '-infinity'::timestamptz), "
        f"COALESCE({target}.{_L2_REVISION_COLUMN}, -1)) "
        f"< (EXCLUDED.{_L2_EPOCH_COLUMN}, EXCLUDED.{_L2_REVISION_COLUMN})"
    )


def ordered_upsert_columns(schema: TableSchema, row: dict[str, Any]) -> list[Column]:
    """the columns an ordered upsert of ``row`` inserts, refusing a write whose fence would compare against nothing.

    The refusals of :func:`build_ordered_upsert_sql`, for a store that writes the same upsert in another dialect.

    :param schema: table schema declaring the ``l2_epoch`` / ``l2_revision`` columns
    :ptype schema: TableSchema
    :param row: the row, order columns included
    :ptype row: dict[str, Any]
    :return: the columns the insert emits (:func:`insert_columns_for_data`)
    :rtype: list[Column]
    :raises RuntimeError: when the schema does not declare both order columns as mutable, or the row carries no order
    """
    cols = insert_columns_for_data(schema, row)
    mutable = {c.name for c in schema.mutable_columns()}
    for name in (_L2_EPOCH_COLUMN, _L2_REVISION_COLUMN):
        if name not in mutable:
            raise RuntimeError(
                f"TableSchema(name={schema.name!r}): an ordered upsert needs {name!r} declared as a mutable column",
            )
        if row.get(name) is None:
            raise RuntimeError(
                f"TableSchema(name={schema.name!r}): an ordered upsert needs the row to carry {name!r}; "
                f"without it the fence compares against nothing",
            )
    return cols


def build_cas_upsert_params(
    schema: TableSchema,
    data: dict[str, Any],
    original_timestamp: datetime | None,
) -> list[Any]:
    """build the parameter list for the NULL-safe CAS upsert path.

    layout: the INSERT's own params (declared column order, filtered by
    :func:`insert_columns_for_data`) then the fence value last. unlike
    :func:`build_cas_params`, ``original_timestamp`` may legitimately be
    ``None`` -- that is the first-write case the NULL-safe fence exists for.

    :param schema: table schema
    :ptype schema: TableSchema
    :param data: row dict keyed by column name
    :ptype data: dict[str, Any]
    :param original_timestamp: pre-mutation fence value, or ``None`` when
        the caller read no row
    :ptype original_timestamp: datetime | None
    :return: parameter list matching the CAS upsert placeholder layout
    :rtype: list[Any]
    :raises RuntimeError: when the schema has no ``cas_column``
    """
    if schema.cas_column is None:
        raise RuntimeError(
            f"TableSchema(name={schema.name!r}): NULL-safe CAS path reached without cas_column",
        )
    params = build_insert_params(schema, data)
    cas_col = schema.column(schema.cas_column)
    params.append(normalize_write_value(cas_col, original_timestamp))
    return params


def build_select_column_list(schema: TableSchema, columns: Sequence[str] | None = None) -> str:
    """render a SELECT projection from declared schema columns.

    projects ONLY the schema's declared columns -- never ``SELECT *`` --
    so a real table column the schema does not declare is never read. a
    declared codec-less column (``VECTOR_TYPE`` / ``TSVECTOR_TYPE``) is
    cast to ``::text`` so asyncpg returns the string form instead of
    raising on the missing codec.

    :param schema: table schema
    :ptype schema: TableSchema
    :param columns: the columns to project, each declared, in this order; every declared column,
        in declared order, when None
    :ptype columns: Sequence[str] | None
    :return: comma-joined projection list
    :rtype: str
    """
    text_cast_types = (_VECTOR_TYPE, _TSVECTOR_TYPE)
    # a versioned or stamped table's "gone" flag is no column of a row a read answers: a read sees only live rows (a
    # versioned table's live newest versions, _newest_source; a stamped one's live rows, _live_condition), whose flag is
    # always false; a stamped table's L3 restore bucket is no declared column at all
    chosen = (
        [col for col in schema.columns if not ((_versioned(schema) or _stamped(schema)) and col.name == GONE_COLUMN)]
        if columns is None
        else [schema.column(name) for name in columns]
    )
    parts: list[str] = []
    for col in chosen:
        name = as_written(col.name)
        parts.append(f"{name}::text AS {name}" if col.column_type in text_cast_types else name)
    return ", ".join(parts)


def build_fetch_sql(schema: TableSchema) -> str:
    """build SELECT SQL for pk-based fetch.

    :param schema: table schema
    :ptype schema: TableSchema
    :return: parameterized SELECT SQL
    :rtype: str
    """
    pk_where, _ = build_where_pk(schema, start=1)
    columns = build_select_column_list(schema)
    return f"SELECT {columns} FROM {_newest_source(schema)} WHERE {pk_where}{_live_condition(schema)}"


def build_delete_sql(schema: TableSchema) -> str:
    """build DELETE SQL for pk-based delete.

    :param schema: table schema
    :ptype schema: TableSchema
    :return: parameterized DELETE SQL
    :rtype: str
    """
    pk_where, _ = build_where_pk(schema, start=1)
    return f"DELETE FROM {schema.name} WHERE {pk_where}"


def build_insert_params(schema: TableSchema, data: dict[str, Any]) -> list[Any]:
    """build the parameter list for the INSERT path in declared order.

    :param schema: table schema
    :ptype schema: TableSchema
    :param data: row dict keyed by column name
    :ptype data: dict[str, Any]
    :return: parameter list matching the SQL column order
    :rtype: list[Any]
    """
    return [normalize_write_value(c, pull_value(schema, data, c)) for c in insert_columns_for_data(schema, data)]


def build_cas_params(
    schema: TableSchema,
    data: dict[str, Any],
    original_timestamp: datetime,
) -> list[Any]:
    """build the parameter list for the CAS UPDATE path.

    layout: pk values in declared order, then mutable columns in
    declared order, then the CAS fence value last.

    :param schema: table schema
    :ptype schema: TableSchema
    :param data: row dict keyed by column name
    :ptype data: dict[str, Any]
    :param original_timestamp: pre-mutation CAS fence value
    :ptype original_timestamp: datetime
    :return: parameter list matching the CAS UPDATE placeholder layout
    :rtype: list[Any]
    """
    params: list[Any] = []
    for pk_name in schema.pk_columns:
        pk_col = schema.column(pk_name)
        params.append(normalize_write_value(pk_col, pull_value(schema, data, pk_col)))
    # filter mutable columns to those the caller supplied (or that
    # have no server_default) so the params list aligns positionally
    # with the SET clause produced by build_cas_update_sql(data).
    for col in cas_mutable_columns_for_data(schema, data):
        params.append(normalize_write_value(col, pull_value(schema, data, col)))
    if schema.cas_column is None:
        # unreachable -- build_cas_update_sql enforces the guard
        raise RuntimeError(
            f"TableSchema(name={schema.name!r}): CAS path reached without cas_column",
        )
    cas_col = schema.column(schema.cas_column)
    params.append(normalize_write_value(cas_col, original_timestamp))
    return params


def build_upsert_statement(
    schema: TableSchema,
    data: dict[str, Any],
    cas: datetime | None,
) -> tuple[str, list[Any]]:
    """the statement and parameters a schema-registered upsert writes ``data`` with: the one rule every SQL store uses.

    Three shapes, chosen by the schema and by whether the caller read a version (a non-``None`` ``cas``):

    * ``cas_column`` set, ``on_conflict='update'`` and a non-``None`` ``cas`` -- the fenced
      ``UPDATE ... WHERE pk AND <cas> = $N`` (:func:`build_cas_update_sql`), on every such schema,
      ``cas_null_safe`` included. A fence value means the caller read the row as existing, so the write is
      update-only: a row deleted since that read affects 0 rows. (The NULL-safe upsert used to serve this case
      too, and a save racing a delete re-created the row the delete had just removed.)
    * ``cas_null_safe=True`` and ``cas=None`` -- the NULL-safe CAS upsert (:func:`build_cas_upsert_sql`), so two
      first writers of one derived key do not overwrite each other.
    * everything else -- the unfenced ``INSERT ... ON CONFLICT`` (:func:`build_insert_sql`).

    ``cas_null_safe`` is read through ``getattr``, as everything here reads the schema duck-typed (the module
    docstring): a descriptor without the attribute keeps the unfenced insert.

    :param schema: table schema
    :ptype schema: TableSchema
    :param data: row dict keyed by column name
    :ptype data: dict[str, Any]
    :param cas: the fence value the caller read, or ``None``
    :ptype cas: datetime | None
    :return: the statement and its parameters
    :rtype: tuple[str, list[Any]]
    """
    shape = upsert_shape(schema, cas)
    if shape == "fenced_update" and cas is not None:
        return build_cas_update_sql(schema, data), build_cas_params(schema, data, cas)
    if shape == "cas_upsert":
        return build_cas_upsert_sql(schema, data), build_cas_upsert_params(schema, data, cas)
    return build_insert_sql(schema, data), build_insert_params(schema, data)


def upsert_shape(schema: TableSchema, cas: datetime | None) -> UpsertShape:
    """which of :func:`build_upsert_statement`'s three shapes a schema-registered upsert takes.

    The one choice every SQL store makes the same way, whatever dialect it then writes the statement in.

    :param schema: table schema
    :ptype schema: TableSchema
    :param cas: the fence value the caller read, or ``None``
    :ptype cas: datetime | None
    :return: ``"fenced_update"``, ``"cas_upsert"`` or ``"insert"``
    :rtype: UpsertShape
    """
    cas_declared = schema.cas_column is not None and schema.on_conflict == "update"
    if cas_declared and cas is not None:
        return "fenced_update"
    if cas_declared and getattr(schema, "cas_null_safe", False):
        return "cas_upsert"
    return "insert"
