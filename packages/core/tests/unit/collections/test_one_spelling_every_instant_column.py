"""Every ``timestamptz`` column a copy and its delta files hold, its key's or not, carries one spelling of an instant
whichever path wrote the row; rows already held keep theirs until a write changes their instant.

The fault (cobalt dev, 2026-12-14): ``lsf_projections.data_time`` (outside the key) held 3,408 rows ending ``Z`` and
110,078 with no zone in one cut, every pair the same instant. A warehouse export's rows spelled an instant with no zone,
the rail's and L3's ``...Z``; the copy respelled key columns alone, and a delta file kept each path's text. A file and
its copy then differed by text alone.

The rolling upgrade this holds: a copy or a full an older pod wrote in two spellings is read as it is, and is never
rewritten for its spelling. A held row takes the one spelling when a write changes its instant; written again with
the same instant it keeps its held text and the part's column keeps its token, so a browser fetches nothing again.
"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import AsyncIterator, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

pa = pytest.importorskip("pyarrow")

from packages.core.tests.copy_workers_support import as_the_pool  # noqa: E402
from threetears.core.collections import delta_fold  # noqa: E402
from threetears.core.collections.copy_parts import PartRule  # noqa: E402
from threetears.core.collections.delta_files import (  # noqa: E402
    TableDelta,
    build_file_table,
    read_delta_table,
    write_delta_file,
)
from threetears.core.collections.delta_fold import DeltaFolds, FoldedTable  # noqa: E402
from threetears.core.collections.epoch_change import EpochChange, EpochWalk, walk_by_count  # noqa: E402
from threetears.core.collections.volume_fulls import current_full_manifest, read_full_part  # noqa: E402
from threetears.core.process_workers import ProcessWorkers  # noqa: E402
from threetears.core.testing.delta_copies import NO_COPIES  # noqa: E402
from threetears.core.testing.l1_tables import TEST_L1_TABLE  # noqa: E402
from threetears.core.collections.schema_backed import (  # noqa: E402
    BIGINT_TYPE,
    DATETIMETZ_TYPE,
    STRING_TYPE,
    Column,
    TableSchema,
    rail_arrow_types,
    rail_instant_columns,
)
from threetears.core.collections.shared_copy import ROWS, ChangePage, SharedCopyBackend, held_parts  # noqa: E402
from threetears.core.shared_arrow import COLUMN_TOKENS_KEY, SharedArrowStore  # noqa: E402

_SCHEMA = pa.schema(
    [
        pa.field("state", pa.string()),
        pa.field("geo", pa.int64()),
        pa.field("data_time", pa.string()),
        pa.field("votes", pa.int64()),
    ]
)
_KEY = ("state", "geo")
_RULE = PartRule("feed", _KEY, scope_column="state")
_INSTANTS = {"feed": {"data_time"}}
_ONE = "2026-11-03T23:59:00.000000+00:00"
#: as a warehouse export spells 2026-11-03 23:59 UTC (no zone), and as the rail does
_EXPORT = "2026-11-03T23:59:00"
_RAIL = "2026-11-03T23:59:00Z"


def _rows(times: Sequence[str | None], votes: Sequence[int], geos: Sequence[int] | None = None) -> Any:
    return pa.table(
        {
            "state": ["VA"] * len(times),
            "geo": pa.array(list(geos) if geos is not None else range(1, len(times) + 1), pa.int64()),
            "data_time": pa.array(list(times), pa.string()),
            "votes": pa.array(list(votes), pa.int64()),
        },
        schema=_SCHEMA,
    )


def _part(store: SharedArrowStore) -> tuple[Any, dict[str, str]]:
    """VA's part as the current version holds it, and its column tokens."""
    current = store.current
    assert current is not None
    path = held_parts(store.root, current.name, "feed")["VA"]
    with pa.memory_map(str(path)) as source:
        rows = pa.ipc.open_file(source).read_all()
    tokens: dict[str, str] = json.loads(rows.schema.metadata[COLUMN_TOKENS_KEY])["columns"]
    return rows.select(_SCHEMA.names).sort_by([("geo", "ascending")]), tokens


def _backend(store: SharedArrowStore, *, instants: bool = True) -> SharedCopyBackend:
    return SharedCopyBackend(
        store, {"feed": _SCHEMA}, {"feed": _RULE}, pack_below=0, instants=_INSTANTS if instants else {}
    )


