"""A cut's full read reserves what it writes: a first piece sized to the cut's own parts, grown as it writes
(``FileSetWriter.write_cut_full``, ``cut_fulls.cut_own_bytes``), never every scope's files up front.

WHY (reports, dev 2026-12-14, after the 2026.11.03 history load): the read's result slot was reserved at the bytes of
every file of its tables, every scope's, though it writes one scope's rows. Race detail's cut asked
for 4,152,008,156 bytes of an 8,589,934,592-byte store holding about 4.6 GB of versions, and every one of its 102 cuts
was refused every move. The owner's rulings (2026-12-14 17:01Z and 17:15Z): a first piece sized by the cut's own files,
grown as it writes; the store's ceiling stays and still refuses, loudly, what truly does not fit.

Counted at night size (1,000,000 results rows over 51 scope parts, ``test_cut_full_write``'s copy): VA's full asks
the store for about VA's own bytes, never the tables whole; a store more than half full that refused the old
reservation now writes the cut; a store with no room for what the cut really writes refuses it naming the bytes, and
nothing is listed; a result grown over many small pieces reads back as the same rows written into one slot.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, Final

import numpy as np
import pyarrow as pa
import pytest
from threetears.core.collections.cut_fulls import cut_full_rows_job, read_columns
from threetears.core.collections.file_set_files import file_set_dir
from threetears.core.collections.file_sets import FileSetWriter
from threetears.core.process_workers import ProcessWorkers
from threetears.core.shared_arrow import (
    PiecedSlot,
    SegmentSlot,
    SharedArrowFullError,
    SharedArrowStore,
    version_parts,
)

from packages.core.tests.unit.collections.moved_keys_world import NIGHT_ROWS, RESULTS_TABLE, SCOPES, UNSCOPED
from packages.core.tests.unit.collections.cut_full_world import TABLES, TIMES, Made, cut_spec
from packages.core.tests.unit.collections.moved_rows_world import (
    PART_RULES,
    SCHEMAS,
    NightCopy,
    key_ordered,
    results_part,
)

#: the file schemas' spare the full's first piece is reserved with beside the cut's own parts (``file_sets``)
_SPARE: Final = 1 << 20
#: the most of every scope's files of the cut's tables VA's full may ask for: VA's own are one 51st of them
_WHOLE_SHARE: Final = 0.1
#: a store for the dev case: the night's copy with room for a scope's full and little else
_SMALL_STORE: Final = 512 << 20


class _Asked(SharedArrowStore):
    """the store, with each room it was asked for up front kept: a slot's bytes, or a slot in pieces' first piece."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.asked: list[int] = []

    def reserve(self, max_bytes: int) -> SegmentSlot:
        self.asked.append(max_bytes)
        return super().reserve(max_bytes)

    def reserve_pieces(self, piece_bytes: int, *, minimum: int | None = None, grow_to: int | None = None) -> PiecedSlot:
        self.asked.append(piece_bytes)
        return super().reserve_pieces(piece_bytes, minimum=minimum, grow_to=grow_to)


@pytest.fixture(scope="module")
def night_parts() -> dict[str, pa.Table]:
    """``test_cut_full_write``'s night: 1,000,000 results rows over 51 scope parts, and a few unscoped rows."""
    parts = {
        scope: key_ordered(results_part(scope, np.arange(at, NIGHT_ROWS, len(SCOPES))), PART_RULES[RESULTS_TABLE].key)
        for at, scope in enumerate(SCOPES)
    }
    parts[UNSCOPED] = key_ordered(results_part(UNSCOPED, np.arange(0, 10)), PART_RULES[RESULTS_TABLE].key)
    return parts


@pytest.fixture
async def workers() -> AsyncIterator[ProcessWorkers]:
    made = ProcessWorkers(workers=1, name="cut-full-slot")
    yield made
    await made.close()


