"""a keyset page past page 1 of a table whose key holds a timestamp, through the L3 rail: the place is bound typed.

Run 20 (2026-12-08): quiet-time cleanup's second page of ``result_snapshots_by_id`` (scope AK, 1,105 versions in the
window, more than a batch) bound its ``source_timestamp`` place as text, ``$8::text::timestamptz``. The rail's broker
turned that ISO text into a datetime (it does not know the placeholder) and its driver refused a datetime for a text
placeholder before the statement was sent, a bare ``DataError`` 22000. Every pass failed there and no table after it
was cleaned.

:class:`_Rail` does to a statement what the rail does: each parameter through 3tears' own ``transport_param`` and the
request's JSON, then the broker's decode (mirrored from the hub), then asyncpg's bind refusal. The statements run on an
in-process DuckDB, so what cleanup removes is the database's answer.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Sequence
from datetime import UTC, date, datetime, timedelta
from typing import Any, cast

import duckdb
import pytest

from threetears.core.backends.arrow_reply import l3_fetch_arrow
from threetears.core.backends.schema_sql import json_default, transport_param
from threetears.core.collections.cleanup_progress import CLEANUP_PROGRESS_TABLE
from threetears.core.collections.owed_holds import OWED_FILES_TABLE
from threetears.core.collections.quiet_cleanup import LoadGate, QuietCleanup
from threetears.core.collections.schema_backed import (
    DATETIMETZ_TYPE,
    INT_TYPE,
    STRING_TYPE,
    Column,
    TableSchema,
    rail_arrow_types,
)
from threetears.core.collections.scope_epochs import WHOLE, EpochSnapshot, ScopeEpochs
from threetears.core.ddl.row_epoch import row_versions
from threetears.core.ddl.run_markers import RUN_MARKERS_TABLE
from threetears.core.keyed import ThreadedDuckDB
from threetears.core.testing.l1_tables import TEST_L1_TABLE
from threetears.interfaces.keyed import Sort, next_past, page_statement

# -- the rail, as the hub decodes a statement's parameters and asyncpg binds them -------------------------------------

#: aibots/hub/broker/read_rows.py ``_ISO_DATETIME_RE``: a scalar string starting so is made a datetime
_HUB_ISO_DATETIME = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}")

#: aibots/hub/broker/read_rows.py ``_ISO_DATE_PREFIX_RE``: a temporal array's element starting so is restored
_HUB_ISO_DATE_PREFIX = re.compile(r"^\d{4}-\d{2}-\d{2}")

#: a placeholder and the type it is first cast to (``$8::text::timestamptz`` declares ``text``; ``$8`` alone, none)
_PLACEHOLDER = re.compile(r"\$(\d{1,5})(?!\d)(?:\s*::\s*([A-Za-z_][A-Za-z_0-9]*(?:\[\])?))?")

_TEXT_TYPES = frozenset({"text", "varchar"})
_TIMESTAMP_TYPES = frozenset({"timestamptz", "timestamp"})


class RefusedBind(Exception):
    """asyncpg's refusal of a parameter for its placeholder's type: ``exceptions.DataError`` (SQLSTATE 22000) raised
    by ``_encode_bind_msg`` before the statement is sent ("invalid input for query argument $8: ... (expected str, got
    datetime)")."""


def _declared(query: str) -> dict[int, str | None]:
    """each placeholder's declared type: the cast its first appearance names, or None (typed by its context)."""
    declared: dict[int, str | None] = {}
    for match in _PLACEHOLDER.finditer(query):
        number = int(match.group(1))
        if number not in declared:
            declared[number] = None if match.group(2) is None else match.group(2).lower()
    return declared


def _hub_decoded(query: str, sent: Sequence[Any]) -> list[Any]:
    """the parameters as the hub binds them, mirroring aibots/hub/broker/read_rows.py ``deserialize_params`` and
    ``deserialize_param`` (READ from hub-wt-load-timeout, 2026-12-08): a placeholder cast to json or jsonb is bound as
    sent; a list cast to an array of timestamps or dates has each ISO element restored (a date under a date array); any
    other scalar string starting ``\\x`` is bytes, and one matching the ISO datetime start is ``datetime.fromisoformat``
    of it (its awareness kept; unchanged when it does not parse), whatever the placeholder's type."""
    declared = _declared(query)
    decoded: list[Any] = []
    for number, value in enumerate(sent, start=1):
        kind = declared.get(number) or ""
        result: Any = value
        if kind in ("json", "jsonb"):
            pass
        elif isinstance(value, list) and kind.removesuffix("[]") in (*_TIMESTAMP_TYPES, "date") and kind.endswith("[]"):
            result = [_restored(element, as_date=kind.startswith("date")) for element in value]
        elif isinstance(value, list):
            result = [bytes.fromhex(e[2:]) if isinstance(e, str) and e.startswith("\\x") else e for e in value]
        elif isinstance(value, str) and value.startswith("\\x"):
            result = bytes.fromhex(value[2:])
        elif isinstance(value, str) and _HUB_ISO_DATETIME.match(value):
            try:
                result = datetime.fromisoformat(value)
            except ValueError:
                result = value
        decoded.append(result)
    return decoded


