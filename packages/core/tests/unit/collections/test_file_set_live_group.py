"""a cut's live group of a table each write holds whole (:func:`read_live_group`): the rows the cut holds now, read
from the newest listed file that holds the table, one stream.

What it answers equals what was last written for the cut across a full, deltas that touch the table and deltas that do
not, with bundles in the chain; it opens one file when the chain's entries record their tables, and walks back an
exact count of files when they do not; a cut never written and a table never written are refused by name, never
answered as no rows; a table changed in part is refused; a version written above the live one is not read; and what
it opens and decodes does not grow as the set's other cuts grow (51 cuts, the night's state count). One single read by
its name (:func:`read_file_set_groups`) answers each asked table's groups it replaced and their rows, and refuses a
table it changed in part.
"""

from __future__ import annotations

import json
import pickle
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pyarrow as pa
import pytest

from threetears.core.collections import file_set_files
from threetears.core.collections.file_set_files import (
    LiveGroup,
    LiveGroupMissingError,
    LiveGroupUnfitError,
    file_set_dir,
    read_file_set_groups,
    read_live_group,
)
from threetears.core.collections.file_sets import FileSetSpec, FileSetTable, FileSetWriter
from threetears.core.process_workers import ProcessWorkers
from threetears.core.shared_arrow import SharedArrowStore

_T0 = datetime(2026, 11, 3, 23, 0, tzinfo=UTC)
_SET = "elections/general/opening"
_GROUP = "group"
_OTHER = "other"
#: the group's columns: the cut's scope first in the key, as a by-scope derived table is keyed
_GROUP_SCHEMA = pa.schema(
    [
        pa.field("state", pa.string(), nullable=False),
        pa.field("row", pa.int64(), nullable=False),
        pa.field("value", pa.string()),
        pa.field("made_at", pa.int64()),
    ]
)
_OTHER_SCHEMA = pa.schema([pa.field("id", pa.int64(), nullable=False), pa.field("v", pa.string())])
_TABLES = {
    _GROUP: FileSetTable(_GROUP_SCHEMA, ("state", "row"), "newest"),
    _OTHER: FileSetTable(_OTHER_SCHEMA, ("id",), "newest"),
}
#: the night's state count: the set's other cuts, beside the one read
_NIGHT_CUTS = 51
#: a cut's groups and rows per group at night (a big state's derived table by race: 1,000 races, 20 rows each), and in
#: the small cut beside it (10 races, 2 rows each)
_NIGHT_GROUPS, _NIGHT_ROWS = 1_000, 20
_SMALL_GROUPS, _SMALL_ROWS = 10, 2


def _at(version: int) -> datetime:
    return _T0 + timedelta(minutes=version)


def _spec(cut: str, *, tables: dict[str, FileSetTable] | None = None, fan_out: int = 3) -> FileSetSpec:
    return FileSetSpec(_SET, cut, _TABLES if tables is None else tables, fan_out=fan_out, full_share=1e9)


def _group(state: str, made_at: int, count: int) -> pa.Table:
    return pa.table(
        {
            "state": pa.array([state] * count, pa.string()),
            "row": pa.array(range(count), pa.int64()),
            "value": pa.array([f"v{made_at}-{n}" for n in range(count)], pa.string()),
            "made_at": pa.array([made_at] * count, pa.int64()),
        },
        schema=_GROUP_SCHEMA,
    )


def _other(version: int) -> pa.Table:
    return pa.table({"id": pa.array([version], pa.int64()), "v": pa.array([f"o{version}"])}, schema=_OTHER_SCHEMA)


def _state(state: str) -> pa.Table:
    """the group's prefix: its one value of the key's first column"""
    return pa.table({"state": pa.array([state], pa.string())})


@pytest.fixture
def root(tmp_path: Path) -> Path:
    made = tmp_path / "volume"
    made.mkdir()
    return made


@pytest.fixture
async def writer(tmp_path: Path, root: Path) -> AsyncIterator[FileSetWriter]:
    workers = ProcessWorkers(workers=2, name="test file set live group")
    store = SharedArrowStore(tmp_path / "shm", max_bytes=1 << 30)
    try:
        yield FileSetWriter(root, workers=workers, handoff=store)
    finally:
        await workers.close()


def _read(root: Path, cut: str) -> LiveGroup:
    return read_live_group(root, _SET, cut, _GROUP, _spec(cut).plans())


def _forget_definitions(root: Path, cut: str) -> None:
    """``live.json`` as a writer from before definitions were recorded left it: no entry says which tables it holds"""
    path = file_set_dir(root, _SET, cut) / "live.json"
    body = json.loads(path.read_bytes())
    for entry in body["live"]["files"]:
        entry.pop("defined", None)
    path.write_text(json.dumps(body))