@pytest.fixture
def store(tmp_path: Path) -> SharedArrowStore:
    return SharedArrowStore(tmp_path / "shm", max_bytes=1 << 28)


async def _held_by_an_older_pod(store: SharedArrowStore, times: Sequence[str]) -> None:
    """the copy as a pod that respelled no column outside the key left it: each row in the text its path gave it."""
    older = _backend(store, instants=False)
    try:
        await older.apply([ChangePage(ROWS, "feed", _rows(times, [10] * len(times)))])
    finally:
        await older.close()


# -- the copy ------------------------------------------------------------------------------------------------------


async def test_a_column_outside_the_key_is_held_in_one_spelling_whichever_path_wrote_it(
    store: SharedArrowStore,
) -> None:
    backend = _backend(store)
    try:
        await backend.apply(
            [
                ChangePage(ROWS, "feed", _rows([_EXPORT, _RAIL], [1, 2])),
                ChangePage(
                    ROWS, "feed", _rows(["2026-11-03T23:59:00+00:00", "2026-11-03T23:59:00.123456Z"], [3, 4], [3, 4])
                ),
                ChangePage(ROWS, "feed", _rows([None], [5], [5])),
            ]
        )
        rows, _ = await asyncio.to_thread(_part, store)
    finally:
        await backend.close()
    assert rows.column("data_time").to_pylist() == [_ONE, _ONE, _ONE, "2026-11-03T23:59:00.123456+00:00", None]


async def test_a_text_that_is_no_instant_fails_the_change_loudly(store: SharedArrowStore) -> None:
    backend = _backend(store)
    try:
        with pytest.raises(ValueError, match="data_time"):
            await backend.apply([ChangePage(ROWS, "feed", _rows(["yesterday"], [1]))])
    finally:
        await backend.close()


async def test_a_row_written_again_with_its_instant_unchanged_keeps_its_held_text_and_token(
    store: SharedArrowStore,
) -> None:
    """an older pod's copy: one row with no zone, one ``Z``. The rail writes both again, same instants, new votes"""
    await _held_by_an_older_pod(store, [_EXPORT, _RAIL, _EXPORT])
    before, tokens = await asyncio.to_thread(_part, store)
    backend = _backend(store)
    try:
        await backend.apply([ChangePage(ROWS, "feed", _rows([_RAIL, _EXPORT], [11, 12]))])
        after, moved = await asyncio.to_thread(_part, store)
    finally:
        await backend.close()
    assert after.column("data_time").equals(before.column("data_time")), "no row's text changed for its spelling"
    assert after.column("votes").to_pylist() == [11, 12, 10]
    assert moved["data_time"] == tokens["data_time"], "the column whose instants did not change keeps its token"
    assert moved["votes"] != tokens["votes"]


async def test_a_row_whose_instant_changes_takes_the_one_spelling_and_the_rest_stay_as_held(
    store: SharedArrowStore,
) -> None:
    await _held_by_an_older_pod(store, [_EXPORT, _RAIL, _EXPORT])
    backend = _backend(store)
    try:
        await backend.apply([ChangePage(ROWS, "feed", _rows(["2026-11-04T00:00:00", _RAIL], [11, 12]))])
        after, _ = await asyncio.to_thread(_part, store)
    finally:
        await backend.close()
    assert after.column("data_time").to_pylist() == ["2026-11-04T00:00:00.000000+00:00", _RAIL, _EXPORT], (
        "the changed instant in the one spelling; the unchanged rows, and the row not written, as held"
    )


async def test_a_whole_change_of_the_same_instants_keeps_the_held_column_and_its_token(
    store: SharedArrowStore,
) -> None:
    """a reload (a whole change) of rows the older pod held, every instant the same, spelled as the rail does"""
    await _held_by_an_older_pod(store, [_EXPORT, _RAIL, "2026-11-03T23:59:00.25"])
    before, tokens = await asyncio.to_thread(_part, store)
    backend = _backend(store)
    try:
        await backend.apply(
            [ChangePage(ROWS, "feed", _rows([_RAIL, _RAIL, "2026-11-03T23:59:00.250000Z"], [10, 10, 10]))],
            whole={"feed"},
        )
        after, moved = await asyncio.to_thread(_part, store)
    finally:
        await backend.close()
    assert after.equals(before), "a reload whose instants did not change writes the held rows back as they were"
    assert moved == tokens, "no column token moves: nothing a browser holds is fetched again"


