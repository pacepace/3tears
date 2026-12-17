"""a file-set write cancelled at any of its awaits leaves nothing of the store's held once its call has ended: the
rows' hand-off is released whether the cancel came before the hand, while it was written, while the job ran or while
the hand-off was being released; and rows lent from a claimed result, closed by their cancelled caller while the
worker is mid-read, are still read whole, their files kept until the worker lets go and gone at the first sweep after.

Why: the hand ran on a thread a cancel cannot stop, awaited bare: a caller cancelled meanwhile left at once, and the
hand-off the thread then made was never released (held in the store's room until the process ended; reported by the
builder of the lent rows, 2026-12-02).

Each await is reached by a gate, never by a sleep: the writer's worker here runs each job on a thread of this process
(:class:`_GatedWorkers`, as a worker process would, outside the caller's task), so the test holds it, and the store's
hand and release, at a known point, and counts what the store holds from its own accounting.
"""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pyarrow as pa
import pytest

from threetears.core.collections.file_sets import FileSetSpec, FileSetTable, FileSetVersion, FileSetWriter, SegmentRows
from threetears.core.process_workers import JobCost, JobMeter, ProcessWorkers
from threetears.core.shared_arrow import MappedSegment, SegmentTables, SharedArrowStore

_COUNTS = pa.schema(
    [
        pa.field("race_id", pa.string(), nullable=False),
        pa.field("county", pa.int32(), nullable=False),
        pa.field("votes", pa.int64()),
    ]
)
_SPEC = FileSetSpec(
    set_name="cancel",
    cut="TX",
    tables={"counts": FileSetTable(schema=_COUNTS, key=("race_id", "county"), kind="newest")},
)
_T0 = datetime(2026, 11, 3, 23, 0, tzinfo=UTC)
#: the most a gate's wait may take before the test fails: a guard against a hang, never a measure
_HANG_GUARD = 30.0


def _counts(start: int, rows: int, votes: int) -> pa.Table:
    return pa.table(
        {
            "race_id": pa.array([f"r{n % 7}" for n in range(start, start + rows)], pa.string()),
            "county": pa.array(list(range(start, start + rows)), pa.int32()),
            "votes": pa.array([votes + n for n in range(rows)], pa.int64()),
        },
        schema=_COUNTS,
    )


class _Gate:
    """a point a thread stops at while armed: ``entered`` once it is there, on through ``go``, ``left`` once past
    what it gates. Unarmed, it passes."""

    def __init__(self) -> None:
        self.armed = False
        self.entered = threading.Event()
        self.go = threading.Event()
        self.left = threading.Event()

    def stop_here(self) -> None:
        if self.armed:
            self.entered.set()
            assert self.go.wait(_HANG_GUARD), "a gate was never opened"

    async def reached(self) -> None:
        assert await asyncio.to_thread(self.entered.wait, _HANG_GUARD), "a gate was never reached"

    async def passed(self) -> None:
        assert await asyncio.to_thread(self.left.wait, _HANG_GUARD), "a gated step never ended"


class _GatedWorkers(ProcessWorkers):
    """the writer's worker, each job run on a thread of this process, held at ``gate`` before it starts: a cancel of
    its caller leaves it running, as it leaves a worker process's job, and the test sees how the job ended."""

    def __init__(self) -> None:
        super().__init__(workers=1, name="test cancelled file sets")
        self.gate = _Gate()
        self.outcome: Any = None

    async def run_costed(self, job: Callable[..., Any], *args: Any, inline: bool = False) -> tuple[Any, JobCost]:
        # ``run`` answers through this, and the writer asks for its job's cost: either way the job is gated here
        def held() -> tuple[Any, JobCost]:
            meter = JobMeter(inline=True)
            try:
                self.gate.stop_here()
                self.outcome = job(*args)
            except Exception as exc:
                self.outcome = exc
                raise
            finally:
                self.gate.left.set()
            return self.outcome, JobCost.of_plain(meter.ended())

        return await asyncio.to_thread(held)


