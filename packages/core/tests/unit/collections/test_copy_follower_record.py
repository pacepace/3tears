"""a copy's record of recent deletes and clears, end to end through the follower: a real ``CopyFollower`` over the
copy's worker backend keeping a record of ``results`` (``SharedCopyBackend(records=...)``), applying real passes from
real stamped delta files of tables whose rows carry ``epoch`` (``record_world``).

Why (2026-12-05, reports design-delta-save-overlaps-the-copy.md, "As built" sections on the record): each piece (the
record declared, written by the apply, read by the merge, its window moved and old buckets let go) was tested at its
own layer; none through a follower's pass, so the follower's wiring (the record staged in the table's change, the
merge seeded from it, the trim staged, the window's epoch kept only once the change applied) had no test. Every
assertion reads the copy's published version (rows held, record entries, the change's mark), the follower's public
``newest_applied`` and the metric; nothing private.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

pytest.importorskip("pyarrow")
pytest.importorskip("duckdb")

from packages.core.tests.unit.collections import copy_hooks  # noqa: E402
from packages.core.tests.unit.collections.record_world import (  # noqa: E402
    RESULTS,
    STATES,
    TALLIES,
    RecordWorld,
    bucket,
    clear_lookups,
    probes,
    stamp,
)


@pytest.fixture
def _volume(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """the shared volume the delta files and the full are saved on and read off."""
    volume = tmp_path / "volume"
    volume.mkdir()
    monkeypatch.setenv("THREETEARS_DELTA_FILES_DIR", str(volume))
    yield volume


async def test_a_stamped_delete_leaves_no_row_and_its_record_entry_publishes_in_the_same_version(
    _volume: Path,
) -> None:
    """Flips if a pass applying a stamped delete of a ``records=`` table leaves the key's row, records no entry of the
    delete in its minute bucket (depth 2, the key, the delete's stamp), or publishes the entry in another change than
    the delete's (the change's mark moves by more than one), or reads L3."""
    world = await RecordWorld(_volume).started()
    try:
        before = world.version()
        assert ("S00", 1) in before.rows[RESULTS]
        assert before.record == []
        assert before.mark is not None

        world.delete(RESULTS, [("S00", 1)], minute=2)
        await world.caught_up()

        after = world.version()
        assert ("S00", 1) not in after.rows[RESULTS]
        assert after.record == [(bucket(2), 2, "S00", 1, stamp(2))]
        assert after.mark == before.mark + 1, "the record entry and the delete were published in different changes"
        assert world.l3.statements == 0
    finally:
        world.close()


async def test_a_later_pass_turns_away_an_older_upsert_of_a_deleted_key_and_takes_a_newer_one(_volume: Path) -> None:
    """Flips if a late file, read in a pass after the one that applied a key's stamped delete, upserts the key at an
    older row epoch and the copy takes it (L3's gone version is newer: it holds no row); or if a newer upsert of the
    key is turned away too."""
    world = await RecordWorld(_volume).started()
    try:
        world.delete(RESULTS, [("S00", 1)], minute=5)
        await world.caught_up()
        assert ("S00", 1) not in world.version().rows[RESULTS]

        world.upsert(RESULTS, [("S00", 1, 99)], minute=3)
        await world.caught_up()
        assert ("S00", 1) not in world.version().rows[RESULTS], "a late older upsert brought a deleted key back"

        world.upsert(RESULTS, [("S00", 1, 77)], minute=6)
        await world.caught_up()
        assert world.version().rows[RESULTS][("S00", 1)] == (77, stamp(6))
        assert world.l3.statements == 0
    finally:
        world.close()


async def test_a_later_pass_turns_away_an_older_upsert_under_a_stamped_clear(_volume: Path) -> None:
    """Flips if a stamped clear of a state leaves its rows or records no depth-1 entry of it, or if a late file read
    in a later pass upserts a key under the cleared prefix at an older row epoch and the copy takes it; or if a newer
    upsert under it is turned away."""
    world = await RecordWorld(_volume).started()
    try:
        world.clear(RESULTS, "S01", minute=5)
        await world.caught_up()
        cleared = world.version()
        assert not [key for key in cleared.rows[RESULTS] if key[0] == "S01"]
        assert cleared.record == [(bucket(5), 1, "S01", 0, stamp(5))]

        world.upsert(RESULTS, [("S01", 2, 99)], minute=4)
        await world.caught_up()
        assert not [key for key in world.version().rows[RESULTS] if key[0] == "S01"], "a late older upsert landed"

        world.upsert(RESULTS, [("S01", 2, 55)], minute=6)
        await world.caught_up()
        assert world.version().rows[RESULTS][("S01", 2)] == (55, stamp(6))
    finally:
        world.close()


async def test_the_window_lets_go_of_buckets_wholly_below_its_floor_and_never_goes_down(_volume: Path) -> None:
    """Flips if a pass whose newest stamp moves the window 20 minutes past a bucket keeps that bucket, lets go of the
    floor's own minute, lets go of anything while the window has not moved past it, or if the table's newest applied
    epoch ever goes down (a late file stamped below it) or moves by another than the pass's newest stamp."""
    world = await RecordWorld(_volume).started()
    try:
        newest = [world.follower.newest_applied(RESULTS)]
        world.delete(RESULTS, [("S00", 1)], minute=4)
        await world.caught_up()
        newest.append(world.follower.newest_applied(RESULTS))
        world.delete(RESULTS, [("S00", 2)], minute=5)
        await world.caught_up()
        newest.append(world.follower.newest_applied(RESULTS))
        assert world.version().buckets() == [bucket(4), bucket(5)]
        assert newest[-1] == stamp(5)

        # minute 25: the floor is minute 5, so minute 4's bucket goes whole and the floor's own stays
        world.upsert(RESULTS, [("S01", 0, 50)], minute=25)
        await world.caught_up()
        newest.append(world.follower.newest_applied(RESULTS))
        assert world.version().buckets() == [bucket(5)]
        assert newest[-1] == stamp(25)

        # a late file stamped below the newest applied: it lands (its key held an older row), the window stays
        world.upsert(RESULTS, [("S01", 3, 60)], minute=22)
        await world.caught_up()
        newest.append(world.follower.newest_applied(RESULTS))
        held = world.version()
        assert held.rows[RESULTS][("S01", 3)] == (60, stamp(22))
        assert held.buckets() == [bucket(5)]
        assert newest[-1] == stamp(25)

        # minute 26: the floor passes minute 5
        world.upsert(RESULTS, [("S01", 0, 51)], minute=26)
        await world.caught_up()
        newest.append(world.follower.newest_applied(RESULTS))
        assert world.version().buckets() == []
        assert newest[-1] == stamp(26)

        known = [epoch for epoch in newest if epoch is not None]
        assert known == sorted(known), f"the newest applied epoch went down: {newest}"
    finally:
        world.close()


async def test_a_pass_that_fails_to_apply_keeps_neither_its_window_nor_its_trim(_volume: Path, tmp_path: Path) -> None:
    """Flips if a pass whose apply fails makes its newest stamp the table's own newest applied epoch, or publishes its
    trim or its rows; or if the pass that then applies leaves the window behind (its newest becomes the table's once
    the change applies, and the trim goes with it)."""
    fails = tmp_path / "fail"
    world = await RecordWorld(_volume, hooks=copy_hooks.FailsWhile(str(fails)), heard=False).started()
    try:
        world.delete(RESULTS, [("S00", 1)], minute=4)
        await world.caught_up()
        assert world.follower.newest_applied(RESULTS) == stamp(4)
        before = world.version()
        assert before.buckets() == [bucket(4)]

        fails.touch()
        world.upsert(RESULTS, [("S01", 0, 50)], minute=25)
        with pytest.raises(RuntimeError, match="failing while"):
            await world.follower.catch_up()
        assert world.follower.newest_applied(RESULTS) == stamp(4), "a failed apply's window was kept"
        failed = world.version()
        assert failed.name == before.name
        assert failed.buckets() == [bucket(4)]
        assert failed.rows[RESULTS][("S01", 0)] == before.rows[RESULTS][("S01", 0)]

        fails.unlink()
        await world.caught_up()
        assert world.follower.newest_applied(RESULTS) == stamp(25)
        applied = world.version()
        assert applied.buckets() == []
        assert applied.rows[RESULTS][("S01", 0)] == (50, stamp(25))
    finally:
        world.close()


async def test_product_hooks_hear_the_tables_rows_and_nothing_of_its_record(_volume: Path) -> None:
    """Flips if, across a delete, a late upsert turned away, a newer upsert, a clear, a late upsert under it and a pass
    moving the window, the product's hooks are told of the record table in any field, or told a minute bucket among
    the scopes touched; or never hear the table's own rows."""
    world = await RecordWorld(_volume).started()
    heard: list[tuple[str, str]] = []
    try:
        steps: tuple[Callable[[], object], ...] = (
            lambda: world.delete(RESULTS, [("S00", 1)], minute=2),
            lambda: world.upsert(RESULTS, [("S00", 1, 99)], minute=1),
            lambda: world.upsert(RESULTS, [("S00", 1, 77)], minute=3),
            lambda: world.clear(RESULTS, "S01", minute=4),
            lambda: world.upsert(RESULTS, [("S01", 2, 99)], minute=3),
            lambda: world.upsert(RESULTS, [("S00", 0, 50)], minute=30),
        )
        for step in steps:
            step()
            await world.caught_up()
            heard.extend(world.version().heard)
        assert world.version().buckets() == [], "the last pass moved the window past every entry"
        assert ("rows", RESULTS) in heard
        assert not [entry for entry in heard if entry[1].startswith("__record__")], heard
        assert {name for where, name in heard if where == "touched"} <= set(STATES), heard
    finally:
        world.close()


async def test_record_probes_are_counted_for_the_recorded_table_alone(_volume: Path) -> None:
    """Flips if ``copy_follower_record_probes_total`` counts other than one probe a depth of the key (2, 1, 0) for
    each bucket the record holds, for the one key a pass merges of the ``records=`` table, or counts any for a table
    the copy keeps no record of; the second table's late upsert lands, as it has no record to turn it away."""
    world = await RecordWorld(_volume).started()
    try:
        results, tallies = probes(RESULTS), probes(TALLIES)
        world.delete(RESULTS, [("S00", 1)], minute=2)
        world.delete(TALLIES, [("S00", 1)], minute=2)
        await world.caught_up()
        assert probes(RESULTS) - results == 0, "the record held no bucket yet"

        world.upsert(RESULTS, [("S00", 1, 5)], minute=1)
        world.upsert(TALLIES, [("S00", 1, 5)], minute=1)
        await world.caught_up()
        assert probes(RESULTS) - results == 3
        assert probes(TALLIES) - tallies == 0
        held = world.version()
        assert ("S00", 1) not in held.rows[RESULTS]
        assert held.rows[TALLIES][("S00", 1)] == (5, stamp(1))
    finally:
        world.close()


async def test_a_handed_back_clear_leading_none_of_the_passs_keys_never_replaces_a_higher_entry(_volume: Path) -> None:
    """Flips if a pass hands back a clear whose prefix leads none of the keys it merged (a commit clearing ``S01`` and
    upserting a key of ``S00``) and its record row, stamped below the entry the record holds for the same bucket, depth
    and prefix, replaces that entry; or if judging it costs other than one keyed lookup of the record. The clear's
    rows are gone either way; the upsert beside it lands."""
    world = await RecordWorld(_volume).started()
    try:
        world.clear(RESULTS, "S01", minute=5, logical=20)
        await world.caught_up()
        assert world.version().record == [(bucket(5), 1, "S01", 0, stamp(5, 20))]

        lookups = clear_lookups(RESULTS)
        world.clear_beside(RESULTS, "S01", [("S00", 2, 42)], minute=5, logical=12)
        await world.caught_up()

        after = world.version()
        assert after.record == [(bucket(5), 1, "S01", 0, stamp(5, 20))], "a lower clear replaced the higher entry"
        assert after.rows[RESULTS][("S00", 2)] == (42, stamp(5, 12))
        assert not [key for key in after.rows[RESULTS] if key[0] == "S01"]
        assert clear_lookups(RESULTS) - lookups == 1
        assert world.l3.statements == 0
    finally:
        world.close()


async def test_a_handed_back_clear_leading_none_of_the_passs_keys_above_the_held_entry_is_recorded(
    _volume: Path,
) -> None:
    """Flips if a clear leading none of the pass's keys, stamped above the entry the record holds for the same bucket,
    depth and prefix, is dropped instead of recorded; or if its judging costs other than one keyed lookup."""
    world = await RecordWorld(_volume).started()
    try:
        world.clear(RESULTS, "S01", minute=5, logical=20)
        await world.caught_up()

        lookups = clear_lookups(RESULTS)
        world.clear_beside(RESULTS, "S01", [("S00", 2, 42)], minute=5, logical=30)
        await world.caught_up()

        assert world.version().record == [(bucket(5), 1, "S01", 0, stamp(5, 30))]
        assert clear_lookups(RESULTS) - lookups == 1
    finally:
        world.close()
