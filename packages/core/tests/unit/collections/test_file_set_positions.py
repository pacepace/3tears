"""a file set's files carry the source positions they cover (:class:`~threetears.core.collections.file_sets.
FileSetPositions`): given on a full, a delta and (from its version) a first view, they are listed on each file's entry,
the version's record and ``live.json``, and read back from ``live.json`` alone, no data file opened. A listing written
without them reads as "not recorded"; a failed or cancelled write lists none; the data files' bytes are the same with
and without them; and positions that are not short strings are refused before any work.

Why: a consumer (the reports pod's ``pod/cut_claims.py``) must find where a cut's files stand per source table from
the listing on the volume, so any pod carries a set on from where another left it, nothing held in a pod's memory.
"""

from __future__ import annotations

import asyncio
import io
import os
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pyarrow as pa
import pytest

from threetears.core.collections.file_set_files import (
    file_set_dir,
    read_live_merged,
    read_live_merged_listed,
    read_live_positions,
    read_live_record,
)
from threetears.core.collections.file_sets import (
    FileSetPositions,
    FileSetSpec,
    FileSetTable,
    FileSetWriter,
)
from threetears.core.process_workers import ProcessWorkers
from threetears.core.shared_arrow import SharedArrowStore

_COUNTS = pa.schema(
    [
        pa.field("race_id", pa.string(), nullable=False),
        pa.field("county", pa.int32(), nullable=False),
        pa.field("votes", pa.int64()),
    ]
)
_KEYS = pa.schema([_COUNTS.field("race_id"), _COUNTS.field("county")])
_TABLES = {"counts": FileSetTable(schema=_COUNTS, key=("race_id", "county"), kind="newest")}
_T0 = datetime(2026, 11, 3, 23, 0, tzinfo=UTC)
_DATA_SUFFIXES = (".arrow", ".arrow.gz")


def _spec(set_name: str, **tiering: Any) -> FileSetSpec:
    return FileSetSpec(set_name=set_name, cut="TX", tables=_TABLES, **tiering)


def _at(version: int) -> datetime:
    return _T0 + timedelta(minutes=version)


def _counts(start: int, rows: int, votes: int) -> pa.Table:
    return pa.table(
        {
            "race_id": pa.array([f"r{n % 7}" for n in range(start, start + rows)], pa.string()),
            "county": pa.array(list(range(start, start + rows)), pa.int32()),
            "votes": pa.array([votes + n for n in range(rows)], pa.int64()),
        },
        schema=_COUNTS,
    )


def _keys(counties: list[int]) -> pa.Table:
    return pa.table(
        {
            "race_id": pa.array([f"r{n % 7}" for n in counties], pa.string()),
            "county": pa.array(counties, pa.int32()),
        },
        schema=_KEYS,
    )


def _at_count(count: int) -> dict[str, str]:
    """the pipeline's positions after ``count`` moves: two source tables, opaque ``{incarnation}:{N}`` text."""
    return {"lsf_results": f"inc-a:{count}", "race_calls": f"inc-b:{count * 2}"}


@pytest.fixture
async def workers() -> AsyncIterator[ProcessWorkers]:
    # one worker, so a job submitted after another runs after it ends (the cancel test waits on that)
    made = ProcessWorkers(workers=1, name="test file set positions")
    try:
        yield made
    finally:
        await made.close()


@pytest.fixture
def store(tmp_path: Path) -> SharedArrowStore:
    return SharedArrowStore(tmp_path / "shm", max_bytes=1 << 30)


@pytest.fixture
def writer(tmp_path: Path, workers: ProcessWorkers, store: SharedArrowStore) -> FileSetWriter:
    return FileSetWriter(tmp_path / "volume", workers=workers, handoff=store)


def _data_files(directory: Path) -> dict[str, bytes]:
    return {
        str(path.relative_to(directory)): path.read_bytes()
        for path in sorted(directory.rglob("*"))
        if path.is_file() and path.name.endswith(_DATA_SUFFIXES)
    }


