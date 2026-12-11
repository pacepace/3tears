"""``cut_claims``: one pod makes a cut's next file, the others do nothing for it, a dead holder's cut is carried
on from the listed position, and where a cut stands is read from its listing on the volume alone.

Two "pods" are two :class:`CutClaims` over one leases bucket (3tears' in-memory ``FakeKvBucket``, each pod through
its own link to it, so one pod's link can be cut as a dead pod's is) and one volume: a tmp directory each pod writes
through its own real 3tears :class:`FileSetWriter` (small Arrow tables, the merges in real worker processes). Where a
cut stands is what the writer listed in ``live.json``; nothing is held in either pod.

The tests run in virtual time (:func:`threetears.core.testing.in_virtual_time`): the lease's renewals, its expiry
timer and the callbacks' waits run on the loop's clock, which jumps to the next timer whenever nothing is ready. No
wall-clock wait, no sleep to let anything settle: work is counted. Except where several cuts' real files are written
while leases are held across them (:func:`test_two_pods_advance_six_cuts_each_once_at_most_three_at_once_each`): the
writer's jobs run in real worker processes, and while the loop waits on one nothing is ready, so a virtual clock jumps
from timer to timer as fast as the loop turns, however long the real write takes; on a slow machine it can pass a
lease's renewal and expiry deadlines while a holder is still writing, and the cut is lost or made twice. That test runs
on the real clock, where a 30-second lease cannot lapse under a write of milliseconds, and each advance starts after a
real 50 ms instead of a virtual second (the overlap the two pods share the cuts by).
"""

from __future__ import annotations

import asyncio
import io
import os
import pickle
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

import pyarrow as pa
import pytest
from prometheus_client import REGISTRY
from threetears.core.collections.delta_list import DeltaListPosition, PositionTextError, listed_at
from threetears.core.collections.file_set_files import (
    VersionListedOtherwiseError,
    chain_unfit,
    file_set_dir,
    read_live_positions,
    table_definition,
)
from threetears.core.collections.file_sets import (
    FileSetPositions,
    FileSetSpec,
    FileSetTable,
    FileSetVersion,
    FileSetWriter,
)
from threetears.core.coordination import KVLease
from threetears.core.process_workers import ProcessWorkers
from threetears.core.serialization import json_datetime, serialize_to_json
from threetears.core.shared_arrow import SharedArrowStore
from threetears.core.testing import in_virtual_time
from threetears.core.testing.kv import FakeKvBucket, FakeNatsClient
from threetears.nats.kv import KvBucketLike

from threetears.core.collections.moved_keys import position_text
from threetears.core.collections.cut_claims import (
    AdvanceNotListedError,
    CutClaims,
    CutKey,
    CutOutcome,
    CutPosition,
    CutStanding,
    ListedAt,
    ListingWithoutPositionsError,
    NoFile,
    Outcome,
    Recorded,
    cut_lease_key,
    reaches,
    standing_of,
)

_SET = "items/2026-autumn/counts"
_COUNTS = pa.schema(
    [
        pa.field("item_id", pa.string(), nullable=False),
        pa.field("part", pa.int32(), nullable=False),
        pa.field("amount", pa.int64()),
    ]
)
_TABLES = {"counts": FileSetTable(schema=_COUNTS, key=("item_id", "part"), kind="newest")}
_T0 = datetime(2026, 11, 3, 23, 0, tzinfo=UTC)
_DATA_SUFFIXES = (".arrow", ".gz")


def _cut(cut: str) -> CutKey:
    return CutKey(_SET, cut)


def _claims(outcome: str) -> float:
    """``file_set_cut_claims_total`` for ``outcome`` in this process so far."""
    return REGISTRY.get_sample_value("file_set_cut_claims_total", {"outcome": outcome}) or 0.0


def _spec(cut: CutKey) -> FileSetSpec:
    return FileSetSpec(set_name=cut.set_name, cut=cut.cut, tables=_TABLES, full_share=1e9)


def _counts(version: int) -> pa.Table:
    rows = range(version * 3, version * 3 + 4)
    return pa.table(
        {
            "item_id": pa.array([f"r{n % 7}" for n in rows], pa.string()),
            "part": pa.array(list(rows), pa.int32()),
            "amount": pa.array([version * 100 + n for n in rows], pa.int64()),
        },
        schema=_COUNTS,
    )


class _Volume:
    """the shared volume: its root, and the worker processes and hand-off store every pod's writer uses."""

    def __init__(self, root: Path, workers: ProcessWorkers, store: SharedArrowStore) -> None:
        self.root = root
        self.workers = workers
        self.store = store

    def writer(self) -> FileSetWriter:
        """a fresh writer over the volume, as a pod (or a restarted one) makes its own."""
        return FileSetWriter(self.root, workers=self.workers, handoff=self.store)

    async def list_at(self, cut: CutKey, *positions: CutPosition | None) -> None:
        """the cut listed as an earlier pod left it: a full reaching the first position, then a delta per next one
        (None: written without positions, as before the writer recorded them)."""
        writer = self.writer()
        first, *rest = positions
        await writer.write_full(_spec(cut), 0, {"counts": _counts(0)}, data_time=_T0, reached=first)
        start = first
        for version, reached in enumerate(rest, start=1):
            await writer.write_version(
                _spec(cut),
                version,
                {"counts": _counts(version)},
                {},
                data_time=_T0 + timedelta(minutes=version),
                start=start,
                reached=reached,
            )
            start = reached

    def positions(self, cut: CutKey) -> FileSetPositions | None:
        return read_live_positions(self.root, cut.set_name, cut.cut)


