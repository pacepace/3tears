"""the writer's drift sample: random keys of its full read from L3 by key and compared at the same generation.

Decision 32 of ``docs/design-pod-delta-files.md``, check B. The full, the delta files' volume and the keyed read are the real
ones; L3 is a DuckDB answering ``fetch`` that records every statement, and the epoch log is a dict of records. The
contract this pins:

- a row L3 holds otherwise than the full at the same generation is found, named, and counted
  (``delta_fold_drift_keys{table}``, ``delta_fold_drift_sampled_keys_total{outcome="differs"}``);
- the only statements reaching L3 are keyed reads of exactly the sampled keys (nothing to pick them: they are drawn
  from the full on the volume);
- a key a commit changed since its part's version is skipped, not reported;
- a replica that does not hold the write lease samples nothing and reads nothing;
- of a part with no whole file (``pieces-2``), only the side files of the pieces a drawn row falls in are read, never
  more than the sample's keys, and its rows compare as a whole file's would;
- a ``timestamptz`` column, in the key or not, compares as its instant: the full's zone-less spelling and the rail's
  ``...Z`` of one instant are equal, an instant a second off is not.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from prometheus_client import REGISTRY

pa = pytest.importorskip("pyarrow")
duckdb = pytest.importorskip("duckdb")

from threetears.core.cache.duckdb_binds import run_bound  # noqa: E402
from threetears.core.testing.keyed_statements import as_lists, bound_values  # noqa: E402
from threetears.core.collections.copy_follower import FollowedTable  # noqa: E402
from threetears.core.collections.delta_drift import DeltaDriftSampler  # noqa: E402
from threetears.core.collections.epoch_change import (  # noqa: E402
    ChangedRow,
    EpochChange,
    EpochWalk,
    key_text,
    walk_by_count,
)
from threetears.core.collections.schema_backed import BIGINT_TYPE, DATETIMETZ_TYPE, STRING_TYPE, Column  # noqa: E402
from threetears.core.collections import delta_drift, delta_files, volume_fulls  # noqa: E402
from threetears.core.collections.copy_parts import part_name, tier_part  # noqa: E402
from threetears.core.collections.volume_fulls import (  # noqa: E402
    FullPart,
    FullPiece,
    FullTable,
    publish_full_manifest,
    rows_fingerprint,
    write_full_part,
)

_TABLE = "results"
_KEY = ("state", "geo_id")
_COLUMNS = (
    Column(name="state", column_type=STRING_TYPE),
    Column(name="geo_id", column_type=BIGINT_TYPE),
    Column(name="votes", column_type=BIGINT_TYPE),
)
_NAMES = tuple(column.name for column in _COLUMNS)
_ROWS = [("VA", i, 10 + i) for i in range(4)] + [("IL", i, 20 + i) for i in range(4)]
_FOLLOWED = FollowedTable(name=_TABLE, key=_KEY, columns=_COLUMNS, scope=("state", "state:"), delta_files=True)

_OPENED: list[Callable[[], None]] = []


@pytest.fixture(autouse=True)
def _close_what_the_test_opened() -> Iterator[None]:
    yield
    while _OPENED:
        _OPENED.pop()()


def _dict_rows(result: Any) -> list[dict[str, Any]]:
    names = [d[0] for d in result.description]
    return [dict(zip(names, row, strict=True)) for row in result.fetchall()]


def _upsert(db: Any, table: str, rows: Sequence[tuple[str, int, int]], key: Sequence[str]) -> None:
    """``rows`` (state, geo_id, votes) upserted into ``table`` in one statement, the last row of a key winning."""
    if not rows:
        return
    put = pa.table(
        {
            "state": pa.array([r[0] for r in rows], pa.string()),
            "geo_id": pa.array([r[1] for r in rows], pa.int64()),
            "votes": pa.array([r[2] for r in rows], pa.int64()),
            "at__": pa.array(range(len(rows)), pa.int64()),
        }
    )
    db.register("_put", put)
    try:
        db.execute(
            f"INSERT OR REPLACE INTO {table} (state, geo_id, votes) SELECT state, geo_id, votes FROM _put "  # noqa: S608
            f"QUALIFY row_number() OVER (PARTITION BY {', '.join(key)} ORDER BY at__ DESC) = 1"
        )
    finally:
        db.unregister("_put")


class _L3:
    """L3 as a DuckDB answering ``fetch``; records every statement and its parameters."""

    async def answers_from_yugabyte(self) -> bool:
        """a PostgreSQL reader's: its keyed batches bounded beside their keys, and the question sent nowhere."""
        return False

    def __init__(self) -> None:
        self.db = duckdb.connect(":memory:")
        _OPENED.append(self.db.close)
        self.db.execute(
            f"CREATE TABLE {_TABLE} (state VARCHAR, geo_id BIGINT, votes BIGINT, PRIMARY KEY (state, geo_id))"
        )
        self.statements: list[tuple[str, tuple[Any, ...]]] = []

    def put(self, rows: list[tuple[str, int, int]]) -> None:
        # one statement over the rows as an Arrow table, the last of a key winning as row-by-row upserts left it: a
        # statement a row binds each value from Python (a failed ``import pandas`` a value, under testament a stat of
        # every path), which held the loop past the loop-stall guard's limit (threetears.core.testing.loop_stall)
        _upsert(self.db, _TABLE, rows, ("state", "geo_id"))

    async def fetch(self, sql: str, *params: Any) -> list[dict[str, Any]]:
        await asyncio.sleep(0)
        self.statements.append((sql, params))
        # L3's array literals (Arrow mode's one text a key column) read back as the lists DuckDB binds
        # each key column a list again (Arrow mode binds one text): DuckDB runs L3's statement
        listed, lists = as_lists(sql, params)
        return run_bound(self.db.cursor(), listed, lists, _dict_rows)