async def _night(writer: FileSetWriter, spec: FileSetSpec, versions: int, *, positions: bool) -> None:
    """a full at version 0, then ``versions`` deltas, each with its positions when ``positions``."""
    await writer.write_full(
        spec, 0, {"counts": _counts(0, 40, 1)}, data_time=_at(0), reached=_at_count(0) if positions else None
    )
    for version in range(1, versions + 1):
        await writer.write_version(
            spec,
            version,
            {"counts": _counts(version * 3, 4, version * 100)},
            {"counts": _keys([version + 20])},
            data_time=_at(version),
            start=_at_count(version - 1) if positions else None,
            reached=_at_count(version) if positions else None,
        )


async def test_positions_round_trip_on_a_full_a_delta_and_a_first_view(writer: FileSetWriter) -> None:
    """the full lists ``reached`` alone, the delta ``start`` and ``reached``, the first view its version's
    ``reached``; the record, the live chain and the typed read all say the same."""
    spec = _spec("round", full_share=1e9)
    full = await writer.write_full(spec, 0, {"counts": _counts(0, 40, 1)}, data_time=_at(0), reached=_at_count(0))
    assert full.positions == FileSetPositions(start=None, reached=_at_count(0))
    assert FileSetPositions.of(full.written[0]) == FileSetPositions(start=None, reached=_at_count(0))
    assert await writer.live_positions(spec.set_name, spec.cut) == FileSetPositions(reached=_at_count(0))

    delta = await writer.write_version(
        spec,
        1,
        {"counts": _counts(3, 4, 100)},
        {},
        data_time=_at(1),
        start=_at_count(0),
        reached=_at_count(1),
    )
    assert delta.positions == FileSetPositions(start=_at_count(0), reached=_at_count(1))
    assert [entry["kind"] for entry in delta.written] == ["d"]
    assert FileSetPositions.of(delta.written[0]) == delta.positions
    # the live chain: the full as it was listed, then the delta
    chain = [FileSetPositions.of(entry) for entry in delta.live["files"]]
    assert chain == [FileSetPositions(reached=_at_count(0)), delta.positions]
    live = await writer.live_positions(spec.set_name, spec.cut)
    assert live == delta.positions and live.recorded

    first = await writer.write_first(spec, 1, {"opening": pa.table({"race_id": pa.array(["r1"], pa.string())})})
    assert first.written[-1]["kind"] == "first"
    assert FileSetPositions.of(first.written[-1]) == FileSetPositions(reached=_at_count(1))
    # the live chain read whole carries each file's positions, the first view's last
    held = await writer.live(spec.set_name, spec.cut)
    assert held is not None
    assert [FileSetPositions.of(entry) for entry in held["files"]] == [*chain, FileSetPositions(reached=_at_count(1))]
    assert FileSetPositions.of(held) == delta.positions
    again = await writer.record(spec.set_name, spec.cut, 1)
    assert again is not None and again.positions == delta.positions


async def test_a_bundle_and_a_rebuilt_full_cover_what_they_merge(writer: FileSetWriter) -> None:
    """a bundle starts where its first delta did and reaches its version's ``reached``; a full rebuilt by merge
    reaches its version's ``reached`` and has no ``start``."""
    spec = _spec("tiers", fan_out=2, full_share=1e9)
    await _night(writer, spec, 1, positions=True)
    record = await writer.write_version(
        spec, 2, {"counts": _counts(9, 3, 5)}, {}, data_time=_at(2), start=_at_count(1), reached=_at_count(2)
    )
    assert [entry["kind"] for entry in record.written] == ["d", "b1"]
    assert FileSetPositions.of(record.written[1]) == FileSetPositions(start=_at_count(0), reached=_at_count(2))

    rebuilt_spec = _spec("rebuilt", full_share=1e-9)
    await writer.write_full(rebuilt_spec, 0, {"counts": _counts(0, 40, 1)}, data_time=_at(0), reached=_at_count(0))
    rebuilt = await writer.write_version(
        rebuilt_spec, 1, {"counts": _counts(3, 4, 7)}, {}, data_time=_at(1), start=_at_count(0), reached=_at_count(1)
    )
    assert [entry["kind"] for entry in rebuilt.written] == ["d", "full"]
    assert FileSetPositions.of(rebuilt.written[1]) == FileSetPositions(reached=_at_count(1))
    assert [FileSetPositions.of(entry) for entry in rebuilt.live["files"]] == [FileSetPositions(reached=_at_count(1))]
    # the version is a delta's, so live.json still names where it started
    assert await writer.live_positions(rebuilt_spec.set_name, rebuilt_spec.cut) == rebuilt.positions


