"""A copy's reload from a full whose states are pieces-2 parts (order 8b of the build plan "a full is the previous full
plus what was added"): a pieces-2 part has no whole file, so a reload stages its pieces' side files.

The contract this pins (``volume_fulls.VolumeFulls._stage_part``, ``FullPart.cut_by_run``):

- a reload of asked states stages exactly the side files of those states' pieces, each by its file and converted as
  an old part's whole file (never adopted as a store part), and no file of another state, nor a store file, is named;
- the copy then holds the same rows as today's reload of the same rows written as one whole file per state, both for
  an asked reload and a whole-table reload;
- a pieces-2 part is cut by run: a start plans its store pieces from the manifest alone, no side file named and no
  part's runs asked of the copy's worker.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import BigInteger, Column as SaColumn, MetaData, String, Table
from threetears.core.testing.l1_tables import L1_EVICTION_INFO, TEST_L1_TABLE

pa = pytest.importorskip("pyarrow")
pytest.importorskip("duckdb")

import numpy as np  # noqa: E402

from threetears.core.cache.duckdb import STAGE_PREFIX, DuckDBBackend, StagedChange  # noqa: E402
from threetears.core.collections import full_pieces, run_pieces  # noqa: E402
from threetears.core.collections.copy_follower import FollowedTable  # noqa: E402
from threetears.core.collections.copy_parts import part_name  # noqa: E402
from threetears.core.collections.copy_reads import QueriedReads  # noqa: E402
from threetears.core.collections.delta_files import read_volume_file  # noqa: E402
from threetears.core.collections.full_newest import newest_index  # noqa: E402
from threetears.core.collections.full_pieces import plan, reach  # noqa: E402
from threetears.core.collections.schema_backed import BIGINT_TYPE, DATETIMETZ_TYPE, STRING_TYPE, Column  # noqa: E402
from threetears.core.collections.volume_fulls import (  # noqa: E402
    PIECES_2_LAYOUT,
    FullPart,
    FullTable,
    StagedFull,
    VolumeFulls,
    publish_full_manifest,
    write_full_part,
    write_state_pieces,
)
from threetears.core.testing.published_copy import PublishedCopy  # noqa: E402

_TABLE = "projections"
_KEY = ("state", "race", "run_id")
_RUNS = ("run_id", "date_run")
_RACES = ("gov", "sen", "house")
_STATES = ("VA", "IL", "OH")
_ASKED = frozenset({"state:VA", "state:IL"})
#: every column L3 holds, the run time too: what the full's parts are fingerprinted over (``other_columns_parts``)
_KINDS = (
    ("state", STRING_TYPE),
    ("race", STRING_TYPE),
    ("run_id", BIGINT_TYPE),
    ("date_run", DATETIMETZ_TYPE),
    ("votes", BIGINT_TYPE),
)
#: the copy's columns: the fold's but its run time, which the copy here does not hold
_FOLLOWED = FollowedTable(
    name=_TABLE,
    key=_KEY,
    columns=(
        Column(name="state", column_type=STRING_TYPE),
        Column(name="race", column_type=STRING_TYPE),
        Column(name="run_id", column_type=BIGINT_TYPE),
        Column(name="votes", column_type=BIGINT_TYPE),
    ),
    scope=("state", "state:"),
    l3_kinds=_KINDS,
)
#: as the piece writer's test: two runs fit a piece, three do not, so a state of six runs is three pieces
_RUN_BYTES = 1_000
_CAP = 2_500
_YOUNG = 1e12
_BASE = np.datetime64("2026-12-07T01:00:00", "us")
_OPENED: list[Any] = []


@pytest.fixture(autouse=True)
def _small_caps(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(full_pieces, "YOUNG_PIECE_BYTES", _CAP)
    monkeypatch.setattr(run_pieces, "YOUNG_PIECE_BYTES", _CAP)  # the shared planner cuts and merges by it
    monkeypatch.setattr(full_pieces, "SETTLED_PIECE_BYTES", _CAP)
    monkeypatch.setattr(run_pieces, "SETTLED_PIECE_BYTES", _CAP)  # the shared planner cuts and merges by it


@pytest.fixture(autouse=True)
def _close_what_the_test_opened() -> Iterator[None]:
    """close every DuckDB the test opened: each runs a worker thread a core."""
    yield
    while _OPENED:
        _OPENED.pop()()


def _rows(state: str, runs: Sequence[int], votes: int = 1) -> Any:
    """a state's rows of ``runs``: one a race a run, its time a minute a run after the base."""
    run = np.repeat(np.asarray(runs, dtype=np.int64), len(_RACES))
    count = len(run)
    return pa.table(
        {
            "state": pa.array(np.full(count, state), pa.string()),
            "race": pa.array(np.tile(np.asarray(_RACES), len(runs)), pa.string()),
            "run_id": pa.array(run),
            "date_run": pa.array(_BASE + run * np.timedelta64(60, "s"), pa.timestamp("us", tz="UTC")),
            "votes": pa.array(run * 10 + votes, pa.int64()),
        }
    )


