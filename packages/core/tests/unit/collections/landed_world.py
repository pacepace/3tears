"""the world the landed-cut tests run in: replicas over one leases bucket and one volume.

The bucket is 3tears' in-memory ``FakeKvBucket``, declared as the hub declares ``leases``: with limit markers
(``subject_delete_marker_ttl``), so a key whose per-key TTL runs out (:meth:`FakeKvBucket.advance_clock`) leaves a
``MaxAge`` marker its watchers hear. Each replica holds its claims under its own ``KVLease`` (``expire_entries=True``,
the pods' shared owner scope), writes through its own real 3tears :class:`FileSetWriter` over the shared volume (small
Arrow tables, the merges in real worker processes), and keeps, as a consumer's index does, the version it holds for
each cut: its own advances' and the landed notes it was told of.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import cast

import pyarrow as pa

from threetears.core.collections.cut_claims import CutClaims, CutKey, CutOutcome, CutPosition, CutStanding, Recorded
from threetears.core.collections.file_sets import FileSetSpec, FileSetTable, FileSetWriter
from threetears.core.collections.landed_cuts import LandedCuts, LandedFollow
from threetears.core.coordination import KVLease
from threetears.core.process_workers import ProcessWorkers
from threetears.core.shared_arrow import SharedArrowStore
from threetears.core.testing.kv import FakeKvBucket, FakeNatsClient
from threetears.nats.kv import KvBucketLike

SET = "items/2026-autumn/counts"
#: the pods' owner scope in the shared leases bucket
SCOPE = "reports"
MARKER_TTL = timedelta(seconds=5)
_COUNTS = pa.schema(
    [
        pa.field("item_id", pa.string(), nullable=False),
        pa.field("part", pa.int32(), nullable=False),
        pa.field("amount", pa.int64()),
    ]
)
_TABLES = {"counts": FileSetTable(schema=_COUNTS, key=("item_id", "part"), kind="newest")}
_T0 = datetime(2026, 11, 3, 23, 0, tzinfo=UTC)
#: how long a test waits for a callback it expects; never reached when the code is right
WAIT = 10.0


def cut(name: str) -> CutKey:
    return CutKey(SET, name)


def _spec(of: CutKey) -> FileSetSpec:
    return FileSetSpec(set_name=of.set_name, cut=of.cut, tables=_TABLES, full_share=1e9)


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


class World:
    """the shared volume and leases bucket, and the worker processes and hand-off store every replica's writer uses."""

    def __init__(
        self,
        root: Path,
        workers: ProcessWorkers,
        store: SharedArrowStore,
        client: FakeNatsClient,
        bucket: FakeKvBucket,
    ) -> None:
        self.root = root
        self.workers = workers
        self.store = store
        self.client = client
        self.bucket = bucket

    def writer(self) -> FileSetWriter:
        return FileSetWriter(self.root, workers=self.workers, handoff=self.store)

    async def list_at(self, of: CutKey, *positions: CutPosition) -> int:
        """the cut listed as an earlier replica left it: a full reaching the first position, a delta per next one;
        answers the live version."""
        writer = self.writer()
        first, *rest = positions
        await writer.write_full(_spec(of), 0, {"counts": _counts(0)}, data_time=_T0, reached=first)
        start, version = first, 0
        for version, reached in enumerate(rest, start=1):
            await writer.write_version(
                _spec(of),
                version,
                {"counts": _counts(version)},
                {},
                data_time=_T0 + timedelta(minutes=version),
                start=start,
                reached=reached,
            )
            start = reached
        return version

    async def list_more(self, of: CutKey, reached: CutPosition) -> int:
        """the cut's next version listed, reaching ``reached``, as a holder that then died left it; answers it."""
        writer = self.writer()
        live = await writer.live(of.set_name, of.cut)
        positions = await writer.live_positions(of.set_name, of.cut)
        assert live is not None and positions is not None and positions.reached is not None
        version = int(live["version"]) + 1
        await writer.write_version(
            _spec(of),
            version,
            {"counts": _counts(version)},
            {},
            data_time=_T0 + timedelta(minutes=version),
            start=positions.reached,
            reached=reached,
        )
        return version

    async def note(self, of: CutKey) -> int | None:
        """the cut's landed note as the bucket holds it."""
        value = await self.bucket.get(key=f"{SCOPE}.file-set-landed.{of.set_name.replace('/', '.')}.{of.cut}")
        return None if value is None else int(value)


@asynccontextmanager
async def world(tmp_path: Path) -> AsyncIterator[World]:
    workers = ProcessWorkers(workers=2, name="test landed cuts")
    try:
        client = FakeNatsClient()
        bucket = await client.ensure_kv_bucket(name="leases", subject_delete_marker_ttl=MARKER_TTL)
        store = SharedArrowStore(tmp_path / "shm", max_bytes=1 << 28)
        yield World(tmp_path / "volume", workers, store, client, bucket)
    finally:
        await workers.close()
        await asyncio.get_running_loop().shutdown_default_executor()


