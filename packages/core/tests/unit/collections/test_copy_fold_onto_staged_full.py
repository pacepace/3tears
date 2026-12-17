"""a table's changes heard after its full fold onto that full, staged and not yet applied, read by key.

The owner's ruling of 2026-12-14 (``diagnosis-label-over-two-moments-2026-12-14.md``, decision 1): a reload lands in
the one version that moves its scopes' label, with the changes its table heard after the full (its kept changes)
applied onto the full before it is shown. Merged onto the copy's rows from before the full, those changes would keep
columns and row epochs the full replaced. So while a table's full is staged and not yet applied
(``CopyFollower.fold_onto_staged_full``), a merge's held rows of that table are the full's, read by key off its stage; the
merge's own rules (newer wins by row epoch, a write keeps every column it left out, a delete removes the held row)
then apply onto the full as they apply onto the copy.

Both backends: the in-process DuckDB (the full a stage table, read by a semi join of its key columns,
``DuckDBBackend.stage_rows_of_keys``) and the copy's worker backend (the full the reload's staged parts in the store,
read in the merge's worker by binary search, ``SharedCopyStages.staged_full_parts``).

The landing that applies the full and the folded keys in one version is built after this; here a pass applies the
folded keys onto the copy, so the rows of the kept keys show what the fold made of them. The registry, the follower,
the delta files and the merge are the real ones; L3, the log and the writer's record are small fakes of their own.
"""

from __future__ import annotations

import asyncio
import logging
import math
import time
from collections.abc import Callable, Iterator, Sequence
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest

pa = pytest.importorskip("pyarrow")
duckdb = pytest.importorskip("duckdb")

from sqlalchemy import BigInteger, Column as SaColumn, DateTime, MetaData, String, Table  # noqa: E402
from threetears.core.cache.duckdb import STAGE_PREFIX, DuckDBBackend, StagedChange  # noqa: E402
from threetears.core.cache.duckdb_binds import run_bound  # noqa: E402
import threetears.core.collections.copy_follower as copy_follower  # noqa: E402
from threetears.core.collections import CollectionRegistry  # noqa: E402
from threetears.core.collections.copy_follower import CopyFollower, FollowedTable, is_reload_stage  # noqa: E402
from threetears.core.collections.copy_key_work import from_ipc, ipc_bytes, staged_prefix_rows_job  # noqa: E402
from threetears.core.collections.copy_queries import CopyQueries  # noqa: E402
from threetears.core.collections.copy_reads import lookup_casts  # noqa: E402
from threetears.core.collections.copy_parts import PartRule  # noqa: E402
from threetears.core.collections.delta_files import TableDelta, write_delta_file  # noqa: E402
from threetears.core.collections.epoch_change import ChangedRow, EpochChange, EpochWalk, walk_by_count  # noqa: E402
from threetears.core.collections.schema_backed import (  # noqa: E402
    BIGINT_TYPE,
    DATETIMETZ_TYPE,
    STRING_TYPE,
    Column,
    rail_arrow_types,
)
from threetears.core.testing.l1_tables import L1_EVICTION_INFO, TEST_L1_TABLE  # noqa: E402
from threetears.core.testing.published_copy import PublishedCopy, SharedCopy, copy_rows  # noqa: E402
from packages.core.tests.copy_workers_support import COPY_WORKERS  # noqa: E402

_TABLE = "results"
_KEY = ("state", "geo_id")
#: the table as every reports delta-file table holds it: its rows' L3 row epoch among its columns, what a merge
#: compares a file row with its held row by
_STAMPED_COLUMNS = (
    Column(name="state", column_type=STRING_TYPE),
    Column(name="geo_id", column_type=BIGINT_TYPE),
    Column(name="votes", column_type=BIGINT_TYPE),
    Column(name="note", column_type=STRING_TYPE),
    Column(name="date_created", column_type=DATETIMETZ_TYPE),
    Column(name="epoch", column_type=BIGINT_TYPE),
)
_STAMPED_TYPES = rail_arrow_types(_STAMPED_COLUMNS)
#: when the copy's warmed rows were first inserted
_BORN = datetime(2026, 11, 3, 21, 45, tzinfo=UTC)