async def test_where_a_set_stands_is_read_without_opening_a_data_file(
    writer: FileSetWriter, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``read_live_positions`` and ``read_live_record`` open only listings: every open is counted, and with every
    data file gone from the volume both still answer."""
    spec = _spec("unread", fan_out=2, full_share=1e9)
    await _night(writer, spec, 3, positions=True)
    await writer.write_first(spec, 3, {"opening": pa.table({"race_id": pa.array(["r1"], pa.string())})})
    root = tmp_path / "volume"
    directory = file_set_dir(root, spec.set_name, spec.cut)
    data = [path for path in directory.rglob("*") if path.is_file() and path.name.endswith(_DATA_SUFFIXES)]
    assert data
    for path in data:
        path.unlink()

    opened: list[str] = []
    real_io_open, real_os_open = io.open, os.open

    def counted_io_open(file: Any, *args: Any, **kwargs: Any) -> Any:
        opened.append(str(file))
        return real_io_open(file, *args, **kwargs)

    def counted_os_open(path: Any, *args: Any, **kwargs: Any) -> Any:
        opened.append(str(path))
        return real_os_open(path, *args, **kwargs)

    monkeypatch.setattr(io, "open", counted_io_open)
    monkeypatch.setattr(os, "open", counted_os_open)
    positions = read_live_positions(root, spec.set_name, spec.cut)
    positions_opens = list(opened)
    record = read_live_record(root, spec.set_name, spec.cut, with_times=True)
    monkeypatch.undo()

    assert positions == FileSetPositions(start=_at_count(2), reached=_at_count(3))
    assert positions_opens == [str(directory / "live.json")]
    assert record is not None and FileSetPositions.of(record) == positions
    assert opened and all(name.endswith(".json") for name in opened)


async def test_a_listing_without_positions_reads_as_not_recorded(writer: FileSetWriter, tmp_path: Path) -> None:
    """a cut written without positions (as every cut before them) answers "not recorded", never an error, and its
    entries keep the shape they always had; a later version with positions builds on it, its bundle naming no
    ``start`` its first delta never had."""
    spec = _spec("older", fan_out=2, full_share=1e9)
    await _night(writer, spec, 1, positions=False)
    live = await writer.live_positions(spec.set_name, spec.cut)
    assert live == FileSetPositions(start=None, reached=None) and not live.recorded
    held = read_live_record(tmp_path / "volume", spec.set_name, spec.cut)
    assert held is not None
    assert all("start" not in entry and "reached" not in entry for entry in [held, *held["files"]])
    record = await writer.record(spec.set_name, spec.cut, 1)
    assert record is not None and not record.positions.recorded

    newer = await writer.write_version(
        spec, 2, {"counts": _counts(9, 3, 5)}, {}, data_time=_at(2), start=_at_count(1), reached=_at_count(2)
    )
    assert [entry["kind"] for entry in newer.written] == ["d", "b1"]
    assert FileSetPositions.of(newer.written[1]) == FileSetPositions(start=None, reached=_at_count(2))
    assert await writer.live_positions(spec.set_name, spec.cut) == newer.positions
    assert await writer.live_positions(spec.set_name, "nothing") is None


async def test_a_failed_write_lists_no_positions(writer: FileSetWriter, tmp_path: Path) -> None:
    """a write the worker refuses, and one that fails after its data file is written but before its record, list
    nothing: ``live.json`` names the previous version's positions, no record names the new ones; the retry lists
    them."""
    spec = _spec("failed", fan_out=2, full_share=1e9)
    await _night(writer, spec, 1, positions=True)
    directory = file_set_dir(tmp_path / "volume", spec.set_name, spec.cut)
    before = await writer.live_positions(spec.set_name, spec.cut)
    assert before == FileSetPositions(start=_at_count(0), reached=_at_count(1))

    # a cleared prefix holding a null (no key does): refused in the worker (``file_set_files._cleared``)
    with pytest.raises(ValueError, match="a cleared prefix holds a null"):
        await writer.write_version(
            spec,
            2,
            {"counts": _counts(1, 1, 7)},
            {},
            cleared={"counts": [pa.table({"race_id": pa.array([None], pa.string())})]},
            data_time=_at(2),
            start=_at_count(1),
            reached=_at_count(2),
        )
    assert await writer.live_positions(spec.set_name, spec.cut) == before

    # the bundle's directory taken by a plain file: version 2's delta is written, then its bundle fails
    (directory / "b1").write_bytes(b"in the way")
    with pytest.raises(OSError):
        await writer.write_version(
            spec, 2, {"counts": _counts(9, 3, 5)}, {}, data_time=_at(2), start=_at_count(1), reached=_at_count(2)
        )
    assert (directory / "d" / "1-2.arrow").is_file()
    assert not (directory / "versions" / "2.json").exists()
    assert await writer.live_positions(spec.set_name, spec.cut) == before

    (directory / "b1").unlink()
    retried = await writer.write_version(
        spec, 2, {"counts": _counts(9, 3, 5)}, {}, data_time=_at(2), start=_at_count(1), reached=_at_count(2)
    )
    assert (
        await writer.live_positions(spec.set_name, spec.cut)
        == retried.positions
        == FileSetPositions(start=_at_count(1), reached=_at_count(2))
    )


async def test_a_cancelled_write_lists_no_positions_or_its_whole_version(writer: FileSetWriter, tmp_path: Path) -> None:
    """a write cancelled before its job is submitted lists nothing; one cancelled while its job runs lists either
    nothing or its whole version, positions with it: never a version without its positions."""
    spec = _spec("cancelled", full_share=1e9)
    await _night(writer, spec, 1, positions=True)
    before = await writer.live_positions(spec.set_name, spec.cut)
    directory = file_set_dir(tmp_path / "volume", spec.set_name, spec.cut)

    def write(version: int) -> Any:
        return writer.write_version(
            spec,
            version,
            {"counts": _counts(version, 30_000, version)},
            {},
            data_time=_at(version),
            start=_at_count(version - 1),
            reached=_at_count(version),
        )

    # cancelled at its first wait (the rows' hand-off, on a thread): its job is never submitted
    writing = asyncio.create_task(write(2))
    await asyncio.sleep(0)
    writing.cancel()
    with pytest.raises(asyncio.CancelledError):
        await writing
    # the one worker runs jobs in turn: once a later job answers, nothing of the cancelled one can still run
    await writer.write_full(_spec("after"), 0, {"counts": _counts(0, 5, 1)}, data_time=_at(0))
    assert not (directory / "versions" / "2.json").exists()
    assert await writer.live_positions(spec.set_name, spec.cut) == before

    # cancelled a few turns in, its job maybe under way: the worker finishes or never starts it
    writing = asyncio.create_task(write(2))
    for _ in range(20):
        await asyncio.sleep(0)
    writing.cancel()
    with pytest.raises(asyncio.CancelledError):
        await writing
    await writer.write_full(_spec("after2"), 0, {"counts": _counts(0, 5, 1)}, data_time=_at(0))
    live = await writer.live_positions(spec.set_name, spec.cut)
    if (directory / "versions" / "2.json").exists():
        assert live == FileSetPositions(start=_at_count(1), reached=_at_count(2))
    else:
        assert live == before


async def test_the_data_files_are_the_same_bytes_with_and_without_positions(
    tmp_path: Path, workers: ProcessWorkers, store: SharedArrowStore
) -> None:
    """positions live in the listings only: every data file and gzip is byte for byte the same either way."""
    with_positions = FileSetWriter(tmp_path / "with", workers=workers, handoff=store)
    without = FileSetWriter(tmp_path / "without", workers=workers, handoff=store)
    # one cut that bundles (no full rebuilt) and one that rebuilds a full at every version
    for spec, kinds in (
        (_spec("bundles", fan_out=2, levels=2, full_share=1e9), {"full", "d", "b1", "b2"}),
        (_spec("rebuilds", full_share=1e-9), {"full", "d"}),
    ):
        await _night(with_positions, spec, 6, positions=True)
        await _night(without, spec, 6, positions=False)
        written = await asyncio.to_thread(_data_files, file_set_dir(tmp_path / "with", spec.set_name, spec.cut))
        assert {name.split("/")[0] for name in written} == kinds
        assert written == await asyncio.to_thread(
            _data_files, file_set_dir(tmp_path / "without", spec.set_name, spec.cut)
        )


@pytest.mark.parametrize(
    ("start", "reached", "error", "match"),
    [
        ({"lsf_results": "inc-a:0"}, None, ValueError, "says where it reaches"),
        ({"lsf_results": "inc-a:0", "race_calls": "inc-b:0"}, {"lsf_results": "inc-a:1"}, ValueError, "race_calls"),
        (None, {"": "inc-a:1"}, ValueError, "1 to 128 characters"),
        (None, {"lsf_results": ""}, ValueError, "1 to 128 characters"),
        (None, {"lsf_results": "x" * 129}, ValueError, "1 to 128 characters"),
        (None, {f"t{n}": "inc-a:1" for n in range(65)}, ValueError, "more than 64"),
        (None, {"lsf_results": 1}, TypeError, "is a string"),
        (None, [("lsf_results", "inc-a:1")], TypeError, "a mapping"),
    ],
)
async def test_positions_that_are_not_short_strings_are_refused_before_any_work(
    writer: FileSetWriter, tmp_path: Path, start: Any, reached: Any, error: type[Exception], match: str
) -> None:
    spec = _spec("refused")
    await writer.write_full(spec, 0, {"counts": _counts(0, 5, 1)}, data_time=_at(0), reached=_at_count(0))
    with pytest.raises(error, match=match):
        await writer.write_version(
            spec, 1, {"counts": _counts(1, 1, 7)}, {}, data_time=_at(1), start=start, reached=reached
        )
    assert not (file_set_dir(tmp_path / "volume", spec.set_name, spec.cut) / "d").exists()
    if start is None:
        # a full's reached is held to the same bounds, refused before its job too
        with pytest.raises(error, match=match):
            await writer.write_full(
                _spec("refused_full"), 0, {"counts": _counts(0, 5, 1)}, data_time=_at(0), reached=reached
            )
        assert not file_set_dir(tmp_path / "volume", "refused_full", "TX").exists()


async def test_the_data_version_round_trips_on_a_full_a_delta_a_bundle_and_a_rebuilt_full(
    writer: FileSetWriter, tmp_path: Path
) -> None:
    """a caller's data version (the version of the data its rows were read at, apart from the number the files are
    listed at) is listed on every file a version writes, its record and ``live.json``, and read back by
    ``FileSetPositions`` from the reads made already: ``read_live_positions``, a record's ``positions``, and
    ``read_live_merged_listed`` (the merged rows with the chain's standing, one ``live.json`` read).

    WHY (owner-approved, cobalt dev 2026-12-16): hand-rebuilt cuts numbered 30186-30188 from a copy at data version
    30151 were judged "files ahead" for good by positions that moved with no data change; the data version names the
    data the files hold."""
    spec = _spec("dataver", fan_out=2, full_share=1e9)
    full = await writer.write_full(
        spec, 30186, {"counts": _counts(0, 40, 1)}, data_time=_at(0), reached=_at_count(0), data_version=30151
    )
    assert full.positions.data_version == 30151
    assert [entry["data_version"] for entry in full.written] == [30151]
    assert full.live["data_version"] == 30151
    listed = await writer.live_positions(spec.set_name, spec.cut)
    assert listed is not None and (listed.version, listed.data_version) == (30186, 30151)
    # not a position: two listings naming the same positions are equal whatever data version they record
    assert listed == FileSetPositions(reached=_at_count(0))

    one = await writer.write_version(
        spec,
        30190,
        {"counts": _counts(3, 4, 100)},
        {},
        data_time=_at(1),
        start=_at_count(0),
        reached=_at_count(1),
        data_version=30190,
    )
    two = await writer.write_version(
        spec,
        30191,
        {"counts": _counts(9, 3, 5)},
        {},
        data_time=_at(2),
        start=_at_count(1),
        reached=_at_count(2),
        data_version=30191,
    )
    assert [entry["kind"] for entry in two.written] == ["d", "b1"]
    assert [entry["data_version"] for entry in two.written] == [30191, 30191]
    assert [FileSetPositions.of(entry).data_version for entry in two.live["files"]] == [30151, 30190, 30191, 30191]
    assert one.positions.data_version == 30190
    again = await writer.record(spec.set_name, spec.cut, 30191)
    assert again is not None and again.positions.data_version == 30191
    standing, rows = read_live_merged_listed(tmp_path / "volume", spec.set_name, spec.cut, spec.plans())
    assert (standing.version, standing.data_version, standing.reached) == (30191, 30191, _at_count(2))
    version, same = read_live_merged(tmp_path / "volume", spec.set_name, spec.cut, spec.plans())
    assert version == 30191 and same["counts"].equals(rows["counts"])

    rebuilt_spec = _spec("dataver_rebuilt", full_share=1e-9)
    await writer.write_full(rebuilt_spec, 0, {"counts": _counts(0, 40, 1)}, data_time=_at(0), data_version=7)
    rebuilt = await writer.write_version(
        rebuilt_spec, 1, {"counts": _counts(3, 4, 7)}, {}, data_time=_at(1), data_version=9
    )
    assert [(entry["kind"], entry["data_version"]) for entry in rebuilt.written] == [("d", 9), ("full", 9)]
    assert [FileSetPositions.of(entry).data_version for entry in rebuilt.live["files"]] == [9]


async def test_a_chain_without_a_data_version_reads_as_before(writer: FileSetWriter, tmp_path: Path) -> None:
    """a cut written with no data version (every cut before it was recorded, or an older writer in a rollout) answers
    None from every reader, never an error, its listings keep the shape they had; a version written with one on top of
    it lists its own and carries the older entries as they were; and one written without one after it reads None
    again, so a reader never takes an older version's data version for the newest's."""
    spec = _spec("no_dataver", fan_out=4, full_share=1e9)
    await _night(writer, spec, 1, positions=True)
    root = tmp_path / "volume"
    held = read_live_record(root, spec.set_name, spec.cut)
    assert held is not None
    assert all("data_version" not in entry for entry in [held, *held["files"]])
    listed = read_live_positions(root, spec.set_name, spec.cut)
    assert listed is not None and listed.data_version is None and listed.recorded
    standing, _rows = read_live_merged_listed(root, spec.set_name, spec.cut, spec.plans())
    assert (standing.version, standing.data_version) == (1, None)

    newer = await writer.write_version(
        spec,
        2,
        {"counts": _counts(9, 3, 5)},
        {},
        data_time=_at(2),
        start=_at_count(1),
        reached=_at_count(2),
        data_version=2,
    )
    assert [FileSetPositions.of(entry).data_version for entry in newer.live["files"]] == [None, None, 2]
    later = await writer.write_version(
        spec, 3, {"counts": _counts(12, 3, 6)}, {}, data_time=_at(3), start=_at_count(2), reached=_at_count(3)
    )
    assert "data_version" not in later.live and later.positions.data_version is None
    found = read_live_positions(root, spec.set_name, spec.cut)
    assert found is not None and found.data_version is None


@pytest.mark.parametrize(
    ("data_version", "error"), [(-1, ValueError), (True, TypeError), ("30151", TypeError), (1.5, TypeError)]
)
async def test_a_data_version_that_is_not_a_whole_number_is_refused_before_any_work(
    writer: FileSetWriter, tmp_path: Path, data_version: Any, error: type[Exception]
) -> None:
    spec = _spec("dataver_refused")
    with pytest.raises(error, match="data_version"):
        await writer.write_full(spec, 0, {"counts": _counts(0, 5, 1)}, data_time=_at(0), data_version=data_version)
    assert not file_set_dir(tmp_path / "volume", spec.set_name, spec.cut).exists()
    await writer.write_full(spec, 0, {"counts": _counts(0, 5, 1)}, data_time=_at(0))
    with pytest.raises(error, match="data_version"):
        await writer.write_version(
            spec, 1, {"counts": _counts(1, 1, 7)}, {}, data_time=_at(1), data_version=data_version
        )
    assert not (file_set_dir(tmp_path / "volume", spec.set_name, spec.cut) / "d").exists()