def _gated(store: SharedArrowStore, monkeypatch: pytest.MonkeyPatch, method: str) -> _Gate:
    """the store's ``method`` (``hand`` or ``release``) held at a gate before it runs, its end marked."""
    gate = _Gate()
    original = getattr(store, method)

    def gated(*args: Any, **kwargs: Any) -> Any:
        try:
            gate.stop_here()
            return original(*args, **kwargs)
        finally:
            gate.left.set()

    monkeypatch.setattr(store, method, gated)
    return gate


@pytest.fixture
def store(tmp_path: Path) -> SharedArrowStore:
    return SharedArrowStore(tmp_path / "shm", max_bytes=1 << 30)


@pytest.fixture
def workers() -> _GatedWorkers:
    return _GatedWorkers()


@pytest.fixture
def writer(tmp_path: Path, store: SharedArrowStore, workers: _GatedWorkers) -> FileSetWriter:
    return FileSetWriter(tmp_path / "volume", workers=workers, handoff=store)


def _call(writer: FileSetWriter, kind: str) -> Callable[[], Awaitable[FileSetVersion]]:
    if kind == "full":
        return lambda: writer.write_full(_SPEC, 1, {"counts": _counts(0, 40, 1)}, data_time=_T0)
    return lambda: writer.write_version(
        _SPEC, 2, {"counts": _counts(30, 20, 9)}, {}, data_time=_T0 + timedelta(minutes=1)
    )


async def _ready(writer: FileSetWriter, kind: str) -> None:
    """a delta needs its cut's full: written first, nothing gated."""
    if kind == "version":
        await writer.write_full(_SPEC, 1, {"counts": _counts(0, 40, 1)}, data_time=_T0)


def _nothing_held(store: SharedArrowStore) -> None:
    status = store.status()
    assert status["handoffs_open"] == 0, "a hand-off was left unreleased"
    store.sweep()
    assert store.handoffs() == ()
    assert store.status()["handoffs_held"] == 0
    assert store.segments() == ()


@pytest.mark.parametrize("kind", ["full", "version"])
async def test_a_write_cancelled_before_it_starts_hands_nothing(
    store: SharedArrowStore, writer: FileSetWriter, kind: str
) -> None:
    await _ready(writer, kind)
    made = store.status()["handoffs_made"]
    writing = asyncio.ensure_future(_call(writer, kind)())
    writing.cancel()
    with pytest.raises(asyncio.CancelledError):
        await writing
    assert store.status()["handoffs_made"] == made
    _nothing_held(store)