@asynccontextmanager
async def _volume(tmp_path: Path) -> AsyncIterator[_Volume]:
    workers = ProcessWorkers(workers=2, name="test cut claims")
    try:
        yield _Volume(tmp_path / "volume", workers, SharedArrowStore(tmp_path / "shm", max_bytes=1 << 28))
    finally:
        await workers.close()
        # the reads' threads joined here, with no timeout: ``asyncio.run`` joins them under a 300-second timer,
        # which the virtual clock reaches at once while a thread is still winding down
        await asyncio.get_running_loop().shutdown_default_executor()


class _Link:
    """one pod's way to the shared bucket; cut, every call fails as an unreachable broker's does."""

    def __init__(self, bucket: FakeKvBucket) -> None:
        self._bucket = bucket
        self.cut = False

    def __getattr__(self, name: str) -> Any:
        found = getattr(self._bucket, name)
        if not callable(found):
            return found

        async def call(*args: Any, **kwargs: Any) -> Any:
            if self.cut:
                raise ConnectionError("kv is unreachable")
            return await found(*args, **kwargs)

        return call


class _Pod:
    """one pod: its lease, its own writer over the volume, its claims, and a count of everything it did. Its advance
    writes the cut's next file through the real 3tears writer, as the contract says: a delta from where the cut
    stood for a recorded listing, a full otherwise."""

    def __init__(
        self,
        name: str,
        bucket: FakeKvBucket,
        volume: _Volume,
        *,
        gate: asyncio.Event | None = None,
        answer_other: bool = False,
        start: float = 1.0,
    ) -> None:
        self.name = name
        #: how long each advance waits before its work: the job's start, on whichever clock the test runs
        self.start = start
        self.link = _Link(bucket)
        self.writer = volume.writer()
        self.gate = gate
        self.answer_other = answer_other
        self.advanced: list[tuple[CutKey, CutStanding]] = []
        self.listed: list[CutKey] = []
        self.in_flight = 0
        self.most_in_flight = 0
        self.wanted: Mapping[CutKey, CutPosition] = {}
        lease = KVLease(None, bucket=cast(KvBucketLike, self.link), pod_id=name, expire_entries=True)
        # built without an advance: each pass gives its own, as a consumer whose work runs only inside its pass does
        self.claims = CutClaims(lease, listing=self.writer)

    async def _advance(self, cut: CutKey, standing: CutStanding) -> CutPosition:
        self.advanced.append((cut, standing))
        self.in_flight += 1
        self.most_in_flight = max(self.most_in_flight, self.in_flight)
        try:
            await asyncio.sleep(self.start)  # the job's start
            if self.gate is not None:
                await self.gate.wait()
            reached = self.wanted[cut]
            live = await self.writer.live(cut.set_name, cut.cut)
            version = 0 if live is None else int(live["version"]) + 1
            at = _T0 + timedelta(minutes=version)
            if isinstance(standing, Recorded):
                rows = {"counts": _counts(version)}
                await self.writer.write_version(
                    _spec(cut), version, rows, {}, data_time=at, start=standing.reached, reached=reached
                )
            else:
                await self.writer.write_full(
                    _spec(cut), version, {"counts": _counts(version)}, data_time=at, reached=reached
                )
            self.listed.append(cut)
            return dict.fromkeys(reached, "other:1") if self.answer_other else reached
        finally:
            self.in_flight -= 1

    async def pass_over(self, behind: Mapping[CutKey, CutPosition], concurrency: int = 3) -> tuple[CutOutcome, ...]:
        self.wanted = {**self.wanted, **behind}
        return await self.claims.advance_behind(tuple(behind.items()), concurrency=concurrency, advance=self._advance)


async def _bucket() -> FakeKvBucket:
    return await FakeNatsClient().kv_bucket(name="leases")


async def _expire(bucket: FakeKvBucket, cut: CutKey, holder: str) -> None:
    """the holder's entry past its expiry, as a dead pod's is once its TTL has run (the 3tears lease tests' way)."""
    key = cut_lease_key(cut)
    entry = await bucket.get_entry(key=key)
    assert entry is not None
    past = datetime.now(UTC) - timedelta(seconds=120)
    expired = serialize_to_json(
        {
            "holder": holder,
            "expires_at": json_datetime(past),
            "acquired_at": json_datetime(past - timedelta(seconds=30)),
        }
    )
    assert await bucket.update(key=key, value=expired, revision=entry[1]) is not None


def test_the_two_standings_come_from_the_listing_typed() -> None:
    assert standing_of(None) == NoFile()
    recorded = standing_of(FileSetPositions(start={"items": "i:1"}, reached={"items": "i:2"}))
    assert isinstance(recorded, Recorded)
    assert (dict(recorded.reached), dict(recorded.start or {})) == ({"items": "i:2"}, {"items": "i:1"})


@in_virtual_time
async def test_of_two_pods_that_see_one_cut_behind_one_makes_the_file_and_the_other_does_nothing(
    tmp_path: Path,
) -> None:
    async with _volume(tmp_path) as volume:
        await volume.list_at(_cut("TX"), {"items": "i:3"})
        bucket, gate = await _bucket(), asyncio.Event()
        a, b = _Pod("pod-a", bucket, volume, gate=gate), _Pod("pod-b", bucket, volume)
        behind = {_cut("TX"): {"items": "i:7"}}
        first = asyncio.create_task(a.pass_over(behind))
        while not a.advanced:
            await asyncio.sleep(0)
        (skipped,) = await b.pass_over(behind)
        gate.set()
        (made,) = await first
    assert (made.outcome, skipped.outcome) == (Outcome.ADVANCED, Outcome.HELD_ELSEWHERE)
    assert a.advanced == [(_cut("TX"), Recorded(reached={"items": "i:3"}))] and made.reached == {"items": "i:7"}
    assert (b.advanced, b.listed, skipped.standing) == ([], [], None), "the pod without the lease read or did work"
    assert volume.positions(_cut("TX")) == FileSetPositions(start={"items": "i:3"}, reached={"items": "i:7"})


