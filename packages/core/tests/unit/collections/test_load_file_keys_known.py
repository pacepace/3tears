"""A load's delta file names its rows and never its reach, and the keys reader takes the load's keys from its rows.

Why (reports dev round 1, 2026-12-09): a load from files (``SchemaBackedCollection.load_files``; the hub's
``l3.load_files``) writes, per request, a whole-table epoch record naming the load's reach (a prefix a state) and a
delta file holding the request's rows. The file never names the reach, and must not: clearing a state's prefix would
drop every other run of that state from every reader. The keys reader (``epoch_change.delta_range_keys``) answered
``unnamed_reach`` for every such record, so every browser cut reading the table could not advance and held its
position for good: three loads of ``lsf_projections`` (10,445 rows) froze 565 cuts.

The contract pinned here:

- a load's own file says it is one (``DeltaKeyRows.load``), and a range holding its record is known from its rows,
  through the real writer (``load_files``), on a table that keeps no versions and on a versioned one, and through the
  moved-keys read at night size: one list block, one file, the load's five key rows, no clear;
- a load that drops prefixes from the copy only still names them, as clears, beside its rows;
- a file an older writer saved for a load (no word) is known by its form, and so is a failed load request's file
  confirmed from L3 (its delete markers too, and empty when nothing landed);
- everything truly unknown stays unknown: a whole-table record naming no file, a recreated file of a record whose
  reach it does not name, a keyed commit's file or a file holding a delete marker under a whole-table record, a range
  the log aged out of; and the word is refused on a file that is not a load's own.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

import numpy as np
import pyarrow as pa
import pytest
from threetears.core.backends.protocol import DurableStore, FileLoad, LoadFile, LoadResult
from threetears.core.backends.schema_sql import versioned_write_set
from threetears.core.collections import WRITE_GENERATION, CollectionRegistry
from threetears.core.collections.caller_transaction import save_delta_files
from threetears.core.collections.delta_files import (
    DeltaKeyRows,
    LoadDelta,
    TableDelta,
    build_file_table,
    read_delta_key_rows,
    write_delta_file,
)
from threetears.core.collections.epoch_change import (
    ChangedRow,
    DeltaFileRange,
    delta_file_ranges,
    delta_range_keys,
)
from threetears.core.collections.moved_keys import KeysVerdict, MovedKeys, MovedSource, moved_keys
from threetears.core.collections.schema_backed import (
    DATETIMETZ_TYPE,
    INT_TYPE,
    STRING_TYPE,
    Column,
    TableSchema,
    collection_for_schema,
    rail_arrow_types,
)
from threetears.core.config import DefaultCoreConfig
from threetears.core.ddl.row_epoch import EPOCH_COLUMN, row_versions
from threetears.core.entities.base import BaseEntity
from threetears.core.process_workers import ProcessWorkers
from threetears.core.shared_arrow import SharedArrowPool, SharedArrowStore
from threetears.core.testing.l1_tables import TEST_L1_TABLE

from packages.core.tests.arrow_door_support import RecordingHub, collection_of
from packages.core.tests.unit.collections.moved_keys_world import (
    CUT_RULE,
    INCARNATION,
    MovedLog,
    NIGHT_ROWS,
    NamedAsks,
    RESULT_COLUMNS,
    RESULTS_TABLE,
    SCOPE_COLUMN,
    SCOPES,
    prefixes_said,
    results_commit,
    written_file,
)

#: the results table as the moved-keys world keys it, opting in to delta files: a table that keeps no versions
_RESULTS_SCHEMA: Final = TableSchema(
    name=RESULTS_TABLE,
    primary_key=(SCOPE_COLUMN, "geo_id"),
    columns=list(RESULT_COLUMNS),
    l1_eviction=TEST_L1_TABLE,
    delta_files=True,
)
_RESULTS: Final = MovedSource(
    table=RESULTS_TABLE, key=(SCOPE_COLUMN, "geo_id"), scope_column=SCOPE_COLUMN, cuts=CUT_RULE
)

#: a versioned table that opts in to delta files, as every reports delta-file table is (LSF's among them)
_VERSIONED: Final = TableSchema(
    name="lsf_like",
    primary_key=("office_key", "geo_id"),
    columns=[
        Column("office_key", STRING_TYPE),
        Column("geo_id", STRING_TYPE),
        Column("votes", INT_TYPE, nullable=True),
        Column("date_created", DATETIMETZ_TYPE, immutable=True, nullable=True),
    ],
    row_epoch=row_versions("office_key"),
    l1_eviction=TEST_L1_TABLE,
    delta_files=True,
)

#: the five keys a load writes in VA: the change
_LOADED_GEOS: Final = (900_001, 900_002, 900_003, 900_004, 900_005)


@pytest.fixture
async def pool(tmp_path: Path) -> AsyncIterator[SharedArrowPool]:
    """one worker process over a shared store of its own."""
    store = SharedArrowStore(tmp_path / "shm", max_bytes=1 << 30)
    made = SharedArrowPool(
        store,
        workers=1,
        private_bytes=1 << 30,
        name="load-keys-test",
        preload=("threetears.core.collections.moved_keys",),
    )
    yield made
    await made.close()


@pytest.fixture
async def lists() -> AsyncIterator[ProcessWorkers]:
    """the process workers the durable lists' blocks are read in."""
    made = ProcessWorkers(workers=1, name="load-keys-lists")
    yield made
    await made.close()