async def test_the_group_is_the_last_written_for_the_cut(writer: FileSetWriter, root: Path) -> None:
    """across a full, then deltas that replace the group (by its prefix, and by the empty prefix), deltas that touch
    only another table, and the bundles they fill: the answer is the group last written, from that version's file,
    one file opened and one table's streams decoded"""
    spec = _spec("TX")
    await writer.write_full(spec, 1, {_GROUP: _group("TX", 1, 5), _OTHER: _other(1)}, data_time=_at(1))
    expected = {1: _group("TX", 1, 5)}
    last = 1
    # each version: the rows of the group written whole, the prefix it clears by, or None for a version not touching it
    steps: list[tuple[pa.Table | None, pa.Table | None]] = [
        (None, None),
        (_group("TX", 3, 7), _state("TX")),
        (None, None),
        (None, None),
        (_group("TX", 6, 2), pa.table({})),
        (_group("TX", 7, 0), _state("TX")),
        (_group("TX", 8, 4), _state("TX")),
    ]
    for version, (rows, cleared) in enumerate(steps, start=2):
        if rows is None:
            await writer.write_version(spec, version, {_OTHER: _other(version)}, {}, data_time=_at(version))
        else:
            await writer.write_version(
                spec, version, {_GROUP: rows}, {}, data_time=_at(version), cleared={_GROUP: [cleared]}
            )
            last = version
            expected[last] = rows
        found = _read(root, "TX")
        assert found.live_version == version
        assert found.version == last
        assert found.rows.equals(expected[last].replace_schema_metadata({"table": _GROUP}))
        assert found.files_opened == 1
    live = json.loads((file_set_dir(root, _SET, "TX") / "live.json").read_bytes())["live"]
    assert any(entry["kind"].endswith("b1") for entry in live["files"]), "the chain holds a bundle"
    assert found.name == "md/7-8.arrow"
    assert found.rows.num_rows == 4


async def test_a_walk_back_opens_an_exact_count(writer: FileSetWriter, root: Path) -> None:
    """with entries that record their tables, the newest file holding the group is the one file opened however far
    back it is; with entries that record none, every single after it is opened to learn it, then it: N + 1"""
    spec = _spec("OH", fan_out=100)
    await writer.write_full(spec, 1, {_GROUP: _group("OH", 1, 3), _OTHER: _other(1)}, data_time=_at(1))
    await writer.write_version(
        spec, 2, {_GROUP: _group("OH", 2, 4)}, {}, data_time=_at(2), cleared={_GROUP: [_state("OH")]}
    )
    passed = 4
    for version in range(3, 3 + passed):
        await writer.write_version(spec, version, {_OTHER: _other(version)}, {}, data_time=_at(version))
    recorded = _read(root, "OH")
    assert (recorded.version, recorded.files_opened) == (2, 1)
    _forget_definitions(root, "OH")
    unrecorded = _read(root, "OH")
    assert (unrecorded.version, unrecorded.files_opened) == (2, passed + 1)
    assert unrecorded.rows.equals(recorded.rows)
    assert unrecorded.streamed_bytes == recorded.streamed_bytes


async def test_the_full_answers_when_no_delta_holds_it(writer: FileSetWriter, root: Path) -> None:
    """a chain whose deltas never touched the group answers the full's group, the full's other table not decoded"""
    spec = _spec("PA", fan_out=100)
    await writer.write_full(spec, 1, {_GROUP: _group("PA", 1, 6), _OTHER: _other(1)}, data_time=_at(1))
    await writer.write_version(spec, 2, {_OTHER: _other(2)}, {}, data_time=_at(2))
    found = _read(root, "PA")
    assert (found.version, found.name, found.files_opened) == (1, "full/1-1.arrow", 1)
    assert found.rows.equals(_group("PA", 1, 6).replace_schema_metadata({"table": _GROUP}))
    full_bytes = (file_set_dir(root, _SET, "PA") / found.name).stat().st_size
    assert 0 < found.streamed_bytes < full_bytes


async def test_a_cut_or_table_never_written_is_refused_by_name(writer: FileSetWriter, root: Path) -> None:
    """no live chain, or no listed file holding the table: a named refusal that crosses a worker whole, never rows"""
    with pytest.raises(LiveGroupMissingError) as never_cut:
        _read(root, "NV")
    assert (never_cut.value.cut, never_cut.value.table) == ("NV", _GROUP)
    assert "no full is written" in never_cut.value.why
    # the cut written under a set that did not declare the table yet
    narrow = _spec("NM", tables={_OTHER: _TABLES[_OTHER]})
    await writer.write_full(narrow, 1, {_OTHER: _other(1)}, data_time=_at(1))
    await writer.write_version(narrow, 2, {_OTHER: _other(2)}, {}, data_time=_at(2))
    with pytest.raises(LiveGroupMissingError) as never_table:
        _read(root, "NM")
    assert "no file of its live chain holds the table" in never_table.value.why
    sent = pickle.loads(pickle.dumps(never_table.value))
    assert type(sent) is LiveGroupMissingError
    assert (sent.set_name, sent.cut, sent.table, sent.why) == (_SET, "NM", _GROUP, never_table.value.why)