#: the full's rows were first inserted here: a row merged onto the full keeps it, one merged onto the copy's row
#: keeps the copy's (:data:`_BORN`)
_FULL_BORN = datetime(2026, 11, 2, 8, 0, tzinfo=UTC)
#: the row epoch of the full's rows, and of one row of it newer than every kept change
_FULL_EPOCH = 50
_FULL_NEWER = 500
#: the row epoch of the kept changes: after the full's rows, before its newer one
_KEPT_EPOCH = 100
#: the full's stage, named as a reload from the volume names its own
_STAGE = f"{STAGE_PREFIX}{_TABLE}__full"
assert is_reload_stage(_STAGE)
_SCHEMA = pa.schema(list(_STAMPED_TYPES.items()))
_STATES = ("VA", "IL")
_COLUMNS = ("state", "geo_id", "votes", "note", "date_created", "epoch")
#: each test runs over both backends
_BACKENDS = pytest.mark.parametrize("shared", [False, True], ids=["duckdb", "worker_backend"])

_OPENED: list[Callable[[], None]] = []


@pytest.fixture(autouse=True)
def _close_what_the_test_opened() -> Iterator[None]:
    """close every DuckDB the test opened (each runs a worker thread a core)."""
    yield
    while _OPENED:
        _OPENED.pop()()
    COPY_WORKERS.jobs.clear()