@pytest.fixture
def night(tmp_path: Path) -> tuple[MovedLog, Path]:
    """the night's results, a million rows across 51 scopes, committed and on the volume (off the event loop)."""
    root = tmp_path / "delta"
    log = MovedLog()
    rows = [(SCOPES[n % len(SCOPES)], n) for n in range(NIGHT_ROWS)]
    log.commit(RESULTS_TABLE, written_file(root, results_commit(rows), "v1-night"))
    return log, root


class _Source:
    """a direct pool's generation source: keeps each advance's record as the writer names it."""

    def __init__(self) -> None:
        self.records: list[dict[str, Any]] = []

    async def current(self, table_name: str) -> str:
        return f"{INCARNATION}:{len(self.records)}"

    async def advance(self, table_name: str) -> str:
        return f"{INCARNATION}:{len(self.records) + 1}"

    async def advance_with_change(
        self,
        table_name: str,
        rows: Sequence[ChangedRow] | None,
        *,
        keys_unknown: bool = False,
        prefixes: Sequence[dict[str, str]] | None = None,
        delta_file: str | None = None,
        copy_prefixes: Sequence[dict[str, str]] | None = None,
    ) -> str:
        self.records.append(
            {
                "whole_table": rows is None and not keys_unknown,
                "prefixes": [dict(prefix) for prefix in prefixes] if prefixes else None,
                "delta_file": delta_file,
                "copy_prefixes": [dict(prefix) for prefix in copy_prefixes] if copy_prefixes else None,
            }
        )
        return f"{INCARNATION}:{len(self.records)}"


class _LoadingStore(DurableStore):
    """L3 as a load reaches it: each request kept and answered loaded whole; every other way in refused."""

    def __init__(self) -> None:
        self.requests = 0

    async def fetch_one(self, table: str, pk: Any, *, conn: Any = None) -> dict[str, Any] | None:
        raise AssertionError("a load reads no row")

    async def upsert(self, table: str, row: Any, **kwargs: Any) -> int:
        raise AssertionError("a load upserts no row")

    async def delete(self, table: str, pk: Any, *, conn: Any = None) -> None:
        raise AssertionError("a load deletes no row")

    async def scan(self, table: str, filters: Any = None) -> list[dict[str, Any]]:
        raise AssertionError("a load scans nothing")

    async def load_files(self, table: str, files: Sequence[LoadFile], **kwargs: Any) -> LoadResult:
        self.requests += 1
        return LoadResult(
            row_count=sum(file.rows for file in files),
            files=tuple(FileLoad(index=index, rows_loaded=file.rows) for index, file in enumerate(files)),
        )