async def test_two_pods_advance_six_cuts_each_once_at_most_three_at_once_each(tmp_path: Path) -> None:
    # the real clock (the module's doc says why): leases of 30 s held across real writes of milliseconds
    async with _volume(tmp_path) as volume:
        bucket = await _bucket()
        a, b = _Pod("pod-a", bucket, volume, start=0.05), _Pod("pod-b", bucket, volume, start=0.05)
        behind = {_cut(scope): {"items": "i:2", "geo": "g:1"} for scope in ("AZ", "GA", "MI", "NV", "PA", "WI")}
        await asyncio.gather(a.pass_over(behind), b.pass_over(behind))
        made = [cut for cut, _ in a.advanced + b.advanced]
        assert sorted(made, key=lambda cut: cut.cut) == sorted(behind, key=lambda cut: cut.cut), "made twice, or not"
        assert a.advanced and b.advanced, "one pod did every cut: the two did not share them"
        assert a.most_in_flight <= 3 and b.most_in_flight <= 3
        assert {type(standing) for _, standing in a.advanced + b.advanced} == {NoFile}
        # a later pass by either pod finds every cut current and makes nothing
        again = (*await a.pass_over(behind), *await b.pass_over(behind))
    assert {outcome.outcome for outcome in again} == {Outcome.CURRENT}
    assert len(a.advanced) + len(b.advanced) == 6


@in_virtual_time
async def test_a_holder_that_dies_mid_work_lists_nothing_and_the_other_pod_carries_on_from_the_listed_delta(
    tmp_path: Path,
) -> None:
    lost_before = _claims("lost")
    async with _volume(tmp_path) as volume:
        # the last listed file is a delta reaching i:40
        await volume.list_at(_cut("PA"), {"items": "i:36"}, {"items": "i:40"})
        bucket = await _bucket()
        a = _Pod("pod-a", bucket, volume, gate=asyncio.Event())  # its work never finishes: the pod dies in it
        b = _Pod("pod-b", bucket, volume)
        behind = {_cut("PA"): {"items": "i:44"}}
        dying = asyncio.create_task(a.pass_over(behind))
        while not a.advanced:
            await asyncio.sleep(0)
        a.link.cut = True  # the pod is gone: it renews no more
        await _expire(bucket, _cut("PA"), "pod-a")  # and its TTL has run
        assert volume.positions(_cut("PA")) == FileSetPositions(start={"items": "i:36"}, reached={"items": "i:40"})
        (carried,) = await b.pass_over(behind)
        (lost,) = await dying  # the dead holder's own lease sets the loss on the loop's clock
        live = await b.writer.live(_SET, "PA")
    assert lost.outcome is Outcome.LOST and a.listed == [], "the lost holder's half-done work was listed"
    assert _claims("lost") - lost_before == 1, "the lost claim was not counted once"
    assert carried.outcome is Outcome.ADVANCED
    assert b.advanced == [(_cut("PA"), Recorded(reached={"items": "i:40"}, start={"items": "i:36"}))]
    assert volume.positions(_cut("PA")) == FileSetPositions(start={"items": "i:40"}, reached={"items": "i:44"})
    assert live is not None and live["files"][-1]["kind"] == "d", "the carrying pod did not write a delta"


@in_virtual_time
async def test_a_pod_taking_the_lease_after_the_holder_finished_reads_the_position_again_and_does_nothing(
    tmp_path: Path,
) -> None:
    async with _volume(tmp_path) as volume:
        await volume.list_at(_cut("GA"), {"items": "i:1"})
        bucket = await _bucket()
        a, b = _Pod("pod-a", bucket, volume), _Pod("pod-b", bucket, volume)
        behind = {_cut("GA"): {"items": "i:5"}}
        (made,) = await a.pass_over(behind)
        (found,) = await b.pass_over(behind)  # it saw the cut behind before a's file was listed
    assert (made.outcome, found.outcome) == (Outcome.ADVANCED, Outcome.CURRENT)
    assert found.standing == Recorded(reached={"items": "i:5"}, start={"items": "i:1"}) and b.advanced == []


@in_virtual_time
async def test_a_fresh_instance_reads_the_same_position_from_the_listing(tmp_path: Path) -> None:
    async with _volume(tmp_path) as volume:
        bucket = await _bucket()
        behind = {_cut("NV"): {"items": "i:3"}}
        (made,) = await _Pod("pod-a", bucket, volume).pass_over(behind)
        restarted = _Pod("pod-a-again", bucket, volume)  # a fresh writer and claims: nothing carried over in memory
        (found,) = await restarted.pass_over(behind)
    assert made.outcome is Outcome.ADVANCED and made.standing == NoFile()
    assert found.outcome is Outcome.CURRENT and found.standing == Recorded(reached={"items": "i:3"})
    assert restarted.advanced == []