@pytest.mark.parametrize("kind", ["full", "version"])
async def test_a_write_cancelled_while_its_rows_are_handed_releases_the_hand_off(
    store: SharedArrowStore, writer: FileSetWriter, workers: _GatedWorkers, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    await _ready(writer, kind)
    workers.gate = _Gate()
    made = store.status()["handoffs_made"]
    hand = _gated(store, monkeypatch, "hand")
    hand.armed = True
    writing = asyncio.ensure_future(_call(writer, kind)())
    await hand.reached()
    writing.cancel()
    hand.go.set()
    with pytest.raises(asyncio.CancelledError):
        await writing
    # the hand ran to its end on its thread: it made the hand-off, and the call did not end holding it
    await hand.passed()
    assert store.status()["handoffs_made"] == made + 1
    _nothing_held(store)
    # no job was given the rows, and nothing was written
    assert not workers.gate.entered.is_set() and not workers.gate.left.is_set()
    assert await writer.record(_SPEC.set_name, _SPEC.cut, 1 if kind == "full" else 2) is None


@pytest.mark.parametrize("kind", ["full", "version"])
async def test_a_write_cancelled_while_its_job_runs_releases_the_hand_off_and_the_job_fails_cleanly(
    store: SharedArrowStore, writer: FileSetWriter, workers: _GatedWorkers, kind: str
) -> None:
    await _ready(writer, kind)
    workers.gate = _Gate()
    workers.gate.armed = True
    made = store.status()["handoffs_made"]
    writing = asyncio.ensure_future(_call(writer, kind)())
    await workers.gate.reached()
    writing.cancel()
    with pytest.raises(asyncio.CancelledError):
        await writing
    # handed, and released as the call ended, its job not yet started on its rows
    assert store.status()["handoffs_made"] == made + 1
    assert store.status()["handoffs_open"] == 0
    workers.gate.go.set()
    await workers.gate.passed()
    # the job, started after its rows were let go, finds them gone and writes nothing
    assert isinstance(workers.outcome, LookupError)
    assert await writer.record(_SPEC.set_name, _SPEC.cut, 1 if kind == "full" else 2) is None
    _nothing_held(store)


@pytest.mark.parametrize("kind", ["full", "version"])
async def test_a_write_cancelled_while_its_hand_off_is_released_ends_released(
    store: SharedArrowStore, writer: FileSetWriter, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    await _ready(writer, kind)
    release = _gated(store, monkeypatch, "release")
    release.armed = True
    writing = asyncio.ensure_future(_call(writer, kind)())
    await release.reached()
    writing.cancel()
    release.go.set()
    with pytest.raises(asyncio.CancelledError):
        await writing
    # the call ended only once the release had: nothing waited on afterwards
    assert release.left.is_set()
    _nothing_held(store)
    # the job had finished: its version stands
    assert await writer.record(_SPEC.set_name, _SPEC.cut, 1 if kind == "full" else 2) is not None


@pytest.mark.parametrize("kind", ["full", "version"])
async def test_a_write_that_ends_holds_nothing(store: SharedArrowStore, writer: FileSetWriter, kind: str) -> None:
    await _ready(writer, kind)
    await _call(writer, kind)()
    _nothing_held(store)


async def test_a_failed_write_releases_its_hand_off(store: SharedArrowStore, writer: FileSetWriter) -> None:
    await writer.write_full(_SPEC, 1, {"counts": _counts(0, 5, 1)}, data_time=_T0)
    # a cleared prefix holding a null (no key does): the worker refuses it after mapping the hand-off, the serving
    # process having checked the prefix's columns alone (``file_set_files._cleared``)
    null_prefix = pa.table({"race_id": pa.array([None], pa.string())})
    with pytest.raises(ValueError, match="a cleared prefix holds a null"):
        await writer.write_version(
            _SPEC, 2, {"counts": _counts(1, 1, 7)}, {}, data_time=_T0, cleared={"counts": [null_prefix]}
        )
    _nothing_held(store)


def _claimed(store: SharedArrowStore, tables: dict[str, pa.Table]) -> MappedSegment:
    slot = store.reserve(8 << 20)
    slot.write(tables)
    segment = store.claim(slot)
    assert segment is not None
    return segment


async def test_lent_rows_closed_by_their_cancelled_caller_mid_read_are_read_whole_and_then_go(
    store: SharedArrowStore, writer: FileSetWriter, workers: _GatedWorkers, monkeypatch: pytest.MonkeyPatch
) -> None:
    rows = _counts(0, 500, 1)
    segment = _claimed(store, {"f": rows})
    # the worker stops once it has mapped the lent rows, before it reads one
    mid_read = _Gate()
    original = SegmentTables.mapped

    def mapped(self: SegmentTables) -> Any:
        held = original(self)
        mid_read.stop_here()
        return held

    monkeypatch.setattr(SegmentTables, "mapped", mapped)
    mid_read.armed = True
    writing = asyncio.ensure_future(writer.write_full(_SPEC, 1, {"counts": SegmentRows(segment, "f")}, data_time=_T0))
    await mid_read.reached()
    writing.cancel()
    with pytest.raises(asyncio.CancelledError):
        await writing
    # the cancelled caller's cleanup closes its result at once; the worker's mapping holds its files
    segment.close()
    store.sweep()
    assert store.segments() == (segment.name,), "a result a worker still maps was removed from under it"
    mid_read.go.set()
    await workers.gate.passed()
    # the read completed: the full holds every row
    assert not isinstance(workers.outcome, BaseException), workers.outcome
    record = FileSetVersion.decode(workers.outcome)
    assert [entry["kind"] for entry in record.written] == ["full"]
    live = await writer.live(_SPEC.set_name, _SPEC.cut)
    assert live is not None and live["version"] == "1"
    # the worker let go: the first sweep after removes the result's files, and nothing else is held
    _nothing_held(store)