class _Log:
    """the table's write generation and its change records."""

    def __init__(self) -> None:
        self.count = 1
        self.records: dict[tuple[str, str], EpochChange] = {}

    async def current(self, table: str) -> str:
        return f"inc:{self.count}"

    def commit(self, keys: list[tuple[str, int]]) -> str:
        self.count += 1
        token = f"inc:{self.count}"
        self.records[(_TABLE, token)] = EpochChange(
            table=_TABLE, token=token, rows=[ChangedRow(ids=[s, str(g)]) for s, g in keys]
        )
        return token

    async def change(self, table_name: str, token: str) -> EpochChange | None:
        return self.records.get((table_name, token))

    async def changes_after(self, table_name: str, after: str, upto: str) -> EpochWalk:
        return await walk_by_count(self, table_name, after, upto)


def _part_rows(rows: list[tuple[str, int, int]]) -> Any:
    return pa.table(
        {
            "state": pa.array([r[0] for r in rows], pa.string()),
            "geo_id": pa.array([r[1] for r in rows], pa.int64()),
            "votes": pa.array([r[2] for r in rows], pa.int64()),
        }
    )


def _world(volume: Path, *, leading: bool = True, sample_keys: int = len(_ROWS)) -> tuple[_L3, _Log, DeltaDriftSampler]:
    """L3 and the writer's full at inc:1, equal; a sampler over them."""
    l3, log = _L3(), _Log()
    l3.put(_ROWS)
    parts = tuple(
        write_full_part(volume, _TABLE, f"state:{state}", _part_rows([r for r in _ROWS if r[0] == state]), "inc:1")
        for state in ("IL", "VA")
    )
    publish_full_manifest(volume, term=1, tables={_TABLE: FullTable(version="inc:1", parts=parts)})
    sampler = DeltaDriftSampler(
        [_FOLLOWED],
        l3,
        generation=log.current,
        changes=log,
        holds_lease=lambda: leading,
        root=volume,
        sample_keys=sample_keys,
        sample_seconds=0,
    )
    return l3, log, sampler


def _sampled(outcome: str) -> float:
    labels = {"table": _TABLE, "outcome": outcome}
    return REGISTRY.get_sample_value("delta_fold_drift_sampled_keys_total", labels) or 0.0


async def test_a_row_l3_holds_otherwise_than_the_full_is_found_and_counted(tmp_path: Path) -> None:
    """Flips if a key whose row L3 holds otherwise than the full at the same generation (votes 999, never committed
    through a delta) is not reported, if an equal key is, or if the gauge and the counter do not say one key
    differs."""
    l3, _log, sampler = _world(tmp_path)
    assert await sampler.sample() == {_TABLE: []}
    assert REGISTRY.get_sample_value("delta_fold_drift_keys", {"table": _TABLE}) == 0
    l3.put([("VA", 1, 999)])
    differs_before = _sampled("differs")
    assert await sampler.sample() == {_TABLE: [("VA", "1")]}
    assert REGISTRY.get_sample_value("delta_fold_drift_keys", {"table": _TABLE}) == 1
    assert _sampled("differs") == differs_before + 1