@in_virtual_time
async def test_reading_where_a_cut_stands_opens_only_its_live_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cut = _cut("WI")
    async with _volume(tmp_path) as volume:
        await volume.list_at(cut, {"items": "i:1"}, {"items": "i:2"}, {"items": "i:3"})
        directory = file_set_dir(volume.root, cut.set_name, cut.cut)
        data = [path for path in directory.rglob("*") if path.is_file() and path.name.endswith(_DATA_SUFFIXES)]
        assert data
        for path in data:
            path.unlink()
        pod = _Pod("pod-a", await _bucket(), volume)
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
        (found,) = await pod.pass_over({cut: {"items": "i:3"}})
        monkeypatch.undo()
    assert found.outcome is Outcome.CURRENT and found.standing == Recorded(
        reached={"items": "i:3"}, start={"items": "i:2"}
    )
    assert opened == [str(directory / "live.json")], "reading where the cut stands opened more than its listing"


def test_a_listing_without_positions_is_an_error_that_says_so() -> None:
    """Flips if a listing that names files but records no position is read as a standing (a full made over it):
    nothing this system writes is so, and the error names what is wrong and what to do."""
    with pytest.raises(ListingWithoutPositionsError, match="records no position per source table") as raised:
        standing_of(FileSetPositions())
    assert "remove the cut's directory" in str(raised.value)


@in_virtual_time
async def test_a_claim_over_a_listing_without_positions_fails_and_makes_nothing(tmp_path: Path) -> None:
    """Flips if a cut whose listing records no position is advanced (a full written over it) or stops the pass: the
    claim fails, saying why (``CutOutcome.error``, the read's own error), the callback is never called, and the
    listing is left as it was."""
    async with _volume(tmp_path) as volume:
        await volume.list_at(_cut("MI"), None, None)  # files listed with no position: no writer of this system's
        a = _Pod("pod-a", await _bucket(), volume)
        (failed, made) = await a.pass_over({_cut("MI"): {"items": "i:9"}, _cut("GA"): {"items": "i:9"}})
    assert failed.outcome is Outcome.FAILED and failed.standing is None
    assert isinstance(failed.error, ListingWithoutPositionsError), failed.error
    assert made.outcome is Outcome.ADVANCED and made.error is None
    assert a.advanced == [(_cut("GA"), NoFile())], "the listing without positions was advanced"
    assert volume.positions(_cut("MI")) == FileSetPositions()


@in_virtual_time
async def test_a_cut_with_no_file_needs_a_full(tmp_path: Path) -> None:
    async with _volume(tmp_path) as volume:
        a = _Pod("pod-a", await _bucket(), volume)
        (made,) = await a.pass_over({_cut("whole"): {"items": "i:9"}})
    assert made.standing == NoFile() and a.advanced == [(_cut("whole"), NoFile())]
    assert volume.positions(_cut("whole")) == FileSetPositions(reached={"items": "i:9"})


@in_virtual_time
async def test_an_advance_whose_listing_is_not_its_answer_fails_once_and_lets_the_cut_go(tmp_path: Path) -> None:
    """Flips if an advance whose listing does not reach its answer is taken as advanced, retried in the pass, kept
    from the next claim, or fails without saying why (``AdvanceNotListedError`` on ``CutOutcome.error``, naming the
    answer and what the listing reaches)."""
    async with _volume(tmp_path) as volume:
        await volume.list_at(_cut("AZ"), {"items": "i:1"})
        bucket = await _bucket()
        wrong = _Pod("pod-a", bucket, volume, answer_other=True)  # lists i:4, answers other:1
        (failed,) = await wrong.pass_over({_cut("AZ"): {"items": "i:4"}})
        # the lease was let go: the next claim anywhere takes the cut, and finds the listing at i:4
        (next_claim,) = await _Pod("pod-b", bucket, volume).pass_over({_cut("AZ"): {"items": "i:4"}})
    assert failed.outcome is Outcome.FAILED and failed.reached == {"items": "other:1"}
    assert isinstance(failed.error, AdvanceNotListedError), failed.error
    assert failed.error.answered == {"items": "other:1"} and failed.error.listed == {"items": "i:4"}
    assert len(wrong.advanced) == 1, "the failed advance was retried"
    assert next_claim.outcome is Outcome.CURRENT


@in_virtual_time
async def test_a_failed_claim_is_counted_once_by_its_outcome(tmp_path: Path) -> None:
    """Flips if a claim whose work failed is not counted in ``file_set_cut_claims_total{outcome="failed"}``, or is
    counted more than once: the metric an operator sees a failing cut by."""
    before = _claims("failed")
    async with _volume(tmp_path) as volume:
        await volume.list_at(_cut("AZ"), {"items": "i:1"})
        wrong = _Pod("pod-a", await _bucket(), volume, answer_other=True)  # lists i:4, answers other:1
        (failed,) = await wrong.pass_over({_cut("AZ"): {"items": "i:4"}})
    assert failed.outcome is Outcome.FAILED
    assert _claims("failed") - before == 1


@in_virtual_time
async def test_a_table_at_another_incarnation_is_behind(tmp_path: Path) -> None:
    async with _volume(tmp_path) as volume:
        await volume.list_at(_cut("NV"), {"items": "old:90"})
        a = _Pod("pod-a", await _bucket(), volume)
        (made,) = await a.pass_over({_cut("NV"): {"items": "new:2"}})
    assert made.outcome is Outcome.ADVANCED and a.advanced == [(_cut("NV"), Recorded(reached={"items": "old:90"}))]


def test_a_position_records_its_token_and_its_place_in_the_durable_delta_list() -> None:
    """Flips if a recorded position loses its list place or its token (the next delta could not be read from the list
    by position, or would start from the wrong record), or a token alone (a full's) is taken for one with a place,
    whatever the incarnation's spelling."""
    at = DeltaListPosition(token="i:5", position=3)
    assert position_text(at) == "i:5@3" and listed_at("i:5@3") == ("i:5", at)
    assert listed_at("i:5") == ("i:5", None)
    odd = DeltaListPosition(token="a@1:b:7", position=12)
    assert listed_at(position_text(odd)) == ("a@1:b:7", odd) and listed_at("a@1:b:7") == ("a@1:b:7", None)


