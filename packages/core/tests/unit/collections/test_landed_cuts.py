"""``landed_cuts.LandedCuts`` and ``CutClaims(landed=)``: a cut's landed note only rises, the holder announces the
version its listing names under the lease and before the release, and a claim that finds the cut current repairs a
note behind it. The world (one leases bucket, one volume, real writers): ``landed_world``.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any, Final, cast
from uuid import uuid7

from packages.core.tests.unit.collections.landed_world import SCOPE, Replica, cut, world
from threetears.core.collections.cut_claims import CutKey, Outcome, cut_lease_key
from threetears.core.collections.cut_updates import SET_POSITION_PREFIX, NamesKnown, name_failed_cuts, set_position_key
from threetears.core.collections.failed_cuts import FAILED_CUT_PREFIX
from threetears.core.collections.file_set_files import read_live_positions
from threetears.core.collections.file_sets import FileSetPositions
from threetears.core.collections.landed_cuts import LandedCuts
from threetears.core.coordination import KVLease
from threetears.core.ddl.row_epoch import restore_floor
from threetears.core.testing.kv import FakeKvBucket, FakeNatsClient
from threetears.nats.kv import KvBucketLike


async def _notes() -> tuple[LandedCuts, KvBucketLike]:
    bucket = cast(KvBucketLike, await FakeNatsClient().kv_bucket(name="leases"))
    return LandedCuts(KVLease(None, bucket=bucket, pod_id="pod-a", key_scope=SCOPE, expire_entries=True)), bucket


def test_a_note_sits_beside_the_claim_under_the_same_owner_scope() -> None:
    lease = KVLease(None, bucket=cast(KvBucketLike, object()), pod_id="pod-a", key_scope=SCOPE)
    notes = LandedCuts(lease)
    assert notes.stored_key(cut("TX")) == f"{SCOPE}.file-set-landed.items.2026-autumn.counts.TX"
    assert lease.stored_key(cut_lease_key(cut("TX"))) == f"{SCOPE}.file-set-cut.items.2026-autumn.counts.TX"


async def test_announce_only_raises_the_note_and_a_race_lost_to_a_higher_version_is_success() -> None:
    notes, bucket = await _notes()
    answers = await asyncio.gather(*(notes.announce(cut("TX"), version) for version in (5, 7, 6, 2, 7)))
    assert all(answer >= asked for answer, asked in zip(answers, (5, 7, 6, 2, 7), strict=True))
    assert await bucket.get(key=notes.stored_key(cut("TX"))) == b"7"
    assert await notes.announce(cut("TX"), 3) == 7, "a lower version lowered the note"
    assert await bucket.get(key=notes.stored_key(cut("TX"))) == b"7"
    assert await notes.announce(cut("TX"), 8) == 8
    assert await bucket.get(key=notes.stored_key(cut("TX"))) == b"8"


async def test_a_note_that_is_not_a_version_is_written_over() -> None:
    notes, bucket = await _notes()
    await bucket.put(key=notes.stored_key(cut("TX")), value=b"not a version")
    assert await notes.announce(cut("TX"), 4) == 4
    assert await bucket.get(key=notes.stored_key(cut("TX"))) == b"4"


async def test_the_listing_s_positions_carry_the_live_version_which_their_equality_does_not_compare(
    tmp_path: Path,
) -> None:
    async with world(tmp_path) as at:
        version = await at.list_at(cut("NV"), {"items": "i:1"}, {"items": "i:2"}, {"items": "i:3"})
        positions = read_live_positions(at.root, cut("NV").set_name, cut("NV").cut)
    assert positions is not None and positions.version == version == 2
    assert positions == FileSetPositions(start={"items": "i:2"}, reached={"items": "i:3"})


async def test_an_advance_announces_the_version_it_listed_under_the_lease_before_the_release(tmp_path: Path) -> None:
    async with world(tmp_path) as at:
        await at.list_at(cut("TX"), {"items": "i:1"})
        holder = Replica("pod-a", at)
        holder.wanted = {cut("TX"): {"items": "i:2"}}
        made = await holder.claims.claim(cut("TX"), {"items": "i:2"}, advance=holder.advance)
        note = await at.bucket.get_latest(key=holder.notes.stored_key(cut("TX")))
        claim = await at.bucket.get_latest(key=holder.lease.stored_key(cut_lease_key(cut("TX"))))
    assert made.outcome is Outcome.ADVANCED and made.version == 1
    assert note[0] == b"1"
    assert claim[0] is None, "the claim was not released"
    assert note[1] < claim[1], "the note was written after the claim was released"


async def test_a_claim_that_finds_the_cut_current_repairs_a_note_behind_and_never_lowers_one_ahead(
    tmp_path: Path,
) -> None:
    async with world(tmp_path) as at:
        listed = await at.list_at(cut("PA"), {"items": "i:1"}, {"items": "i:2"})
        replica = Replica("pod-b", at)
        # the holder that listed version 1 died before it announced: there is no note
        assert await at.note(cut("PA")) is None
        found = await replica.claims.claim(cut("PA"), {"items": "i:2"}, advance=replica.advance)
        repaired = await at.note(cut("PA"))
        await replica.notes.announce(cut("PA"), 5)
        again = await replica.claims.claim(cut("PA"), {"items": "i:2"}, advance=replica.advance)
        kept = await at.note(cut("PA"))
    assert found.outcome is Outcome.CURRENT and found.version == listed == 1
    assert repaired == 1
    assert again.outcome is Outcome.CURRENT and kept == 5
    assert replica.advanced == [], "a current cut was worked on"


class _RefusingNotes:
    """the shared bucket, through a link whose writes of one note fail as an unreachable broker's do."""

    def __init__(self, bucket: FakeKvBucket, note: str) -> None:
        self._bucket = bucket
        self._note = note

    def __getattr__(self, name: str) -> Any:
        found = getattr(self._bucket, name)
        if name not in ("create", "update"):
            return found

        async def write(**kwargs: Any) -> Any:
            if kwargs["key"] == self._note:
                raise ConnectionError("kv is unreachable")
            return await found(**kwargs)

        return write