async def test_a_table_changed_in_part_is_refused(writer: FileSetWriter, root: Path) -> None:
    """a delta writing the group's rows with no clear, or a sequence table: refused, never a part read as the whole"""
    spec = _spec("GA")
    await writer.write_full(spec, 1, {_GROUP: _group("GA", 1, 3), _OTHER: _other(1)}, data_time=_at(1))
    await writer.write_version(spec, 2, {_GROUP: _group("GA", 2, 1)}, {}, data_time=_at(2))
    with pytest.raises(LiveGroupUnfitError) as in_part:
        _read(root, "GA")
    assert "d/1-2.arrow" in in_part.value.why
    assert type(pickle.loads(pickle.dumps(in_part.value))) is LiveGroupUnfitError
    sequence = {**_TABLES, _GROUP: FileSetTable(_GROUP_SCHEMA, ("state", "row"), "sequence", order="made_at")}
    with pytest.raises(LiveGroupUnfitError):
        read_live_group(root, _SET, "GA", _GROUP, _spec("GA", tables=sequence).plans())


async def test_a_version_above_live_is_not_read(writer: FileSetWriter, root: Path) -> None:
    """a version whose files are written but whose listing has not moved ``live.json`` is not read: only listed files"""
    spec = _spec("FL")
    await writer.write_full(spec, 1, {_GROUP: _group("FL", 1, 2), _OTHER: _other(1)}, data_time=_at(1))
    await writer.write_version(
        spec, 2, {_GROUP: _group("FL", 2, 3)}, {}, data_time=_at(2), cleared={_GROUP: [_state("FL")]}
    )
    live = file_set_dir(root, _SET, "FL") / "live.json"
    listed = live.read_bytes()
    await writer.write_version(
        spec, 3, {_GROUP: _group("FL", 3, 9)}, {}, data_time=_at(3), cleared={_GROUP: [_state("FL")]}
    )
    live.write_bytes(listed)  # the version's files are there, unlisted
    found = _read(root, "FL")
    assert (found.live_version, found.version) == (2, 2)
    assert found.rows.equals(_group("FL", 2, 3).replace_schema_metadata({"table": _GROUP}))