async def test_only_keyed_reads_of_the_sampled_keys_reach_l3(tmp_path: Path) -> None:
    """Flips if picking the keys reads L3 (a scan, a count, a random order there), or if anything but one keyed read
    naming exactly the sampled keys reaches it: one statement, its bound key arrays the sample's size, its rows
    exactly the sampled keys'."""
    l3, _log, sampler = _world(tmp_path, sample_keys=3)
    assert await sampler.sample() == {_TABLE: []}
    assert len(l3.statements) == 1
    sql, params = l3.statements[0]
    # the key columns bound as one array each, one entry a sampled key (then the planner's hints, deduplicated)
    states, geo_ids = bound_values(sql, params, 1), bound_values(sql, params, 2)
    assert len(set(zip(states, geo_ids, strict=True))) == len(states) == 3
    listed, lists = as_lists(sql, params)
    answered = run_bound(l3.db.cursor(), listed, lists, _dict_rows)
    assert {(row["state"], str(row["geo_id"])) for row in answered} == set(zip(states, geo_ids, strict=True))
    assert _sampled("equal") >= 3


async def test_a_key_changed_since_the_full_is_skipped_not_reported(tmp_path: Path) -> None:
    """Flips if a key a commit changed after its part's version (VA 1 at inc:2, the full still at inc:1) is reported
    as drift instead of skipped and counted ``changed_since``; or if the other keys stop being compared."""
    l3, log, sampler = _world(tmp_path)
    l3.put([("VA", 1, 555)])
    log.commit([("VA", 1)])
    changed_before, equal_before = _sampled("changed_since"), _sampled("equal")
    assert await sampler.sample() == {_TABLE: []}
    assert _sampled("changed_since") == changed_before + 1
    assert _sampled("equal") == equal_before + len(_ROWS) - 1


async def test_a_replica_that_is_not_the_writer_samples_nothing(tmp_path: Path) -> None:
    """Flips if a replica that does not hold the write lease samples: it would read L3 from every pod."""
    l3, _log, sampler = _world(tmp_path, leading=False)
    l3.put([("VA", 1, 999)])
    assert await sampler.sample() == {}
    assert l3.statements == []


#: a pieces-2 state: VA's rows, six run-range pieces of two rows each (highest range first), each its own side file
_PIECED = [("VA", i, 100 + i) for i in range(12)]
_PIECE_ROWS = 2


def _pieced_world(
    volume: Path, monkeypatch: pytest.MonkeyPatch, *, sample_keys: int
) -> tuple[_L3, DeltaDriftSampler, dict[str, set[tuple[str, str]]], list[str]]:
    """L3 and the writer's full at inc:1, equal: IL an old-form part (its whole file), VA a pieces-2 part built by hand
    from the manifest's types; every volume file read is recorded (relative to the root).

    :return: L3, the sampler, each VA side file's keys (as text), and the files read
    """
    l3 = _L3()
    l3.put(_ROWS[4:] + _PIECED)
    old = write_full_part(volume, _TABLE, "state:IL", _part_rows(_ROWS[4:]), "inc:1")
    keys_of: dict[str, set[tuple[str, str]]] = {}
    pieces: list[FullPiece] = []
    for first in reversed(range(0, len(_PIECED), _PIECE_ROWS)):
        held = _PIECED[first : first + _PIECE_ROWS]
        side = f".fulls/parts/{_TABLE}/side-{first:02d}.arrow"
        rows = _part_rows(held)
        (volume / side).parent.mkdir(parents=True, exist_ok=True)
        with (volume / side).open("wb") as sink:
            delta_files.write_volume_file(sink, rows)
        keys_of[side] = {(state, str(geo_id)) for state, geo_id, _votes in held}
        pieces.append(
            FullPiece(
                file=f".fulls/parts/{_TABLE}/store-{first:02d}.arrow",
                part=tier_part("VA", 0, first, first + _PIECE_ROWS - 1),
                rows=rows.num_rows,
                first=first,
                last=first + _PIECE_ROWS - 1,
                newest=first == len(_PIECED) - _PIECE_ROWS,
                side=side,
                bytes=1,
                side_bytes=(volume / side).stat().st_size,
                fingerprint=rows_fingerprint(rows),
                at=float(first),
            )
        )
    pieced = FullPart.of_pieces(scope="state:VA", version="inc:1", part=part_name("VA"), pieces=pieces)
    publish_full_manifest(volume, term=1, tables={_TABLE: FullTable(version="inc:1", parts=(old, pieced))})
    read: list[str] = []
    real = delta_files.read_volume_file

    def spy(path: Path, **kwargs: Any) -> Any:
        read.append(path.relative_to(volume).as_posix())
        return real(path, **kwargs)

    monkeypatch.setattr(volume_fulls, "read_volume_file", spy)
    monkeypatch.setattr(delta_drift, "read_volume_file", spy, raising=False)
    log = _Log()
    sampler = DeltaDriftSampler(
        [_FOLLOWED],
        l3,
        generation=log.current,
        changes=log,
        holds_lease=lambda: True,
        root=volume,
        sample_keys=sample_keys,
        sample_seconds=0,
    )
    return l3, sampler, keys_of, read