def _restored(element: Any, *, as_date: bool) -> Any:
    if isinstance(element, str) and _HUB_ISO_DATE_PREFIX.match(element):
        try:
            moment = datetime.fromisoformat(element)
        except ValueError:
            return element
        return moment.date() if as_date else moment
    return element


def _refuse_mismatched(query: str, bound: Sequence[Any]) -> None:
    """asyncpg's encoders: a ``text`` placeholder takes a ``str`` only; a timestamp one a datetime (or a date) only,
    never a ``str``; an array's elements likewise. A placeholder typed by its context is not judged here."""
    for number, kind in _declared(query).items():
        value = bound[number - 1]
        if kind is None or value is None:
            continue
        elements = value if kind.endswith("[]") and isinstance(value, list) else [value]
        base = kind.removesuffix("[]")
        for element in elements:
            if element is None:
                continue
            if base in _TEXT_TYPES and not isinstance(element, str):
                raise RefusedBind(
                    f"invalid input for query argument ${number}: {element!r} (expected str, got "
                    f"{type(element).__name__})"
                )
            if base in _TIMESTAMP_TYPES and not isinstance(element, (datetime, date)):
                raise RefusedBind(
                    f"invalid input for query argument ${number}: {element!r} (expected a datetime.date or "
                    f"datetime.datetime instance, got {type(element).__name__!r})"
                )


def through_the_rail(query: str, params: Sequence[Any]) -> list[Any]:
    """the parameters the database is handed for ``query`` sent over the rail, or :class:`RefusedBind`: each through
    ``transport_param`` and the request's JSON (``NatsProxyL3Backend``'s ``json.dumps(..., default=json_default)``),
    then the hub's decode, then asyncpg's bind."""
    sent = json.loads(json.dumps([transport_param(value) for value in params], default=json_default))
    bound = _hub_decoded(query, sent)
    _refuse_mismatched(query, bound)
    return bound


# -- the statement --------------------------------------------------------------------------------------------------

#: a results table keyed by a timestamp, as reports declares ``result_snapshots_by_id``: its scope not in its key
_SNAPSHOTS = TableSchema(
    name="ts_snapshots",
    primary_key=("office_key", "source_timestamp"),
    columns=[
        Column("office_key", STRING_TYPE),
        Column("source_timestamp", DATETIMETZ_TYPE),
        Column("join_state_code", STRING_TYPE),
        Column("votes", INT_TYPE, nullable=True),
    ],
    row_epoch=row_versions("join_state_code"),
    l1_eviction=TEST_L1_TABLE,
)

#: the table cleaned after it: a pass that stops at the first never reaches this one
_AFTER = TableSchema(
    name="ts_after",
    primary_key=("office_key", "candidate"),
    columns=[
        Column("office_key", STRING_TYPE),
        Column("candidate", STRING_TYPE),
        Column("join_state_code", STRING_TYPE),
        Column("votes", INT_TYPE, nullable=True),
    ],
    row_epoch=row_versions("join_state_code"),
    l1_eviction=TEST_L1_TABLE,
)

_WHEN = datetime(2026, 11, 13, 18, 0, 53, tzinfo=UTC)


def _cleanup_order() -> tuple[Sort, ...]:
    """the order cleanup visits ``_SNAPSHOTS``'s scope in (``QuietCleanup._order``: the epoch, then the key past the
    scope, each cast to its key array type's element); the cleanup test below runs cleanup's own."""
    return (Sort("epoch", cast="bigint"), Sort("office_key", cast="text"), Sort("source_timestamp", cast="timestamptz"))