# -- delta files ---------------------------------------------------------------------------------------------------

_COLUMNS = (
    Column("office", STRING_TYPE),
    Column("taken_at", DATETIMETZ_TYPE),
    Column("data_time", DATETIMETZ_TYPE),
    Column("payload", STRING_TYPE),
    Column("date_created", DATETIMETZ_TYPE),
)
_DELTA_KEY = ("office", "taken_at")


def _delta() -> TableDelta:
    return TableDelta(
        name="snaps", types=rail_arrow_types(_COLUMNS), key=_DELTA_KEY, instants=rail_instant_columns(_COLUMNS)
    )


def test_the_instants_a_delta_file_holds_are_its_text_timestamptz_columns() -> None:
    assert rail_instant_columns(_COLUMNS) == frozenset({"taken_at", "data_time"}), (
        "a date_ column is an instant in Arrow, never text"
    )


def test_a_delta_file_holds_every_path_s_instants_in_one_spelling() -> None:
    """a write's dict rows (a datetime the rail spells ``Z``), an Arrow write and a warehouse load (no zone), and a
    delete of a key named by a datetime: every instant, key and not, rows and markers, in the one spelling"""
    delta = _delta()
    at = datetime(2026, 11, 3, 23, 59, 0, 123456, tzinfo=UTC)
    delta.rows([{"office": "P", "taken_at": at, "data_time": at, "payload": "rail"}], ["payload"])
    delta.arrow(
        pa.table(
            {
                "office": ["S"],
                "taken_at": [_EXPORT],
                "data_time": ["2026-11-03 18:59:00-05"],
                "payload": ["arrow"],
            }
        ),
        ["payload"],
    )
    delta.load([pa.table({"office": ["H"], "taken_at": [_EXPORT], "data_time": [_EXPORT]})], [1], {"payload": "x"})
    delta.deletes([("G", datetime(2026, 11, 3, 23, 59, tzinfo=UTC))])
    table = delta.table("w1")
    by_office = {row["office"]: row for row in table.select(["office", "taken_at", "data_time"]).to_pylist()}
    assert by_office == {
        "P": {
            "office": "P",
            "taken_at": "2026-11-03T23:59:00.123456+00:00",
            "data_time": "2026-11-03T23:59:00.123456+00:00",
        },
        "S": {"office": "S", "taken_at": _ONE, "data_time": _ONE},
        "H": {"office": "H", "taken_at": _ONE, "data_time": _ONE},
        "G": {"office": "G", "taken_at": _ONE, "data_time": None},
    }
    assert table.num_rows == 4, "one row a row written and a marker a key deleted: respelling adds none"


def test_a_delta_file_refuses_a_text_that_is_no_instant() -> None:
    delta = _delta()
    delta.arrow(
        pa.table({"office": ["S"], "taken_at": [_EXPORT], "data_time": ["soon"], "payload": ["arrow"]}), ["payload"]
    )
    with pytest.raises(ValueError, match="data_time"):
        delta.table("w1")


def test_a_file_built_with_no_instants_keeps_each_text_as_handed() -> None:
    """a caller naming no instants (an older plan) builds the file as a file was built before"""
    types = rail_arrow_types(_COLUMNS)
    rows = pa.table({"office": ["S"], "taken_at": [_EXPORT], "data_time": [_RAIL], "payload": ["p"]})
    table = build_file_table("snaps", types, _DELTA_KEY, {}, [], [("arrow", rows, ["payload"])], "w1")
    assert table.select(["taken_at", "data_time"]).to_pylist() == [{"taken_at": _EXPORT, "data_time": _RAIL}]