def _held_to(store: SharedArrowStore, room: int) -> SegmentSlot:
    """a slot held so the store has ``room`` bytes left: what the dev store's two versions held beside a cut."""
    status = store.status()
    fill = store.max_bytes - status["held_bytes"] - status["reserved_bytes"] - room
    assert fill > 0, (store.max_bytes, status, room)
    return SharedArrowStore.reserve(store, fill)


def _va_own(store: SharedArrowStore, version: str) -> int:
    """VA's own bytes of the cut's tables, read off the version's manifest here (not by the code under test): VA's
    part of each table split by the scope, and every file of the table shipped whole."""
    parts = version_parts(store.root, version)
    own = 0
    for name, scope_column in TABLES:
        files = parts[name]
        if scope_column is None:
            own += sum(file.nbytes for file in files.parts.values())
            own += 0 if files.whole is None else files.whole.nbytes
        else:
            own += files.parts["VA"].nbytes
    return own


def _every_scopes(store: SharedArrowStore, version: str) -> int:
    """every scope's bytes of the cut's tables, read off the version's manifest: each table's whole file and every one
    of its parts. What the old read reserved for one scope's full."""
    parts = version_parts(store.root, version)
    every = 0
    for name, _scope in TABLES:
        files = parts[name]
        every += sum(file.nbytes for file in files.parts.values())
        every += 0 if files.whole is None else files.whole.nbytes
    return every


def _live_version(root: Path, cut: str) -> int | None:
    listing = file_set_dir(root, "items", cut) / "live.json"
    return int(json.loads(listing.read_text())["live"]["version"]) if listing.exists() else None


async def _va_full(writer: FileSetWriter, copy: NightCopy) -> Any:
    return await writer.write_cut_full(
        cut_spec("VA"), 1, copy.at(), TABLES, scope="VA", time_columns=TIMES, group_column="item_key", produce=Made()
    )


async def test_a_scopes_full_asks_for_its_own_bytes_never_every_scopes_files(
    workers: ProcessWorkers, night_parts: dict[str, pa.Table], tmp_path: Path
) -> None:
    """Flips if VA's full asks the store for more than VA's own parts and the spare, or a tenth or more of every
    scope's files of its tables (the old reservation was all of them: 51 of VA's share), or holds at its peak more
    than its own parts and the spare, or less than it wrote."""
    store = _Asked(tmp_path / "shm", max_bytes=4 << 30)
    copy = NightCopy(store, night_parts)
    writer = FileSetWriter(tmp_path / "files", workers=workers, handoff=store)
    with store.lease(copy.version):
        whole = await asyncio.to_thread(_every_scopes, store, copy.version)
        own = await asyncio.to_thread(_va_own, store, copy.version)
        done = await _va_full(writer, copy)
    # the one room asked of the store up front: VA's own parts and the spare (the old read asked every scope's files)
    assert store.asked == [own + _SPARE], (store.asked, own, whole)
    print(  # noqa: T201
        f"VA's full: asked {store.asked}, held at most {done.reserved_bytes}, wrote {done.written_bytes}; "
        f"VA's own parts {own}; every scope's files {whole}"
    )
    assert own + _SPARE < _WHOLE_SHARE * whole
    assert 0 < done.written_bytes <= done.reserved_bytes <= own + _SPARE
    assert await asyncio.to_thread(_live_version, tmp_path / "files", "VA") == 1


async def test_a_store_more_than_half_full_writes_the_cut_its_old_reservation_was_refused(
    workers: ProcessWorkers, night_parts: dict[str, pa.Table], tmp_path: Path
) -> None:
    """Flips if a store more than half full, with room for VA's own rows but not for every scope's files of its tables
    (the old reservation, refused on dev), refuses VA's full: it is written, within the room, and its version live."""
    store = SharedArrowStore(tmp_path / "shm", max_bytes=_SMALL_STORE)
    copy = NightCopy(store, night_parts)
    writer = FileSetWriter(tmp_path / "files", workers=workers, handoff=store)
    with store.lease(copy.version):
        whole = await asyncio.to_thread(_every_scopes, store, copy.version)
        own = await asyncio.to_thread(_va_own, store, copy.version)
        room = whole // 2
        assert 2 * (own + _SPARE) < room < whole + _SPARE, (own, room, whole)
        held = _held_to(store, room)
        status = store.status()
        assert status["held_bytes"] + status["reserved_bytes"] > store.max_bytes // 2
        print(f"room {room}: the old reservation {whole + _SPARE}, VA's own {own}")  # noqa: T201
        try:
            done = await _va_full(writer, copy)
        finally:
            store.discard(held)
    assert done.read.rows_written > 0
    assert done.reserved_bytes < room
    assert await asyncio.to_thread(_live_version, tmp_path / "files", "VA") == 1
    assert store.status()["slots_open"] == 0