async def test_a_note_that_cannot_be_written_leaves_the_advance_standing(tmp_path: Path) -> None:
    async with world(tmp_path) as at:
        await at.list_at(cut("OH"), {"items": "i:1"})
        note = f"{SCOPE}.file-set-landed.items.2026-autumn.counts.OH"
        holder = Replica("pod-a", at, bucket=cast(KvBucketLike, _RefusingNotes(at.bucket, note)))
        holder.wanted = {cut("OH"): {"items": "i:2"}}
        made = await holder.claims.claim(cut("OH"), {"items": "i:2"}, advance=holder.advance)
    assert made.outcome is Outcome.ADVANCED and made.version == 1
    assert holder.advanced == [cut("OH")]
    assert await at.note(cut("OH")) is None


#: one night's group of sets as cobalt dev's leases bucket held it: the reports product's report set, 15 reports, 6 of
#: them also written as their internal twin (``<report>/internal``), 21 sets of 1,075 cuts in all. The report ids are
#: representative (snake case, the length of the product's), the category and set are the night's
_CATEGORY: Final = "enr_election_night"
_REPORT_SET: Final = "2026_12_12"
_REPORTS: Final = (
    "overview",
    "race_detail",
    "county_results",
    "precinct_results",
    "house_balance",
    "senate_balance",
    "governor_races",
    "ballot_measures",
    "turnout_by_county",
    "race_calls",
    "vote_remaining",
    "exit_polls",
    "state_legislature",
    "congress_seats",
    "contest_scores",
)
_TWINNED: Final = _REPORTS[:6]
#: each set's cuts: the 51 states (DC included); four sets also carry the national cut, so the group's cuts are the
#: 1,075 measured (17 x 51 + 4 x 52)
_STATES: Final = (
    "AK AL AR AZ CA CO CT DC DE FL GA HI IA ID IL IN KS KY LA MA MD ME MI MN MO MS MT NC ND NE NH NJ NM NV NY OH OK OR "
    "PA RI SC SD TN TX UT VA VT WA WI WV WY"
).split()
_WITH_NATIONAL: Final = 4
#: a pod's owner scope, as the hub composes it (``tool_pod-<32 hex>``), and the shared bucket's name the notes and
#: positions are kept in (``<ns>-pod-state``, apart from the leases since 2026-12-11)
_POD_SCOPE: Final = "tool_pod-" + "0123456789abcdef" * 2
_STATE_BUCKET: Final = "aibots-pod-state"
#: each set's source tables, as its position names them
_TABLES: Final = tuple(f"{name}_table" for name in ("results", "races", "candidates", "units", "calls", "estimates"))
#: the compare-and-set header every note and position write carries (create expects revision 0, a raise the note's
#: revision), which the server stores with the message and ``FakeKvBucket.stored_bytes`` leaves out: counted here at a
#: 10-digit revision, a busy bucket's sequence
_CAS_HEADER: Final = b"NATS/1.0\r\nNats-Expected-Last-Subject-Sequence: 1234567890\r\n\r\n"


def _group_sets() -> tuple[str, ...]:
    reports = (*_REPORTS, *(f"{report}/internal" for report in _TWINNED))
    return tuple(f"{_CATEGORY}/{_REPORT_SET}/{report}" for report in reports)