def test_a_recovery_file_made_of_l3_s_rows_holds_their_instants_in_one_spelling(tmp_path: Path) -> None:
    """the writer's recovery reads a leftover file's keys' rows from L3 (each instant ``...Z``, or Postgres' text) and
    writes them as one delta file: its instants, key and not, are in the one spelling a write's file holds"""
    columns = [column for column in _COLUMNS if column.name != "date_created"]
    table = FoldedTable.of(TableSchema(name="snaps", primary_key=_DELTA_KEY, columns=columns, delta_files=True))
    left = TableDelta(name="snaps", types=rail_arrow_types(columns), key=_DELTA_KEY)
    left.rows([{"office": "P", "taken_at": _RAIL, "data_time": _EXPORT, "payload": "a"}], ["payload"])
    leftover = write_delta_file(tmp_path, left, "w1")
    as_the_pool(
        delta_fold.recovery_reach_job,
        str(tmp_path),
        table.plain(),
        table.kinds,
        None,
        (leftover,),
        (),
        "work.reach.arrow",
        "work.keys.arrow",
        100,
    )
    pages = pa.table({"office": ["P"], "taken_at": ["2026-11-03 23:59:00+00"], "data_time": [_RAIL], "payload": ["b"]})
    with pa.OSFile(str(tmp_path / "work.pages.arrow"), "wb") as sink, pa.ipc.new_file(sink, pages.schema) as writer:
        writer.write_table(pages)
    file, rows, _ = as_the_pool(
        delta_fold.recovery_delta_job,
        str(tmp_path),
        table.plain(),
        table.kinds,
        None,
        "work.reach.arrow",
        ("work.pages.arrow",),
        (),
        (),
        False,
        7,
    )
    recovered = read_delta_table(tmp_path / file, table="snaps")
    assert rows == 1
    assert recovered.rows.select(["taken_at", "data_time"]).to_pylist() == [{"taken_at": _ONE, "data_time": _ONE}]


# -- a full rebuilt from L3 ----------------------------------------------------------------------------------------


class _L3:
    """L3 answering each table's rows as a direct pool does (a ``datetime`` an instant), whatever the read asks."""

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows

    async def fetch(self, sql: str, *params: Any) -> list[dict[str, Any]]:
        if sql.startswith("SELECT version()"):
            return [{"v": "PostgreSQL 16.4"}]
        assert re.search(r'FROM "?feed"?', sql), sql
        return sorted(self.rows, key=lambda row: (row["state"], row["geo"]))


class _Tokens:
    """each table's current write generation, as a writer's start reads it."""

    async def current(self, table_name: str) -> str:
        return "inc:7"

    async def advance(self, table_name: str) -> str | None:
        raise AssertionError("a rebuild advances nothing")


class _NoLog:
    """an epoch log holding no record."""

    async def change(self, table_name: str, token: str) -> EpochChange | None:
        return None

    async def changes_after(self, table_name: str, after: str, upto: str) -> EpochWalk:
        return await walk_by_count(self, table_name, after, upto)


@pytest.fixture
async def workers() -> AsyncIterator[ProcessWorkers]:
    made = ProcessWorkers(workers=1, name="test one spelling rebuild")
    try:
        yield made
    finally:
        await made.close()


async def test_a_full_rebuilt_from_l3_holds_its_instants_in_one_spelling(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """a writer finding no full reads the table from L3 whole (each instant ``...Z``, a fraction kept): the full's
    parts hold the one spelling a delta file's rows do, so a copy loading them as they are holds it too"""
    schema = TableSchema(
        name="feed",
        primary_key=_KEY,
        columns=[
            Column("state", STRING_TYPE),
            Column("geo", BIGINT_TYPE),
            Column("data_time", DATETIMETZ_TYPE, nullable=True),
            Column("votes", BIGINT_TYPE, nullable=True),
        ],
        l1_eviction=TEST_L1_TABLE,
        delta_files=True,
    )
    rows = [
        {"state": "VA", "geo": 1, "data_time": datetime(2026, 11, 3, 23, 59, tzinfo=UTC), "votes": 1},
        {"state": "VA", "geo": 2, "data_time": datetime(2026, 11, 3, 23, 59, 0, 250000, tzinfo=UTC), "votes": 2},
        {"state": "VA", "geo": 3, "data_time": None, "votes": 3},
    ]
    folds = DeltaFolds(
        tmp_path,
        [FoldedTable.of(schema, scope=("state", "state:"))],
        retention="delete",
        copies=NO_COPIES,
        workers=workers,
    )
    try:
        assert await folds.start(_L3(rows), _Tokens(), changes=_NoLog(), version=3) == ("feed",)
        manifest = current_full_manifest(tmp_path)
        assert manifest is not None
        (part,) = manifest.tables["feed"].parts
        held = read_full_part(tmp_path, part)
    finally:
        await folds.close()
    assert held.sort_by([("geo", "ascending")]).column("data_time").to_pylist() == [
        _ONE,
        "2026-11-03T23:59:00.250000+00:00",
        None,
    ]