async def test_a_store_without_room_for_the_cuts_own_rows_refuses_it_naming_the_bytes_and_nothing_is_listed(
    workers: ProcessWorkers, night_parts: dict[str, pa.Table], tmp_path: Path
) -> None:
    """Flips if a full whose cut's own rows truly do not fit the store's room is written, lists a version, keeps a
    slot open, or is refused without naming the bytes it needed."""
    store = SharedArrowStore(tmp_path / "shm", max_bytes=_SMALL_STORE)
    copy = NightCopy(store, night_parts)
    writer = FileSetWriter(tmp_path / "files", workers=workers, handoff=store)
    with store.lease(copy.version):
        own = await asyncio.to_thread(_va_own, store, copy.version)
        held = _held_to(store, own // 2)
        refused = store.refused
        try:
            with pytest.raises(SharedArrowFullError, match=rf"no room for a {own + _SPARE}-byte piece") as full:
                await _va_full(writer, copy)
        finally:
            store.discard(held)
    print(f"refused: {full.value}")  # noqa: T201
    assert store.refused == refused + 1
    assert await asyncio.to_thread(_live_version, tmp_path / "files", "VA") is None
    assert store.status()["slots_open"] == 0
    assert store.status()["pieces_open"] == 0


async def test_a_result_grown_over_many_pieces_reads_back_as_the_rows_written_into_one_slot(
    workers: ProcessWorkers, night_parts: dict[str, pa.Table], tmp_path: Path
) -> None:
    """Flips if the cut's rows written into pieces of 64 KiB (a first piece far under what the read writes: each
    moved on, or grown, as its file passes it) differ in any table from the same rows written into one slot of every
    byte they may take, or the pieced result holds as much of the store as that slot."""
    store = SharedArrowStore(tmp_path / "shm", max_bytes=4 << 30)
    copy = NightCopy(store, night_parts)
    plain = tuple(
        (name, read_columns(SCHEMAS[name].names, SCHEMAS[name], scope, TIMES), tuple(SCHEMAS[name].names), scope)
        for name, scope in TABLES
    )
    with store.lease(copy.version):
        whole = await asyncio.to_thread(_every_scopes, store, copy.version)
        grown_before = store.status()["pieces_grown"]
        pieced = store.reserve_pieces(64 << 10, grow_to=whole + _SPARE)
        answer = await workers.run(
            cut_full_rows_job, str(store.root), copy.version, plain, "VA", TIMES, None, pieced.plain()
        )
        one = store.reserve(whole + _SPARE)
        again = await workers.run(
            cut_full_rows_job,
            str(store.root),
            copy.version,
            plain,
            "VA",
            TIMES,
            None,
            (one.root, one.slot_id, one.max_bytes),
        )
        grown = store.claim(pieced)
        single = store.claim(one)
    assert grown is not None and single is not None
    try:
        assert answer == again
        assert store.status()["pieces_grown"] > grown_before
        print(  # noqa: T201
            f"in pieces: held at most {grown.reserved_bytes}, wrote {grown.nbytes}; one slot {single.reserved_bytes}"
        )
        assert grown.nbytes <= grown.reserved_bytes < single.reserved_bytes
        entries = answer[0]
        assert len(entries) > 1
        for _table, name in entries:
            assert grown.tables[name].equals(single.tables[name])
    finally:
        grown.close()
        single.close()