def _results_collection(root: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Any, _Source]:
    """the results collection on a direct pool whose source keeps each record: the writer's record and file, both
    real."""
    monkeypatch.setenv("THREETEARS_DELTA_FILES_DIR", str(root))

    class _Result(BaseEntity):
        primary_key_field = "geo_id"

    source, registry = _Source(), CollectionRegistry()
    registry.set_generation_source(source)
    base = collection_for_schema(_RESULTS_SCHEMA, entity_class=_Result)
    results = type("_Results", (base,), {"write_generation": WRITE_GENERATION})(registry, DefaultCoreConfig(), None)
    results.l3_pool = _LoadingStore()
    return results, source


def _va_rows(geos: Sequence[int] = _LOADED_GEOS) -> pa.Table:
    return pa.table(
        {
            SCOPE_COLUMN: pa.array(["VA"] * len(geos), pa.string()),
            "geo_id": pa.array(list(geos), pa.int64()),
            "amount": pa.array(np.ones(len(geos), dtype=np.int64)),
        }
    )


async def _load_va(results: Any, delta: LoadDelta) -> None:
    """one load of VA, as an LSF refresh loads a state: its reach the state's prefix."""
    rows = delta.rows[0]
    await results.load_files(
        [LoadFile(url="https://bucket/va.parquet", rows=rows.num_rows)],
        columns=[SCOPE_COLUMN, "geo_id", "amount"],
        prefixes=[{SCOPE_COLUMN: "VA"}],
        delta=delta,
    )


async def _one_range(log: MovedLog, table: str, after: str) -> DeltaFileRange:
    (span,) = await delta_file_ranges(log, {table: (after, log.head())})
    return span


def _read(root: Path, file: str, table: str, state: str) -> DeltaKeyRows:
    return read_delta_key_rows(root / file, state_column=state, table=table)


