"""rows lent to the file-set writer from a claimed worker result (:class:`~threetears.core.collections.file_sets.
SegmentRows`): the files are byte for byte the handed path's, no row is copied into a hand-off on the way, and the
result's files go once the caller closes it, whether the write succeeded, failed or was cancelled.

Why: a caller whose rows already sit in a worker's result copied them into a new hand-off, on a thread, before the
writer took them: every written row twice (audit 2026-12-02).
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pyarrow as pa
import pytest

from threetears.core.collections.file_set_files import file_set_dir
from threetears.core.collections.file_sets import FileSetSpec, FileSetTable, FileSetWriter, SegmentRows
from threetears.core.process_workers import ProcessWorkers
from threetears.core.shared_arrow import MappedSegment, SharedArrowStore

_COUNTS = pa.schema(
    [
        pa.field("race_id", pa.string(), nullable=False),
        pa.field("county", pa.int32(), nullable=False),
        pa.field("votes", pa.int64()),
    ]
)
_KEYS = pa.schema([_COUNTS.field("race_id"), _COUNTS.field("county")])
_SPEC = FileSetSpec(
    set_name="lent", cut="TX", tables={"counts": FileSetTable(schema=_COUNTS, key=("race_id", "county"), kind="newest")}
)
_T0 = datetime(2026, 11, 3, 23, 0, tzinfo=UTC)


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


def _claimed(store: SharedArrowStore, tables: dict[str, pa.Table]) -> MappedSegment:
    """a worker's result as the serving process holds it: written into a slot, then claimed."""
    slot = store.reserve(8 << 20)
    slot.write(tables)
    segment = store.claim(slot)
    assert segment is not None
    return segment


def _files(directory: Path) -> dict[str, bytes]:
    return {
        str(path.relative_to(directory)): path.read_bytes() for path in sorted(directory.rglob("*")) if path.is_file()
    }


@pytest.fixture
async def workers() -> AsyncIterator[ProcessWorkers]:
    # one worker, so a job submitted after another runs after it ends (the cancel test waits on that)
    made = ProcessWorkers(workers=1, name="test lent file sets")
    try:
        yield made
    finally:
        await made.close()


@pytest.fixture
def store(tmp_path: Path) -> SharedArrowStore:
    return SharedArrowStore(tmp_path / "shm", max_bytes=1 << 30)