@pytest.fixture(autouse=True)
def _volume(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """the shared volume the delta files are saved on and read off."""
    monkeypatch.setenv("THREETEARS_DELTA_FILES_DIR", str(tmp_path))
    return tmp_path


def _metadata() -> MetaData:
    metadata = MetaData()
    Table(
        _TABLE,
        metadata,
        SaColumn("state", String(8), primary_key=True),
        SaColumn("geo_id", BigInteger, primary_key=True),
        SaColumn("votes", BigInteger),
        SaColumn("note", String(32)),
        SaColumn("date_created", DateTime(timezone=True)),
        SaColumn("epoch", BigInteger),
        info={L1_EVICTION_INFO: TEST_L1_TABLE},
    )
    return metadata


def _dict_rows(result: Any) -> list[dict[str, Any]]:
    names = [d[0] for d in result.description]
    return [dict(zip(names, row, strict=True)) for row in result.fetchall()]


class _L3:
    """L3 as a DuckDB answering ``fetch`` (the warm's read alone), counting every statement after the warm."""

    def __init__(self) -> None:
        self.db = duckdb.connect(":memory:")
        _OPENED.append(self.db.close)
        self.db.execute("SET TimeZone = 'UTC'")
        self.db.execute(
            f"CREATE TABLE {_TABLE} (state VARCHAR, geo_id BIGINT, votes BIGINT, note VARCHAR, "
            "date_created TIMESTAMPTZ, epoch BIGINT DEFAULT 1, PRIMARY KEY (state, geo_id))"
        )
        self.statements = 0

    def insert(self, rows: Sequence[dict[str, Any]]) -> None:
        # one statement over the rows as Arrow (a statement a row held the loop past the loop-stall guard's limit)
        put = pa.Table.from_pylist(
            [{name: row[name] for name in ("state", "geo_id", "votes", "note", "date_created")} for row in rows],
            schema=pa.schema(
                [
                    ("state", pa.string()),
                    ("geo_id", pa.int64()),
                    ("votes", pa.int64()),
                    ("note", pa.string()),
                    ("date_created", pa.timestamp("us", tz="UTC")),
                ]
            ),
        )
        self.db.register("_put", put)
        try:
            self.db.execute(
                f"INSERT INTO {_TABLE} (state, geo_id, votes, note, date_created) SELECT * FROM _put"  # noqa: S608
            )
        finally:
            self.db.unregister("_put")

    async def fetch(self, sql: str, *params: Any) -> list[dict[str, Any]]:
        rows = await asyncio.to_thread(run_bound, self.db.cursor(), sql, params, _dict_rows)
        if not sql.startswith("SELECT version()"):
            self.statements += 1
        return rows


class _Log:
    """the table's write generation and its change records, each naming its commit's delta file."""

    def __init__(self) -> None:
        self.count = 0
        self.records: dict[str, EpochChange] = {}

    async def current(self, table: str) -> str:
        return f"inc:{self.count}"

    def commit(self, keys: Sequence[tuple[str, int]], delta_file: str | None = None) -> str:
        self.count += 1
        token = f"inc:{self.count}"
        self.records[token] = EpochChange(
            table=_TABLE, token=token, rows=[ChangedRow(ids=[s, str(g)]) for s, g in keys], delta_file=delta_file
        )
        return token

    async def change(self, table_name: str, token: str) -> EpochChange | None:
        return self.records.get(token)

    async def changes_after(self, table_name: str, after: str, upto: str) -> EpochWalk:
        return await walk_by_count(self, table_name, after, upto)


class _Scopes:
    """the writer's record, settled: each scope's epoch."""

    def __init__(self) -> None:
        self.version = 1
        self.epochs: dict[str, int] = {"state:VA": 1, "state:IL": 1}

    async def settled(self) -> Any:
        return SimpleNamespace(version=self.version, epochs=dict(self.epochs), pending=frozenset())

    def commit(self, *scopes: str) -> None:
        self.version += 1
        for scope in scopes:
            self.epochs[scope] = self.version


def _row(state: str, geo_id: int, votes: int, note: str | None = "first", born: datetime = _BORN) -> dict[str, Any]:
    return {"state": state, "geo_id": geo_id, "votes": votes, "note": note, "date_created": born}


def _save(volume: Path, write: str, rows: list[dict[str, Any]], written: list[str]) -> str:
    """a commit's delta file of ``rows``, its write set ``written``, each row carrying its row epoch."""
    delta = TableDelta(name=_TABLE, types=_STAMPED_TYPES, key=_KEY)
    delta.rows(rows, written)
    return write_delta_file(volume, delta, write)


class _StageReads:
    """each read of the staged full by key: the keys asked, the rows answered, its seconds."""

    def __init__(self) -> None:
        self.asked: list[int] = []
        self.answered: list[int] = []
        self.seconds: list[float] = []
        self.keys: list[Any] = []


class _PassLines(logging.Handler):
    """each pass line's ``stage_sources.held_read``: the parts the merge's worker searched for the held rows, the rows
    it probed, and the parts it probed whole for not saying their order."""

    def __init__(self) -> None:
        super().__init__(logging.INFO)
        self.held_reads: list[dict[str, int]] = []

    def emit(self, record: logging.LogRecord) -> None:
        if record.getMessage() == "copy follower pass applied":
            data = getattr(record, "extra_data", None) or {}
            self.held_reads.append(dict(data["stage_sources"]["held_read"]))


class _World:
    """the copy (the in-process DuckDB published as shared Arrow, or the copy's worker backend), warmed with VA and IL
    0..4 at row epoch 1, and its follower; every read of the staged full and every keyed read of the copy's rows of
    the table counted, and each pass line's held read kept."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *, shared: bool) -> None:
        self.l3, self.log, self.lock = _L3(), _Log(), _Scopes()
        followed = FollowedTable(
            name=_TABLE, key=_KEY, columns=_STAMPED_COLUMNS, scope=("state", "state:"), delta_files=True
        )
        registry = CollectionRegistry()
        registry.follow_generation(_TABLE)
        self.shared: SharedCopy | None = None
        self.backend: DuckDBBackend | None = None
        self.published: Any
        if shared:
            # a part a state, as a pod's copy cuts the table by its declared scope
            self.shared = SharedCopy([followed])
            self.published = self.shared.copy
            queries = self.shared.queries
        else:
            self.backend = DuckDBBackend()
            _OPENED.append(self.backend.reset)
            self.backend.initialize(_metadata())
            self.published = PublishedCopy(self.backend, rules={_TABLE: PartRule(_TABLE, _KEY)})
            queries = self.published.queries
        self.follower = CopyFollower(
            registry,
            [followed],
            self.published,
            self.l3,
            settled=self.lock.settled,
            generation=self.log.current,
            changes=self.log,
            page_size=50,
            stamp_table="scope_epochs",
            drift_workers=COPY_WORKERS,
            queries=queries,
        )
        self.follower.register()
        self.lines = _PassLines()
        logger = logging.getLogger(copy_follower.__name__)
        logger.addHandler(self.lines)
        level = logger.level
        logger.setLevel(logging.INFO)

        def unhooked() -> None:
            logger.removeHandler(self.lines)
            logger.setLevel(level)

        _OPENED.append(unhooked)
        self.reads = _StageReads()
        self.copy_reads = 0
        self.parts_asked = 0
        staged = getattr(self.published, "stage_rows_of_keys", None)
        handed = getattr(self.published, "staged_full_parts", None)

        async def staged_full_parts(stage: str, table: str, values: Any = None) -> Any:
            assert handed is not None
            self.parts_asked += 1
            return await handed(stage, table, values)

        # raising=False: on a copy with no such read the spy is never called, and the test fails on what it holds.
        # Each backend's own read alone is spied on: a spy names a read the follower then takes the backend to have
        if shared:
            monkeypatch.setattr(self.published, "staged_full_parts", staged_full_parts, raising=False)

        def stage_read(stage: str, table: str, columns: Any, keys: Any, out: Any) -> Any:
            assert staged is not None
            began = time.perf_counter()
            rows = staged(stage, table, columns, keys, out)
            self.reads.seconds.append(time.perf_counter() - began)
            self.reads.asked.append(keys.num_rows)
            self.reads.answered.append(rows.num_rows)
            self.reads.keys.append(keys)
            return rows

        if not shared:
            monkeypatch.setattr(self.published, "stage_rows_of_keys", stage_read, raising=False)
        looked = CopyQueries.lookup

        async def lookup(queries: CopyQueries, table: str, keys: Any, key: Sequence[str], **kwargs: Any) -> Any:
            # every keyed read of the copy's own rows goes through its query pool's lookup
            if table == _TABLE:
                self.copy_reads += 1
            return await looked(queries, table, keys, key, **kwargs)

        monkeypatch.setattr(CopyQueries, "lookup", lookup)

    async def warmed(self) -> None:
        if self.shared is not None:
            await self.shared.started()
        rows = [_row(state, i, 10 + i) for state in _STATES for i in range(5)]
        self.l3.insert(rows)
        self.log.commit([(row["state"], row["geo_id"]) for row in rows])
        await self.follower.warm()
        assert await self.follower.catch_up()
        self.l3.statements = 0
        self.copy_reads = 0
        self.lines.held_reads.clear()

    async def full_staged(self, rows: Any) -> None:
        """the full's rows staged beside the copy as a reload stages them, and the table's merges switched onto it."""
        await asyncio.to_thread(self.published.stage_rows, _STAGE, _TABLE, rows, _KEY)
        if self.shared is not None:
            # the worker backend's reload: its full cut into the store's parts in the reload worker, held unpublished
            whole = StagedChange(table=_TABLE, key=_KEY, rows=_STAGE, whole=True, whole_kind="recovery")
            await self.published.prepare_staged([whole])
        self.follower.fold_onto_staged_full(_TABLE, _STAGE)

    def kept(self, write: str, rows: list[dict[str, Any]], written: list[str], volume: Path) -> None:
        """a change of the table heard after its full: its file, its record, its scopes' commit."""
        name = _save(volume, write, rows, written)
        self.log.commit([(row["state"], row["geo_id"]) for row in rows], delta_file=name)
        self.lock.commit(*{f"state:{row['state']}" for row in rows})

    def deleted(self, write: str, keys: list[tuple[str, int]], epoch: int, volume: Path) -> None:
        """a stamped delete of ``keys`` at ``epoch``, heard after the full."""
        delta = TableDelta(name=_TABLE, types=_STAMPED_TYPES, key=_KEY, stamps=True)
        delta.deletes(keys, epoch=epoch)
        self.log.commit(keys, delta_file=write_delta_file(volume, delta, write))
        self.lock.commit(*{f"state:{state}" for state, _ in keys})

    def held(self) -> dict[tuple[str, int], tuple[Any, ...]]:
        """each key the copy holds: its votes, note, date_created (an instant) and row epoch."""
        if self.shared is not None:
            found = copy_rows(self.shared.store, _TABLE, _COLUMNS)
        else:
            assert self.backend is not None
            with self.backend.read_snapshot() as cursor:
                found = cursor.execute(f"SELECT {', '.join(_COLUMNS)} FROM {_TABLE}").fetchall()  # noqa: S608
        return {(s, g): (v, n, _instant(d), e) for s, g, v, n, d, e in found}

    async def close(self) -> None:
        self.follower.stop()
        if self.shared is not None:
            await self.shared.close()


def _instant(value: Any) -> datetime | None:
    if value is None:
        return None
    return (datetime.fromisoformat(value) if isinstance(value, str) else value).astimezone(UTC)


def _full(rows: list[tuple[str, int, int, int]]) -> Any:
    """the full's rows (state, geo_id, votes, row epoch), each noted ``full`` and born at :data:`_FULL_BORN`."""
    return pa.table(
        {
            "state": pa.array([r[0] for r in rows], pa.string()),
            "geo_id": pa.array([r[1] for r in rows], pa.int64()),
            "votes": pa.array([r[2] for r in rows], pa.int64()),
            "note": pa.array(["full"] * len(rows), pa.string()),
            "date_created": pa.array([_FULL_BORN.isoformat()] * len(rows), pa.string()),
            "epoch": pa.array([r[3] for r in rows], pa.int64()),
        },
        schema=_SCHEMA,
    )


def _night_full(count: int) -> Any:
    """``count`` rows of the full over VA and IL, in random order (the order a full's parts are staged in is the
    state's, never the key's), each at :data:`_FULL_EPOCH`. Arrow throughout, no Python row."""
    order = np.random.default_rng(14).permutation(count)
    geo = order // 2
    return pa.table(
        {
            "state": pa.array(np.where(order % 2 == 0, "VA", "IL"), pa.string()),
            "geo_id": pa.array(geo, pa.int64()),
            "votes": pa.array(geo + 1, pa.int64()),
            "note": pa.repeat(pa.scalar("full", pa.string()), count),
            "date_created": pa.repeat(pa.scalar(_FULL_BORN.isoformat(), pa.string()), count),
            "epoch": pa.array(np.full(count, _FULL_EPOCH), pa.int64()),
        },
        schema=_SCHEMA,
    )


#: the night's staged full: 2,000,000 rows, the size the owner's decision measured the stage's keyed read at
_NIGHT_ROWS = 2_000_000
#: the kept keys folded onto it
_KEPT_KEYS = 5


@_BACKENDS
async def test_the_fold_of_a_few_kept_keys_onto_a_night_size_staged_full_brings_only_their_rows_to_arrow(
    _volume: Path, monkeypatch: pytest.MonkeyPatch, shared: bool
) -> None:
    """Change cost of the fold, at night size: a staged full of 2,000,000 rows and 5 keys its table heard after it.
    The pass reads the full once, by those keys, and only their rows reach Arrow; it reads none of the copy's own
    rows of them, and never the full whole. Each kept key ends as its change merged onto the full's row.

    In-process: one read of the stage by the 5 keys, 5 rows answered. Worker backend: the full's staged parts handed
    to the merge once; its worker searches VA's part alone (of VA's and IL's, 1,000,000 rows each), by binary search,
    each key at most ``ceil(log2(rows + 1)) + 1`` rows probed, no part probed whole.

    Flips if the merge's held rows come from the copy's rows from before the full (the fold reads nothing of the
    full), or the full is read whole or more than once (rows past the keys reach Arrow)."""
    world = _World(monkeypatch, shared=shared)
    await world.warmed()
    await world.full_staged(await asyncio.to_thread(_night_full, _NIGHT_ROWS))
    # votes alone, after the full: each keeps the full's note and date_created
    world.kept(
        "w1",
        [{**_row("VA", i, 1_000 + i, None), "epoch": _KEPT_EPOCH} for i in range(_KEPT_KEYS)],
        ["state", "geo_id", "votes"],
        _volume,
    )
    assert await world.follower.catch_up()
    seen = {
        "asked": world.reads.asked,
        "answered": world.reads.answered,
        "copy_reads": world.copy_reads,
        "parts_asked": world.parts_asked,
        "held_reads": world.lines.held_reads,
    }
    if shared:
        bound = _KEPT_KEYS * (math.ceil(math.log2(_NIGHT_ROWS // 2 + 1)) + 1)
        read = world.lines.held_reads[-1]
        assert world.parts_asked == 1, seen
        assert read["parts"] == 1 and read["unordered_parts"] == 0, seen
        assert 0 < read["rows_probed"] <= bound, (seen, bound)
    else:
        assert world.reads.asked == [_KEPT_KEYS] and world.reads.answered == [_KEPT_KEYS], seen
    assert world.copy_reads == 0, seen
    held = world.held()
    assert {("VA", i): held[("VA", i)] for i in range(_KEPT_KEYS)} == {
        ("VA", i): (1_000 + i, "full", _FULL_BORN, _KEPT_EPOCH) for i in range(_KEPT_KEYS)
    }
    assert world.l3.statements == 0
    await world.close()


@_BACKENDS
async def test_a_kept_change_newer_than_the_full_wins_over_the_fulls_row(
    _volume: Path, monkeypatch: pytest.MonkeyPatch, shared: bool
) -> None:
    """Flips if a kept change is merged onto the copy's row from before the full: the row would keep the copy's
    date_created, which the write left out, instead of the full's."""
    world = _World(monkeypatch, shared=shared)
    await world.warmed()
    await world.full_staged(_full([("VA", 0, 500, _FULL_EPOCH)]))
    world.kept(
        "w1", [{**_row("VA", 0, 7, "second"), "epoch": _KEPT_EPOCH}], ["state", "geo_id", "votes", "note"], _volume
    )
    assert await world.follower.catch_up()
    assert world.held()[("VA", 0)] == (7, "second", _FULL_BORN, _KEPT_EPOCH)
    await world.close()


@_BACKENDS
async def test_a_kept_change_older_than_the_fulls_row_loses_to_it(
    _volume: Path, monkeypatch: pytest.MonkeyPatch, shared: bool
) -> None:
    """Flips if the kept change is compared with the copy's row (row epoch 1) instead of the full's (500): the older
    change would replace the full's newer row."""
    world = _World(monkeypatch, shared=shared)
    await world.warmed()
    await world.full_staged(_full([("VA", 2, 502, _FULL_NEWER)]))
    world.kept(
        "w1", [{**_row("VA", 2, 9, "older"), "epoch": _KEPT_EPOCH}], ["state", "geo_id", "votes", "note"], _volume
    )
    assert await world.follower.catch_up()
    assert world.held()[("VA", 2)] == (502, "full", _FULL_BORN, _FULL_NEWER)
    await world.close()


@_BACKENDS
async def test_a_partial_kept_change_keeps_the_fulls_other_columns(
    _volume: Path, monkeypatch: pytest.MonkeyPatch, shared: bool
) -> None:
    """Flips if a write of votes alone keeps the copy's note and date_created from before the full, not the full's."""
    world = _World(monkeypatch, shared=shared)
    await world.warmed()
    await world.full_staged(_full([("VA", 1, 501, _FULL_EPOCH)]))
    world.kept("w1", [{**_row("VA", 1, 8, None), "epoch": _KEPT_EPOCH}], ["state", "geo_id", "votes"], _volume)
    assert await world.follower.catch_up()
    assert world.held()[("VA", 1)] == (8, "full", _FULL_BORN, _KEPT_EPOCH)
    await world.close()


@_BACKENDS
async def test_a_kept_delete_removes_the_fulls_row_and_an_older_one_leaves_it(
    _volume: Path, monkeypatch: pytest.MonkeyPatch, shared: bool
) -> None:
    """A delete after the full's row removes it; a delete older than the full's row (VA 5, which the copy never
    held) leaves the full's row, as L3 keeps the newer version. Flips if the deletes are judged against the copy's
    rows: VA 5 would be absent."""
    world = _World(monkeypatch, shared=shared)
    await world.warmed()
    await world.full_staged(_full([("VA", 3, 503, _FULL_EPOCH), ("VA", 5, 505, _FULL_NEWER)]))
    world.deleted("w1", [("VA", 3), ("VA", 5)], _KEPT_EPOCH, _volume)
    assert await world.follower.catch_up()
    held = world.held()
    assert ("VA", 3) not in held
    assert held[("VA", 5)] == (505, "full", _FULL_BORN, _FULL_NEWER)
    await world.close()


@_BACKENDS
async def test_a_kept_change_of_a_key_absent_from_the_full_inserts_it(
    _volume: Path, monkeypatch: pytest.MonkeyPatch, shared: bool
) -> None:
    """VA 4 is held by the copy and absent from the full (the full no longer has it): a write of votes alone after
    the full inserts it with nothing kept from the copy's row. Flips if the copy's note and date_created are kept."""
    world = _World(monkeypatch, shared=shared)
    await world.warmed()
    await world.full_staged(_full([("VA", 0, 500, _FULL_EPOCH)]))
    world.kept("w1", [{**_row("VA", 4, 9, None, _BORN), "epoch": _KEPT_EPOCH}], ["state", "geo_id", "votes"], _volume)
    assert await world.follower.catch_up()
    votes, note, _born, epoch = world.held()[("VA", 4)]
    assert (votes, note, epoch) == (9, None, _KEPT_EPOCH)
    await world.close()


@_BACKENDS
async def test_a_full_landed_by_state_folds_a_state_not_landed_onto_the_full_and_a_landed_one_onto_the_copy(
    _volume: Path, monkeypatch: pytest.MonkeyPatch, shared: bool
) -> None:
    """A full landed state by state (the owner's ruling of 2026-12-14): while VA is staged and not landed and IL has
    landed, a kept write of votes alone to each merges VA's onto the full's row (its note and date_created) and IL's
    onto the copy's. On the worker backend the merge's worker reads VA's key off the reload's staged part of VA alone
    and IL's off the leased version, each by binary search: two parts searched, none probed whole. Flips if a state
    not landed merges onto the copy's row from before the full, or a landed one onto the staged full."""
    world = _World(monkeypatch, shared=shared)
    await world.warmed()
    full = _full([("VA", 1, 501, _FULL_EPOCH), ("IL", 1, 601, _FULL_EPOCH)])
    va, il = (f"{STAGE_PREFIX}{_TABLE}__s{index}__full" for index in range(2))
    if shared:
        # the worker backend's reload, staged whole and published a state at a time
        await asyncio.to_thread(world.published.stage_rows, _STAGE, _TABLE, full, _KEY)
        whole = StagedChange(table=_TABLE, key=_KEY, rows=_STAGE, whole=True, whole_kind="recovery")
        assert await world.published.prepare_landing(whole, "state", {va: "VA", il: "IL"})
    else:
        await asyncio.to_thread(
            world.published.stage_rows, va, _TABLE, full.filter(pa.compute.equal(full.column("state"), "VA")), _KEY
        )
    world.follower.fold_onto_staged_full(_TABLE, va, scope="state:VA")
    world.kept(
        "w1",
        [{**_row(state, 1, votes, None), "epoch": _KEPT_EPOCH} for state, votes in (("VA", 8), ("IL", 9))],
        ["state", "geo_id", "votes"],
        _volume,
    )
    assert await world.follower.catch_up()
    held = world.held()
    assert held[("VA", 1)] == (8, "full", _FULL_BORN, _KEPT_EPOCH), held
    assert held[("IL", 1)] == (9, "first", _BORN, _KEPT_EPOCH), held
    if shared:
        read = world.lines.held_reads[-1]
        assert read["parts"] == 2 and read["unordered_parts"] == 0, world.lines.held_reads
        assert 0 < read["rows_probed"] <= 2 * (math.ceil(math.log2(5 + 1)) + 1), world.lines.held_reads
    else:
        assert world.reads.asked == [1], world.reads.asked
    assert world.l3.statements == 0
    await world.close()


#: a table keyed by its state and an instant: the instant held as text in the copy's one spelling
#: (``arrow_keys.stored_instants``), compared by value as ``timestamptz`` (``copy_reads.lookup_casts``)
_TIMED = "events"
_TIMED_KEY = ("state", "at")
_TIMED_COLUMNS = (
    Column(name="state", column_type=STRING_TYPE),
    Column(name="at", column_type=DATETIMETZ_TYPE),
    Column(name="votes", column_type=BIGINT_TYPE),
)


async def test_a_clear_of_a_state_not_landed_finds_an_instant_keyed_row_asked_in_the_rails_spelling() -> None:
    """A clear heard after a full landed state by state reads the staged full of a state not yet landed
    (``copy_key_work.staged_prefix_rows_job``) under prefixes naming an instant key column. The staged parts hold the
    instant in the copy's stored spelling (``...T08:00:00.000000+00:00``); the clear names it as the rail writes it
    (``...T08:00:00Z``). The job compares each prefix as the copy's own read of a landed state's keys does
    (``lookup_casts``: the asked instant respelled, the held column never), so it finds VA's 08:00 row and no other,
    and a prefix of the state alone finds every row of VA's and none of IL's. Flips if the staged read compares the
    held column cast to text with the asked text (VA 08:00 missed: its row would survive the clear), or reads a state
    the prefixes do not name."""
    followed = FollowedTable(
        name=_TIMED, key=_TIMED_KEY, columns=_TIMED_COLUMNS, scope=("state", "state:"), delta_files=True
    )
    shared = SharedCopy([followed])
    await shared.started()
    stored = ("2026-11-02T08:00:00.000000+00:00", "2026-11-02T09:30:00.000000+00:00")
    full = pa.table(
        {
            "state": pa.array(["IL", "IL", "VA", "VA"], pa.string()),
            "at": pa.array([*stored, *stored], pa.string()),
            "votes": pa.array([1, 2, 3, 4], pa.int64()),
        },
        schema=pa.schema(list(rail_arrow_types(_TIMED_COLUMNS).items())),
    )
    stage = f"{STAGE_PREFIX}{_TIMED}__full"
    va, il = (f"{STAGE_PREFIX}{_TIMED}__s{index}__full" for index in range(2))
    await asyncio.to_thread(shared.copy.stage_rows, stage, _TIMED, full, _TIMED_KEY)
    whole = StagedChange(table=_TIMED, key=_TIMED_KEY, rows=stage, whole=True, whole_kind="recovery")
    assert await shared.copy.prepare_landing(whole, "state", {va: "VA", il: "IL"})
    parts = await shared.copy.staged_full_parts(va, _TIMED, ("VA",))
    out = ("state", "at", "votes")
    casts = lookup_casts(followed, _TIMED_KEY)
    assert casts == (("at", "timestamptz"),), casts
    asked = pa.table({"state": ["VA"], "at": ["2026-11-02T08:00:00Z"]})
    found = from_ipc(
        await COPY_WORKERS.run(staged_prefix_rows_job, parts, _TIMED, _TIMED_KEY, ipc_bytes(asked), out, casts)
    )
    assert found.to_pydict() == {"state": ["VA"], "at": [stored[0]], "votes": [3]}, found.to_pydict()
    whole_state = from_ipc(
        await COPY_WORKERS.run(
            staged_prefix_rows_job, parts, _TIMED, ("state",), ipc_bytes(pa.table({"state": ["VA"]})), out, casts
        )
    )
    assert whole_state.to_pydict() == {"state": ["VA", "VA"], "at": list(stored), "votes": [3, 4]}, whole_state
    await shared.close()