@pytest.mark.parametrize("yugabyte", [True, False], ids=["yugabyte-legs", "postgres-row"])
@pytest.mark.parametrize(
    "held",
    [_WHEN.isoformat().replace("+00:00", "Z"), _WHEN.isoformat(), _WHEN],
    ids=["rail-arrow-text", "isoformat-text", "datetime"],
)
def test_page_two_binds_the_timestamp_place_typed_and_the_rail_takes_it(yugabyte: bool, held: Any) -> None:
    """Flips if page 2 of a scope binds a timestamp key column's place as text (``$n::text::timestamptz``): the hub
    makes its ISO text a datetime and asyncpg refuses it for the text placeholder (run 20). The place is the last row
    as cleanup reads it: the rail's Arrow page holds the timestamp as text (``...Z``); a direct pool's as a datetime."""
    order = _cleanup_order()
    last = {"epoch": 58871797460959232, "office_key": "gv_AK", "source_timestamp": held}
    past = next_past(order, last)
    sql, params = page_statement(
        "ts_snapshots",
        ("office_key", "source_timestamp", "epoch", "gone"),
        {"join_state_code": "AK"},
        order,
        500,
        past,
        not yugabyte,
        (),
        (),
        None,
        seek_legs=yugabyte,
    )
    # the rail first: on the old statement this is the refusal run 20 met
    bound = through_the_rail(sql, params)
    numbers = [number for number, value in enumerate(params, start=1) if value == _WHEN]
    assert len(numbers) == 1, params
    (number,) = numbers
    assert isinstance(params[number - 1], datetime), params
    assert f"${number}::timestamptz" in sql, sql
    assert f"${number}::text" not in sql, sql
    # the epoch place is still text cast back (no other place changed)
    assert "::text::bigint" in sql, sql
    assert bound[number - 1] == _WHEN


def test_the_rail_double_refuses_the_old_text_place() -> None:
    """The double is no rubber stamp: the statement run 20 sent (the place as text through ``text``) is refused as
    the hub refused it, and a text place the hub leaves alone is not."""
    sql = 'SELECT 1 FROM t WHERE t."source_timestamp" >= $1::text::timestamptz AND t."k" = $2::text'
    with pytest.raises(RefusedBind, match=r"\$1: .*expected str, got datetime"):
        through_the_rail(sql, ["2026-11-13T18:00:53+00:00", "x"])
    assert through_the_rail(sql, ["2026-11-13 18:00:53+00", "x"]) == ["2026-11-13 18:00:53+00", "x"]
    with pytest.raises(RefusedBind, match=r"\$1: .*got 'str'"):
        through_the_rail('SELECT 1 FROM t WHERE t."s" > $1::timestamptz', ["2026-11-13 18:00:53+00"])


# -- quiet-time cleanup, past page 1, then the next table -----------------------------------------------------------

_DDL = f"""
CREATE TABLE ts_snapshots (office_key TEXT, source_timestamp TIMESTAMPTZ, join_state_code TEXT, votes BIGINT,
    epoch BIGINT NOT NULL, gone BOOLEAN NOT NULL DEFAULT false, PRIMARY KEY (office_key, source_timestamp, epoch));
CREATE TABLE ts_after (office_key TEXT, candidate TEXT, join_state_code TEXT, votes BIGINT, epoch BIGINT NOT NULL,
    gone BOOLEAN NOT NULL DEFAULT false, PRIMARY KEY (office_key, candidate, epoch));
CREATE TABLE {RUN_MARKERS_TABLE} (table_name TEXT, scope TEXT, prefix TEXT, epoch BIGINT,
    PRIMARY KEY (table_name, scope, prefix, epoch));
CREATE TABLE {CLEANUP_PROGRESS_TABLE} (table_name TEXT, scope TEXT, cleaned_to BIGINT, PRIMARY KEY (table_name, scope));
CREATE TABLE {OWED_FILES_TABLE} (table_name TEXT, s_min BIGINT, file TEXT, s_max BIGINT,
    PRIMARY KEY (table_name, s_min, file));
"""

_BASE = 1_000_000 << 15


def _at(offset: int) -> int:
    return _BASE + offset


class _Epochs:
    """the scope epochs cleanup listens to: one quiet snapshot."""

    def __init__(self, scopes: tuple[str, ...]) -> None:
        self.snap = EpochSnapshot(
            version=1, writing=None, epochs={WHOLE: 1, **{f"state:{s}": 1 for s in scopes}}, previous={}
        )

    def on_change(self, listener: Callable[[], None]) -> Callable[[], None]:
        return lambda: None

    async def snapshot(self) -> EpochSnapshot:
        return self.snap


