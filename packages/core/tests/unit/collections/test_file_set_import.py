"""a set's files brought from elsewhere, read by name, and a cut removed (:func:`~threetears.core.collections.
file_set_files.import_file_set_part`, :func:`~threetears.core.collections.file_set_files.read_file_set_full`,
:func:`~threetears.core.collections.file_set_files.read_file_set_first`,
:func:`~threetears.core.collections.file_set_files.remove_cut`).

Why: a set's history built away from the pods (a local replay) is brought onto a volume file by file under the names
its writer gave them (the reports pod's ``report_set_files_import``), each written once and never over another's, and
a listing never landing before the files it names; a built set is checked against a reference full read by its name;
a writer carrying a first view's rows forward reads the previous first view by its name;
and a cut a writer cannot carry on (its listing records no position) is removed by an operator's step, whole or not
at all, never one whose listing records positions.

The source cuts are written by the real writer (:class:`~threetears.core.collections.file_sets.FileSetWriter`); each
test then works on a second volume, or on the source's own.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pyarrow as pa
import pytest

from threetears.core.collections.file_set_files import (
    CutRecordsPositionsError,
    FileSetImport,
    FileSetImportDigestError,
    FileSetImportMissingError,
    file_set_dir,
    import_file_set_part,
    read_file_set_first,
    read_file_set_full,
    read_live_record,
    remove_cut,
)
from threetears.core.collections.file_sets import FileSetSpec, FileSetTable, FileSetWriter
from threetears.core.process_workers import ProcessWorkers
from threetears.core.shared_arrow import SharedArrowStore

_COUNTS = pa.schema(
    [
        pa.field("race_id", pa.string(), nullable=False),
        pa.field("county", pa.int32(), nullable=False),
        pa.field("votes", pa.int64()),
    ]
)
_KEYS = pa.schema([_COUNTS.field("race_id"), _COUNTS.field("county")])
_TABLES = {"counts": FileSetTable(schema=_COUNTS, key=("race_id", "county"), kind="newest")}
_SET = "night/2026_11_03/overview"
_CUT = "TX"
_T0 = datetime(2026, 11, 3, 23, 0, tzinfo=UTC)
#: the source's versions: a full at 0, deltas 1 to 3, and a first view at 3
_LAST = 3


def _spec() -> FileSetSpec:
    return FileSetSpec(set_name=_SET, cut=_CUT, tables=_TABLES, full_share=1e9)


def _counts(start: int, rows: int, votes: int) -> pa.Table:
    return pa.table(
        {
            "race_id": pa.array([f"r{n % 7}" for n in range(start, start + rows)], pa.string()),
            "county": pa.array(list(range(start, start + rows)), pa.int32()),
            "votes": pa.array([votes + n for n in range(rows)], pa.int64()),
        },
        schema=_COUNTS,
    )


def _keys(counties: list[int]) -> pa.Table:
    return pa.table(
        {
            "race_id": pa.array([f"r{n % 7}" for n in counties], pa.string()),
            "county": pa.array(counties, pa.int32()),
        },
        schema=_KEYS,
    )


@pytest.fixture
async def workers() -> AsyncIterator[ProcessWorkers]:
    made = ProcessWorkers(workers=1, name="test file set import")
    try:
        yield made
    finally:
        await made.close()


@pytest.fixture
def writer(tmp_path: Path, workers: ProcessWorkers) -> FileSetWriter:
    return FileSetWriter(
        tmp_path / "source", workers=workers, handoff=SharedArrowStore(tmp_path / "shm", max_bytes=1 << 30)
    )


async def _night(writer: FileSetWriter, *, positions: bool) -> None:
    """a full at version 0, deltas 1 to :data:`_LAST`, and a first view at the last: positions on each when asked."""
    spec = _spec()
    await writer.write_full(
        spec,
        0,
        {"counts": _counts(0, 40, 1)},
        data_time=_T0,
        reached={"results": "inc:0"} if positions else None,
    )
    for version in range(1, _LAST + 1):
        await writer.write_version(
            spec,
            version,
            {"counts": _counts(version * 3, 4, version * 100)},
            {"counts": _keys([version + 20])},
            data_time=_T0 + timedelta(minutes=version),
            start={"results": f"inc:{version - 1}"} if positions else None,
            reached={"results": f"inc:{version}"} if positions else None,
        )
    await writer.write_first(spec, _LAST, {"view": _counts(0, 3, 1)})


@pytest.fixture
async def source(tmp_path: Path, writer: FileSetWriter) -> Path:
    """the source volume's root, its cut written without positions."""
    await _night(writer, positions=False)
    return tmp_path / "source"


