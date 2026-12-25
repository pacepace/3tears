"""a pass's read of the record of recent deletes probes only the minute buckets that can turn one of its rows away,
end to end through the follower (``record_world``): a real ``CopyFollower`` over the copy's worker backend, real
stamped delta files, the record's entries read back from the published version.

Why (dev replay 11, two pods, 2026-12-11): the same 34,001-row forecast pass's merge rose from 0.30 s to 1.42 s over
twelve minutes as the record grew a bucket a minute, because every pass probed each of its keys' depths in every bucket
the record held (about 20 at the window's full size). An entry of bucket b is stamped before minute b + 1, so its floor
is at most the first epoch of minute b + 1; a pass whose rows are all stamped at or above its lowest stamp needs only
the buckets from the minute before that stamp's on. A late file stamped in an old minute widens the read by itself.

Every answer here is the one probing every bucket gives: the turned-away rows, the record left behind, and (test 2)
the floor the record's every bucket sets, read in the test from the published version.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterator
from pathlib import Path

import pytest

pytest.importorskip("pyarrow")
pytest.importorskip("duckdb")

from packages.core.tests.unit.collections.record_as_is_support import key_texts, record_entries  # noqa: E402
from packages.core.tests.unit.collections.record_world import (  # noqa: E402
    KEY,
    RESULTS,
    TYPES,
    WRITTEN,
    RecordWorld,
    bucket,
    probes,
    stamp,
)
from threetears.core.collections import copy_follower  # noqa: E402
from threetears.core.collections.copy_key_work import from_ipc  # noqa: E402
from threetears.core.collections.delta_files import (  # noqa: E402
    RECORD_COPY_ONLY,
    RECORD_STAMP,
    TableDelta,
    write_delta_file,
)
from threetears.core.ddl.row_epoch import EPOCH_COLUMN  # noqa: E402

#: probes a key depth a bucket: the key's own delete (2), its state's clear (1), a reset (0)
_DEPTHS = len(KEY) + 1


@pytest.fixture
def _volume(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """the shared volume the delta files and the full are saved on and read off."""
    volume = tmp_path / "volume"
    volume.mkdir()
    monkeypatch.setenv("THREETEARS_DELTA_FILES_DIR", str(volume))
    yield volume


async def _a_bucket_a_minute(world: RecordWorld, minutes: range) -> None:
    """one delete of a key the copy never held a minute, each its own pass: one record bucket a minute."""
    for minute in minutes:
        world.delete(RESULTS, [("S01", 100 + minute)], minute=minute)
        await world.caught_up()


def _all_buckets_floor(world: RecordWorld, key: tuple[str, int]) -> int | None:
    """the floor every bucket of the record sets ``key`` (its entries' newest bar: the stamp, a copy-only one's plus
    one), read from the published version as the read of every bucket reads it; None for none."""
    found, _ = record_entries(world, key_texts([key]))
    rows = from_ipc(found).to_pylist() if found else []
    return max((row[RECORD_STAMP] + int(row[RECORD_COPY_ONLY]) for row in rows), default=None)


async def test_a_passs_record_probes_stay_flat_as_the_record_grows_to_twenty_buckets(
    _volume: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Flips if a pass whose rows are all stamped in the newest minute probes the record in more than the two buckets
    its rows can be turned away by (its own minute and the one before): at most keys x (width + 1) x 2 probes a pass
    as the record grows from 1 to 20 buckets, the pass's line saying the same buckets and probes as the metric. Old
    code probed every bucket: (4 + 1 + 1) x 20 = 120 probes at 20 buckets."""
    world = await RecordWorld(_volume).started()
    try:
        keys = [("S00", geo) for geo in range(4)]
        per_pass: list[tuple[int, int, int]] = []
        for minute in range(1, 21):
            await _a_bucket_a_minute(world, range(minute, minute + 1))
            assert len(world.version().buckets()) == minute
            before = probes(RESULTS)
            world.upsert(RESULTS, [(state, geo, 1_000 + minute) for state, geo in keys], minute=minute)
            caplog.clear()
            with caplog.at_level(logging.INFO, logger=copy_follower.__name__):
                await world.caught_up()
            lines = [
                record.extra_data["stage_sources"]["record"]  # type: ignore[attr-defined]
                for record in caplog.records
                if record.getMessage() == "copy follower pass applied"
            ]
            said = [line for line in lines if line["probes"]]
            assert len(said) == 1, lines
            per_pass.append((minute, int(probes(RESULTS) - before), said[0]["buckets"]))
            assert said[0]["probes"] == per_pass[-1][1]
        bound = len(keys) * _DEPTHS * 2
        assert all(count <= bound and buckets <= 2 for _, count, buckets in per_pass), per_pass
        held = world.version().rows[RESULTS]
        assert all(held[key] == (1_020, stamp(20)) for key in keys)
    finally:
        world.close()


