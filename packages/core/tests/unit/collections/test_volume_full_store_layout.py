"""A full's part the writer writes as a copy's store holds one part (``volume_fulls.STORE_LAYOUT``) is served by the
copy as the writer's own bytes: no row decoded, checked, cut, cast or written again (Pace, 2026-12-02: the writer
writes in a format that is easy to read).

The contract this pins (``volume_fulls.write_full_part``, ``shared_copy._loaded_as_is``):

- the writer names, per state's part, the copy's part it is and its layout in the manifest; a file of several scope
  values, of no scope, or an older writer's names none;
- a copy that holds the table a part a state serves each such part as the file's IPC bytes byte for byte (the
  volume's checksum trailer left out), counted ``parts_adopted``, its checksum verified as it is copied;
- old-layout parts (zstd, unordered, a part of no layout) beside new-layout ones still load, converted as before;
- a damaged new-layout file fails the load, never served;
- a served part is the store's own file, so a writer's sweep of the volume never takes a row a copy serves; the sweep
  keeps every new-layout part a manifest in use names.
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any

import pytest

pa = pytest.importorskip("pyarrow")
pytest.importorskip("duckdb")

from threetears.core.cache.duckdb import StagedChange  # noqa: E402
from threetears.core.collections import shared_copy, volume_fulls  # noqa: E402
from threetears.core.collections.copy_follower import FollowedTable  # noqa: E402
from threetears.core.collections.copy_parts import part_name  # noqa: E402
from threetears.core.collections.delta_files import DeltaFileUnreadableError, write_volume_file  # noqa: E402
from threetears.core.collections.schema_backed import BIGINT_TYPE, STRING_TYPE, Column  # noqa: E402
from threetears.core.collections.shared_copy import held_parts  # noqa: E402
from threetears.core.collections.volume_fulls import (  # noqa: E402
    STORE_LAYOUT,
    FullManifest,
    FullPart,
    FullTable,
    VolumeFulls,
    deletable_full_files,
    publish_full_manifest,
    write_full_part,
)
from threetears.core.shared_arrow import COLUMN_TOKENS_KEY  # noqa: E402
from threetears.core.testing.published_copy import SharedCopy  # noqa: E402

_TABLE = "votes"
_KEY = ("state", "geo_id")
_FOLLOWED = FollowedTable(
    name=_TABLE,
    key=_KEY,
    columns=(
        Column(name="state", column_type=STRING_TYPE),
        Column(name="geo_id", column_type=BIGINT_TYPE),
        Column(name="votes", column_type=BIGINT_TYPE),
    ),
    scope=("state", "state:"),
    delta_files=True,
)
#: the volume's checksum trailer: the sha256, then its mark
_TRAILER = 32 + len(b"3tsha256")


def _votes(state: str, geo_ids: list[int]) -> Any:
    return pa.table(
        {
            "state": pa.array([state] * len(geo_ids), pa.string()),
            "geo_id": pa.array(geo_ids, pa.int64()),
            "votes": pa.array([geo * 10 for geo in geo_ids], pa.int64()),
        }
    )


def _new_part(root: Path, state: str, geo_ids: list[int], version: str = "inc:4") -> FullPart:
    return write_full_part(
        root, _TABLE, f"state:{state}", _votes(state, geo_ids), version, key=_KEY, scope_column="state"
    )


def _old_part(root: Path, state: str, geo_ids: list[int]) -> FullPart:
    """a part as a writer before 0.96.2 wrote it: zstd, its rows in the order folded, nothing said of order."""
    file = f".fulls/parts/{_TABLE}/old-{state}.arrow"
    (root / file).parent.mkdir(parents=True, exist_ok=True)
    rows = _votes(state, geo_ids)
    with (root / file).open("wb") as sink:
        write_volume_file(sink, rows, compression="zstd")
    return FullPart(scope=f"state:{state}", file=file, version="inc:4", rows=rows.num_rows)


class _Applied(logging.Handler):
    """the copy's apply logs: the part files each took as is and each put in key order."""

    def __init__(self) -> None:
        super().__init__(logging.INFO)
        self.adopted: list[int] = []
        self.resorted: list[int] = []

    def emit(self, record: logging.LogRecord) -> None:
        data = getattr(record, "extra_data", None) or {}
        if record.getMessage() == "copy applied a change":
            self.adopted.append(int(data.get("parts_adopted", 0)))
            self.resorted.append(int(data["parts_resorted"]))


async def _load(shared: SharedCopy, root: Path, manifest: FullManifest) -> _Applied:
    applied = _Applied()
    logger = logging.getLogger(shared_copy.__name__)
    level = logger.level
    logger.addHandler(applied)
    logger.setLevel(logging.INFO)
    try:
        copy = shared.copy

        async def apply_each(change: StagedChange) -> None:
            await copy.apply_staged([change])

        staged = await VolumeFulls(root, [_FOLLOWED]).stage(copy, manifest=manifest, apply_each=apply_each)
        assert not isinstance(staged, volume_fulls.FullAbsent)
    finally:
        logger.removeHandler(applied)
        logger.setLevel(level)
    return applied