def _held_runs(rows: Any) -> Any:
    """the fold's runs as the planner takes them: one row a run, its rows, store bytes and newest time."""
    runs, counts = np.unique(rows.column("run_id").to_numpy(), return_counts=True)
    at = (_BASE + runs * np.timedelta64(60, "s")).astype("datetime64[us]").astype(np.int64) / 1e6
    return pa.table(
        {
            "run": pa.array(runs, pa.int64()),
            "rows": pa.array(counts, pa.int64()),
            "bytes": pa.array(np.full(len(runs), _RUN_BYTES), pa.int64()),
            "at": pa.array(at, pa.float64()),
        }
    )


def _pieced(root: Path, state: str, rows: Any) -> FullPart:
    """a state's first pieces-2 part of ``rows``, written by the piece writer from the stable cut's plan."""
    runs = pa.array(np.unique(rows.column("run_id").to_numpy()), pa.int64())
    planned = plan(part_name(state), reach((), runs), _held_runs(rows), _YOUNG)
    part = write_state_pieces(
        root,
        _TABLE,
        f"state:{state}",
        "inc:7",
        rows,
        planned,
        part=part_name(state),
        previous=None,
        key=_KEY,
        runs=_RUNS,
        stored=lambda side: side,
        newest=newest_index(rows, _KEY, _RUNS),
    )
    assert part is not None and part.layout == PIECES_2_LAYOUT
    assert len(part.pieces) > 1, "the fixture means a state of several pieces"
    return part


def _state_rows() -> dict[str, Any]:
    return {state: _rows(state, range(1, 7), votes=at) for at, state in enumerate(_STATES)}


def _pieced_full(root: Path) -> tuple[FullPart, ...]:
    """the full of every state's pieces-2 part, written as the writer writes it: blocking, so a test runs it on a
    thread. Why: written in a test's loop turn, its pieces' fingerprints and fsyncs held the loop 0.26 s on
    brooks-14th-mbp, past the loop gate (2026-12-16)."""
    parts = tuple(_pieced(root, state, rows) for state, rows in _state_rows().items())
    publish_full_manifest(root, term=1, tables={_TABLE: FullTable(version="inc:7", parts=parts)})
    return parts


def _whole_full(root: Path) -> tuple[FullPart, ...]:
    """today's form of the same rows: one whole file a state."""
    parts = tuple(
        write_full_part(root, _TABLE, f"state:{state}", rows, "inc:7", key=_KEY)
        for state, rows in _state_rows().items()
    )
    publish_full_manifest(root, term=1, tables={_TABLE: FullTable(version="inc:7", parts=parts)})
    return parts


class _FileStages(DuckDBBackend):
    """a copy that stages a part by its file (``_StagesPartFiles``), as the worker backend does: each file named is
    said, then its rows read and staged as the apply worker would convert them (the copy's columns, nothing adopted)."""

    def __init__(self) -> None:
        super().__init__()
        self.named: list[tuple[Path, int, int, str | None]] = []

    def stage_part_file(
        self,
        stage: str,
        table: str,
        path: Path,
        *,
        rows: int,
        nbytes: int,
        starts: Any = None,
        lengths: Any = None,
        checked: Any = None,
        part: str | None = None,
    ) -> int:
        assert starts is None and lengths is None, "a reload stages each file whole"
        self.named.append((path, rows, nbytes, part))
        held = read_volume_file(path).select([column.name for column in _FOLLOWED.columns])
        assert held.num_rows == rows
        return int(self.stage_rows(stage, table, held, _KEY))


def _initialized(backend: DuckDBBackend) -> DuckDBBackend:
    metadata = MetaData()
    Table(
        _TABLE,
        metadata,
        SaColumn("state", String(8), primary_key=True),
        SaColumn("race", String(8), primary_key=True),
        SaColumn("run_id", BigInteger, primary_key=True),
        SaColumn("votes", BigInteger),
        info={L1_EVICTION_INFO: TEST_L1_TABLE},
    )
    backend.initialize(metadata)
    _OPENED.append(backend.reset)
    return backend


def _seeded(backend: DuckDBBackend) -> DuckDBBackend:
    """the copy before the reload: every state's rows with other votes, and a run the full no longer holds."""
    held = pa.concat_tables([_rows(state, range(1, 8), votes=9) for state in _STATES]).select(
        [column.name for column in _FOLLOWED.columns]
    )
    backend.stage_rows(f"{STAGE_PREFIX}seed__rows", _TABLE, held, _KEY)
    backend.apply_staged([StagedChange(table=_TABLE, key=_KEY, rows=f"{STAGE_PREFIX}seed__rows")], mark=1)
    return backend


def _held(backend: DuckDBBackend) -> list[tuple[Any, ...]]:
    with backend.read_snapshot() as cursor:
        return sorted(cursor.execute(f"SELECT state, race, run_id, votes FROM {_TABLE}").fetchall())