def _phase(name: str) -> int:
    """the order a cut's files are brought in: data files first, records next, ``live.json`` last."""
    if name == "live.json":
        return 2
    return 1 if name.startswith(("versions/", "firsts/")) else 0


def _files(root: Path) -> list[tuple[str, bytes]]:
    """a cut's files under their names, in the order they are brought in (a test's own listing of its fixture)."""
    directory = file_set_dir(root, _SET, _CUT)
    named = [
        str(path.relative_to(directory))
        for path in directory.rglob("*")
        if path.is_file() and not path.name.startswith(".")
    ]
    return [(name, (directory / name).read_bytes()) for name in sorted(named, key=lambda name: (_phase(name), name))]


def _whole(root: Path, name: str, data: bytes) -> FileSetImport:
    return import_file_set_part(
        root, _SET, _CUT, name, sha256=hashlib.sha256(data).hexdigest(), size=len(data), offset=0, data=data
    )


def _staged(directory: Path) -> list[str]:
    """the dot names under a cut: staging files an import left."""
    return sorted(str(path.relative_to(directory)) for path in directory.rglob(".*"))


async def test_a_cut_brought_in_whole_file_by_file_is_the_writers_bytes(tmp_path: Path, source: Path) -> None:
    target = tmp_path / "target"
    files = await asyncio.to_thread(_files, source)
    assert any(name == "live.json" for name, _ in files) and any(name.startswith("firsts/") for name, _ in files)
    for name, data in files:
        assert _whole(target, name, data) == FileSetImport("written", len(data)), name
    assert await asyncio.to_thread(_files, target) == files
    assert _staged(file_set_dir(target, _SET, _CUT)) == []
    assert read_live_record(target, _SET, _CUT) == read_live_record(source, _SET, _CUT)


async def test_a_file_brought_in_parts_lands_once_whole(tmp_path: Path, source: Path) -> None:
    target = tmp_path / "target"
    name, data = next(
        (name, data) for name, data in await asyncio.to_thread(_files, source) if name == "full/0-0.arrow"
    )
    digest = hashlib.sha256(data).hexdigest()
    third = len(data) // 3
    final = file_set_dir(target, _SET, _CUT) / name

    def part(offset: int, end: int) -> FileSetImport:
        return import_file_set_part(
            target, _SET, _CUT, name, sha256=digest, size=len(data), offset=offset, data=data[offset:end]
        )

    assert part(0, third) == FileSetImport("partial", third)
    assert not final.exists()
    assert part(third, 2 * third) == FileSetImport("partial", 2 * third)
    assert part(2 * third, len(data)) == FileSetImport("written", len(data))
    assert await asyncio.to_thread(final.read_bytes) == data
    assert _staged(file_set_dir(target, _SET, _CUT)) == []


async def test_a_piece_at_the_wrong_offset_answers_partial_and_appends_nothing(tmp_path: Path, source: Path) -> None:
    target = tmp_path / "target"
    name, data = next(
        (name, data) for name, data in await asyncio.to_thread(_files, source) if name == "full/0-0.arrow"
    )
    digest = hashlib.sha256(data).hexdigest()
    half = len(data) // 2

    def part(offset: int, end: int) -> FileSetImport:
        return import_file_set_part(
            target, _SET, _CUT, name, sha256=digest, size=len(data), offset=offset, data=data[offset:end]
        )

    assert part(0, half) == FileSetImport("partial", half)
    assert part(half + 1, len(data)) == FileSetImport("partial", half)
    assert part(0, half) == FileSetImport("partial", half)
    # a piece with no bytes asks where the file stands
    assert import_file_set_part(
        target, _SET, _CUT, name, sha256=digest, size=len(data), offset=0, data=b""
    ) == FileSetImport("partial", half)
    assert part(half, len(data)) == FileSetImport("written", len(data))
    assert await asyncio.to_thread((file_set_dir(target, _SET, _CUT) / name).read_bytes) == data