def _poison(store: SharedArrowStore, monkeypatch: pytest.MonkeyPatch) -> None:
    """a hand-off made from here on fails the test: lent rows must never be copied into one."""

    def refused(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("lent rows were copied into a hand-off")

    monkeypatch.setattr(store, "hand", refused)


async def test_lent_rows_write_the_handed_paths_bytes_and_are_never_copied(
    tmp_path: Path, store: SharedArrowStore, workers: ProcessWorkers, monkeypatch: pytest.MonkeyPatch
) -> None:
    full = _counts(0, 200, 1_000)
    changed = _counts(150, 80, 5_000)
    deleted = _keys([3, 4, 5])
    first = pa.table({"opening": pa.array(["r1", "r2"], pa.string())})

    handed_root = tmp_path / "handed"
    handed = FileSetWriter(handed_root, workers=workers, handoff=store)
    await handed.write_full(_SPEC, 1, {"counts": full}, data_time=_T0)
    await handed.write_version(_SPEC, 2, {"counts": changed}, {"counts": deleted}, data_time=_T0 + timedelta(1))
    await handed.write_first(_SPEC, 2, {"first": first})

    segment = _claimed(store, {"f": full, "r": changed, "x": deleted, "v": first})
    made = store.status()["handoffs_made"]
    _poison(store, monkeypatch)
    lent_root = tmp_path / "lent"
    lent = FileSetWriter(lent_root, workers=workers, handoff=store)
    try:
        await lent.write_full(_SPEC, 1, {"counts": SegmentRows(segment, "f")}, data_time=_T0)
        await lent.write_version(
            _SPEC,
            2,
            {"counts": SegmentRows(segment, "r")},
            {"counts": SegmentRows(segment, "x")},
            data_time=_T0 + timedelta(1),
        )
        await lent.write_first(_SPEC, 2, {"first": SegmentRows(segment, "v")})
    finally:
        segment.close()

    assert store.status()["handoffs_made"] == made
    written = await asyncio.to_thread(_files, file_set_dir(lent_root, _SPEC.set_name, _SPEC.cut))
    assert written == await asyncio.to_thread(_files, file_set_dir(handed_root, _SPEC.set_name, _SPEC.cut))
    assert any(name.startswith("d/") for name in written)
    assert store.segments() == ()


async def test_lent_and_handed_rows_mix_in_one_write(
    tmp_path: Path, store: SharedArrowStore, workers: ProcessWorkers
) -> None:
    writer = FileSetWriter(tmp_path / "volume", workers=workers, handoff=store)
    await writer.write_full(_SPEC, 1, {"counts": _counts(0, 20, 1)}, data_time=_T0)
    segment = _claimed(store, {"x": _keys([1, 2])})
    made = store.status()["handoffs_made"]
    try:
        record = await writer.write_version(
            _SPEC, 2, {"counts": _counts(10, 5, 9)}, {"counts": SegmentRows(segment, "x")}, data_time=_T0
        )
    finally:
        segment.close()
    # the plain rows were handed (one hand-off), the lent ones not
    assert store.status()["handoffs_made"] == made + 1
    assert record.written[0]["kind"] == "d"
    assert store.segments() == () and store.handoffs() == ()


async def test_a_failed_write_lets_the_result_go(
    tmp_path: Path, store: SharedArrowStore, workers: ProcessWorkers
) -> None:
    writer = FileSetWriter(tmp_path / "volume", workers=workers, handoff=store)
    await writer.write_full(_SPEC, 1, {"counts": _counts(0, 20, 1)}, data_time=_T0)
    # a cleared prefix holding a null (no key does): the worker refuses it after mapping the lent rows, the serving
    # process having checked the prefix's columns alone (``file_set_files._cleared``)
    segment = _claimed(store, {"r": _counts(1, 1, 7), "c": pa.table({"race_id": pa.array([None], pa.string())})})
    try:
        with pytest.raises(ValueError, match="a cleared prefix holds a null"):
            await writer.write_version(
                _SPEC,
                2,
                {"counts": SegmentRows(segment, "r")},
                {},
                data_time=_T0,
                cleared={"counts": [SegmentRows(segment, "c")]},
            )
    finally:
        segment.close()
    # the worker let the result go as it failed: the caller's close removed its files at once
    assert store.segments() == ()


async def test_a_cancelled_write_lets_the_result_go_once_its_worker_ends(
    tmp_path: Path, store: SharedArrowStore, workers: ProcessWorkers
) -> None:
    writer = FileSetWriter(tmp_path / "volume", workers=workers, handoff=store)
    segment = _claimed(store, {"f": _counts(0, 50_000, 1)})
    writing = asyncio.create_task(writer.write_full(_SPEC, 1, {"counts": SegmentRows(segment, "f")}, data_time=_T0))
    await asyncio.sleep(0)  # one turn: the write under way, its job submitted or about to be
    writing.cancel()
    with pytest.raises(asyncio.CancelledError):
        await writing
    # the caller closes at once, as a cancelled caller's cleanup does; the worker may still be reading
    segment.close()
    # the one worker runs jobs in turn: once a later job answers, the cancelled one has ended
    other = _claimed(store, {"f": _counts(0, 5, 1)})
    try:
        spec = FileSetSpec(set_name="after", cut="TX", tables=_SPEC.tables)
        await writer.write_full(spec, 1, {"counts": SegmentRows(other, "f")}, data_time=_T0)
    finally:
        other.close()
    store.sweep()
    assert store.segments() == ()
    assert store.handoffs() == ()


async def test_a_closed_or_unknown_result_is_refused_before_any_work(
    tmp_path: Path, store: SharedArrowStore, workers: ProcessWorkers
) -> None:
    writer = FileSetWriter(tmp_path / "volume", workers=workers, handoff=store)
    segment = _claimed(store, {"f": _counts(0, 5, 1)})
    with pytest.raises(KeyError, match="missing"):
        await writer.write_full(_SPEC, 1, {"counts": SegmentRows(segment, "missing")}, data_time=_T0)
    with pytest.raises(KeyError, match="missing"):
        segment.lend({"f", "missing"})
    segment.close()
    with pytest.raises(KeyError, match="or is closed"):
        await writer.write_full(_SPEC, 1, {"counts": SegmentRows(segment, "f")}, data_time=_T0)
    with pytest.raises(ValueError, match="closed"):
        segment.lend({"f"})
    assert not file_set_dir(tmp_path / "volume", _SPEC.set_name, _SPEC.cut).exists()
