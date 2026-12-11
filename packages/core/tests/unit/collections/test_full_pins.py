"""a copy's pins on the fulls it reads, carried by its beat: the writer's sweep keeps every file a live copy's pinned
manifest names, a gone copy's pins go with its beat, and a copy or a beat older than 0.96.4 behaves as before.

Why (cobalt prod 2026-12-02 10:50-10:52 UTC): the sweep kept only the current manifest and the one before it, and
during an LSF back fill a manifest lived 5-10 s while a copy's reload of one table read its parts for ~25 s; three
reloads of lsf_feed_why failed on ``FileNotFoundError`` of a part swept under them.
"""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

pa = pytest.importorskip("pyarrow")

from threetears.core.collections.delta_copy_beats import CopyBeat, CopyBeats, CopyPositions  # noqa: E402
from threetears.core.collections.volume_fulls import (  # noqa: E402
    FullManifest,
    FullTable,
    deletable_full_files,
    publish_full_manifest,
    write_full_part,
)
from threetears.core.coordination.lease import KVLease  # noqa: E402
from threetears.core.testing.kv import FakeNatsClient  # noqa: E402

_TABLE = "votes"


def _rows(state: str, votes: int) -> Any:
    return pa.table(
        {
            "state": pa.array([state] * 3, pa.string()),
            "geo_id": pa.array(range(3), pa.int64()),
            "votes": pa.array([votes] * 3, pa.int64()),
        }
    )


def _publish(root: Path, term: int, votes: int) -> FullManifest:
    """a full whose TX part is new (a back fill's load changed it) and whose GA part is the first one's."""
    parts = [write_full_part(root, _TABLE, "state:TX", _rows("TX", votes), f"inc:{term}")]
    if term == 1:
        parts.append(write_full_part(root, _TABLE, "state:GA", _rows("GA", 0), "inc:1"))
    else:
        first = sorted((root / ".fulls" / "manifests").iterdir())[0]
        ga = next(p for p in FullManifest.decode(first.read_bytes()).tables[_TABLE].parts if p.scope == "state:GA")
        parts.append(ga)
    return publish_full_manifest(root, term=term, tables={_TABLE: FullTable(version=f"inc:{term}", parts=tuple(parts))})


def _swept(root: Path, pinned: Any) -> list[str]:
    """the writer's sweep after its publish, as a fold round runs it: what it lists, deleted."""
    listed = deletable_full_files(root, pinned=pinned)
    for file in listed:
        (root / file).unlink(missing_ok=True)
    return listed


def test_the_sweep_keeps_every_file_a_pinned_manifest_names_and_deletes_them_once_the_pin_drops(
    tmp_path: Path,
) -> None:
    """Flips if the sweep deletes a part of a manifest a live copy reads (``pinned``) once two newer ones published, if
    it keeps them after the pin drops, if a failed read of the pins (None) lets it delete anything, or if a pin naming
    a path (not a manifest's own name) makes it read outside the manifests."""
    read = _publish(tmp_path, 1, votes=1)
    tx_read = next(p.whole_file for p in read.tables[_TABLE].parts if p.scope == "state:TX")
    for term in (2, 3, 4, 5):
        _publish(tmp_path, term, votes=term)
        _swept(tmp_path, pinned=(read.name,))
    assert (tmp_path / tx_read).exists(), "a part of the pinned manifest was swept"
    assert (tmp_path / ".fulls" / "manifests" / read.name).exists()

    _publish(tmp_path, 6, votes=6)
    assert _swept(tmp_path, pinned=None) == [], "a sweep with the pins unread deleted a file"
    assert (tmp_path / tx_read).exists()

    _swept(tmp_path, pinned=("../manifests/" + read.name,))
    assert not (tmp_path / tx_read).exists(), "a pin naming a path kept a file: it named no manifest"
    assert not (tmp_path / ".fulls" / "manifests" / read.name).exists()
    left = sorted(p.name for p in (tmp_path / ".fulls" / "manifests").iterdir())
    assert len(left) == 2, f"only the current manifest and its previous are left once no pin holds: {left}"