async def test_a_file_brought_in_again_answers_same_and_is_not_touched(tmp_path: Path, source: Path) -> None:
    target = tmp_path / "target"
    name, data = next((name, data) for name, data in await asyncio.to_thread(_files, source) if name.startswith("d/"))
    assert _whole(target, name, data).state == "written"
    final = file_set_dir(target, _SET, _CUT) / name
    before = final.stat()
    assert _whole(target, name, data) == FileSetImport("same", len(data))
    after = final.stat()
    assert (after.st_ino, after.st_mtime_ns, after.st_size) == (before.st_ino, before.st_mtime_ns, before.st_size)
    assert _staged(file_set_dir(target, _SET, _CUT)) == []


async def test_other_bytes_under_a_taken_name_answer_differs_and_the_file_is_untouched(
    tmp_path: Path, source: Path
) -> None:
    target = tmp_path / "target"
    name, data = next((name, data) for name, data in await asyncio.to_thread(_files, source) if name.startswith("d/"))
    assert _whole(target, name, data).state == "written"
    final = file_set_dir(target, _SET, _CUT) / name
    before = final.stat()
    other = data + b"other"
    assert _whole(target, name, other) == FileSetImport("differs", len(data))
    after = final.stat()
    assert await asyncio.to_thread(final.read_bytes) == data
    assert (after.st_ino, after.st_mtime_ns) == (before.st_ino, before.st_mtime_ns)


@pytest.mark.parametrize(
    "name",
    [
        "notes.txt",
        "../live.json",
        "full/0-1.arrow",
        "first/2-3.arrow",
        "d/3-3.arrow",
        "d/01-2.arrow",
        "x/0-0.arrow",
        "versions/01.json",
        "firsts/3.json.gz",
        "times/5-4.json",
        "live.json.gz",
        "full/0-0.arrow.partial",
    ],
)
def test_a_name_the_writer_never_writes_is_refused(tmp_path: Path, name: str) -> None:
    target = tmp_path / "target"
    with pytest.raises(ValueError, match="writer writes"):
        _whole(target, name, b"bytes")
    assert not target.exists()


async def test_bytes_that_are_not_the_digest_are_discarded_and_refused(tmp_path: Path, source: Path) -> None:
    target = tmp_path / "target"
    name, data = next(
        (name, data) for name, data in await asyncio.to_thread(_files, source) if name == "full/0-0.arrow"
    )
    wrong = hashlib.sha256(b"another file").hexdigest()
    with pytest.raises(FileSetImportDigestError):
        import_file_set_part(target, _SET, _CUT, name, sha256=wrong, size=len(data), offset=0, data=data)
    directory = file_set_dir(target, _SET, _CUT)
    assert not (directory / name).exists()
    assert _staged(directory) == []
    # the right digest then lands it from the start
    assert _whole(target, name, data).state == "written"


async def test_a_record_naming_a_file_not_there_is_refused_until_it_is(tmp_path: Path, source: Path) -> None:
    target = tmp_path / "target"
    files = dict(await asyncio.to_thread(_files, source))
    record = files["versions/0.json"]
    directory = file_set_dir(target, _SET, _CUT)
    with pytest.raises(FileSetImportMissingError):
        _whole(target, "versions/0.json", record)
    assert not (directory / "versions" / "0.json").exists()
    assert _whole(target, "full/0-0.arrow", files["full/0-0.arrow"]).state == "written"
    # the full's stored gzip is named by the record too
    with pytest.raises(FileSetImportMissingError):
        import_file_set_part(
            target,
            _SET,
            _CUT,
            "versions/0.json",
            sha256=hashlib.sha256(record).hexdigest(),
            size=len(record),
            offset=len(record),
            data=b"",
        )
    assert _whole(target, "full/0-0.arrow.gz", files["full/0-0.arrow.gz"]).state == "written"
    # the record's bytes stayed staged: a call with no bytes lands it
    assert import_file_set_part(
        target,
        _SET,
        _CUT,
        "versions/0.json",
        sha256=hashlib.sha256(record).hexdigest(),
        size=len(record),
        offset=0,
        data=b"",
    ) == FileSetImport("written", len(record))
    assert await asyncio.to_thread((directory / "versions" / "0.json").read_bytes) == record
    assert _staged(directory) == []