async def test_a_five_row_load_at_night_size_is_known_from_its_rows_one_block_one_file_five_keys(
    pool: SharedArrowPool,
    lists: ProcessWorkers,
    night: tuple[MovedLog, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Flips if a load's record (whole-table, naming VA's prefix as its reach; its file the rows alone) makes the
    table's keys unknown, which froze 565 cuts on dev, or costs more than the change. Through the real writer
    (``load_files`` saving its file, its direct pool writing its record), then the moved-keys read at night size (a
    million rows across 51 scopes before the cut). The read is by key: the table's durable list from the cut's list
    position (one block), the one file the record names, and its five key rows; VA is never cleared (its other rows
    stay), and the keys are the five loaded."""
    log, root = night
    results, source = _results_collection(root, monkeypatch)
    log.fold(root)
    start = log.at(log.head())
    await _load_va(results, LoadDelta(rows=[_va_rows()]))
    (record,) = source.records
    assert record["whole_table"] and record["prefixes"] == [{SCOPE_COLUMN: "VA"}], "the record names the load's reach"
    token = log.add(RESULTS_TABLE, **{**record, "part": (0, 1)})
    log.fold(root)
    moved: MovedKeys = await moved_keys(
        pool,
        log,
        [_RESULTS],
        {RESULTS_TABLE: start},
        {RESULTS_TABLE: token},
        root,
        list_workers=lists,
        asks=NamedAsks(),
    )
    try:
        table = moved.tables[RESULTS_TABLE]
        assert table.verdict is KeysVerdict.KNOWN, f"the load's keys were not taken from its rows: {table.why}"
        assert table.decided_by is None
        assert moved.files_read == 1 and moved.key_rows_read == len(_LOADED_GEOS), "the load's one file and its rows"
        assert moved.list_blocks_read == 1
        rows = table.of_cut("VA")
        assert rows is not None
        assert rows["geo_id"].to_pylist() == list(_LOADED_GEOS)
        assert table.prefixes is None, "the load's reach is never a clear: VA's other rows stay"
        assert table.reached == token
    finally:
        if moved.segment is not None:
            moved.segment.close()
    read = _read(root, record["delta_file"], RESULTS_TABLE, SCOPE_COLUMN)
    assert read.load and not read.prefixes.num_rows, "the file says it is a load's, and clears nothing"


async def test_a_versioned_tables_load_through_the_real_writer_is_known_and_says_it_is_a_load(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a versioned table's load (its rows each key's whole new version, every column written; LSF's tables
    are versioned) is read as keys unknown under the record the hub writes for it: whole-table, the load's reach."""
    monkeypatch.setenv("THREETEARS_DELTA_FILES_DIR", str(tmp_path))
    collection = collection_of(_VERSIONED)
    collection.l3_pool = RecordingHub(write_arrow=True).proxy()
    given = pa.table({"office_key": ["sn_NC1"], "geo_id": ["00001"], "votes": pa.array([1], pa.int64())})
    handed: list[dict[str, str]] = []
    await collection.load_files(
        [LoadFile(url="https://bucket/nc.parquet", rows=1)],
        columns=["office_key", "geo_id", "votes"],
        delta=LoadDelta(rows=[given]),
        prefixes=[{"office_key": "sn_NC1"}],
        on_commit=lambda files, _generations: handed.append(dict(files)),
        write_version=17,
    )
    [files] = handed
    file = files[_VERSIONED.name]
    log = MovedLog()
    start = log.add(_VERSIONED.name, rows=[ChangedRow(ids=["x", "y"])])
    token = log.add(_VERSIONED.name, whole_table=True, prefixes=[{"office_key": "sn_NC1"}], delta_file=file)
    span = await _one_range(log, _VERSIONED.name, start)
    read = _read(tmp_path, file, _VERSIONED.name, "office_key")
    answer = delta_range_keys(span, {file: read})
    assert (answer.outcome, answer.why, answer.token) == ("known", None, None), f"unknown at {token}"
    assert read.load
    assert read.rows["geo_id"].to_pylist() == ["00001"]


async def test_a_load_that_drops_prefixes_from_the_copy_still_names_them_beside_its_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a load's word that its rows are its whole change replaces the copy-only drops its last file names: the
    file still clears them (after its rows), the record names them beside its reach, and the keys are known."""
    results, source = _results_collection(tmp_path, monkeypatch)
    gone = {SCOPE_COLUMN: "VA", "geo_id": "7"}
    await _load_va(results, LoadDelta(rows=[_va_rows()], copy_only_prefixes=[gone]))
    (record,) = source.records
    assert record["copy_prefixes"] == [gone]
    log = MovedLog()
    start = log.add(RESULTS_TABLE, rows=[ChangedRow(ids=["x"])])
    log.add(RESULTS_TABLE, **record)
    read = _read(tmp_path, record["delta_file"], RESULTS_TABLE, SCOPE_COLUMN)
    assert read.load
    assert prefixes_said(read.prefixes) == (gone,), "the drop is still named, as a clear"
    answer = delta_range_keys(await _one_range(log, RESULTS_TABLE, start), {record["delta_file"]: read})
    assert answer.outcome == "known"


async def _old_writers_load_file(schema: TableSchema, given: pa.Table, constants: dict[str, Any]) -> str:
    """the file a writer built before the word saved for one load request: ``_save_load_delta``'s own steps then (the
    table's delta, the request's rows with the load's constants and the columns its rows write, saved by the one save
    path), the word not set."""
    collection = collection_of(schema)
    delta = collection.table_delta()
    delta.load([given], [given.num_rows], constants, versioned_write_set(schema) or ())
    named = await save_delta_files({schema.name: delta}, version=17, s_max=constants.get(EPOCH_COLUMN))
    return named[schema.name]


@pytest.mark.parametrize("versioned", [False, True])
async def test_a_load_file_an_older_writer_saved_is_known_by_its_form(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, versioned: bool
) -> None:
    """Flips if a load's file saved before the word (dev's and prod's volumes hold them) stays keys unknown: its form is
    a load's alone (no clear, no delete marker, one set of columns written: none, or every column on a versioned
    table), so the stuck cuts advance on their next pass with no data touched."""
    monkeypatch.setenv("THREETEARS_DELTA_FILES_DIR", str(tmp_path))
    if versioned:
        schema, state = _VERSIONED, "office_key"
        given = pa.table(
            {"office_key": ["sn_NC1", "sn_NC1"], "geo_id": ["1", "2"], "votes": pa.array([1, 2], pa.int64())}
        )
        constants: dict[str, Any] = {EPOCH_COLUMN: 5}
        reach = [{"office_key": "sn_NC1"}]
    else:
        schema, state, given, constants, reach = _RESULTS_SCHEMA, SCOPE_COLUMN, _va_rows(), {}, [{SCOPE_COLUMN: "VA"}]
    file = await _old_writers_load_file(schema, given, constants)
    read = _read(tmp_path, file, schema.name, state)
    assert not read.load and read.load_form, "an older writer's load file: no word, a load's form"
    log = MovedLog()
    start = log.add(schema.name, rows=[ChangedRow(ids=["x", "y"])])
    log.add(schema.name, whole_table=True, prefixes=reach, delta_file=file)
    answer = delta_range_keys(await _one_range(log, schema.name, start), {file: read})
    assert (answer.outcome, answer.why) == ("known", None)


def _confirmed(root: Path, write: str, rows: Sequence[tuple[str, int]], deletes: Sequence[tuple[str, int]]) -> str:
    """a failed load request's file as the writer confirms it from L3 (``delta_recreate``): the rows L3 took, a delete
    marker for each key it did not, no clear (the load cleared none), marked confirmed."""
    return written_file(root, results_commit(rows, deletes=deletes), write, confirmed=True)


async def test_a_failed_load_requests_file_confirmed_from_l3_is_known_and_so_is_one_that_landed_nothing(
    tmp_path: Path,
) -> None:
    """Flips if a failed load request's file the writer wrote again from L3 (its record unconfirmed, whole-table, the
    load's reach) is read as keys unknown: its keys are the request's, rows for those that landed and delete markers for
    those that did not. A request that landed nothing is confirmed as an empty file: no key moved, known."""
    log = MovedLog()
    start = log.add(RESULTS_TABLE, rows=[ChangedRow(ids=["x"])])
    reach = [{SCOPE_COLUMN: "VA"}]
    some = _confirmed(tmp_path, "v1-failed", [("VA", 1)], [("VA", 2)])
    none = _confirmed(tmp_path, "v2-nothing", [], [])
    for file in (some, none):
        log.add(RESULTS_TABLE, whole_table=True, prefixes=reach, delta_file=file, delta_file_unconfirmed=True)
    reads = {file: _read(tmp_path, file, RESULTS_TABLE, SCOPE_COLUMN) for file in (some, none)}
    assert all(read.load_form and not read.load for read in reads.values())
    answer = delta_range_keys(await _one_range(log, RESULTS_TABLE, start), reads)
    assert (answer.outcome, answer.why) == ("known", None)


async def test_what_is_truly_unknown_stays_unknown(tmp_path: Path) -> None:
    """Flips if anything whose keys are nowhere a reader can take them reads as known: a whole-table record naming no
    file, a recreated file under a whole-table record whose reach it does not name (rebuilt from a record naming no
    prefix), a keyed commit's file or a file holding a delete marker under a whole-table record (no load's form), or a
    range the log aged out of. Each names the record that decided it."""
    reach = [{SCOPE_COLUMN: "VA"}]
    # a keyed write setting some columns of a row held (an upsert's SET list): never a load's form
    upsert = TableDelta(name=RESULTS_TABLE, types=rail_arrow_types(RESULT_COLUMNS), key=(SCOPE_COLUMN, "geo_id"))
    upsert.arrow(_va_rows((1,)).select([SCOPE_COLUMN, "geo_id", "amount"]), ["amount"])
    keyed = written_file(tmp_path, upsert, "v1-keyed")
    marker = written_file(tmp_path, results_commit([], deletes=[("VA", 1)]), "v2-marker")
    recreated = written_file(tmp_path, results_commit([("VA", 1)]), "v3-again", recreated=True)
    cases = {"none": None, "keyed": keyed, "marker": marker, "recreated": recreated}
    for name, file in cases.items():
        log = MovedLog()
        start = log.add(RESULTS_TABLE, rows=[ChangedRow(ids=["x"])])
        token = log.add(RESULTS_TABLE, whole_table=True, prefixes=reach, delta_file=file)
        reads = {} if file is None else {file: _read(tmp_path, file, RESULTS_TABLE, SCOPE_COLUMN)}
        answer = delta_range_keys(await _one_range(log, RESULTS_TABLE, start), reads)
        want = "no_file" if file is None else "unnamed_reach"
        assert (answer.outcome, answer.why, answer.token) == ("unknown", want, token), name
        assert file is None or not (reads[file].load or reads[file].load_form), name
    log = MovedLog()
    start = log.add(RESULTS_TABLE, rows=[ChangedRow(ids=["x"])])
    log.add(RESULTS_TABLE, whole_table=True, prefixes=reach, delta_file=keyed)
    log.first = 3
    assert delta_range_keys(await _one_range(log, RESULTS_TABLE, start), {}).why == "aged_out"


def test_only_a_load_requests_own_file_takes_the_word(tmp_path: Path) -> None:
    """Flips if a file that is not a load request's own could say its rows are its whole change: one clearing a prefix
    before its rows, holding a keyed write's rows or a delete marker, or made from L3 is refused the word."""
    types = rail_arrow_types(RESULT_COLUMNS)
    key = (SCOPE_COLUMN, "geo_id")
    loaded: tuple[Any, ...] = ("load", [_va_rows()], [len(_LOADED_GEOS)], {}, ())
    made = build_file_table(RESULTS_TABLE, types, key, {}, [], [loaded], "w1", load=True)
    assert made.schema.metadata[b"threetears.delta.load"] == b"1"
    keyed = results_commit([("VA", 1)]).segments()
    with pytest.raises(ValueError, match="only a load request's own file"):
        build_file_table(RESULTS_TABLE, types, key, {}, [], keyed, "w2", load=True)
    with pytest.raises(ValueError, match="only a load request's own file"):
        build_file_table(RESULTS_TABLE, types, key, {}, [{SCOPE_COLUMN: "VA"}], [loaded], "w3", load=True)
    with pytest.raises(ValueError, match="only a load request's own file"):
        build_file_table(RESULTS_TABLE, types, key, {}, [], [loaded], "w4", load=True, from_l3=True)
    at = datetime(2026, 12, 9, tzinfo=UTC)
    with pytest.raises(ValueError, match="only a load request's own file"):
        build_file_table(RESULTS_TABLE, types, key, {}, [], [loaded], "w5", load=True, recreated_at=at)
    plain = TableDelta(name=RESULTS_TABLE, types=types, key=key)
    plain.arrow(_va_rows(), [SCOPE_COLUMN, "geo_id", "amount"])
    assert not _read(tmp_path, write_delta_file(tmp_path, plain, "w6"), RESULTS_TABLE, SCOPE_COLUMN).load
