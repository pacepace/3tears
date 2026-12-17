"""The as-is route honours the copy's record of recent deletes (record build order step 4): with the range rule on
(``keep_newer=True``), a whole file holding a key a delete or clear of an earlier pass floors above the key's row goes
to the merge, counted ``recorded``, and the key stays gone; the stamped clears of a file applied as it is that the
merge never reads are handed back as the record's rows; and the follower reads the record once a pass, by key, before
the as-is check, handing both jobs the same entries. The switch stays off: the follower passes ``keep_newer=False``.

Why (2026-12-05, reports design-delta-save-overlaps-the-copy.md, "Order 3 stopped at design", finding 2, option B):
applied as it is, a late older upsert of a key an earlier pass deleted has no held row to be compared with, so the key
came back; and a clear inside such a file reaching no merged key was never recorded. The record's entries in these
tests are those real follower passes wrote (``record_world``); the jobs run through ``as_the_pool``
(``record_as_is_support``).
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("pyarrow")
pytest.importorskip("duckdb")

from packages.core.tests.copy_workers_support import COPY_WORKERS  # noqa: E402
from packages.core.tests.unit.collections.record_as_is_support import (  # noqa: E402
    LargeRecordWorld,
    Pass,
    entries_of,
    partial_file,
    whole_file,
)
from packages.core.tests.unit.collections.record_world import (  # noqa: E402
    RESULTS,
    RecordWorld,
    bucket,
    probes,
    stamp,
)
from threetears.core.collections.copy_key_work import from_ipc  # noqa: E402


@pytest.fixture
def _volume(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """the shared volume the delta files and the full are saved on and read off."""
    volume = tmp_path / "volume"
    volume.mkdir()
    monkeypatch.setenv("THREETEARS_DELTA_FILES_DIR", str(volume))
    yield volume


async def test_a_late_whole_file_of_a_key_deleted_in_an_earlier_pass_is_routed_recorded_and_the_key_stays_gone(
    _volume: Path,
) -> None:
    """Flips if, with the range rule on, a whole file upserting a key at a row epoch below the stamped delete an
    earlier pass applied (and recorded) is applied as it is, is counted on another route than ``recorded``, or if the
    merge it goes to, handed the same entries, brings the key back."""
    world = await RecordWorld(_volume).started()
    try:
        world.delete(RESULTS, [("S00", 1)], minute=5)
        await world.caught_up()
        assert ("S00", 1) not in world.version().rows[RESULTS]

        late = whole_file(_volume, "late", [("S00", 1, 99, 3)])
        one = Pass(world, [("S00", 1)], [("inc:90", 0)], [("inc:90", late, stamp(3), stamp(3))])
        assert one.recorded, "the record's entry of the delete was not read for the key"
        routed = one.routed()
        assert (routed.flags, routed.found) == ([False], []), "a late older upsert of a deleted key was applied as is"
        assert tuple(routed.routes) == (0, 0, 0, 1), routed.routes
        assert routed.cleared is None
        assert ("S00", 1) not in one.merged(routed).rows, "the merge brought a deleted key back"
    finally:
        world.close()


async def test_a_late_whole_file_under_a_stamped_clear_is_routed_recorded_and_its_keys_stay_gone(
    _volume: Path,
) -> None:
    """Flips if, with the range rule on, a whole file upserting keys under a state an earlier pass cleared (stamped,
    recorded at depth 1), at a row epoch below the clear, is applied as it is (a key the copy held, and one it never
    held, which only the record's entry can turn away), or if the merge lands either."""
    world = await RecordWorld(_volume).started()
    try:
        world.clear(RESULTS, "S01", minute=5)
        await world.caught_up()

        late = whole_file(_volume, "late", [("S01", 2, 99, 4), ("S01", 9, 98, 4)])
        keys = [("S01", 2), ("S01", 9)]
        one = Pass(world, keys, [("inc:90", 0), ("inc:90", 1)], [("inc:90", late, stamp(4), stamp(4))])
        routed = one.routed()
        assert (routed.flags, routed.found) == ([False, False], [])
        assert routed.routes.recorded == 1, routed.routes
        merged = one.merged(routed)
        assert not [key for key in merged.rows if key[0] == "S01"], f"a late older upsert landed: {merged.rows}"
    finally:
        world.close()


@pytest.mark.parametrize("minute", [5, 6], ids=["equal", "newer"])
async def test_a_whole_file_whose_keys_have_no_entry_or_a_floor_not_above_them_is_applied_as_it_is(
    _volume: Path, minute: int
) -> None:
    """Flips if, with the range rule on, a whole file is sent to the merge although no key of it has a record entry
    above its row there: one key with no entry, one deleted at minute 5 and upserted again at or after it (a newer
    upsert of a deleted key lands, at an equal stamp too, as the merge's own compare lets it)."""
    world = await RecordWorld(_volume).started()
    try:
        world.delete(RESULTS, [("S00", 1)], minute=5)
        await world.caught_up()

        again = whole_file(_volume, "again", [("S00", 1, 77, minute), ("S00", 2, 78, minute)])
        keys = [("S00", 1), ("S00", 2)]
        one = Pass(world, keys, [("inc:90", 0), ("inc:90", 1)], [("inc:90", again, stamp(minute), stamp(minute))])
        routed = one.routed()
        assert (routed.flags, routed.found) == ([True, True], [again]), routed.routes
        assert tuple(routed.routes) == (0, 0, 0, 0), routed.routes
    finally:
        world.close()


async def test_a_clear_inside_a_whole_file_the_merge_never_reads_is_recorded_and_turns_away_a_later_older_file(
    _volume: Path,
) -> None:
    """Flips if the stamped clear of a whole file applied as it is, whose every key of its epoch it holds itself (so
    the merge never reads it), is not handed back as the record's row (its minute, depth 1, the state, its stamp); if
    the merge job, handed it beside its own, does not hand it back (unjudged, as it leads none of the keys merged); or
    if a later pass's late older file under the cleared state, handed that row as the record's entry, is applied as it
    is or lands. The record's row is handed on as the follower would stage it; the stage itself is not driven here."""
    world = await RecordWorld(_volume).started()
    try:
        loaded = whole_file(
            _volume, "loaded", [("S01", geo, 50 + geo, 10) for geo in range(4)], cleared=("S01",), cleared_at=10
        )
        edit = partial_file(_volume, "edit", [("S00", 1, 70, 10)])
        keys = [("S01", geo) for geo in range(4)] + [("S00", 1)]
        heard = [("inc:90", at) for at in range(4)] + [("inc:91", 4)]
        one = Pass(
            world, keys, heard, [("inc:90", loaded, stamp(10), stamp(10)), ("inc:91", edit, stamp(10), stamp(10))]
        )
        routed = one.routed()
        assert (routed.flags, routed.found) == ([True, True, True, True, False], [loaded])
        entry = (bucket(10), 1, "S01", 0, stamp(10))
        assert entries_of(routed.cleared) == [entry], "a clear the merge never reads was not handed back"
        merged = one.merged(routed)
        assert merged.rows == {("S00", 1): (70, stamp(10))}
        assert entries_of(merged.kept) == []
        assert entries_of(merged.unjudged) == [entry], "the merge dropped the clear handed beside its own"

        older = whole_file(_volume, "older", [("S01", 7, 1, 8)])
        later = Pass(
            world, [("S01", 7)], [("inc:92", 0)], [("inc:92", older, stamp(8), stamp(8))], recorded=routed.cleared_bytes
        )
        routed_later = later.routed()
        assert (routed_later.flags, routed_later.routes.recorded) == ([False], 1), routed_later.routes
        assert ("S01", 7) not in later.merged(routed_later).rows, "a late older file under a recorded clear landed"
    finally:
        world.close()


async def test_a_clear_inside_a_whole_file_the_merge_reads_is_recorded_once_by_the_merge(_volume: Path) -> None:
    """Flips if the as-is job hands back the clear of a whole file the merge reads anyway (the clear reaches held keys
    the file does not write again, merged at its epoch), so the record would get it twice; or if the merge does not
    record it, or leaves a held key under it."""
    world = await RecordWorld(_volume).started()
    try:
        loaded = whole_file(
            _volume, "loaded", [("S01", geo, 50 + geo, 10) for geo in range(2)], cleared=("S01",), cleared_at=10
        )
        keys = [("S01", geo) for geo in range(4)]
        one = Pass(world, keys, [("inc:90", at) for at in range(4)], [("inc:90", loaded, stamp(10), stamp(10))])
        routed = one.routed()
        assert (routed.flags, routed.found) == ([True, True, False, False], [loaded])
        assert routed.cleared is None, "a clear the merge reads was handed back by the as-is job too"
        merged = one.merged(routed)
        assert merged.rows == {}, "a held key under the clear was left"
        assert entries_of(merged.kept) + entries_of(merged.unjudged) == [(bucket(10), 1, "S01", 0, stamp(10))]
    finally:
        world.close()


async def test_with_the_rule_off_the_record_changes_no_route_and_hands_back_no_clear(_volume: Path) -> None:
    """Flips if, with the range rule off (today's follower), handing the as-is job the record and its entries applies
    a file as it is to a copy holding the row epoch, counts any route, or hands back a clear: the guard of 2026-12-05
    stands until the switch."""
    world = await RecordWorld(_volume).started()
    try:
        world.delete(RESULTS, [("S00", 1)], minute=5)
        await world.caught_up()
        loaded = whole_file(_volume, "loaded", [("S00", 1, 9, 3)], cleared=("S01",), cleared_at=3)
        one = Pass(world, [("S00", 1)], [("inc:90", 0)], [("inc:90", loaded, stamp(3), stamp(3))])
        routed = one.routed(keep_newer=False)
        assert (routed.flags, routed.found, tuple(routed.routes), routed.cleared) == ([False], [], (0, 0, 0, 0), None)
    finally:
        world.close()


async def test_the_follower_reads_the_record_once_a_pass_before_the_as_is_check_and_hands_both_jobs_the_entries(
    _volume: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if, for a copy holding the row epoch and keeping a record, the follower reads the record for a pass's key
    other than once (one probe a depth of the key in the one bucket held: 3), reads it after the as-is check, hands
    the as-is check other entries than the merge (or none), hands the merge none, or switches the range rule on."""
    world = await RecordWorld(_volume).started()
    calls: dict[str, list[tuple[Any, ...]]] = {"as_is_job": [], "merged_job": []}
    at_check: list[float] = []
    real_run = COPY_WORKERS.run

    async def seen(job: Any, *args: Any, inline: bool = False) -> Any:
        if job.__name__ in calls and args[0] == RESULTS:
            calls[job.__name__].append(args)
            if job.__name__ == "as_is_job":
                at_check.append(probes(RESULTS))
        return await real_run(job, *args, inline=inline)

    try:
        world.delete(RESULTS, [("S00", 1)], minute=2)
        await world.caught_up()
        monkeypatch.setattr(COPY_WORKERS, "run", seen)
        before = probes(RESULTS)

        world.upsert(RESULTS, [("S00", 1, 5)], minute=1)
        await world.caught_up()

        assert probes(RESULTS) - before == 3, "the record was read other than once for the pass's one key"
        assert at_check == [before + 3], "the record was not read before the as-is check"
        (check,), (merge,) = calls["as_is_job"], calls["merged_job"]
        assert check[9] is False, "a production caller switched the range rule on"
        assert check[10] is not None and check[10] == merge[10], "the as-is check was not handed the table's record"
        assert check[11] and check[11] == merge[11], "the two jobs were handed other entries, or none"
        assert ("S00", 1) not in world.version().rows[RESULTS]
    finally:
        world.close()


async def test_five_keys_against_the_large_table_read_five_keys_record_entries_and_no_held_part_for_the_check(
    _volume: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a pass of 5 keys, against a table of 100,000 rows whose record holds 1,000 entries in one bucket,
    reads the record more than once, probes other than the 5 keys' distinct record keys in the one bucket (5 deletes,
    their one state, one reset: 7, under the bound of 5 x 3), takes more than the 5 keys' own entries or maps more than
    the bucket's one part; or if the as-is check is handed more than the pass's 5 keys and their 5 entries (it is
    handed no held row: the table is never read for it)."""
    world = await LargeRecordWorld(_volume, per_state=50_000).started()
    reads: list[Any] = []
    checks: list[tuple[Any, ...]] = []
    queries = world.shared.queries
    real_entries = queries.record_entries
    real_run = COPY_WORKERS.run

    async def counted(*args: Any, **kwargs: Any) -> Any:
        answer = await real_entries(*args, **kwargs)
        reads.append(answer.counts)
        return answer

    async def seen(job: Any, *args: Any, inline: bool = False) -> Any:
        if job.__name__ == "as_is_job" and args[0] == RESULTS:
            checks.append(args)
        return await real_run(job, *args, inline=inline)

    try:
        world.delete(RESULTS, [("S00", geo) for geo in range(1_000)], minute=2)
        await world.caught_up()
        monkeypatch.setattr(queries, "record_entries", counted)
        monkeypatch.setattr(COPY_WORKERS, "run", seen)
        before = probes(RESULTS)

        world.upsert(RESULTS, [("S00", geo, 1) for geo in range(0, 1_000, 200)], minute=1)
        await world.caught_up()

        assert probes(RESULTS) - before == 7 <= 5 * 3
        assert len(reads) == 1, f"the record was read {len(reads)} times in the pass"
        (counts,) = reads
        assert counts.taken == 5, counts
        assert counts.parts_mapped == 1, counts
        (check,) = checks
        assert from_ipc(check[4]).num_rows == 5
        assert from_ipc(check[11]).num_rows == 5
        # on a thread: the test's own read of every row into Python, not the copy's work; at twice this table's rows it
        # held the loop 0.25 s in one turn, the loop-stall guard's limit
        held = (await asyncio.to_thread(world.version)).rows[RESULTS]
        assert not [geo for geo in range(0, 1_000, 200) if ("S00", geo) in held], "a late older upsert landed"
        assert len(held) == 100_000 - 1_000
    finally:
        world.close()