def _served(shared: SharedCopy) -> dict[str, bytes]:
    """each part the copy's current version serves of the table, as its file's bytes."""
    with shared.store.lease() as version:
        return {part: path.read_bytes() for part, path in held_parts(shared.store.root, version.name, _TABLE).items()}


def _body(root: Path, part: FullPart) -> bytes:
    """a volume file's IPC bytes: the file without its checksum trailer."""
    return (root / part.whole_file).read_bytes()[:-_TRAILER]


# --- what the writer writes ------------------------------------------------------------------------------------------


def test_the_writer_names_the_copys_part_a_states_file_is(tmp_path: Path) -> None:
    """Flips if a state's part stops naming the copy's part it is and its layout, names one for a file of several
    scope values or of no scope column given, or is written without the column tokens a store's part carries."""
    part = _new_part(tmp_path, "TX", [3, 1, 2])
    assert (part.layout, part.part) == (STORE_LAYOUT, "TX")
    spaced = write_full_part(
        tmp_path, _TABLE, "state:New York", _votes("New York", [1]), "inc:4", key=_KEY, scope_column="state"
    )
    assert spaced.part == part_name("New York") != "New York", "a value the store refuses as a name is escaped"
    two = pa.concat_tables([_votes("TX", [1]), _votes("GA", [2])])
    mixed = write_full_part(tmp_path, _TABLE, "state:TX", two, "inc:4", key=_KEY, scope_column="state")
    assert (mixed.layout, mixed.part) == (None, None), "a file of two scope values is never one part"
    plain = write_full_part(tmp_path, _TABLE, "state:TX", _votes("TX", [1]), "inc:4", key=_KEY)
    assert (plain.layout, plain.part) == (None, None)
    with pa.memory_map(str(tmp_path / part.whole_file)) as source:
        schema = pa.ipc.open_file(pa.BufferReader(source.read_buffer().slice(0, source.size() - _TRAILER))).schema
    assert COLUMN_TOKENS_KEY in (schema.metadata or {}), "the file carries a store part's column tokens"


def test_a_manifest_says_which_parts_are_written_as_the_store_holds_them(tmp_path: Path) -> None:
    """Flips if the layout and part are lost in the manifest's round trip, or a manifest an older writer published
    (no layout) reads as a store-layout part: a copy would take a file the store does not hold so."""
    new, old = _new_part(tmp_path, "TX", [1]), _old_part(tmp_path, "GA", [2])
    published = publish_full_manifest(tmp_path, term=1, tables={_TABLE: FullTable(version="inc:4", parts=(new, old))})
    read = FullManifest.decode(published.encode())
    assert read.tables[_TABLE].parts == (new, old)
    body = new.encode()
    assert (body["layout"], body["part"]) == (STORE_LAYOUT, "TX")
    assert "layout" not in old.encode() and "part" not in old.encode(), "an older reader is shown only what it knows"
    older = {key: value for key, value in body.items() if key not in ("layout", "part")}
    assert FullPart.decode(older).layout is None


# --- what the copy serves --------------------------------------------------------------------------------------------


async def test_a_store_layout_part_is_served_as_the_writers_own_bytes(tmp_path: Path) -> None:
    """Flips if a copy loading a part written as its store holds it does any of the old load's conversions: maps and
    checks its rows' order, names each row's part, cuts it, casts it, stamps it and writes it into the store again.
    Each is a write of the rows anew: the part the copy serves would then not be the writer's file byte for byte (its
    column tokens, at least, fresh), and ``parts_adopted`` would not count it."""
    parts = (_new_part(tmp_path, "TX", [9, 3, 1]), _new_part(tmp_path, "GA", [5, 2]), _new_part(tmp_path, "NC", [7]))
    manifest = publish_full_manifest(tmp_path, term=1, tables={_TABLE: FullTable(version="inc:4", parts=parts)})
    shared = await SharedCopy([_FOLLOWED]).started()
    try:
        applied = await _load(shared, tmp_path, manifest)
        served = await asyncio.to_thread(_served, shared)
        rows = await asyncio.to_thread(shared.rows, _TABLE)
    finally:
        await shared.close()
    assert served == {part.part: await asyncio.to_thread(_body, tmp_path, part) for part in parts}, (
        "each served part is the writer's bytes"
    )
    assert sum(applied.adopted) == len(parts) and not any(applied.resorted), (applied.adopted, applied.resorted)
    assert rows == sorted(
        [("TX", g, g * 10) for g in (1, 3, 9)] + [("GA", g, g * 10) for g in (2, 5)] + [("NC", 7, 70)]
    )