class _RailedDuckDB:
    """an L3 reached over the rail: every statement's parameters go :func:`through_the_rail` (refused as the hub's
    driver refuses them), then to DuckDB as the hub binds them; rows answered as the rail answers them (an Arrow read
    goes through ``l3_fetch_arrow``'s dict path, a timestamp as the hub's JSON text)."""

    def __init__(self, conn: Any) -> None:
        self._db = ThreadedDuckDB(conn)
        self.refused: list[str] = []

    async def answers_from_yugabyte(self) -> bool:
        return False

    def _bound(self, query: str, params: Sequence[Any]) -> list[Any]:
        try:
            return through_the_rail(query, params)
        except RefusedBind as exc:
            self.refused.append(str(exc))
            raise

    async def fetch(self, query: str, /, *params: Any) -> list[dict[str, Any]]:
        return await self._db.fetch(query, *self._bound(query, params))

    async def execute(self, query: str, /, *params: Any) -> str:
        return await self._db.execute(query, *self._bound(query, params))


@pytest.fixture
def conn() -> Any:
    db = duckdb.connect()
    # the hub's database session answers in UTC, as the rail's reply then writes it (``...Z``)
    db.execute("SET GLOBAL TimeZone = 'UTC'")
    for statement in _DDL.split(";"):
        if statement.strip():
            db.execute(statement)
    return db


def _rows(conn: Any, table: str) -> set[tuple[Any, ...]]:
    return {tuple(row) for row in conn.execute(f"SELECT office_key, epoch FROM {table}").fetchall()}


async def test_cleanup_pages_a_timestamp_keyed_scope_past_page_one_and_cleans_the_next_table(conn: Any) -> None:
    """Flips if quiet-time cleanup's page 2 of a scope of a table keyed by a timestamp binds its place so the rail
    refuses it (run 20: ``result_snapshots_by_id``, AK, 1,105 versions in the window over a batch of 500; every pass
    failed there and every table after it was never cleaned)."""
    # six keys, two versions each, a batch of two: page 1 visits o0 and o1's older versions, page 2 (past o1's place,
    # its timestamp held as the rail's text) o2 and o3's, and so on; each of the first three pages removes two
    # versions. (A page removing ONE version of a timestamp key binds that key as one bare ISO text, which the hub
    # re-types too: the key batch's bind, not the page's place, and not this test's subject.)
    for index in range(6):
        stamp = _WHEN + timedelta(seconds=index)
        for offset in (10, 50):
            conn.execute(
                "INSERT INTO ts_snapshots VALUES (?, ?, 'AK', 1, ?, false)", [f"o{index}", stamp, _at(offset + index)]
            )
    for offset in (10, 50):
        conn.execute("INSERT INTO ts_after VALUES ('o9', 'a', 'AK', 1, ?, false)", [_at(offset)])
    railed = _RailedDuckDB(conn)
    epochs = _Epochs(("AK",))

    async def window() -> int | None:
        return _at(100)

    cleanup = QuietCleanup(
        railed,
        (_SNAPSHOTS, _AFTER),
        LoadGate(cast(ScopeEpochs, epochs)),
        window,
        scope_prefix="state:",
        batch=2,
    )
    swept = await cleanup.clean()
    assert railed.refused == []
    assert swept.finished
    assert _rows(conn, "ts_snapshots") == {(f"o{index}", _at(50 + index)) for index in range(6)}
    assert _rows(conn, "ts_after") == {("o9", _at(50))}


async def test_the_rails_arrow_page_holds_the_timestamp_as_the_text_the_hub_retypes(conn: Any) -> None:
    """The double answers as the rail does: a page's timestamp key is the hub's JSON text of it (``...Z``), the text
    page 2's place is made of, which the hub's decode makes a datetime again."""
    conn.execute("INSERT INTO ts_snapshots VALUES ('o0', ?, 'AK', 1, 1, false)", [_WHEN])
    types = rail_arrow_types([_SNAPSHOTS.column("office_key"), _SNAPSHOTS.column("source_timestamp")])
    page = await l3_fetch_arrow(
        _RailedDuckDB(conn), "SELECT office_key, source_timestamp FROM ts_snapshots", types=types
    )
    held = page.column("source_timestamp")[0].as_py()
    assert held == "2026-11-13T18:00:53Z"
    assert _hub_decoded("SELECT $1::text", [held]) == [_WHEN]