async def test_a_first_views_record_naming_a_file_not_there_is_refused(tmp_path: Path, source: Path) -> None:
    target = tmp_path / "target"
    files = dict(await asyncio.to_thread(_files, source))
    with pytest.raises(FileSetImportMissingError):
        _whole(target, f"firsts/{_LAST}.json", files[f"firsts/{_LAST}.json"])
    assert not (file_set_dir(target, _SET, _CUT) / "firsts" / f"{_LAST}.json").exists()


async def test_live_json_lands_only_with_its_files_and_record_and_only_where_none_is(
    tmp_path: Path, source: Path
) -> None:
    target = tmp_path / "target"
    files = await asyncio.to_thread(_files, source)
    live = dict(files)["live.json"]
    directory = file_set_dir(target, _SET, _CUT)
    for name, data in files:
        if not name.startswith("versions/") and name != "live.json":
            _whole(target, name, data)
    # every data file is there, its version's record is not
    with pytest.raises(FileSetImportMissingError, match="record"):
        _whole(target, "live.json", live)
    assert not (directory / "live.json").exists()
    for name, data in files:
        if name.startswith("versions/"):
            assert _whole(target, name, data).state == "written", name
    # a cut that has its own live.json keeps it: an import never moves a live chain
    held = json.dumps({"format": 1, "version": "0", "live": {"version": "0", "files": []}}).encode()
    (directory / "live.json").write_bytes(held)
    before = (directory / "live.json").stat()
    assert _whole(target, "live.json", live) == FileSetImport("differs", len(held))
    assert await asyncio.to_thread((directory / "live.json").read_bytes) == held
    assert (directory / "live.json").stat().st_ino == before.st_ino
    (directory / "live.json").unlink()
    # its bytes stayed staged from the refusal: a piece from the start is no piece at the staged end, and a call
    # with no bytes lands it
    assert _whole(target, "live.json", live) == FileSetImport("partial", len(live))
    assert import_file_set_part(
        target,
        _SET,
        _CUT,
        "live.json",
        sha256=hashlib.sha256(live).hexdigest(),
        size=len(live),
        offset=len(live),
        data=b"",
    ) == FileSetImport("written", len(live))
    assert await asyncio.to_thread((directory / "live.json").read_bytes) == live
    assert _staged(directory) == []


async def test_live_json_naming_a_time_block_not_there_is_refused(tmp_path: Path, source: Path) -> None:
    target = tmp_path / "target"
    files = await asyncio.to_thread(_files, source)
    for name, data in files:
        if name != "live.json":
            _whole(target, name, data)
    body = json.loads(dict(files)["live.json"])
    body["times"]["blocks"] = [
        {"kind": "times", "from": "0", "to": "127", "name": "times/0-127.json", "bytes": 10, "earliest": None}
    ]
    with pytest.raises(FileSetImportMissingError, match="times/0-127.json"):
        _whole(target, "live.json", json.dumps(body, sort_keys=True).encode())
    assert not (file_set_dir(target, _SET, _CUT) / "live.json").exists()


async def test_a_full_read_by_name_is_what_the_writer_wrote(writer: FileSetWriter, tmp_path: Path) -> None:
    given = _counts(0, 40, 1)
    await writer.write_full(_spec(), 0, {"counts": given}, data_time=_T0)
    root = tmp_path / "source"
    tables = read_file_set_full(root, _SET, _CUT, "full/0-0.arrow")
    assert sorted(tables) == ["counts"]
    held = tables["counts"]
    assert held.schema.remove_metadata() == _COUNTS
    assert held.schema.metadata[b"table"] == b"counts"
    order = [("race_id", "ascending"), ("county", "ascending")]
    assert held.to_pylist() == given.sort_by(order).to_pylist()
    for name in ("d/0-1.arrow", "first/0-0.arrow", "full/0-1.arrow", "versions/0.json", "../full/0-0.arrow"):
        with pytest.raises(ValueError, match="full"):
            read_file_set_full(root, _SET, _CUT, name)
    with pytest.raises(FileNotFoundError):
        read_file_set_full(root, _SET, _CUT, "full/9-9.arrow")


