"""The as-is check's record route (record build order step 4) driven at the pool's jobs over the record world's real
record: the record's entries are those real passes of the follower wrote (``record_world.RecordWorld``), read back by
key from the copy's current version as the follower reads them (``shared_copy.record_version_entries``), and handed to
the as-is job with the range rule on (``keep_newer=True``) and then to the merge job, each through ``as_the_pool``.

Why at the jobs (2026-12-05): the follower passes ``keep_newer=False`` until the switch goes on (fast-path order 3),
so the record route is reachable only through the job's argument; the merge job given the as-is job's flags and the
same entries is what the follower would run next.

**Files:** whole files are made with the writer's own ``TableDelta`` naming every column in each row's write set,
as a versioned table's real writer now records it (``schema_sql.versioned_write_set``); the record world's own
writes name the write set of an upsert, so none of them is whole. A support module under plain names.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
import pyarrow as pa  # type: ignore[import-untyped]
import pyarrow.compute as pc  # type: ignore[import-untyped]

from packages.core.tests.copy_workers_support import as_the_pool
from packages.core.tests.unit.collections.record_world import (
    FULL_VERSION,
    KEY,
    NAMES,
    RESULTS,
    STATES,
    TALLIES,
    TYPES,
    WRITTEN,
    RecordWorld,
    stamp,
)
from threetears.core.collections.copy_key_work import (
    RECORD_BUCKET,
    RECORD_DEPTH,
    as_is_answer,
    as_is_job,
    epoch_plan_job,
    from_ipc,
    ipc_bytes,
    merged_answer,
    merged_job,
)
from threetears.core.collections.delta_files import RECORD_STAMP, TableDelta, write_delta_file
from threetears.core.collections.shared_copy import record_version_entries
from threetears.core.collections.volume_fulls import FullTable, publish_full_manifest, write_full_part
from threetears.core.ddl.row_epoch import EPOCH_COLUMN


def whole_file(
    volume: Path,
    label: str,
    rows: Sequence[tuple[str, int, int, int]],
    *,
    cleared: Sequence[str] = (),
    cleared_at: int | None = None,
) -> str:
    """a stamped delta file of ``results`` whose rows are whole: each (state, geo_id, votes, minute) in key order, its
    write set every column; with ``cleared``, it first clears each named state, stamped at minute ``cleared_at``."""
    delta = TableDelta(name=RESULTS, types=TYPES, key=KEY, stamps=True)
    if cleared:
        assert cleared_at is not None
        delta.clears([{"state": state} for state in cleared], epoch=stamp(cleared_at))
    delta.rows(
        [{"state": s, "geo_id": g, "votes": v, EPOCH_COLUMN: stamp(m)} for s, g, v, m in sorted(rows)],
        list(NAMES),
    )
    return write_delta_file(volume, delta, label)


def partial_file(volume: Path, label: str, rows: Sequence[tuple[str, int, int, int]]) -> str:
    """a stamped delta file of ``results`` writing some columns of held rows (an upsert's set, never whole)."""
    delta = TableDelta(name=RESULTS, types=TYPES, key=KEY, stamps=True)
    delta.rows(
        [{"state": s, "geo_id": g, "votes": v, EPOCH_COLUMN: stamp(m)} for s, g, v, m in sorted(rows)],
        list(WRITTEN),
    )
    return write_delta_file(volume, delta, label)


def key_texts(keys: Sequence[tuple[str, int]]) -> pa.Table:
    """a pass's keys as the follower holds them: the key columns as text."""
    return pa.table({"state": [s for s, _ in keys], "geo_id": [str(g) for _, g in keys]})


def record_entries(world: RecordWorld, keys: pa.Table) -> tuple[bytes, Any]:
    """the record's entries reaching ``keys`` in the copy's current version, read by key as the follower reads them,
    as the IPC the jobs take (empty for none), and what the read cost."""
    store = world.shared.store
    with store.lease() as current:
        read = record_version_entries(store.root, current.name, world.record, keys)
        # serialised while the version is leased: the rows are mapped from it
        found = ipc_bytes(read.rows) if read.rows.num_rows else b""
    return found, read.counts


def entries_of(rows: Any) -> list[tuple[int, int, str, int, int]]:
    """record rows as (bucket, depth, state, geo_id, stamp), sorted; [] for none."""
    if rows is None:
        return []
    return sorted(
        zip(
            *(rows.column(name).to_pylist() for name in (RECORD_BUCKET, RECORD_DEPTH, "state", "geo_id", RECORD_STAMP)),
            strict=True,
        )
    )


@dataclass(frozen=True)
class Routed:
    """the as-is job's answer: per key whether a file applied as it is holds it, those files, the routes, and the
    record rows of the clears the merge will not read (Arrow, and the IPC the merge job takes)."""

    flags: list[bool]
    found: list[str]
    routes: Any
    cleared: Any
    flag_bytes: bytes
    cleared_bytes: bytes


@dataclass(frozen=True)
class Merged:
    """the merge job's answer: each merged key's row (votes, epoch), and its record rows, judged and unjudged."""

    rows: dict[tuple[str, int], tuple[int, int | None]]
    kept: Any
    unjudged: Any


class Pass:
    """one pass of ``results`` as the follower would hand it to its jobs: the keys, the epochs heard at each, each
    epoch's file and its range of row stamps, and the record's entries for the keys (read from the copy's current
    version, or given).

    :param world: the record world, started
    :param keys: the pass's keys, in position order
    :param heard: each (epoch, key position) heard
    :param files: each (epoch, file, s_min, s_max)
    :param recorded: the record's entries to hand the jobs, IPC; None reads them from the copy
    """

    def __init__(
        self,
        world: RecordWorld,
        keys: Sequence[tuple[str, int]],
        heard: Sequence[tuple[str, int]],
        files: Sequence[tuple[str, str, int | None, int | None]],
        *,
        recorded: bytes | None = None,
    ) -> None:
        self.world = world
        self.held_keys = tuple(keys)
        self.keys = key_texts(keys)
        pairs = pa.table(
            {"__epoch": [epoch for epoch, _ in heard], "__at": pa.array([at for _, at in heard], pa.int64())}
        )
        self.plan = as_the_pool(epoch_plan_job, ipc_bytes(pairs), len(keys))
        self.named = tuple(sorted((epoch, name) for epoch, name, _, _ in files))
        self.ranges = tuple(sorted((epoch, low, high) for epoch, _, low, high in files))
        spec = world.shared.copy.record_spec(RESULTS)
        assert spec is not None
        self.record = spec.plain()
        if recorded is None:
            self.recorded, self.counts = record_entries(world, self.keys)
        else:
            self.recorded, self.counts = recorded, None

    def routed(self, *, keep_newer: bool = True) -> Routed:
        """the as-is job, through the pool's rule."""
        flags, found, routes, cleared = as_is_answer(
            as_the_pool(
                as_is_job,
                RESULTS,
                KEY,
                frozenset(),
                NAMES,
                ipc_bytes(self.keys),
                self.plan,
                self.named,
                str(self.world.volume),
                self.ranges,
                keep_newer,
                self.record,
                self.recorded,
            )
        )
        return Routed(
            flags=[bool(flag) for flag in flags.tolist()],
            found=[name for name, _, _ in found],
            routes=routes,
            cleared=from_ipc(cleared) if cleared else None,
            flag_bytes=np.asarray(flags, dtype=bool).tobytes(),
            cleared_bytes=cleared,
        )

    def merged(self, routed: Routed) -> Merged:
        """the merge job over the keys ``routed`` did not apply as they are, handed the same entries and the clears
        it handed back, through the pool's rule; the copy's held rows of the keys read from its current version."""
        held = self.world.version().rows[RESULTS]
        picked = [(s, g, *held[(s, g)]) for s, g in self.held_keys if (s, g) in held]
        schema = pa.schema(list(TYPES.items()))
        rows = pa.Table.from_arrays(
            [pa.array([row[at] for row in picked], schema.field(at).type) for at in range(len(schema))],
            schema=schema,
        )
        wait, merged, _, _, _, _, _, kept, unjudged = merged_answer(
            as_the_pool(
                merged_job,
                RESULTS,
                KEY,
                frozenset(),
                ipc_bytes(self.keys),
                ipc_bytes(rows),
                self.plan,
                self.named,
                (),
                str(self.world.volume),
                routed.flag_bytes,
                self.record,
                self.recorded,
                routed.cleared_bytes,
            )
        )
        assert wait is None, wait
        return Merged(
            rows={
                (s, g): (v, e) for s, g, v, e in zip(*(merged.column(name).to_pylist() for name in NAMES), strict=True)
            },
            kept=kept,
            unjudged=unjudged,
        )


def _large_rows(per_state: int) -> pa.Table:
    """each state's ``per_state`` keys, votes 10 + geo, each at the epoch of minute 0."""
    geos = np.tile(np.arange(per_state, dtype=np.int64), len(STATES))
    states = np.repeat(np.array(STATES, dtype=object), per_state)
    return pa.table(
        {
            "state": pa.array(states, pa.string()),
            "geo_id": pa.array(geos, pa.int64()),
            "votes": pa.array(geos + 10, pa.int64()),
            EPOCH_COLUMN: pa.array(np.full(len(geos), stamp(0), dtype=np.int64), pa.int64()),
        }
    )


class LargeRecordWorld(RecordWorld):
    """the record world started from a full of ``per_state`` keys a state: the table a change-cost test holds a pass
    of a few keys against.

    :param volume: the delta files' directory
    :param per_state: keys a state in the full
    """

    def __init__(self, volume: Path, *, per_state: int) -> None:
        super().__init__(volume)
        self.per_state = per_state

    async def started(self) -> LargeRecordWorld:
        """the large full published on the volume at ``FULL_VERSION``, and the copy started from it and current.

        The full is made and published on a thread: it is the test's own setup (the writer's work, which the copy under
        test never does), and 100,000 rows of it, made, fingerprinted, written and synced in one turn, were 0.30 s of
        the loop's CPU on a busy laptop, half of it ``rows_fingerprint``, past the loop-stall guard's 0.25 s."""
        await asyncio.to_thread(self._publish_full)
        self.follower.register()
        await self.shared.started()
        await self.follower.start()
        await self.caught_up()
        return self

    def _publish_full(self) -> None:
        """the large full's part files and manifest written to the volume; blocking (:meth:`started`)."""
        rows = _large_rows(self.per_state)
        tables = {}
        for name in (RESULTS, TALLIES):
            parts = tuple(
                write_full_part(
                    self.volume,
                    name,
                    f"state:{state}",
                    rows.filter(pc.equal(rows["state"], state)),
                    FULL_VERSION,
                    key=KEY,
                )
                for state in STATES
            )
            tables[name] = FullTable(version=FULL_VERSION, parts=parts)
        publish_full_manifest(self.volume, term=1, tables=tables)