def test_a_position_with_its_list_place_reaches_by_its_token_alone() -> None:
    """Flips if the list place is compared as a count (a cut at ``i:5@3`` taken as past ``i:6``, or behind ``i:5``):
    the place says where the token is in the list, never how far."""
    standing = Recorded(reached={"items": "i:5@3"})
    assert reaches(standing, {"items": "i:5"}) and reaches(standing, {"items": "i:4"})
    assert not reaches(standing, {"items": "i:6"}) and not reaches(standing, {"items": "j:5"})


def test_a_listed_text_that_is_no_position_is_refused_never_taken_as_reaching() -> None:
    """Flips if a cut whose listing records no position is taken as at or past the copy's: split by hand, ``"7"`` and
    ``"5"`` were counts of one empty incarnation, so the cut was answered as reaching and skipped, never rewritten."""
    with pytest.raises(PositionTextError):
        reaches(Recorded(reached={"items": "7"}), {"items": "5"})
    with pytest.raises(PositionTextError):
        reaches(Recorded(reached={"items": "i:7"}), {"items": "i:x"})


@in_virtual_time
async def test_a_cut_listed_at_a_list_place_reads_back_the_same_text_and_advances_from_it(tmp_path: Path) -> None:
    async with _volume(tmp_path) as volume:
        await volume.list_at(_cut("GA"), {"items": "i:1"}, {"items": "i:5@3"})
        a = _Pod("pod-a", await _bucket(), volume)
        (current,) = await a.pass_over({_cut("GA"): {"items": "i:5"}})
        (made,) = await a.pass_over({_cut("GA"): {"items": "i:9"}})
    assert current.outcome is Outcome.CURRENT and a.advanced[0][1] == Recorded(
        reached={"items": "i:5@3"}, start={"items": "i:1"}
    )
    assert made.outcome is Outcome.ADVANCED


@in_virtual_time
async def test_an_advance_that_lists_nothing_is_unchanged_and_the_listing_is_not_read_again(tmp_path: Path) -> None:
    """Flips if an advance that answers None (it wrote nothing: nothing moved for the cut, or a table it cannot
    advance by its keys) is taken as a failure or an advance, or makes the claim read the listing again."""
    async with _volume(tmp_path) as volume:
        await volume.list_at(_cut("OH"), {"items": "i:1"})
        reads: list[CutStanding] = []

        async def nothing(cut: CutKey, standing: CutStanding) -> CutPosition | None:
            reads.append(standing)
            return None

        writer = volume.writer()
        claims = CutClaims(
            KVLease(None, bucket=cast(KvBucketLike, await _bucket()), pod_id="pod-a", expire_entries=True),
            listing=writer,
        )
        listed = 0
        real = writer.live_positions

        async def counted(set_name: str, cut: str) -> FileSetPositions | None:
            nonlocal listed
            listed += 1
            return await real(set_name, cut)

        writer.live_positions = counted  # type: ignore[method-assign]
        (outcome,) = await claims.advance_behind([(_cut("OH"), {"items": "i:4"})], concurrency=1, advance=nothing)
    assert outcome.outcome is Outcome.UNCHANGED and outcome.standing == Recorded(reached={"items": "i:1"})
    assert outcome.reached is None and reads == [Recorded(reached={"items": "i:1"})]
    assert listed == 1, "the listing was read again after an advance that listed nothing"
    assert volume.positions(_cut("OH")) == FileSetPositions(reached={"items": "i:1"})


async def test_a_lease_whose_keys_do_not_expire_at_the_server_is_refused_saying_how_to_fix(tmp_path: Path) -> None:
    async with _volume(tmp_path) as volume:
        lasting = KVLease(None, bucket=cast(KvBucketLike, await _bucket()), pod_id="pod-a")
        with pytest.raises(ValueError, match=r"expire_entries=True"):
            CutClaims(lasting, listing=volume.writer())


@in_virtual_time
async def test_one_long_lived_claims_runs_each_call_s_own_advance_and_no_other(tmp_path: Path) -> None:
    """the advance is given per call: one ``CutClaims`` serves a consumer's passes, each pass's work its own."""
    ran: list[tuple[str, CutKey]] = []

    def advance_of(pass_name: str) -> Callable[[CutKey, CutStanding], Awaitable[CutPosition | None]]:
        async def advance(cut: CutKey, standing: CutStanding) -> CutPosition | None:
            ran.append((pass_name, cut))
            return None

        return advance

    async with _volume(tmp_path) as volume:
        for name in ("OH", "PA"):
            await volume.list_at(_cut(name), {"items": "i:1"})
        claims = CutClaims(
            KVLease(None, bucket=cast(KvBucketLike, await _bucket()), pod_id="pod-a", expire_entries=True),
            listing=volume.writer(),
        )
        await claims.advance_behind([(_cut("OH"), {"items": "i:4"})], concurrency=1, advance=advance_of("first"))
        await claims.advance_behind([(_cut("PA"), {"items": "i:4"})], concurrency=1, advance=advance_of("second"))
        third = await claims.claim(_cut("OH"), {"items": "i:4"}, advance=advance_of("third"))
        current = await claims.claim(_cut("PA"), {"items": "i:1"}, advance=advance_of("never"))
    assert ran == [("first", _cut("OH")), ("second", _cut("PA")), ("third", _cut("OH"))]
    assert third.outcome is Outcome.UNCHANGED and current.outcome is Outcome.CURRENT