async def test_a_dead_copys_pin_is_released_with_its_beat_by_the_recovery_never_by_a_timer_of_its_own() -> None:
    """Flips if a copy's pin is not said in its beat at once, if a reader drops a pin by the beat's age (a timer of its
    own: a slow copy's files would go mid-read), or if a copy that died keeps its pins after the recovery removes its
    stale beat (its files would stay on the volume for good)."""
    now = [1_000_000.0]
    nats = FakeNatsClient()
    copy = CopyBeats(KVLease(nats, pod_id="reports"), copy_id="copy-a", clock=lambda: now[0], marks=False)
    reader = CopyBeats(KVLease(nats, pod_id="reports"), clock=lambda: now[0])
    await copy.register()
    await copy.beat({_TABLE: "inc:1"})
    await copy.pin_full("full-00000000000000000007-00000000000000000001.json")
    assert (await reader.positions()).pinned_fulls() == ("full-00000000000000000007-00000000000000000001.json",)

    now[0] += 3_600.0  # the copy died: no beat for an hour
    assert (await reader.positions()).pinned_fulls() == ("full-00000000000000000007-00000000000000000001.json",), (
        "a reader judged the pin by its beat's age"
    )
    assert await reader.recover_pass() == ("copy-a",)
    assert (await reader.positions()).pinned_fulls() == (), "a gone copy's pin outlived its beat"


async def test_two_reads_of_one_manifest_pin_it_until_both_are_done_and_a_pins_only_beat_puts_nothing_a_change() -> (
    None
):
    """Flips if one reader's unpin drops another's pin of the same manifest (two tables reloading from one full), or if
    a copy beating for its pins (a fold that keeps its delta files) puts its beat after every change (an L2 put a
    change on every replica), or if its puts do not say the marks it held at them (a fold that keeps its files judges
    a failed load's file that landed nothing by them: Pace's ruling, 2026-12-03); a mark moved by a change and not yet
    put is not said."""
    nats = FakeNatsClient()
    copy = CopyBeats(KVLease(nats, pod_id="reports"), copy_id="copy-a", marks=False)
    reader = CopyBeats(KVLease(nats, pod_id="reports"))
    await copy.register()
    assert await copy.beat({_TABLE: "inc:1"}, renew=False), "the first beat after the start is put"
    assert not await copy.beat({_TABLE: "inc:2"}, renew=False), "a pins-only beat was put for a change"
    [beat] = (await reader.positions()).beats
    assert dict(beat.epochs) == {_TABLE: "inc:1"} and not beat.starting

    await copy.pin_full("full-a.json")
    await copy.pin_full("full-a.json")
    await copy.unpin_full("full-a.json")
    assert (await reader.positions()).pinned_fulls() == ("full-a.json",), "one reader's unpin dropped the other's pin"
    await copy.unpin_full("full-a.json")
    assert (await reader.positions()).pinned_fulls() == ()


def test_a_beat_older_than_pins_pins_nothing_and_a_new_beat_keeps_every_field_an_older_reader_reads(
    tmp_path: Path,
) -> None:
    """Flips if a beat put by a copy older than 0.96.4 (no ``fulls``) fails to decode (the fold would delete no delta
    file and keep every full file for good) or pins anything (the sweep keeps current and previous, as before), or if a
    new beat drops a field an older writer's decoder reads (a writer mid-roll would refuse every delete)."""
    old = json.dumps(
        {"copy": "copy-a", "epochs": {_TABLE: "inc:4"}, "starting": False, "beat_at": "2026-12-02T10:50:00+00:00"}
    )
    positions = CopyPositions(beats=(CopyBeat.decode(old.encode()),))
    assert positions.pinned_fulls() == ()
    read = _publish(tmp_path, 1, votes=1)
    for term in (2, 3):
        _publish(tmp_path, term, votes=term)
    listed = _swept(tmp_path, pinned=positions.pinned_fulls())
    assert f".fulls/manifests/{read.name}" in listed, "with no pin the sweep goes on as before 0.96.4"

    body = json.loads(CopyBeat(copy="copy-b", fulls=("full-x.json",)).encode())
    assert {"copy", "epochs", "starting", "beat_at"} <= set(body), "a field an older decoder reads is gone"
    assert body["fulls"] == ["full-x.json"]


