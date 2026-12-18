"""A set's failed cuts' names from one read of its position's key (``cut_updates.failed_names``), at night size.

The change it holds: a consumer proving the cuts a change did not name (reports' ``_set_walked_named``) read each one's
failed record, one KV get a cut (on cobalt dev 886 unchanged cuts, most of a 41 s move). Here, four sets of 51 state
cuts, two failed in each: learning which cuts failed costs one KV read a set, never one a cut, and the names are
exactly the failed ones. Around it, what keeps that answer exact: a record is written only after its cut's name; a
value older code wrote (no mark) never answers "whole"; marking one reads each cut's record once and loses to any
name written meanwhile. Every bucket is the in-memory ``FakeKvBucket``; counted, never timed.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Final, cast

import json

import pytest
from threetears.core.collections.cut_claims import CutKey
from threetears.core.collections.cut_updates import (
    SET_POSITION_PREFIX,
    NamesKnown,
    failed_names,
    name_failed_cuts,
    record_cut_failed,
    set_position_key,
)
from threetears.core.collections.failed_cuts import FAILED_CUT_PREFIX, clear_failed, read_failed, record_failed
from threetears.core.testing.kv import FakeKvBucket, FakeNatsClient
from threetears.nats.kv import KvBucketLike

#: a night-size set: one cut a state
_CUTS: Final = tuple(f"S{n:02d}" for n in range(51))
#: the sets of a night's reports
_SETS: Final = tuple(f"reports/{name}" for name in ("overview", "race_detail", "county", "precinct"))
#: the two cuts failed in each set
_FAILED: Final = ("S07", "S44")
#: each table's position, as a set's value holds it
_POSITION: Final = {"results": "inc-1:1200@40", "races": "inc-1:1180@39"}
_PIN: Final = {"results": "inc-1:1300@44", "races": "inc-1:1300@44"}
_CODE: Final = "code-1"


@pytest.fixture
async def positions() -> FakeKvBucket:
    """the sets' positions' bucket (memory, as the repo's buckets are), one a test."""
    return await FakeNatsClient().kv_bucket(name="file-set-positions")


def _key(set_name: str) -> str:
    return set_position_key(set_name, prefix=SET_POSITION_PREFIX)


async def _held_by_older_code(positions: FakeKvBucket, set_name: str, names: tuple[str, ...] = ()) -> None:
    """the set's value as code older than the mark writes it: each table's position and the failed names, no mark."""
    value: dict[str, object] = dict(_POSITION)
    if names:
        value["#failed"] = sorted(names)
    await positions.put(key=_key(set_name), value=json.dumps(value).encode())


async def _failed(positions: FakeKvBucket, set_name: str, cut: str) -> None:
    """the cut's build failed: recorded as a caller records a full that failed after the set's pass."""
    recorded = await record_cut_failed(
        cast(KvBucketLike, positions),
        CutKey(set_name, cut),
        version=9,
        code=_CODE,
        pinned=_PIN,
        error="LookupError",
        position_prefix=SET_POSITION_PREFIX,
        failed_prefix=FAILED_CUT_PREFIX,
    )
    assert recorded is not None, "the name could not be written"


def _counting(positions: FakeKvBucket, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """every key read from now on, in order."""
    read: list[str] = []
    original = positions.get_entry

    async def counted(*, key: str) -> tuple[bytes, int] | None:
        read.append(key)
        return await original(key=key)

    monkeypatch.setattr(positions, "get_entry", counted)
    return read


async def test_learning_the_failed_cuts_of_night_size_sets_reads_one_key_a_set_and_names_exactly_the_failed(
    positions: FakeKvBucket, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if learning which of a set's cuts failed reads a key a cut (51 a set here, 886 on cobalt dev's move) or
    names any cut but the failed ones: four sets of 51 cuts, each marked once, two failed in each; then one read a
    set, the set's position key alone, gives exactly those two, and says the answer is whole."""
    kv = cast(KvBucketLike, positions)
    for set_name in _SETS:
        await _held_by_older_code(positions, set_name)
        marked = await name_failed_cuts(
            kv, set_name, _CUTS, position_prefix=SET_POSITION_PREFIX, failed_prefix=FAILED_CUT_PREFIX
        )
        assert marked.whole and marked.names == frozenset()
        for cut in _FAILED:
            await _failed(positions, set_name, cut)
    read = _counting(positions, monkeypatch)
    answers = [await failed_names(kv, set_name, position_prefix=SET_POSITION_PREFIX) for set_name in _SETS]
    assert read == [_key(set_name) for set_name in _SETS], f"{len(read)} reads for {len(_SETS)} sets: {read[:6]}"
    for set_name, answer in zip(_SETS, answers, strict=True):
        assert answer.set_name == set_name and answer.known is NamesKnown.WHOLE
        assert answer.names == frozenset(_FAILED), (set_name, sorted(answer.names))
    # the reads it replaces: one record a cut, 51 a set, finding the same two
    read.clear()
    by_record = {
        cut for cut in _CUTS if await read_failed(kv, CutKey(_SETS[0], cut), prefix=FAILED_CUT_PREFIX) is not None
    }
    assert by_record == set(_FAILED) and len(read) == len(_CUTS)


async def test_a_value_older_code_wrote_is_never_whole_and_an_absent_one_is_no_position(
    positions: FakeKvBucket,
) -> None:
    """Flips if a value with no mark (older code's: a record it wrote outside a pass has no name) answers whole, or
    an absent key answers anything but "no position": a cut not named may still have a record, so the caller must not
    prove it unchanged from such an answer."""
    kv = cast(KvBucketLike, positions)
    set_name = _SETS[0]
    absent = await failed_names(kv, set_name, position_prefix=SET_POSITION_PREFIX)
    assert absent.known is NamesKnown.NO_POSITION and not absent.whole and absent.revision is None
    await _held_by_older_code(positions, set_name, ("S07",))
    await record_failed(
        kv, CutKey(set_name, "S44"), version=9, code=_CODE, pinned=_PIN, error="E", prefix=FAILED_CUT_PREFIX
    )
    older = await failed_names(kv, set_name, position_prefix=SET_POSITION_PREFIX)
    assert older.known is NamesKnown.NOT_MARKED and not older.whole
    assert older.names == frozenset({"S07"})


async def test_marking_names_every_cut_with_a_record_once_and_a_failure_after_it_is_named_first(
    positions: FakeKvBucket, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if marking a value misses a cut whose record older code wrote, reads more than one record key a cut and
    the set's key, or reads anything once marked; or if a failure recorded after the mark is not named: the record of
    S44 (older code's, no name) is found and named; marked, a second call reads the key alone; S12's failure then
    names S12 before its record, and the answer stays whole."""
    kv = cast(KvBucketLike, positions)
    set_name = _SETS[1]
    await _held_by_older_code(positions, set_name, ("S07",))
    await record_failed(
        kv, CutKey(set_name, "S44"), version=9, code=_CODE, pinned=_PIN, error="E", prefix=FAILED_CUT_PREFIX
    )
    read = _counting(positions, monkeypatch)
    marked = await name_failed_cuts(
        kv, set_name, _CUTS, position_prefix=SET_POSITION_PREFIX, failed_prefix=FAILED_CUT_PREFIX
    )
    assert marked.known is NamesKnown.WHOLE and marked.names == frozenset({"S07", "S44"})
    assert len(read) == 1 + len(_CUTS) - 1, "not one read a cut not named, plus the set's key"
    read.clear()
    again = await name_failed_cuts(
        kv, set_name, _CUTS, position_prefix=SET_POSITION_PREFIX, failed_prefix=FAILED_CUT_PREFIX
    )
    assert again.whole and read == [_key(set_name)], read
    await _failed(positions, set_name, "S12")
    after = await failed_names(kv, set_name, position_prefix=SET_POSITION_PREFIX)
    assert after.whole and after.names == frozenset({"S07", "S12", "S44"})
    entry = await positions.get_entry(key=_key(set_name))
    assert entry is not None
    assert {table: at for table, at in json.loads(entry[0]).items() if not table.startswith("#")} == _POSITION, (
        "naming a cut changed a table's position"
    )


async def test_marking_loses_to_a_name_written_while_it_reads_the_records(
    positions: FakeKvBucket, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a value is marked whole past a failure named while the records were being read (its record may land
    after the mark's read of it): the mark's compare-and-set loses, the answer says not marked, and the next call
    marks it with the new name."""
    kv = cast(KvBucketLike, positions)
    set_name = _SETS[2]
    await _held_by_older_code(positions, set_name)
    original = positions.get_entry
    raced: list[str] = []

    async def racing(*, key: str) -> tuple[bytes, int] | None:
        if key != _key(set_name) and not raced:
            raced.append(key)
            await _failed(positions, set_name, "S30")
        return await original(key=key)

    monkeypatch.setattr(positions, "get_entry", racing)
    lost = await name_failed_cuts(
        kv, set_name, _CUTS, position_prefix=SET_POSITION_PREFIX, failed_prefix=FAILED_CUT_PREFIX
    )
    assert lost.known is NamesKnown.NOT_MARKED, "marked past a name written meanwhile"
    marked = await name_failed_cuts(
        kv, set_name, _CUTS, position_prefix=SET_POSITION_PREFIX, failed_prefix=FAILED_CUT_PREFIX
    )
    assert marked.whole and marked.names == frozenset({"S30"})


async def test_a_failure_recorded_while_the_key_is_absent_leaves_a_value_of_names_alone(
    positions: FakeKvBucket,
) -> None:
    """Flips if a cut failed before its set has a position (a first full) leaves a record no value names, or if the
    value made for its name carries a position: the value holds the name alone, answers not marked, and no table's
    position (the settle that makes the position keeps the name, ``test_cut_updates``)."""
    kv = cast(KvBucketLike, positions)
    set_name = _SETS[3]
    await _failed(positions, set_name, "S07")
    assert await read_failed(kv, CutKey(set_name, "S07"), prefix=FAILED_CUT_PREFIX) is not None
    answer = await failed_names(kv, set_name, position_prefix=SET_POSITION_PREFIX)
    assert answer.known is NamesKnown.NOT_MARKED and answer.names == frozenset({"S07"})
    entry = await positions.get_entry(key=_key(set_name))
    assert entry is not None and json.loads(entry[0]) == {"#failed": ["S07"]}


async def test_a_cleared_failed_record_leaves_nothing_in_the_bucket_and_the_cut_can_fail_again_at_once(
    positions: FakeKvBucket,
) -> None:
    """Flips if clearing a cut's failed record leaves a delete marker kept as long as the bucket. In the shared, bounded
    leases bucket the records sit in (discard new: full, every new lease is refused), cobalt dev held 417 such markers
    for 11 live records, about 200 KB, one per cut that ever failed and was cleared. The clear leaves the lapsing marker
    a released lease leaves (``lease.RELEASED_MARKER_TTL``), and a cut failing again while it stands is recorded over
    it, as an acquire lands over a released lease's."""
    kv = cast(KvBucketLike, positions)
    cut = CutKey(_SETS[0], "S07")
    await record_failed(kv, cut, version=9, code=_CODE, pinned=_PIN, error="LookupError", prefix=FAILED_CUT_PREFIX)
    assert await clear_failed(kv, cut, upto=_PIN, prefix=FAILED_CUT_PREFIX)
    again = await record_failed(
        kv, cut, version=10, code=_CODE, pinned=_PIN, error="LookupError", prefix=FAILED_CUT_PREFIX
    )
    assert await read_failed(kv, cut, prefix=FAILED_CUT_PREFIX) == again, "a failure after a clear was not recorded"
    assert await clear_failed(kv, cut, upto=_PIN, prefix=FAILED_CUT_PREFIX)

    positions.advance_clock(timedelta(seconds=6))  # past a removal marker's lifetime (lease.RELEASED_MARKER_TTL)
    assert positions.stored_messages == 0, "a cleared record left a marker that outlives it"