@in_virtual_time
async def test_a_claim_key_carries_the_lease_ttl_so_a_dead_holder_s_key_leaves_nats(tmp_path: Path) -> None:
    async with _volume(tmp_path) as volume:
        bucket = await _bucket()
        await volume.list_at(_cut("IA"), {"items": "i:1"})
        dead = KVLease(None, bucket=cast(KvBucketLike, bucket), pod_id="pod-dead", expire_entries=True)
        await dead.acquire(cut_lease_key(_cut("IA")), ttl_seconds=30, max_wait_seconds=0)
        bucket.advance_clock(timedelta(seconds=29))
        assert await bucket.get_entry(key=cut_lease_key(_cut("IA"))) is not None
        bucket.advance_clock(timedelta(seconds=1))
        assert await bucket.get_entry(key=cut_lease_key(_cut("IA"))) is None, "the dead holder's key stayed"
        pod = _Pod("pod-b", bucket, volume)
        (taken,) = await pod.pass_over({_cut("IA"): {"items": "i:2"}})
    assert taken.outcome is Outcome.ADVANCED


def test_an_advance_not_listed_crosses_a_process_whole() -> None:
    """the failed claim's error comes back pickled as itself: its type, text, cut and both positions."""
    error = AdvanceNotListedError(CutKey("races", "VT"), {"t": "7"}, None)
    back = pickle.loads(pickle.dumps(error))
    assert type(back) is AdvanceNotListedError
    assert str(back) == str(error)
    assert (back.cut, dict(back.answered), back.listed) == (CutKey("races", "VT"), {"t": "7"}, None)


# -- another replica's listing of the same version (the owner, 2026-12-09; the module's section of that name) ----------


async def _second_claimant(
    volume: _Volume, bucket: FakeKvBucket, cut: CutKey, own: CutPosition, version: int
) -> tuple[CutOutcome, list[FileSetVersion]]:
    """the second of two replicas that each build ``cut``'s first file at ``version``: its claim's first read of the
    listing says "no file" (the first replica's listing not yet seen from here), so its advance writes the full at
    ``version`` reaching its own copy's ``own``, and answers that version with it (:class:`ListedAt`). Answers the
    claim's outcome and the records its write was given."""
    writer = volume.writer()
    real = writer.live_positions
    reads = 0

    async def first_read_stale(set_name: str, cut: str) -> FileSetPositions | None:
        nonlocal reads
        reads += 1
        return None if reads == 1 else await real(set_name, cut)

    writer.live_positions = first_read_stale  # type: ignore[method-assign]
    claims = CutClaims(
        KVLease(None, bucket=cast(KvBucketLike, bucket), pod_id="pod-b", expire_entries=True), listing=writer
    )
    given: list[FileSetVersion] = []

    async def full(key: CutKey, standing: CutStanding) -> ListedAt:
        assert standing == NoFile()
        record = await writer.write_full(_spec(key), version, {"counts": _counts(version)}, data_time=_T0, reached=own)
        given.append(record)
        return ListedAt(reached=own, version=version)

    (outcome,) = await claims.advance_behind([(cut, own)], concurrency=1, advance=full)
    return outcome, given


@in_virtual_time
async def test_a_second_replica_finding_its_version_listed_by_the_first_at_or_past_it_takes_the_cut_over(
    tmp_path: Path,
) -> None:
    """Flips if two replicas building one cut's first file at one version leave the second failed: the first listed
    that version at copy positions at or past the second's, so the cut's file exists and is current. The second's
    claim is the cut taken over (``CURRENT``, the listing as found), with no error, nothing counted failed, and the
    lease let go, so the next claim anywhere finds the cut current."""
    failed_before = _claims("failed")
    async with _volume(tmp_path) as volume:
        bucket = await _bucket()
        first = _Pod("pod-a", bucket, volume)
        (made,) = await first.pass_over({_cut("AK"): {"counts": "i:5", "geo": "g:2"}})
        second, given = await _second_claimant(volume, bucket, _cut("AK"), {"counts": "i:5", "geo": "g:1"}, 0)
        (again,) = await _Pod("pod-c", bucket, volume).pass_over({_cut("AK"): {"counts": "i:5", "geo": "g:1"}})
    assert made.outcome is Outcome.ADVANCED and made.version == 0
    assert [record.already_existed for record in given] == [True], "the second's write was not the first's record"
    assert second.outcome is Outcome.CURRENT, second.error
    assert (second.error, second.failed_by) == (None, None)
    assert second.standing == Recorded(reached={"counts": "i:5", "geo": "g:2"}) and second.version == 0
    assert _claims("failed") == failed_before
    assert again.outcome is Outcome.CURRENT, "the second's claim was left held"
    assert volume.positions(_cut("AK")) == FileSetPositions(reached={"counts": "i:5", "geo": "g:2"})


@in_virtual_time
async def test_a_second_replica_finding_its_version_listed_behind_it_still_fails(tmp_path: Path) -> None:
    """Flips if a listing of the same version that stands behind the second replica's copy on any table is taken as
    the cut taken over: the listed file does not hold what the second's copy does, so its advance failed."""
    async with _volume(tmp_path) as volume:
        bucket = await _bucket()
        await _Pod("pod-a", bucket, volume).pass_over({_cut("AL"): {"counts": "i:5", "geo": "g:1"}})
        second, _given = await _second_claimant(volume, bucket, _cut("AL"), {"counts": "i:5", "geo": "g:2"}, 0)
    assert second.outcome is Outcome.FAILED
    assert isinstance(second.error, AdvanceNotListedError), second.error
    assert second.error.listed == {"counts": "i:5", "geo": "g:1"}