async def test_a_late_files_row_older_than_an_entry_in_an_old_bucket_is_turned_away(_volume: Path) -> None:
    """Flips if a late file's upsert of a key, stamped below that key's delete in a bucket thirteen minutes older than
    the newest, lands in the copy because the pass read only its newest buckets: in one pass beside a fresh file of the
    newest minute, the late row turns the read back to its own minute. The answer is the one every bucket's floor
    gives (read in the test from the published version); the fresh row lands."""
    world = await RecordWorld(_volume).started()
    try:
        world.delete(RESULTS, [("S00", 1)], minute=2)
        await world.caught_up()
        await _a_bucket_a_minute(world, range(3, 16))
        assert world.version().buckets() == [bucket(minute) for minute in range(2, 16)]
        floor = await asyncio.to_thread(_all_buckets_floor, world, ("S00", 1))
        assert floor == stamp(2)

        world.upsert(RESULTS, [("S00", 1, 99)], minute=1)
        world.upsert(RESULTS, [("S00", 2, 77)], minute=15)
        await world.caught_up()
        held = world.version().rows[RESULTS]
        # every bucket's answer: a row below the floor is turned away
        assert (("S00", 1) in held) == (stamp(1) >= floor), "a late older upsert brought a deleted key back"
        assert ("S00", 1) not in held
        assert held[("S00", 2)] == (77, stamp(15))
    finally:
        world.close()


async def test_a_row_older_than_the_whole_record_probes_every_bucket_as_before(_volume: Path) -> None:
    """Flips if a late row stamped below every bucket the record holds is read against fewer than all of them (one
    probe a depth a bucket, as before: 3 x 5) or lands over the key's delete."""
    world = await RecordWorld(_volume).started()
    try:
        world.delete(RESULTS, [("S00", 1)], minute=2)
        await world.caught_up()
        await _a_bucket_a_minute(world, range(3, 7))
        assert len(world.version().buckets()) == 5

        before = probes(RESULTS)
        world.upsert(RESULTS, [("S00", 1, 99)], minute=0)
        await world.caught_up()
        assert probes(RESULTS) - before == _DEPTHS * 5
        assert ("S00", 1) not in world.version().rows[RESULTS]
    finally:
        world.close()


async def test_a_copy_only_clear_at_a_buckets_edge_turns_away_what_it_should_and_keeps_the_record_as_before(
    _volume: Path,
) -> None:
    """Flips if a copy-only clear stamped at the last epoch of a minute (its floor the first epoch of the next) does
    not turn away a late row at its own stamp, turns away a row at the next minute's first epoch, or if a delete of the
    key at that first epoch, in a pass whose lowest stamp is it, is recorded beside the clear's entry it does not rise
    above (the read missed the clear's bucket, one before the pass's own)."""
    world = await RecordWorld(_volume).started()
    try:
        edge = stamp(6) - 1
        assert bucket(5) * 60_000 << 15 <= edge < bucket(6) * 60_000 << 15
        delta = TableDelta(name=RESULTS, types=TYPES, key=KEY, stamps=True)
        # a load's shape: its rows written, one of them dropped from the copy alone after they apply (L3 keeps it)
        delta.rows(
            [{"state": "S00", "geo_id": geo, "votes": 70 + geo, EPOCH_COLUMN: edge} for geo in (0, 2)], list(WRITTEN)
        )
        delta.copy_clears([{"state": "S00", "geo_id": 2}])
        delta.stamp_copy_clears(edge)
        world.log.keyed(RESULTS, [("S00", 0), ("S00", 2)], write_delta_file(_volume, delta, "copy-only"), edge)
        world.lock.commit("state:S00")
        await world.caught_up()
        cleared = world.version()
        assert ("S00", 2) not in cleared.rows[RESULTS]
        assert cleared.record == [(bucket(5), 2, "S00", 2, edge)]
        assert await asyncio.to_thread(_all_buckets_floor, world, ("S00", 2)) == stamp(6)

        # a late row at the clear's own stamp: a copy-only clear removes rows at or below it
        late = TableDelta(name=RESULTS, types=TYPES, key=KEY, stamps=True)
        late.rows([{"state": "S00", "geo_id": 2, "votes": 98, EPOCH_COLUMN: edge}], list(WRITTEN))
        world.log.keyed(RESULTS, [("S00", 2)], write_delta_file(_volume, late, "late"), edge)
        world.lock.commit("state:S00")
        await world.caught_up()
        assert ("S00", 2) not in world.version().rows[RESULTS], "a row at a copy-only clear's stamp came back"

        # the next minute's first epoch is above it: the row lands
        world.upsert(RESULTS, [("S00", 2, 66)], minute=6)
        await world.caught_up()
        assert world.version().rows[RESULTS][("S00", 2)] == (66, stamp(6))

        # its delete at that epoch rises no higher than the clear's entry (both bar the same epoch): left out, as the
        # read of every bucket leaves it
        world.delete(RESULTS, [("S00", 2)], minute=6)
        await world.caught_up()
        after = world.version()
        assert ("S00", 2) not in after.rows[RESULTS]
        assert after.record == [(bucket(5), 2, "S00", 2, edge)]
    finally:
        world.close()