def _run_rows(state: str, votes: int) -> Any:
    """a per-run table's state: 3 runs of 3 races, in key order, a run's time following its number."""
    runs = [run for run in (1, 2, 3) for _ in range(3)]
    return pa.table(
        {
            "state": pa.array([state] * 9, pa.string()),
            "run": pa.array(runs, pa.int64()),
            "race": pa.array([race for _ in (1, 2, 3) for race in range(3)], pa.int64()),
            "votes": pa.array([votes] * 9, pa.int64()),
            "at": pa.array([f"2026-11-04T00:00:0{run}" for run in runs], pa.string()),
        }
    )


def _publish_pieced(root: Path, term: int, votes: int) -> FullManifest:
    """a full of one per-run state written in the ``pieces-1`` layout: its own file and its run-range pieces."""
    part = write_full_part(
        root,
        _TABLE,
        "state:TX",
        _run_rows("TX", votes),
        f"inc:{term}",
        key=("state", "run", "race"),
        scope_column="state",
        runs=("run", "at"),
        # the copy's store columns as the fold's own (the hook a store schema names): the part is written ``pieces-1``
        stored=lambda rows: rows,
    )
    return publish_full_manifest(root, term=term, tables={_TABLE: FullTable(version=f"inc:{term}", parts=(part,))})


def test_the_sweep_keeps_the_piece_files_of_a_pinned_pieced_manifest_not_only_the_parts_own_file(
    tmp_path: Path,
) -> None:
    """Flips if the sweep keeps a pinned manifest's part file but deletes its pieces (``FullPart.pieces``, the
    ``pieces-1`` layout a copy's start serves from): the copy reading that manifest would fail on a piece swept under
    it. Flips too if the pieces stay once the pin drops."""
    read = _publish_pieced(tmp_path, 1, votes=1)
    (part,) = read.tables[_TABLE].parts
    assert part.layout == "pieces-1" and part.pieces, "the part was written in pieces"
    files = part.own_files()
    assert any(piece.file != part.file for piece in part.pieces), "a piece is a file of its own"
    for term in (2, 3, 4, 5):
        _publish_pieced(tmp_path, term, votes=term)
        _swept(tmp_path, pinned=(read.name,))
    missing = [file for file in files if not (tmp_path / file).exists()]
    assert not missing, f"a file of the pinned manifest's pieced part was swept: {missing}"

    _swept(tmp_path, pinned=())
    left = [file for file in files if (tmp_path / file).exists()]
    assert not left, f"the pin dropped and the sweep kept its part's files: {left}"


async def test_a_stopped_copys_and_a_gone_copys_beats_leave_nothing_in_the_leases_bucket() -> None:
    """Flips if a copy's beat key outlives the copy in the shared, bounded leases bucket: a clean stop or the recovery
    that removes a gone copy's beat leaving a delete marker that is never written over (the key names a copy that never
    beats again), kept until the hub's next start swept it and listed by every recovery pass meanwhile."""
    now = [1_000_000.0]
    nats = FakeNatsClient()
    stopping = CopyBeats(KVLease(nats, pod_id="reports"), copy_id="copy-a", clock=lambda: now[0])
    dying = CopyBeats(KVLease(nats, pod_id="reports"), copy_id="copy-b", clock=lambda: now[0])
    await stopping.beat({_TABLE: "inc:1"})
    await dying.beat({_TABLE: "inc:1"})
    now[0] += 3_600.0  # copy-b died: no beat for an hour
    await stopping.beat({_TABLE: "inc:2"})
    assert await stopping.recover_pass() == ("copy-b",)
    await stopping.stop()

    bucket = await nats.kv_bucket(name="leases")
    bucket.advance_clock(timedelta(seconds=6))  # past a removal marker's lifetime (lease.RELEASED_MARKER_TTL)
    assert bucket.stored_messages == 0, "a removed beat's marker stays in the bucket"