async def test_what_it_reads_stays_flat_as_other_cuts_grow(
    writer: FileSetWriter, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """one cut's read opens that cut's one file and decodes the same bytes with one other cut or the night's 51, each
    other cut's group far larger than its own"""
    spec = _spec("TX", fan_out=100)
    await writer.write_full(spec, 1, {_GROUP: _group("TX", 1, 4), _OTHER: _other(1)}, data_time=_at(1))
    await writer.write_version(
        spec, 2, {_GROUP: _group("TX", 2, 5)}, {}, data_time=_at(2), cleared={_GROUP: [_state("TX")]}
    )
    opened: list[str] = []
    mapped: Callable[..., Any] = pa.memory_map

    def counted(path: str, *args: Any, **kwargs: Any) -> Any:
        opened.append(path)
        return mapped(path, *args, **kwargs)

    # the module maps each file it opens through pyarrow's own memory_map
    monkeypatch.setattr(pa, "memory_map", counted)

    await writer.write_full(_spec("C00"), 1, {_GROUP: _group("C00", 1, 500)}, data_time=_at(1))
    opened.clear()
    small = _read(root, "TX")
    small_opened = list(opened)
    for number in range(1, _NIGHT_CUTS):
        await writer.write_full(
            _spec(f"C{number:02d}"), 1, {_GROUP: _group(f"C{number:02d}", 1, 500)}, data_time=_at(1)
        )
    opened.clear()
    night = _read(root, "TX")
    assert opened == small_opened
    assert len(opened) == 1 and opened[0].startswith(str(file_set_dir(root, _SET, "TX")))
    assert (night.files_opened, night.streamed_bytes) == (small.files_opened, small.streamed_bytes)
    assert night.rows.equals(small.rows)


async def test_a_singles_groups_are_read_by_its_name(writer: FileSetWriter, root: Path) -> None:
    """one single by its name: each asked table's groups it replaced (a group cleared to no row among them) and their
    rows after it, the declared columns; a single not changing the table answers none of it; a table it changed other
    than by whole groups is refused, never answered as the groups it holds; a name not a single's is refused"""
    spec = _spec("TX")
    grouped = [plan for plan in spec.plans() if plan[0] == _GROUP]
    both = pa.concat_tables([_group("AK", 1, 3), _group("TX", 1, 5), _group("WY", 1, 2)])
    await writer.write_full(spec, 1, {_GROUP: both, _OTHER: _other(1)}, data_time=_at(1))
    cleared = pa.table({"state": pa.array(["TX", "WY"], pa.string())})
    await writer.write_version(spec, 2, {_GROUP: _group("TX", 2, 2)}, {}, data_time=_at(2), cleared={_GROUP: [cleared]})
    await writer.write_version(spec, 3, {_OTHER: _other(3)}, {}, data_time=_at(3))
    live = json.loads((file_set_dir(root, _SET, "TX") / "live.json").read_bytes())["live"]
    singles = {int(entry["to"]): str(entry["name"]) for entry in live["files"] if entry["kind"] in ("d", "md")}
    ((table, (groups, rows)),) = read_file_set_groups(root, _SET, "TX", singles[2], grouped).items()
    assert table == _GROUP
    assert groups.equals(pa.array(["TX", "WY"], pa.string())), "both groups replaced, WY's to no row"
    assert rows.replace_schema_metadata(None).equals(_group("TX", 2, 2))
    assert read_file_set_groups(root, _SET, "TX", singles[3], grouped) == {}, "the single does not change the table"
    with pytest.raises(LiveGroupUnfitError, match="other than by whole groups"):
        read_file_set_groups(root, _SET, "TX", singles[3], spec.plans())
    with pytest.raises(ValueError, match="no single's name"):
        read_file_set_groups(root, _SET, "TX", "full/1-1.arrow", grouped)


async def _five_rows_changed(writer: FileSetWriter, root: Path, cut: str, groups: int, rows: int) -> str:
    """a cut of ``groups`` groups of ``rows`` rows each in its full (and another table as large beside it), then one
    version changing one group to five rows and the other table as much as the full held: the single's name"""
    spec = _spec(cut)
    held = pa.concat_tables([_group(f"G{n:04d}", 1, rows) for n in range(groups)])
    beside = pa.table(
        {"id": pa.array(range(groups * rows), pa.int64()), "v": pa.array(["o"] * (groups * rows))}, schema=_OTHER_SCHEMA
    )
    await writer.write_full(spec, 1, {_GROUP: held, _OTHER: beside}, data_time=_at(1))
    await writer.write_version(
        spec,
        2,
        {_GROUP: _group("G0003", 2, 5), _OTHER: beside},
        {},
        data_time=_at(2),
        cleared={_GROUP: [_state("G0003")]},
    )
    live = json.loads((file_set_dir(root, _SET, cut) / "live.json").read_bytes())["live"]
    (name,) = [str(entry["name"]) for entry in live["files"] if entry["kind"] in ("d", "md") and int(entry["to"]) == 2]
    return name


async def test_a_singles_groups_read_touches_its_change_alone_at_night_size(
    writer: FileSetWriter, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Rows read against rows changed: a five-row change to one group, read by its single's name, decodes those five
    rows and the one cleared group of the table asked, and no more, in a cut of 10 groups of 2 rows and in one of
    1,000 groups of 20 rows (20,000 rows, 4,000 times the change) alike; the other table's change in the same single
    (as many rows as the cut) is passed by its headers, never decoded. Flips if the read decodes the cut's rows, the
    full's, or a table not asked."""
    decoded: list[tuple[int, int]] = []
    streams: Callable[..., Any] = file_set_files._tables_streams  # noqa: SLF001 - counted where the read decodes

    def counted(path: Path, tables: frozenset[str]) -> Any:
        found, streamed = streams(path, tables)
        decoded.append((sum(rows.num_rows for held in found.values() for _w, rows in held), streamed))
        return found, streamed

    monkeypatch.setattr(file_set_files, "_tables_streams", counted)
    answers = []
    for cut, groups, rows in (("SM", _SMALL_GROUPS, _SMALL_ROWS), ("NT", _NIGHT_GROUPS, _NIGHT_ROWS)):
        name = await _five_rows_changed(writer, root, cut, groups, rows)
        grouped = [plan for plan in _spec(cut).plans() if plan[0] == _GROUP]
        answers.append(read_file_set_groups(root, _SET, cut, name, grouped))
    small, night = decoded
    assert small[0] == night[0] == 5 + 1, (small, night)
    assert small[1] == night[1], "the same bytes decoded whatever the cut's size"
    for answer in answers:
        ((table, (changed, rows)),) = answer.items()
        assert table == _GROUP and changed.to_pylist() == ["G0003"] and rows.num_rows == 5