#: what one night-size group of sets' landed notes and set positions hold in the ``pod-state`` bucket (apart from the
#: leases since 2026-12-11: ``threetears.core.coordination.pod_state``), as the NATS server's memory store counts a
#: message (subject + headers + value + 16 bytes), so the bucket's cap is set from a number the code proves: groups
#: held at once x this, with the failed records' few keys (the hub's ``pod_state_max_bytes``). A group is the sets one
#: consumer run writes together: on cobalt dev, the reports product's report set, 21 sets (15 reports, 6 with their
#: internal twin) of 1,075 cuts. The arithmetic, at that shape:
#:
#: - a note, 1,075 of them, 238,380 bytes (about 222 each): the subject ``$KV.aibots-pod-state.`` + the stored key
#:   ``tool_pod-<32 hex>.file-set-landed.<category>.<set>.<report>[.internal].<state>`` (about 126), the version as
#:   decimal text (an epoch, 17), the compare-and-set header its write carries (``Nats-Expected-Last-Subject-Sequence``
#:   at a 10-digit revision, 61) and the store's 16;
#: - a set's position, 21 of them, 13,141 bytes (about 626 each): six tables' ``<incarnation>:<count>@<place>`` and
#:   the ``#named`` mark, with the same header and overhead;
#: - 251,521 bytes in all, rounded up to the next KiB here (in the leases bucket's shorter subject, 3 bytes a key
#:   less: 248,233).
#:
#: Neither is ever removed (a note lives as long as the bucket). The size test below builds the group from the code's
#: own keys and encoders and asserts the sum sits in the KiB under this, so a note made one byte bigger (1,075 bytes a
#: group) fails it, and so does a smaller one until this is lowered to match. Kept here, where it is proven: no code
#: reads it (tests/enforcement/test_public_api_has_a_caller.py holds a public name to a caller in src)
_NIGHT_SET_GROUP_BYTES = 251_904


async def test_a_night_size_group_of_sets_notes_and_positions_hold_the_bytes_the_pod_state_bucket_is_sized_by() -> None:
    """Flips if a landed note or a set's position grows, or the group's count of keys moves: the shared pod-state bucket
    (memory, a hard cap, discard new: full, every new note or position is refused) is sized as groups x
    ``_NIGHT_SET_GROUP_BYTES``, and a note is never removed (it lives as long as the bucket). Every key and value is the
    code's own: ``LandedCuts.announce`` writes each note at an epoch as the reports product's versions are, and each set's
    position is the one ``cut_updates.name_failed_cuts`` stores, at a copy incarnation and position of night size."""
    bucket = await FakeNatsClient().kv_bucket(name=_STATE_BUCKET)
    lease = KVLease(None, bucket=cast(KvBucketLike, bucket), pod_id="pod-a", key_scope=_POD_SCOPE)
    notes = LandedCuts(lease)
    version = restore_floor(1_797_033_600_000)  # an epoch on the night: 17 digits
    incarnation = str(uuid7())
    position = {table: f"{incarnation}:{1_250_000 + n}@{4_800 + n}" for n, table in enumerate(_TABLES)}
    sets = _group_sets()
    for index, set_name in enumerate(sets):
        cuts = (*_STATES, "US") if index < _WITH_NATIONAL else tuple(_STATES)
        for state in cuts:
            assert await notes.announce(CutKey(set_name, state), version) == version
        # the position as a settle makes it, then marked named by the code's own writer of the stored value
        position_prefix = lease.stored_key(SET_POSITION_PREFIX)
        key = set_position_key(set_name, prefix=position_prefix)
        assert await bucket.create(key=key, value=json.dumps(position, separators=(",", ":")).encode()) is not None
        named = await name_failed_cuts(
            cast(KvBucketLike, bucket),
            set_name,
            cuts,
            position_prefix=position_prefix,
            failed_prefix=lease.stored_key(FAILED_CUT_PREFIX),
        )
        assert named.known is NamesKnown.WHOLE and not named.names

    messages = bucket.stored_messages
    held = bucket.stored_bytes + messages * len(_CAS_HEADER)
    print(f"a night group: {messages} keys, {held} bytes, {held / messages:.0f} a key")
    assert (len(sets), messages) == (21, 1_075 + 21), "the group's shape is not the night's"
    assert held <= _NIGHT_SET_GROUP_BYTES < held + 1024, (
        f"a night group holds {held} bytes in the pod-state bucket; _NIGHT_SET_GROUP_BYTES says {_NIGHT_SET_GROUP_BYTES}: "
        "a note or a position changed size, so the bucket's cap and this figure are set again from the new one"
    )