class Replica:
    """one replica: its lease, writer, notes and one long-lived claims (built without an advance: each pass gives
    its own, as a consumer whose work runs only inside its pass does), the version it holds per cut, and a record of
    every callback. Its advance writes the cut's next file through the real writer (a delta from a recorded listing, a
    full otherwise) reaching what it was asked; ``gate`` holds the advance before it writes, ``fail`` makes it raise.
    A cut handed back (``reclaim``) is recorded; the test runs the consumer's next pass (:meth:`next_pass`)."""

    def __init__(
        self, name: str, at: World, *, gate: asyncio.Event | None = None, bucket: KvBucketLike | None = None
    ) -> None:
        self.name = name
        self.world = at
        self.gate = gate
        self.fail = False
        self.lease = KVLease(
            None,
            bucket=cast(KvBucketLike, at.bucket) if bucket is None else bucket,
            pod_id=name,
            key_scope=SCOPE,
            expire_entries=True,
        )
        self.writer = at.writer()
        self.notes = LandedCuts(self.lease)
        self.claims = CutClaims(self.lease, listing=self.writer, landed=self.notes)
        self.wanted: dict[CutKey, CutPosition] = {}
        self.versions: dict[CutKey, int] = {}
        self.advanced: list[CutKey] = []
        self.landed: list[tuple[CutKey, int]] = []
        #: every cut the follow handed back, in order; the first ``passed`` of them a pass has claimed again
        self.reclaimed: list[CutKey] = []
        self.passed = 0
        self.started = asyncio.Event()
        self.heard = asyncio.Event()
        self.landed_fails = False
        #: every claim this replica's claims ended, its own passes' and its follow's take-overs alike
        self.outcomes: list[CutOutcome] = []
        self.claims.on_outcome(self.outcomes.append)

    async def advance(self, of: CutKey, standing: CutStanding) -> CutPosition:
        self.advanced.append(of)
        self.started.set()
        if self.gate is not None:
            await self.gate.wait()
        if self.fail:
            raise ConnectionError("the advance's job failed")
        reached = self.wanted[of]
        live = await self.writer.live(of.set_name, of.cut)
        version = 0 if live is None else int(live["version"]) + 1
        at = _T0 + timedelta(minutes=version)
        if isinstance(standing, Recorded):
            await self.writer.write_version(
                _spec(of),
                version,
                {"counts": _counts(version)},
                {},
                data_time=at,
                start=standing.reached,
                reached=reached,
            )
        else:
            await self.writer.write_full(
                _spec(of), version, {"counts": _counts(version)}, data_time=at, reached=reached
            )
        self.versions[of] = version
        return reached

    async def held(self, of: CutKey) -> int | None:
        return self.versions.get(of)

    async def on_landed(self, of: CutKey, version: int) -> None:
        self.landed.append((of, version))
        self.heard.set()
        if self.landed_fails:
            raise ConnectionError("the landed chain could not be read")
        self.versions[of] = version

    def on_reclaim(self, of: CutKey) -> None:
        self.reclaimed.append(of)

    async def pass_over(self, behind: Mapping[CutKey, CutPosition]) -> None:
        self.wanted = {**self.wanted, **behind}
        await self.claims.advance_behind(tuple(behind.items()), concurrency=3, advance=self.advance)

    async def next_pass(self) -> None:
        """the consumer's next pass over the cuts handed back, for the positions its copy holds, through the same
        claims (and so pushed to its follow as each ends)."""
        handed, self.passed = self.reclaimed[self.passed :], len(self.reclaimed)
        await self.pass_over({of: self.wanted[of] for of in handed})

    def follow(self, sets: str = SET) -> LandedFollow:
        return LandedFollow(self.claims, sets, held=self.held, landed=self.on_landed, reclaim=self.on_reclaim)

    def ended(self, of: CutKey) -> list[str]:
        """what each of this replica's claims of ``of`` came to, in order."""
        return [outcome.outcome.value for outcome in self.outcomes if outcome.cut == of]


@asynccontextmanager
async def following(replica: Replica, follow: LandedFollow | None = None) -> AsyncIterator[LandedFollow]:
    """the replica's follow of the set (``follow``, already built, or a new one), running and caught up, stopped on
    the way out."""
    follow = replica.follow() if follow is None else follow
    task = asyncio.create_task(follow.run())
    try:
        await until(lambda: follow.caught_up or task.done(), "the follow caught up")
        if task.done():
            task.result()
        yield follow
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def until(condition: Callable[[], bool], what: str) -> None:
    """wait, bounded, for ``condition()`` to hold, asked again every 10 ms: the follow's callbacks run on its own tasks,
    and the writes they cause run in worker processes, so there is no one event to wait on."""

    async def ask() -> None:
        while not condition():
            await asyncio.sleep(0.01)

    try:
        await asyncio.wait_for(ask(), timeout=WAIT)
    except TimeoutError:
        raise AssertionError(f"never happened: {what}") from None