@in_virtual_time
async def test_a_second_replica_finding_another_version_listed_still_fails(tmp_path: Path) -> None:
    """Flips if a listing at a version other than the one the second replica wrote is taken as the cut taken over,
    however far its positions reach: only the same version is another replica's copy of the same file."""
    async with _volume(tmp_path) as volume:
        await volume.list_at(_cut("AZ"), {"counts": "i:5"}, {"counts": "i:6"})
        second, given = await _second_claimant(volume, await _bucket(), _cut("AZ"), {"counts": "i:4"}, 0)
    assert [record.already_existed for record in given] == [True]
    assert second.outcome is Outcome.FAILED
    assert isinstance(second.error, AdvanceNotListedError), second.error
    assert second.error.listed == {"counts": "i:6"}


# -- a cut asked to be rewritten whole (the module's section of that name) ---------------------------------------------

#: the counts table as a later deploy declares it: a column more, so a cut's files written before are of another
#: definition
_COUNTS_WIDER = pa.schema([*_COUNTS, pa.field("note", pa.string())])
_WIDER = {"counts": FileSetTable(schema=_COUNTS_WIDER, key=("item_id", "part"), kind="newest")}


def _wider_spec(cut: CutKey) -> FileSetSpec:
    return FileSetSpec(set_name=cut.set_name, cut=cut.cut, tables=_WIDER, full_share=1e9)


def _wider_counts(version: int) -> pa.Table:
    narrow = _counts(version)
    return narrow.append_column("note", pa.array([None] * narrow.num_rows, pa.string())).cast(_COUNTS_WIDER)


def _rewriter(
    writer: FileSetWriter,
    ran: list[CutKey],
    *,
    at_standing: bool = False,
    spec: Callable[[CutKey], FileSetSpec] = _wider_spec,
) -> Callable[[CutKey, CutStanding], Awaitable[ListedAt]]:
    """an advance that writes the cut's full whole at its copy's position, under ``spec``'s definition: at the version
    above the listed one, or (``at_standing``) at the listed one itself, as a writer that took the listed version for
    its own would."""

    async def advance(cut: CutKey, standing: CutStanding) -> ListedAt:
        ran.append(cut)
        assert isinstance(standing, Recorded)
        live = await writer.live(cut.set_name, cut.cut)
        assert live is not None
        version = int(live["version"]) + (0 if at_standing else 1)
        rows = {"counts": _wider_counts(version) if spec is _wider_spec else _counts(version)}
        await writer.write_full(
            spec(cut), version, rows, data_time=_T0 + timedelta(minutes=version), reached=standing.reached
        )
        return ListedAt(reached=standing.reached, version=version)

    return advance


def _claims_over(writer: FileSetWriter, bucket: FakeKvBucket) -> CutClaims:
    return CutClaims(
        KVLease(None, bucket=cast(KvBucketLike, bucket), pod_id="pod-a", expire_entries=True), listing=writer
    )


@in_virtual_time
async def test_a_current_cut_named_to_rewrite_is_written_whole_once_and_said_advanced(tmp_path: Path) -> None:
    """Flips if a cut asked to be rewritten whole whose listing already reaches the copy's position is answered
    current with its old-definition files kept (the gap: its files stood until its next data move), is written more
    than once, or if a current cut not named runs the work: the named one is written whole once at the next version,
    under the new definition, and said advanced; the other is current, its callback never run."""
    async with _volume(tmp_path) as volume:
        for name in ("TX", "GA"):
            await volume.list_at(_cut(name), {"items": "i:3"}, {"items": "i:5"})
        writer, ran = volume.writer(), list[CutKey]()
        claims = _claims_over(writer, await _bucket())
        wanted = {"items": "i:5"}
        rewritten, current = await claims.advance_behind(
            [(_cut("TX"), wanted), (_cut("GA"), wanted)],
            concurrency=2,
            advance=_rewriter(writer, ran),
            rewrite=frozenset({_cut("TX")}),
        )
        live = await writer.live(_SET, "TX")
        untouched = await writer.live(_SET, "GA")
    assert ran == [_cut("TX")], "the work ran for a cut not named, or more than once"
    assert rewritten.outcome is Outcome.ADVANCED, rewritten.error
    assert rewritten.version == 2 and rewritten.reached == wanted
    assert current.outcome is Outcome.CURRENT and current.version == 1
    assert live is not None and [entry["kind"] for entry in live["files"]] == ["full"], "not rewritten whole"
    wider = {"counts": table_definition(_COUNTS_WIDER, ("item_id", "part"))}
    assert chain_unfit(live["files"], wider) == (), "not rewritten under the new definition"
    assert untouched is not None and chain_unfit(untouched["files"], wider), "the cut not named was rewritten"
    assert volume.positions(_cut("TX")) == FileSetPositions(reached=wanted)


@in_virtual_time
async def test_a_rewrite_written_at_the_listed_version_with_other_contents_is_refused(tmp_path: Path) -> None:
    """Flips if a rewrite at the version already listed, under another definition, is taken as written: the writer
    refuses it (``VersionListedOtherwiseError``), the claim fails with that error, and the old files stand."""
    async with _volume(tmp_path) as volume:
        await volume.list_at(_cut("PA"), {"items": "i:3"})
        writer, ran = volume.writer(), list[CutKey]()
        (refused,) = await _claims_over(writer, await _bucket()).advance_behind(
            [(_cut("PA"), {"items": "i:3"})],
            concurrency=1,
            advance=_rewriter(writer, ran, at_standing=True),
            rewrite=frozenset({_cut("PA")}),
        )
        live = await writer.live(_SET, "PA")
    assert ran == [_cut("PA")]
    assert refused.outcome is Outcome.FAILED and isinstance(refused.error, VersionListedOtherwiseError), refused.error
    assert live is not None and int(live["version"]) == 0
    narrow = {"counts": table_definition(_COUNTS, ("item_id", "part"))}
    assert chain_unfit(live["files"], narrow) == (), "the old files did not stand"


