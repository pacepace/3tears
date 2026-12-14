"""Integration: a cut's claim held by a holder that died is heard ended on a real server, the cut is handed back to
the replica that skipped it, and that replica's next pass claims it.

What the in-memory bucket cannot prove: that a real server (2.11+) expires a claim key written with the lease's
``Nats-TTL`` on a ``leases`` bucket declared with limit markers, places its ``MaxAge`` marker, and pushes it to the
skipper's named prefix consumer; that the skipper's follow reads it as the claim's end and hands the cut back
(``reclaim``) once; that the pass's claim of the cut then lands over the marker (a lease ``create`` on a key whose
latest message is a server ``MaxAge`` marker); and that the landed note it announces is pushed back to it.

Uses the session-scoped ``nats_container`` fixture; a checkout without docker skips cleanly.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pyarrow as pa
import pytest

from threetears.core.collections.cut_claims import CutClaims, CutKey, CutPosition, CutStanding, Recorded, cut_lease_key
from threetears.core.collections.file_sets import FileSetSpec, FileSetTable, FileSetWriter
from threetears.core.collections.landed_cuts import LandedCuts, LandedFollow
from threetears.core.coordination import KVLease
from threetears.core.process_workers import ProcessWorkers
from threetears.core.shared_arrow import SharedArrowStore
from threetears.nats import NatsClient, set_default_namespace

pytestmark = pytest.mark.integration

_SET = "items/2026-autumn/counts"
_SCOPE = "reports"
#: the marker's own lifetime, as the hub would declare it
_MARKER_TTL = timedelta(seconds=5)
#: the dead holder's key's lifetime: the shortest the server takes
_DEAD_TTL = 1
#: the server expires a message on its own clock, not on the second: room for that, never a sleep the test relies on
_WAIT = 20.0
_SCHEMA = pa.schema([pa.field("item_id", pa.string(), nullable=False), pa.field("amount", pa.int64())])
_TABLES = {"counts": FileSetTable(schema=_SCHEMA, key=("item_id",), kind="newest")}
_T0 = datetime(2026, 11, 3, 23, 0, tzinfo=UTC)


def _spec(cut: CutKey) -> FileSetSpec:
    return FileSetSpec(set_name=cut.set_name, cut=cut.cut, tables=_TABLES, full_share=1e9)


def _rows(version: int) -> pa.Table:
    return pa.table({"item_id": [f"r{version}"], "amount": [version]}, schema=_SCHEMA)


async def test_a_dead_holder_s_claim_expires_the_cut_is_handed_back_and_the_next_pass_claims_it(
    nats_container: str, tmp_path: Path
) -> None:
    namespace = f"landed{uuid.uuid4().hex[:6]}"
    set_default_namespace(namespace)
    cut = CutKey(_SET, "TX")
    wanted: CutPosition = {"items": "i:2"}
    workers = ProcessWorkers(workers=1, name="test landed cuts live")
    try:
        writer = FileSetWriter(
            tmp_path / "volume", workers=workers, handoff=SharedArrowStore(tmp_path / "shm", max_bytes=1 << 26)
        )
        await writer.write_full(_spec(cut), 0, {"counts": _rows(0)}, data_time=_T0, reached={"items": "i:1"})
        async with (
            await NatsClient.connect(
                nats_url=nats_container, nats_subject_namespace=namespace, client_name="hub"
            ) as hub,
            await NatsClient.connect(nats_url=nats_container, nats_subject_namespace=namespace, client_name="a") as a,
            await NatsClient.connect(nats_url=nats_container, nats_subject_namespace=namespace, client_name="b") as b,
        ):
            # declared as the hub declares the pods' leases bucket: limit markers on
            await hub.ensure_kv_bucket(name="leases", owns_bucket=True, subject_delete_marker_ttl=_MARKER_TTL)
            dead = KVLease(a, pod_id="pod-a", key_scope=_SCOPE, expire_entries=True)
            await dead.acquire(cut_lease_key(cut), ttl_seconds=_DEAD_TTL, max_wait_seconds=0)

            lease = KVLease(b, pod_id="pod-b", key_scope=_SCOPE, expire_entries=True)
            advanced: list[CutKey] = []
            landed: list[tuple[CutKey, int]] = []
            versions: dict[CutKey, int] = {cut: 0}

            async def advance(of: CutKey, standing: CutStanding) -> CutPosition:
                assert isinstance(standing, Recorded)
                advanced.append(of)
                await writer.write_version(
                    _spec(of), 1, {"counts": _rows(1)}, {}, data_time=_T0, start=standing.reached, reached=wanted
                )
                versions[of] = 1
                return wanted

            async def held(of: CutKey) -> int | None:
                return versions.get(of)

            async def on_landed(of: CutKey, version: int) -> None:
                landed.append((of, version))
                versions[of] = version

            handed_back = asyncio.Event()
            reclaimed: list[CutKey] = []

            def reclaim(of: CutKey) -> None:
                reclaimed.append(of)
                handed_back.set()

            claims = CutClaims(lease, listing=writer, landed=LandedCuts(lease))
            ended: list[str] = []
            claims.on_outcome(lambda outcome: ended.append(outcome.outcome.value))
            follow = LandedFollow(claims, _SET, held=held, landed=on_landed, reclaim=reclaim)
            task = asyncio.create_task(follow.run())
            try:

                async def caught_up() -> None:
                    while not follow.caught_up:
                        await asyncio.sleep(0.05)

                await asyncio.wait_for(caught_up(), _WAIT)
                (skipped,) = await claims.advance_behind([(cut, wanted)], concurrency=1, advance=advance)
                assert skipped.outcome.value == "held_elsewhere"
                # nothing renews the dead holder's key: the server expires it, its marker is pushed, the cut is handed
                # back; the replica's next pass claims it
                await asyncio.wait_for(handed_back.wait(), _WAIT)
                (taken,) = await claims.advance_behind([(cut, wanted)], concurrency=1, advance=advance)
                assert taken.outcome.value == "advanced"
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            # the note lives with the file sets' lasting state (pod-state, read through to leases while pods move over)
            note = await (await lease.state_bucket()).get(key=LandedCuts(lease).stored_key(cut))
    finally:
        await workers.close()
    assert ended == ["held_elsewhere", "advanced"] and advanced == [cut] and reclaimed == [cut]
    assert note == b"1"
    assert landed == [], "the replica was told of a landing it made itself"