async def test_a_first_view_read_by_name_is_what_the_writer_wrote(source: Path) -> None:
    # the source's first view is at its last version, its one table the caller's own "view"
    tables = read_file_set_first(source, _SET, _CUT, f"first/{_LAST}-{_LAST}.arrow")
    assert sorted(tables) == ["view"]
    held = tables["view"]
    assert held.schema.metadata[b"table"] == b"view"
    assert held.column_names == _COUNTS.names
    assert held.to_pylist() == _counts(0, 3, 1).to_pylist()
    # the name the live chain gives it is the one it reads by
    live = read_live_record(source, _SET, _CUT)
    assert live is not None
    named = [entry["name"] for entry in live["files"] if entry["kind"] == "first"]
    assert named == [f"first/{_LAST}-{_LAST}.arrow"]
    assert read_file_set_first(source, _SET, _CUT, named[0])["view"].to_pylist() == held.to_pylist()


async def test_a_first_view_read_refuses_any_name_not_a_first_views(source: Path) -> None:
    refused = (
        "full/0-0.arrow",
        "d/0-1.arrow",
        "b1/0-2.arrow",
        "md/0-1.arrow",
        f"first/{_LAST}-{_LAST}.arrow.gz",
        "first/2-3.arrow",
        f"firsts/{_LAST}.json",
        "versions/0.json",
        "live.json",
        f"../first/{_LAST}-{_LAST}.arrow",
        f"first/0{_LAST}-0{_LAST}.arrow",
    )
    for name in refused:
        with pytest.raises(ValueError, match="first view"):
            read_file_set_first(source, _SET, _CUT, name)
    # a full's name read as a first view is refused before any file is opened, and a first view's as a full
    with pytest.raises(ValueError, match="full"):
        read_file_set_full(source, _SET, _CUT, f"first/{_LAST}-{_LAST}.arrow")
    with pytest.raises(FileNotFoundError):
        read_file_set_first(source, _SET, _CUT, "first/9-9.arrow")


async def test_a_cut_whose_listing_records_positions_is_never_removed(writer: FileSetWriter, tmp_path: Path) -> None:
    await _night(writer, positions=True)
    root = tmp_path / "source"
    before = await asyncio.to_thread(_files, root)
    with pytest.raises(CutRecordsPositionsError):
        remove_cut(root, _SET, _CUT)
    assert await asyncio.to_thread(_files, root) == before
    assert sorted(path.name for path in file_set_dir(root, _SET, _CUT).parent.iterdir()) == [_CUT]


async def test_a_cut_without_positions_is_removed_whole(source: Path) -> None:
    directory = file_set_dir(source, _SET, _CUT)
    sibling = file_set_dir(source, _SET, "GA")
    sibling.mkdir()
    (sibling / "live.json").write_bytes(b"{}")
    done = remove_cut(source, _SET, _CUT)
    assert done.state == "removed" and done.removed and done.directory == directory
    assert not directory.exists()
    # nothing set aside is left beside the cuts, and the other cut is as it was
    assert sorted(path.name for path in directory.parent.iterdir()) == ["GA"]
    assert await asyncio.to_thread((sibling / "live.json").read_bytes) == b"{}"


def test_a_cut_that_is_not_there_is_answered_absent(tmp_path: Path) -> None:
    done = remove_cut(tmp_path, _SET, _CUT)
    assert done.state == "absent" and not done.removed
    assert not (tmp_path / ".file-sets").exists()


async def test_a_reader_that_opened_a_file_before_the_removal_reads_it_whole(source: Path) -> None:
    path = file_set_dir(source, _SET, _CUT) / "full" / "0-0.arrow"
    data = await asyncio.to_thread(path.read_bytes)
    with path.open("rb") as reader:
        reader.read(1)
        assert remove_cut(source, _SET, _CUT).removed
        assert not path.exists()
        # POSIX: an open file outlives its name's rename and unlink
        assert data[:1] + reader.read() == data