@in_virtual_time
async def test_a_rewrite_that_leaves_the_listed_version_where_it_was_fails_never_advanced(tmp_path: Path) -> None:
    """Flips if a rewrite whose listing, read again, names the version it was found at is said advanced: at the
    standing positions the listing reaches the answer whether anything was written or not (here the writer answers the
    listed full, same definition, found), so only a version above the one found is a rewrite."""
    async with _volume(tmp_path) as volume:
        await volume.list_at(_cut("NV"), {"items": "i:3"})
        writer, ran = volume.writer(), list[CutKey]()
        (failed,) = await _claims_over(writer, await _bucket()).advance_behind(
            [(_cut("NV"), {"items": "i:3"})],
            concurrency=1,
            advance=_rewriter(writer, ran, at_standing=True, spec=_spec),
            rewrite=frozenset({_cut("NV")}),
        )
    assert failed.outcome is Outcome.FAILED
    assert isinstance(failed.error, AdvanceNotListedError), failed.error
    assert (failed.error.rewritten_from, failed.error.version) == (0, 0)
    assert "none above it" in str(failed.error)
    back = pickle.loads(pickle.dumps(failed.error))
    assert type(back) is AdvanceNotListedError and (back.rewritten_from, back.version) == (0, 0)


async def test_a_cut_to_rewrite_that_the_pass_is_not_given_is_refused(tmp_path: Path) -> None:
    async with _volume(tmp_path) as volume:
        claims = _claims_over(volume.writer(), await _bucket())

        async def never(cut: CutKey, standing: CutStanding) -> None:
            raise AssertionError("no cut should be worked")

        with pytest.raises(ValueError, match=r"items/2026-autumn/counts/OH"):
            await claims.advance_behind(
                [(_cut("PA"), {"items": "i:1"})], concurrency=1, advance=never, rewrite=frozenset({_cut("OH")})
            )


class _CountedListing:
    """a listing of many current cuts held in memory, each at version 1 reaching ``i:5``, counting its reads by cut;
    a cut's "rewrite" raises its version. Stands in for the writer where only the claim's reads are counted."""

    def __init__(self, cuts: Sequence[CutKey]) -> None:
        self.versions = {cut.cut: 1 for cut in cuts}
        self.reads: dict[str, int] = {}

    async def live_positions(self, set_name: str, cut: str) -> FileSetPositions | None:
        self.reads[cut] = self.reads.get(cut, 0) + 1
        return FileSetPositions(reached={"items": "i:5"}, version=self.versions[cut])


class _CountedBucket:
    """the leases bucket, counting every call made to it."""

    def __init__(self, bucket: FakeKvBucket) -> None:
        self._bucket = bucket
        self.calls = 0

    def __getattr__(self, name: str) -> Any:
        found = getattr(self._bucket, name)
        if not callable(found):
            return found

        async def call(*args: Any, **kwargs: Any) -> Any:
            self.calls += 1
            return await found(*args, **kwargs)

        return call


@in_virtual_time
async def test_fifty_one_current_cuts_with_two_to_rewrite_cost_two_cuts_of_work_and_reads(tmp_path: Path) -> None:
    """Flips if asking for two cuts whole costs more than those two: the same 51 claims (one lease, one listing read
    each), plus for each of the two its work and the one read after it. No cut not named reads, claims or works more
    than in a pass that names none."""
    cuts = [_cut(f"C{n:02d}") for n in range(51)]
    named = frozenset(cuts[7:9])
    listing = _CountedListing(cuts)
    bucket = _CountedBucket(await _bucket())
    claims = CutClaims(
        KVLease(None, bucket=cast(KvBucketLike, bucket), pod_id="pod-a", expire_entries=True),
        listing=cast(FileSetWriter, listing),
    )
    ran: list[CutKey] = []

    async def rewrite(cut: CutKey, standing: CutStanding) -> ListedAt:
        ran.append(cut)
        listing.versions[cut.cut] += 1
        return ListedAt(reached={"items": "i:5"}, version=listing.versions[cut.cut])

    behind = [(cut, {"items": "i:5"}) for cut in cuts]
    plain = await claims.advance_behind(behind, concurrency=4, advance=rewrite)
    plain_reads, plain_calls = dict(listing.reads), bucket.calls
    listing.reads, bucket.calls = {}, 0
    asked = await claims.advance_behind(behind, concurrency=4, advance=rewrite, rewrite=named)
    assert {outcome.outcome for outcome in plain} == {Outcome.CURRENT} and plain_reads == {c.cut: 1 for c in cuts}
    assert ran == sorted(named, key=lambda cut: cut.cut), "the work ran for a cut not named, or more than once"
    assert [o.cut for o in asked if o.outcome is Outcome.ADVANCED] == sorted(named, key=lambda cut: cut.cut)
    assert {o.outcome for o in asked if o.cut not in named} == {Outcome.CURRENT}
    assert listing.reads == {c.cut: 2 if c in named else 1 for c in cuts}, "reads beyond the two named cuts' one each"
    assert bucket.calls == plain_calls, "the lease was used more than one claim a cut"