async def test_old_and_store_layout_parts_load_side_by_side(tmp_path: Path) -> None:
    """Flips if a volume holding an older writer's parts beside store-layout ones (writers and pods upgrade at
    different times) fails to load, drops a row, or takes a part of no layout as is."""
    new = _new_part(tmp_path, "TX", [2, 1])
    old = _old_part(tmp_path, "GA", [9, 4])  # zstd, out of key order
    plain = write_full_part(tmp_path, _TABLE, "state:NC", _votes("NC", [3]), "inc:4", key=_KEY)  # no layout named
    manifest = publish_full_manifest(
        tmp_path, term=1, tables={_TABLE: FullTable(version="inc:4", parts=(new, old, plain))}
    )
    shared = await SharedCopy([_FOLLOWED]).started()
    try:
        applied = await _load(shared, tmp_path, manifest)
        served = await asyncio.to_thread(_served, shared)
        rows = await asyncio.to_thread(shared.rows, _TABLE)
    finally:
        await shared.close()
    assert rows == sorted([("TX", 1, 10), ("TX", 2, 20), ("GA", 4, 40), ("GA", 9, 90), ("NC", 3, 30)])
    assert served["TX"] == await asyncio.to_thread(_body, tmp_path, new)
    assert served["NC"] != await asyncio.to_thread(_body, tmp_path, plain), (
        "a part of no layout is converted (written anew), as before"
    )
    assert sum(applied.adopted) == 1 and sum(applied.resorted) == 1, (applied.adopted, applied.resorted)


async def test_a_damaged_store_layout_part_fails_the_load(tmp_path: Path) -> None:
    """Flips if a store-layout part whose bytes no longer match its checksum is served: taken as is, it is hashed as
    it is copied, and a mismatch fails the load."""
    part = _new_part(tmp_path, "TX", [1, 2, 3])
    raw = bytearray(await asyncio.to_thread((tmp_path / part.whole_file).read_bytes))
    at = raw.find(b"\x0a\x00\x00\x00\x00\x00\x00\x00")  # a value of votes (10) in the batch's body
    assert at > 0
    raw[at] = 0x0B
    (tmp_path / part.whole_file).write_bytes(bytes(raw))
    manifest = publish_full_manifest(tmp_path, term=1, tables={_TABLE: FullTable(version="inc:4", parts=(part,))})
    shared = await SharedCopy([_FOLLOWED]).started()
    try:
        with pytest.raises(DeltaFileUnreadableError, match="checksum"):
            await _load(shared, tmp_path, manifest)
        rows = await asyncio.to_thread(shared.rows, _TABLE)
    finally:
        await shared.close()
    assert rows == [], "nothing of the damaged part is served"


async def test_a_sweep_never_takes_a_row_a_copy_serves(tmp_path: Path) -> None:
    """Flips if a served store-layout part still reads the volume's file (the writer's sweep would then take rows a
    copy serves), or the sweep lists a store-layout part a manifest in use names."""

    def written() -> tuple[tuple[FullPart, FullPart], Any]:
        first = (_new_part(tmp_path, "TX", [1, 2]), _new_part(tmp_path, "GA", [3]))
        return first, publish_full_manifest(tmp_path, term=1, tables={_TABLE: FullTable(version="inc:4", parts=first)})

    def newer() -> tuple[FullPart, FullPart, list[str]]:
        second = _new_part(tmp_path, "TX", [1, 2, 4], "inc:5")
        publish_full_manifest(tmp_path, term=1, tables={_TABLE: FullTable(version="inc:5", parts=(second, first[1]))})
        third = _new_part(tmp_path, "TX", [1, 2, 4, 5], "inc:6")
        publish_full_manifest(tmp_path, term=1, tables={_TABLE: FullTable(version="inc:6", parts=(third, first[1]))})
        return second, third, list(deletable_full_files(tmp_path))

    # the writer's part files and manifests are written in a thread, off the loop the stall guard watches
    first, manifest = await asyncio.to_thread(written)
    shared = await SharedCopy([_FOLLOWED]).started()
    try:
        await _load(shared, tmp_path, manifest)
        # two newer fulls, each a new TX part, GA's carried: the first TX part is named by neither in use
        second, third, swept = await asyncio.to_thread(newer)
        assert first[0].file in swept
        assert not {second.file, third.file, first[1].file} & set(swept), "a part a manifest in use names is kept"
        for file in swept:
            (tmp_path / file).unlink()
        rows = await asyncio.to_thread(shared.rows, _TABLE)
    finally:
        await shared.close()
    assert rows == [("GA", 3, 30), ("TX", 1, 10), ("TX", 2, 20)], "the copy serves its rows with the file gone"