async def test_a_pieced_part_reads_only_the_side_files_of_drawn_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a sample of a pieces-2 part reads any side file no drawn row falls in (the state's every piece, a whole
    read by another name), more side files than the sample's keys, or any file the manifest does not name as a side
    or whole file; or if it cannot sample the part at all (today: it reads ``part.file``, which a pieces-2 part has
    none of). Five rounds of three keys over 16 rows in 7 files."""
    l3, sampler, keys_of, read = _pieced_world(tmp_path, monkeypatch, sample_keys=3)
    for _round in range(5):
        read.clear()
        l3.statements.clear()
        assert await sampler.sample() == {_TABLE: []}
        sql, params = l3.statements[0]
        sampled = set(zip(bound_values(sql, params, 1), bound_values(sql, params, 2), strict=True))
        assert len(sampled) == 3
        sides = [file for file in read if file in keys_of]
        assert len(sides) == len(set(sides)) <= 3
        # exactly the pieces a drawn key lies in: none without one, every one with one
        assert set(sides) == {side for side, keys in keys_of.items() if keys & sampled}
        others = [file for file in read if file not in keys_of]
        assert len(others) <= 1
        assert all(file.startswith(f".fulls/parts/{_TABLE}/") for file in others)


async def test_a_pieced_part_finds_a_row_l3_holds_otherwise(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Flips if a row of a pieces-2 part is read from the wrong place in its piece (a drawn offset taken against the
    part rather than the piece), so an equal key reads as differing or the one row L3 holds otherwise is missed;
    every key of both parts drawn."""
    l3, sampler, _keys_of, read = _pieced_world(tmp_path, monkeypatch, sample_keys=len(_ROWS[4:]) + len(_PIECED))
    assert await sampler.sample() == {_TABLE: []}
    l3.put([("VA", 7, 999)])
    assert await sampler.sample() == {_TABLE: [("VA", "7")]}
    assert len(read) == 2 * (1 + len(_PIECED) // _PIECE_ROWS)


#: a table keyed by a timestamp (as reports' ``result_snapshots_by_id``), with a timestamp outside its key too
_TIMED = "snapshots"
_TIMED_KEY = ("state", "taken_at")
_TIMED_COLUMNS = (
    Column(name="state", column_type=STRING_TYPE),
    Column(name="taken_at", column_type=DATETIMETZ_TYPE),
    Column(name="votes", column_type=BIGINT_TYPE),
    Column(name="loaded_at", column_type=DATETIMETZ_TYPE),
)
_TIMED_FOLLOWED = FollowedTable(name=_TIMED, key=_TIMED_KEY, columns=_TIMED_COLUMNS, delta_files=True)
_BASE = datetime(2026, 11, 3, 21, 45, tzinfo=UTC)
#: (state, taken_at, votes, loaded_at): a whole second, and one with microseconds
_TIMED_ROWS = [
    ("VA", _BASE + timedelta(minutes=i), 10 + i, _BASE + timedelta(hours=1, microseconds=1234 * i)) for i in range(4)
]


class _TimedL3(_L3):
    """L3 holding the timestamps as instants (``TIMESTAMPTZ``), answered as the rail spells them (``...Z``)."""

    def __init__(self) -> None:  # noqa: D107 -- the table differs, nothing else
        self.db = duckdb.connect(":memory:")
        _OPENED.append(self.db.close)
        self.db.execute("SET TimeZone = 'UTC'")
        self.db.execute(
            f"CREATE TABLE {_TIMED} (state VARCHAR, taken_at TIMESTAMPTZ, votes BIGINT, loaded_at TIMESTAMPTZ, "
            "PRIMARY KEY (state, taken_at))"
        )
        self.statements = []

    def put_timed(self, rows: list[tuple[str, datetime, int, datetime]]) -> None:
        for row in rows:
            self.db.execute(f"INSERT OR REPLACE INTO {_TIMED} VALUES (?, ?, ?, ?)", list(row))  # noqa: S608

    def drop(self, state: str, taken_at: datetime) -> None:
        self.db.execute(f"DELETE FROM {_TIMED} WHERE state = ? AND taken_at = ?", [state, taken_at])  # noqa: S608


def _zoneless(at: datetime) -> str:
    """an instant as a delta file of a warehouse export spells a zone-less timestamp: its UTC wall clock, no zone."""
    return at.replace(tzinfo=None).isoformat()


def _timed_world(volume: Path) -> tuple[_TimedL3, DeltaDriftSampler]:
    """L3 holding the instants, the writer's full at inc:1 holding the same instants spelled with no zone."""
    l3, log = _TimedL3(), _Log()
    l3.put_timed(_TIMED_ROWS)
    held = pa.table(
        {
            "state": pa.array([r[0] for r in _TIMED_ROWS], pa.string()),
            "taken_at": pa.array([_zoneless(r[1]) for r in _TIMED_ROWS], pa.string()),
            "votes": pa.array([r[2] for r in _TIMED_ROWS], pa.int64()),
            "loaded_at": pa.array([_zoneless(r[3]) for r in _TIMED_ROWS], pa.string()),
        }
    )
    part = write_full_part(volume, _TIMED, "", held, "inc:1")
    publish_full_manifest(volume, term=1, tables={_TIMED: FullTable(version="inc:1", parts=(part,))})
    sampler = DeltaDriftSampler(
        [_TIMED_FOLLOWED],
        l3,
        generation=log.current,
        changes=log,
        holds_lease=lambda: True,
        root=volume,
        sample_keys=len(_TIMED_ROWS),
        sample_seconds=0,
    )
    return l3, sampler


def _named(state: str, taken_at: datetime) -> tuple[str, str]:
    return (state, key_text(taken_at, instant=True))


async def test_a_timestamp_spelled_without_its_zone_is_the_instant_l3_answers(tmp_path: Path) -> None:
    """Flips if the sample compares a ``timestamptz`` column's text rather than its instant: the full spells each
    timestamp, in the key and out of it, with no zone (as a delta file of a warehouse export does), L3 answers the
    same instants as the rail spells them (``...Z``), and every row would differ (cobalt dev and prod: 287-300 of
    300 sampled keys a load)."""
    _l3, sampler = _timed_world(tmp_path)
    assert await sampler.sample() == {_TIMED: []}


async def test_a_timestamp_or_value_that_truly_differs_is_still_found(tmp_path: Path) -> None:
    """Flips if comparing instants hides a real difference: a non-key instant one second off, another column off, or
    a key whose instant L3 holds one second later (the full's key then gone from L3), each reported by its key."""
    l3, sampler = _timed_world(tmp_path)
    state, taken_at, votes, loaded_at = _TIMED_ROWS[1]
    l3.put_timed([(state, taken_at, votes, loaded_at + timedelta(seconds=1))])
    assert await sampler.sample() == {_TIMED: [_named(state, taken_at)]}
    l3.put_timed([_TIMED_ROWS[1]])
    state, taken_at, votes, loaded_at = _TIMED_ROWS[2]
    l3.put_timed([(state, taken_at, votes + 1, loaded_at)])
    assert await sampler.sample() == {_TIMED: [_named(state, taken_at)]}
    l3.put_timed([_TIMED_ROWS[2]])
    state, taken_at, votes, loaded_at = _TIMED_ROWS[3]
    l3.drop(state, taken_at)
    l3.put_timed([(state, taken_at + timedelta(seconds=1), votes, loaded_at)])
    assert await sampler.sample() == {_TIMED: [_named(state, taken_at)]}