async def _reloaded(root: Path, backend: DuckDBBackend, states: frozenset[str] | None) -> list[tuple[Any, ...]]:
    """the copy's rows after a reload of ``states`` (None: the whole table) from the current full."""
    reads = None if states is None else QueriedReads(PublishedCopy(backend).queries)
    staged = await VolumeFulls(root, [_FOLLOWED]).stage(
        backend, stage_name=lambda name: f"{STAGE_PREFIX}{name}__full", states=states, reads=reads
    )
    assert isinstance(staged, StagedFull), staged
    backend.apply_staged(staged.changes, mark=2)
    return _held(backend)


@pytest.mark.parametrize("states", [_ASKED, None], ids=["asked_states", "whole_table"])
async def test_a_reload_from_pieces_gives_the_rows_of_todays_whole_file_reload(
    tmp_path: Path, states: frozenset[str] | None
) -> None:
    """Flips if a reload of a full of pieces-2 parts (asked states, or the whole table) gives the copy other rows than
    today's reload of the same rows written as one whole file a state: a row of a piece left out or doubled, a row of
    a state not asked replaced, or the reload refused for a part with no whole file."""
    whole_root, pieced_root = tmp_path / "whole", tmp_path / "pieced"
    # the writer's side, off the loop: the fulls written are the test's, not the copy's reload (_pieced_full's why)
    await asyncio.to_thread(_whole_full, whole_root)
    await asyncio.to_thread(_pieced_full, pieced_root)
    today = await _reloaded(whole_root, _seeded(_initialized(DuckDBBackend())), states)
    from_pieces = await _reloaded(pieced_root, _seeded(_initialized(DuckDBBackend())), states)
    assert from_pieces == today
    # a reloaded state holds the full's rows (the copy's run 7 gone); a state not asked keeps the copy's own
    assert ("VA", "gov", 7, 79) not in from_pieces
    assert (("OH", "gov", 7, 79) in from_pieces) == (states is not None)
    assert ("VA", "gov", 6, 60) in from_pieces


async def test_an_asked_reload_names_only_the_asked_states_side_files(tmp_path: Path) -> None:
    """Flips if a reload of asked states names a file of a state not asked, a store piece, or an index file, or misses
    a side file of an asked state; or stages a side file as a store part (adopted, not converted as the whole file
    was), or by other rows or bytes than its manifest says. The reload is state-sized by design: nothing else read."""
    parts = await asyncio.to_thread(_pieced_full, tmp_path)
    stages = _FileStages()
    backend = _seeded(_initialized(stages))
    held = await _reloaded(tmp_path, backend, _ASKED)
    asked = [part for part in parts if part.scope in _ASKED]
    sides = {tmp_path / str(piece.side) for part in asked for piece in part.pieces}
    named = {path for path, _, _, _ in stages.named}
    assert named == sides, "exactly the asked states' side files"
    assert len(stages.named) == len(sides), "each side file staged once"
    others = {tmp_path / file for part in parts if part.scope not in _ASKED for file in part.own_files()}
    assert not named & others, "no file of a state not asked is named"
    stores = {tmp_path / file for part in asked for file in part.own_files()} - sides
    assert not named & stores, "no store piece or index file of an asked state is named"
    by_side = {tmp_path / str(piece.side): piece for part in asked for piece in part.pieces}
    for path, rows, nbytes, adopted in stages.named:
        assert adopted is None, "a side file is converted as the whole file was, never adopted as a store part"
        assert rows == by_side[path].rows and nbytes == by_side[path].side_bytes
    by_state = _state_rows()
    expected = pa.concat_tables([by_state["VA"], by_state["IL"]]).select(["state", "race", "run_id", "votes"])
    assert [row for row in held if row[0] in ("VA", "IL")] == sorted(
        zip(*(expected.column(name).to_pylist() for name in expected.column_names), strict=True)
    )


async def test_a_pieces_2_part_is_cut_by_run_and_a_start_plans_its_store_pieces(tmp_path: Path) -> None:
    """Flips if a pieces-2 part is not cut by run (a start, a back fill or the writer's cut-by-run ask would fall back
    to a whole file it does not have), or a start's plan of it names a side file, or asks the copy's worker for the
    part's runs instead of planning from the manifest."""
    part = (await asyncio.to_thread(_pieced_full, tmp_path))[0]
    assert part.cut_by_run

    async def part_runs(*_args: Any) -> Any:
        raise AssertionError("a part cut by run is planned from its manifest, nothing read")

    planned = await VolumeFulls(tmp_path, [_FOLLOWED]).part_plan(_FOLLOWED, part, part_runs, whole=True)
    assert planned is not None
    assert planned.column("file").to_pylist() == [piece.file for piece in part.pieces]
    assert planned.column("part").to_pylist() == [piece.part for piece in part.pieces]
    assert planned.column("bytes").to_pylist() == [piece.bytes for piece in part.pieces]
    assert not {str(piece.side) for piece in part.pieces} & set(planned.column("file").to_pylist())
