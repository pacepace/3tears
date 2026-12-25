"""file sets for the browser (:mod:`threetears.core.collections.file_sets`): what a browser rebuilds from the files is
what the rows are, bundles and fulls equal the singles they merge, a full lands at its share and not before, a version
is written once however many writers, nothing is ever deleted, and the bytes are the browser's format.

The browser's merge is modelled here in plain Python (:func:`_apply`, :func:`_combine`), the rule SDK ``merge.ts``
states, so the writer's Arrow merges are checked against an independent reading of the same rule.
"""

from __future__ import annotations

import asyncio
import gzip
import hashlib
import itertools
import json
import os
import pickle
import random
from collections.abc import AsyncIterator, Iterable, Iterator, Mapping
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import numpy as np
import pyarrow as pa
import pyarrow.ipc as pa_ipc
import pytest

from threetears.core.collections.file_sets import (
    FileSetSpec,
    FileSetTable,
    FileSetVersion,
    FileSetWriter,
    file_set_gzip_path,
    live_files,
)
from threetears.core.collections import file_set_files
from threetears.core.collections.delta_files import DeltaFileUnreadableError
from threetears.core.collections.file_set_files import (
    VersionOvertakenError,
    file_set_dir,
    file_set_time,
    read_live_merged,
    write_file_set_full_job,
    write_file_set_version_job,
)
from threetears.core.process_workers import JobCost, MemoryMeasure, ProcessWorkers, job_cost
from threetears.core.shared_arrow import SharedArrowStore

from packages.core.tests.copy_workers_support import as_the_pool

_COUNTS = pa.schema(
    [
        pa.field("race_id", pa.string(), nullable=False),
        pa.field("county", pa.int32(), nullable=False),
        pa.field("votes", pa.int64()),
        pa.field("pct", pa.float64()),
        pa.field("name", pa.string()),
    ]
)
_SNAPS = pa.schema(
    [
        pa.field("race_id", pa.string(), nullable=False),
        pa.field("ts", pa.int64(), nullable=False),
        pa.field("winner", pa.string()),
        pa.field("votes", pa.int64()),
    ]
)
_TABLES = {
    "counts": FileSetTable(schema=_COUNTS, key=("race_id", "county"), kind="newest"),
    "snaps": FileSetTable(schema=_SNAPS, key=("race_id", "ts"), kind="sequence", order="ts"),
}
_KEYS = {"counts": ("race_id", "county"), "snaps": ("race_id", "ts")}
#: the time of version 0's data; each later version's is a minute on (:func:`_at`)
_T0 = datetime(2026, 11, 3, 23, 0, tzinfo=UTC)


def _at(version: int) -> datetime:
    return _T0 + timedelta(minutes=version)


Rows = dict[tuple[Any, ...], dict[str, Any]]


@pytest.fixture
def root(tmp_path: Path) -> Path:
    made = tmp_path / "volume"
    made.mkdir()
    return made


@pytest.fixture
async def writer(tmp_path: Path, root: Path) -> AsyncIterator[FileSetWriter]:
    workers = ProcessWorkers(workers=2, name="test file sets")
    store = SharedArrowStore(tmp_path / "shm", max_bytes=1 << 30)
    try:
        yield FileSetWriter(root, workers=workers, handoff=store)
    finally:
        await workers.close()


def _spec(set_name: str, **tiering: Any) -> FileSetSpec:
    return FileSetSpec(set_name=set_name, cut="TX", tables=_TABLES, **tiering)


def _table(rows: Rows, schema: pa.Schema) -> pa.Table:
    return pa.Table.from_pylist(list(rows.values()), schema=schema)


def _keys_table(keys: list[tuple[Any, ...]], name: str) -> pa.Table:
    schema = pa.schema([_TABLES[name].schema.field(column) for column in _KEYS[name]])
    return pa.Table.from_pylist([dict(zip(_KEYS[name], key, strict=True)) for key in keys], schema=schema)


class _Night:
    """a seeded sequence of versions: each one's rows written and keys deleted, and the truth after it."""

    def __init__(self, seed: int, *, races: int = 6, counties: int = 8) -> None:
        self.random = random.Random(seed)
        self.races = [f"r{n:02d}" for n in range(races)]
        self.counties = counties
        self.truth: dict[str, Rows] = {"counts": {}, "snaps": {}}
        self.clock = 0
        for race in self.races:
            for county in range(counties):
                self.truth["counts"][(race, county)] = self._count(race, county)
            self._snapshot(self.truth["snaps"], race)

    def _count(self, race: str, county: int) -> dict[str, Any]:
        votes = self.random.randrange(10_000)
        return {"race_id": race, "county": county, "votes": votes, "pct": votes / 10_000, "name": f"c{county}"}

    def _snapshot(self, into: Rows, race: str) -> None:
        self.clock += 1
        into[(race, self.clock)] = {"race_id": race, "ts": self.clock, "winner": None, "votes": self.clock * 7}

    def step(self) -> tuple[dict[str, pa.Table], dict[str, pa.Table]]:
        """one version: some counts rewritten or added, some deleted; new snapshots, an old one rewritten (a call),
        one deleted."""
        written: dict[str, Rows] = {"counts": {}, "snaps": {}}
        deleted: dict[str, list[tuple[Any, ...]]] = {"counts": [], "snaps": []}
        for _ in range(self.random.randrange(1, 6)):
            race, county = self.random.choice(self.races), self.random.randrange(self.counties + 3)
            written["counts"][(race, county)] = self._count(race, county)
        held = [key for key in self.truth["counts"] if key not in written["counts"]]
        for key in self.random.sample(held, k=min(len(held), self.random.randrange(0, 3))):
            deleted["counts"].append(key)
        for race in self.random.sample(self.races, k=2):
            self._snapshot(written["snaps"], race)
        old = [key for key in self.truth["snaps"] if key not in written["snaps"]]
        called = self.random.choice(old)
        written["snaps"][called] = {**self.truth["snaps"][called], "winner": "called"}
        gone = self.random.choice([key for key in old if key != called])
        deleted["snaps"].append(gone)
        for name in ("counts", "snaps"):
            self.truth[name].update(written[name])
            for key in deleted[name]:
                self.truth[name].pop(key, None)
        rows = {name: _table(written[name], _TABLES[name].schema) for name in written}
        deletes = {name: _keys_table(deleted[name], name) for name in deleted if deleted[name]}
        return rows, deletes

    def tables(self) -> dict[str, pa.Table]:
        return {name: _table(self.truth[name], _TABLES[name].schema) for name in self.truth}


def _keyed(rows: pa.Table, name: str) -> Rows:
    return {tuple(row[column] for column in _KEYS[name]): row for row in rows.to_pylist()}


def _apply(held: dict[str, Rows], delta: dict[str, pa.Table]) -> None:
    """``merge.ts``' ``applyDelta``, in Python: a row replaces its key's, a marker removes it."""
    for name, rows in delta.items():
        for key, row in _keyed(rows, name).items():
            if row.pop("_deleted"):
                held[name].pop(key, None)
            else:
                held[name][key] = row


def _combine(files: list[dict[str, pa.Table]]) -> dict[str, Rows]:
    """``merge.ts``' ``combineDeltas`` over several files, in Python: newest row per key, markers kept."""
    out: dict[str, Rows] = {}
    for delta in files:
        for name, rows in delta.items():
            out.setdefault(name, {}).update(_keyed(rows, name))
    return out


def _held(full: dict[str, pa.Table]) -> dict[str, Rows]:
    return {name: _keyed(rows, name) for name, rows in full.items()}


def _files(root: Path, spec: FileSetSpec) -> Path:
    return root / ".file-sets" / spec.set_name / spec.cut


def _read(root: Path, spec: FileSetSpec, entry: Any) -> dict[str, pa.Table]:
    """a file's tables, read as ``catchUp.ts``' ``readTables`` reads them: stream after stream, each by its ``table``."""
    whole = (_files(root, spec) / entry["name"]).read_bytes()
    reader = pa.BufferReader(whole)
    tables = {}
    while reader.tell() < len(whole):
        table = pa_ipc.open_stream(reader).read_all()
        tables[table.schema.metadata[b"table"].decode()] = table
    return tables


async def _night(writer: FileSetWriter, spec: FileSetSpec, night: _Night, versions: int) -> list[FileSetVersion]:
    records = [await writer.write_full(spec, 0, night.tables(), data_time=_at(0))]
    for version in range(1, versions + 1):
        rows, deletes = night.step()
        records.append(await writer.write_version(spec, version, rows, deletes, data_time=_at(version)))
    return records


@pytest.mark.parametrize("seed", [1, 2, 3])
async def test_a_full_and_every_delta_after_it_rebuild_the_rows(writer: FileSetWriter, root: Path, seed: int) -> None:
    """full(v0) + d(v1..vn), applied as the browser does, equals a full written from scratch at vn: both kinds, with
    deletes, and an old snapshot rewritten inside the sequence table every version."""
    spec = _spec("chain", fan_out=4, full_share=1e9)
    night = _Night(seed)
    records = await _night(writer, spec, night, 14)
    held = _held(await asyncio.to_thread(_read, root, spec, records[0].written[0]))
    for record in records[1:]:
        (delta,) = [entry for entry in record.written if entry["kind"] == "d"]
        _apply(held, await asyncio.to_thread(_read, root, spec, delta))
    scratch = _spec("scratch")
    fresh = await writer.write_full(scratch, 14, night.tables(), data_time=_at(14))
    assert held == _held(await asyncio.to_thread(_read, root, scratch, fresh.written[0])) == night.truth
    # the same through the writer's own merges: the bundles it combined, then the singles after the last one
    held = _held(await asyncio.to_thread(_read, root, spec, records[0].written[0]))
    bundles = [entry for record in records for entry in record.written if entry["kind"] == "b1"]
    assert bundles
    for bundle in bundles:
        _apply(held, await asyncio.to_thread(_read, root, spec, bundle))
    for record in records[int(bundles[-1]["to"]) + 1 :]:
        _apply(held, await asyncio.to_thread(_read, root, spec, record.written[0]))
    assert held == night.truth
    # and a full the writer rebuilt by merge, a version at a time on a second night of the same seed
    merged = _spec("merged", full_share=1e-9)
    again = _Night(seed)
    rebuilt = await _night(writer, merged, again, 14)
    last = [entry for entry in rebuilt[-1].written if entry["kind"] == "full"]
    assert len(last) == 1
    assert _held(await asyncio.to_thread(_read, root, merged, last[0])) == again.truth == night.truth


async def test_bundles_equal_their_singles_merged(writer: FileSetWriter, root: Path) -> None:
    """every bundle holds its group's singles combined, markers kept; a second-level bundle its first-level ones'."""
    spec = _spec("bundles", fan_out=3, levels=2, full_share=1e9)
    records = await _night(writer, spec, _Night(7), 18)
    written = [entry for record in records for entry in record.written]
    singles = {(entry["from"], entry["to"]): entry for entry in written if entry["kind"] == "d"}
    firsts = [entry for entry in written if entry["kind"] == "b1"]
    seconds = [entry for entry in written if entry["kind"] == "b2"]
    assert len(firsts) == 6
    assert len(seconds) == 2
    order = sorted(singles, key=lambda span: int(span[0]))
    for bundle, below in [(entry, "d") for entry in firsts] + [(entry, "b1") for entry in seconds]:
        pool = singles if below == "d" else {(entry["from"], entry["to"]): entry for entry in firsts}
        group = [
            pool[span]
            for span in sorted(pool, key=lambda span: int(span[0]))
            if int(bundle["from"]) <= int(span[0]) and int(span[1]) <= int(bundle["to"])
        ]
        assert len(group) == 3
        assert group[0]["from"] == bundle["from"] and group[-1]["to"] == bundle["to"]
        expected = _combine([await asyncio.to_thread(_read, root, spec, entry) for entry in group])
        got = {name: _keyed(rows, name) for name, rows in (await asyncio.to_thread(_read, root, spec, bundle)).items()}
        assert got == expected
    assert order[0] == ("0", "1")


async def test_a_full_lands_at_its_share_of_the_last_full_and_not_before(writer: FileSetWriter, root: Path) -> None:
    """a new full exactly when the singles since the last full reach half its bytes; merged, it equals the truth."""
    spec = _spec("threshold", fan_out=4)
    night = _Night(11, races=20, counties=20)
    records = await _night(writer, spec, night, 40)
    full_bytes = int(records[0].written[0]["bytes"])
    since = 0
    merged = 0
    for record in records[1:]:
        (delta,) = [entry for entry in record.written if entry["kind"] == "d"]
        since += int(delta["bytes"])
        fulls = [entry for entry in record.written if entry["kind"] == "full"]
        if since >= 0.5 * full_bytes:
            assert len(fulls) == 1, f"version {record.version}: {since} bytes since a {full_bytes}-byte full"
            assert record.live["files"] == [fulls[0]]
            full_bytes, since = int(fulls[0]["bytes"]), 0
            merged += 1
        else:
            assert not fulls, f"version {record.version}: a full at {since} of {full_bytes} bytes"
            assert record.live["files"][0]["kind"] == "full"
    assert merged >= 2
    last_full = [entry for record in records for entry in record.written if entry["kind"] == "full"][-1]
    live = await writer.live(spec.set_name, spec.cut)
    assert live is not None
    held = _held(await asyncio.to_thread(_read, root, spec, last_full))
    for entry in live["files"][1:]:
        if entry["kind"] == "d":
            _apply(held, await asyncio.to_thread(_read, root, spec, entry))
    assert held == night.truth


async def test_two_writers_of_one_version_leave_one_copy(tmp_path: Path, root: Path) -> None:
    """two replicas writing the same version side by side, then again: one file a name, one record, both answered
    with it, and no temporary file left."""
    workers = ProcessWorkers(workers=2, name="test file sets twice")
    first = FileSetWriter(root, workers=workers, handoff=SharedArrowStore(tmp_path / "shm-a", max_bytes=1 << 30))
    second = FileSetWriter(root, workers=workers, handoff=SharedArrowStore(tmp_path / "shm-b", max_bytes=1 << 30))
    try:
        spec = _spec("twice", fan_out=2, full_share=1e9)
        night = _Night(5)
        tables = night.tables()
        made = await asyncio.gather(
            first.write_full(spec, 0, tables, data_time=_at(0)), second.write_full(spec, 0, tables, data_time=_at(0))
        )
        assert made[0] == made[1]
        for version in (1, 2):
            rows, deletes = night.step()
            answers = await asyncio.gather(
                first.write_version(spec, version, rows, deletes, data_time=_at(version)),
                second.write_version(spec, version, rows, deletes, data_time=_at(version)),
            )
            again = await first.write_version(spec, version, rows, deletes, data_time=_at(version))
            assert answers[0] == answers[1] == again
    finally:
        await workers.close()
    files = sorted(str(path.relative_to(_files(root, spec))) for path in _files(root, spec).rglob("*"))
    assert [name for name in files if name.endswith(".partial") or "/." in f"/{name}"] == []
    assert sorted(name for name in files if name.endswith(".arrow")) == [
        "b1/0-2.arrow",
        "d/0-1.arrow",
        "d/1-2.arrow",
        "full/0-0.arrow",
    ]
    assert sorted(name for name in files if name.endswith(".json")) == [
        "live.json",
        "versions/0.json",
        "versions/1.json",
        "versions/2.json",
    ]


async def test_a_write_says_whether_it_wrote_the_record_or_found_it_already_there(writer: FileSetWriter) -> None:
    """Flips if a write that found its version's record already written (another replica finished exactly that
    version first) answers as one that wrote it, so its caller counts a file it did not write as written (owner's
    ruling 2026-12-04): for a full, a delta and a first view; or if the flag changes the record's equality, or a record
    read back claims either."""
    spec = _spec("existed")
    night = _Night(4)
    tables = night.tables()
    full = await writer.write_full(spec, 0, tables, data_time=_at(0))
    assert full.already_existed is False
    full_again = await writer.write_full(spec, 0, tables, data_time=_at(0))
    assert full_again.already_existed is True
    assert full_again == full, "the flag describes the call, not the record"
    rows, deletes = night.step()
    delta = await writer.write_version(spec, 1, rows, deletes, data_time=_at(1))
    assert delta.already_existed is False
    delta_again = await writer.write_version(spec, 1, rows, deletes, data_time=_at(1))
    assert delta_again.already_existed is True
    assert delta_again == delta
    first = await writer.write_first(spec, 1, {"view": pa.table({"n": [1, 2]})})
    assert first.already_existed is False
    first_again = await writer.write_first(spec, 1, {"view": pa.table({"n": [1, 2]})})
    assert first_again.already_existed is True
    assert first_again == first
    read_back = await writer.record(spec.set_name, spec.cut, 1)
    assert read_back is not None and read_back.already_existed is False and read_back == first


def test_a_write_that_loses_the_race_to_its_record_says_it_found_it(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a writer that read no record, wrote its files, then found another writer's record under the version's
    name as it went to write its own (the replicas' race, past the early check), answers as one that wrote it: a full
    and a delta, the jobs run in this process. The other writer's record lands while this one gzips its files, after
    its early check read no record and before it writes its own."""
    won = _spec("race-won")
    plans = won.plans()
    won_dir = _files(root, won)
    as_the_pool(write_file_set_full_job, str(root), won.set_name, won.cut, 0, file_set_time(_at(0)), plans, (), None)
    as_the_pool(
        write_file_set_version_job,
        str(root),
        won.set_name,
        won.cut,
        1,
        file_set_time(_at(1)),
        plans,
        (),
        won.fan_out,
        won.levels,
        won.full_share,
        None,
    )
    # the other writer's record, landed under the version's name the first time this writer gzips a file: past its
    # early check, before its record (the gzip is made between the two, for every file a job saves)
    landing: dict[Path, bytes] = {}

    class _RecordLandsWhileGzipping:
        @staticmethod
        def compress(data: Any, *args: Any, **kwargs: Any) -> bytes:
            for path, record in list(landing.items()):
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(record)
                del landing[path]
            return gzip.compress(data, *args, **kwargs)

    monkeypatch.setattr(file_set_files, "gzip", _RecordLandsWhileGzipping())
    # a full: the other writer's record lands, no live chain yet (it died before moving live)
    lost_full = _spec("race-lost-full")
    landed_full = _files(root, lost_full) / "versions" / "0.json"
    assert not landed_full.exists()
    landing[landed_full] = (won_dir / "versions" / "0.json").read_bytes()
    answer = json.loads(
        as_the_pool(
            write_file_set_full_job,
            str(root),
            lost_full.set_name,
            lost_full.cut,
            0,
            file_set_time(_at(0)),
            plans,
            (),
            None,
        )
    )
    assert answer["already_existed"] is True
    assert FileSetVersion.decode(json.dumps(answer)).already_existed is True
    # a delta: live at 0 when read, the other writer's record for 1 landing before this one's
    lost_delta = _spec("race-lost-delta")
    as_the_pool(
        write_file_set_full_job,
        str(root),
        lost_delta.set_name,
        lost_delta.cut,
        0,
        file_set_time(_at(0)),
        plans,
        (),
        None,
    )
    landed_delta = _files(root, lost_delta) / "versions" / "1.json"
    assert not landed_delta.exists()
    landing[landed_delta] = (won_dir / "versions" / "1.json").read_bytes()
    answer = json.loads(
        as_the_pool(
            write_file_set_version_job,
            str(root),
            lost_delta.set_name,
            lost_delta.cut,
            1,
            file_set_time(_at(1)),
            plans,
            (),
            lost_delta.fan_out,
            lost_delta.levels,
            lost_delta.full_share,
            None,
        )
    )
    assert answer["already_existed"] is True
    assert not landing, "the other writer's record never landed"
    # the winner's own answers (no record there before) said it wrote
    raw = as_the_pool(
        write_file_set_full_job, str(root), "race-fresh", won.cut, 0, file_set_time(_at(0)), plans, (), None
    )
    assert "already_existed" not in json.loads(raw)
    assert FileSetVersion.decode(raw).already_existed is False


async def test_the_stored_record_never_carries_the_calls_answer(writer: FileSetWriter, root: Path) -> None:
    """Flips if whether a call found its record already there is persisted: a set every version of which was written
    twice (the second write finding the first's record) holds records and a ``live.json`` byte-identical to a set
    written once, and none names the flag."""
    once, twice = _spec("stored-once"), _spec("stored-twice")
    night = _Night(6)
    tables = night.tables()
    await writer.write_full(once, 0, tables, data_time=_at(0))
    await writer.write_full(twice, 0, tables, data_time=_at(0))
    assert (await writer.write_full(twice, 0, tables, data_time=_at(0))).already_existed is True
    for version in (1, 2):
        rows, deletes = night.step()
        await writer.write_version(once, version, rows, deletes, data_time=_at(version))
        await writer.write_version(twice, version, rows, deletes, data_time=_at(version))
        found = await writer.write_version(twice, version, rows, deletes, data_time=_at(version))
        assert found.already_existed is True
    for name in ("versions/0.json", "versions/1.json", "versions/2.json", "live.json"):
        stored = await asyncio.to_thread((_files(root, twice) / name).read_bytes)
        assert stored == await asyncio.to_thread((_files(root, once) / name).read_bytes), name
        assert b"already_existed" not in stored, name


def test_a_caller_that_ignores_the_flag_is_unaffected() -> None:
    """Flips if a record built or decoded without the flag stops loading, reads as found rather than written, or no
    longer equals the same record answered as found."""
    live: dict[str, Any] = {"version": "3", "files": []}
    body = {"version": "3", "previous": "2", "written": [], "live": live}
    built = FileSetVersion(version=3, previous=2, written=(), live=live)
    decoded = FileSetVersion.decode(json.dumps(body))
    found = FileSetVersion.decode(json.dumps({**body, "already_existed": True}))
    assert built.already_existed is False and decoded.already_existed is False and found.already_existed is True
    assert built == decoded == found


async def test_a_write_says_its_written_totals_and_its_first_view(writer: FileSetWriter, root: Path) -> None:
    """Flips if a write's answer stops saying the total bytes and gzip bytes of the files its record names (a full, a
    delta, a first view: its version's files and its own), so a caller tallying a write walks ``written`` again; or if
    the totals reach a stored record or ``live.json``; or if a record read back (no totals in it) decodes other ones;
    or if the first view's entry is not the one its write added."""
    spec = _spec("totals")
    night = _Night(4)
    full = await writer.write_full(spec, 0, night.tables(), data_time=_at(0))
    rows, deletes = night.step()
    delta = await writer.write_version(spec, 1, rows, deletes, data_time=_at(1))
    first = await writer.write_first(spec, 1, {"view": pa.table({"n": [1, 2]})})
    for record in (full, delta, first):
        assert record.written_bytes == sum(int(entry["bytes"]) for entry in record.written) > 0
        assert record.written_gzip_bytes == sum(int(entry["gzip_bytes"]) for entry in record.written) > 0
    assert full.first_view is None and delta.first_view is None
    assert first.first_view is not None and first.first_view["kind"] == "first"
    assert first.written_bytes == delta.written_bytes + int(first.first_view["bytes"])
    for name in ("versions/0.json", "versions/1.json", "live.json"):
        stored = await asyncio.to_thread((_files(root, spec) / name).read_bytes)
        assert b"written_bytes" not in stored and b"written_gzip_bytes" not in stored, name
    read_back = await writer.record(spec.set_name, spec.cut, 1)
    assert read_back is not None
    assert (read_back.written_bytes, read_back.written_gzip_bytes) == (first.written_bytes, first.written_gzip_bytes)


def test_a_record_without_its_totals_still_decodes_and_sums_them() -> None:
    """Flips if a record or answer from before the totals (no ``written_bytes``, an entry with no ``gzip_bytes``)
    stops loading or decodes totals other than its entries' sums; if an answer's own totals are not the ones taken; or
    if the totals change a record's equality."""
    live: dict[str, Any] = {"version": "3", "files": []}
    written = [
        {"kind": "d", "from": 3, "to": 3, "name": "d/3-3.arrow", "bytes": 100, "gzip_bytes": 40},
        {"kind": "full", "from": 0, "to": 3, "name": "full/0-3.arrow", "bytes": 7},
    ]
    body = {"version": "3", "previous": "2", "written": written, "live": live}
    old = FileSetVersion.decode(json.dumps(body))
    assert (old.written_bytes, old.written_gzip_bytes) == (107, 40)
    said = FileSetVersion.decode(json.dumps({**body, "written_bytes": 1, "written_gzip_bytes": 2}))
    assert (said.written_bytes, said.written_gzip_bytes) == (1, 2)
    assert old == said == FileSetVersion(version=3, previous=2, written=tuple(written), live=live)
    assert old.first_view is None


async def test_nothing_is_deleted_when_a_newer_full_lands(writer: FileSetWriter, root: Path) -> None:
    """every file any version wrote is still there after newer fulls; the live chain names the newest full and only
    what follows it; each older version's record still names the files it wrote."""
    spec = _spec("kept", fan_out=3)
    records = await _night(writer, spec, _Night(3, races=12, counties=12), 30)
    fulls = [entry for record in records for entry in record.written if entry["kind"] == "full"]
    assert len(fulls) >= 3
    for record in records:
        assert await writer.record(spec.set_name, spec.cut, record.version) == record
        for entry in record.written:
            assert (_files(root, spec) / entry["name"]).is_file()
    live = await writer.live(spec.set_name, spec.cut)
    assert live is not None
    newest = fulls[-1]
    assert live["files"][0] == newest
    assert [entry for entry in live["files"] if entry["kind"] == "full"] == [newest]
    assert all(int(entry["from"]) >= int(newest["to"]) for entry in live["files"])
    assert live["version"] == str(records[-1].version)


async def test_the_bytes_are_the_browsers_format(writer: FileSetWriter, root: Path) -> None:
    """one plain (uncompressed) IPC stream per table laid end to end, in name order, each naming its table under
    ``table`` and nothing else; deltas carry a non-null ``_deleted`` and only the tables they change; a full carries
    every table and never the column; ``most_recent_ind`` is never written."""
    spec = _spec("format", fan_out=2, full_share=1e9)
    night = _Night(9)
    full = await writer.write_full(spec, 0, night.tables(), data_time=_at(0))
    rows, deletes = night.step()
    only_counts = await writer.write_version(spec, 1, {"counts": rows["counts"]}, {}, data_time=_at(1))
    both = await writer.write_version(spec, 2, *night.step(), data_time=_at(2))

    def streams(entry: Any) -> list[tuple[pa.Table, bytes]]:
        whole = (_files(root, spec) / entry["name"]).read_bytes()
        reader = pa.BufferReader(whole)
        found = []
        while reader.tell() < len(whole):
            start = reader.tell()
            table = pa_ipc.open_stream(reader).read_all()
            found.append((table, whole[start : reader.tell()]))
        return found

    def plain(table: pa.Table) -> bytes:
        sink = pa.BufferOutputStream()
        with pa_ipc.new_stream(sink, table.schema) as stream:
            stream.write_table(table)
        return bytes(sink.getvalue().to_pybytes())

    cases = [(full.written[0], ["counts", "snaps"], False)]
    cases.append((only_counts.written[0], ["counts"], True))
    cases += [(entry, ["counts", "snaps"], True) for entry in both.written]
    for entry, names, is_delta in cases:
        found = await asyncio.to_thread(streams, entry)
        assert [table.schema.metadata for table, _ in found] == [{b"table": name.encode()} for name in names]
        for (table, raw), name in zip(found, names, strict=True):
            assert raw == plain(table), "a stream is plain IPC, nothing compressed inside"
            assert "most_recent_ind" not in table.column_names
            declared = _TABLES[name].schema.names
            if is_delta:
                assert table.column_names == [*declared, "_deleted"]
                assert table.schema.field("_deleted").type == pa.bool_()
                assert table.column("_deleted").null_count == 0
            else:
                assert table.column_names == declared
    assert [entry["kind"] for entry in both.written] == ["d", "b1"]


def test_a_live_chain_takes_the_sdk_files_block_shape() -> None:
    """``{version, files: [{kind, from, to, path}]}`` with nothing else, ``from`` equal to ``to`` for a full."""
    live = {
        "version": "12",
        "files": [
            {"kind": "full", "from": "10", "to": "10", "name": "full/10-10.arrow", "bytes": 9},
            {"kind": "d", "from": "10", "to": "11", "name": "d/10-11.arrow", "bytes": 3},
            {"kind": "d", "from": "11", "to": "12", "name": "d/11-12.arrow", "bytes": 3},
        ],
    }
    assert live_files(live, "/api/v1/rest/enr/acme/TX/reports/overview/files") == {
        "version": "12",
        "files": [
            {
                "kind": "full",
                "from": "10",
                "to": "10",
                "path": "/api/v1/rest/enr/acme/TX/reports/overview/files/full/10-10",
            },
            {"kind": "d", "from": "10", "to": "11", "path": "/api/v1/rest/enr/acme/TX/reports/overview/files/d/10-11"},
            {"kind": "d", "from": "11", "to": "12", "path": "/api/v1/rest/enr/acme/TX/reports/overview/files/d/11-12"},
        ],
    }


async def test_a_delta_before_any_full_or_out_of_order_is_refused(writer: FileSetWriter) -> None:
    """no full, no deltas; a version at or below the live one, not yet written, is refused."""
    spec = _spec("refused")
    night = _Night(4)
    with pytest.raises(LookupError):
        await writer.write_version(spec, 1, *night.step(), data_time=_at(1))
    await writer.write_full(spec, 5, night.tables(), data_time=_at(5))
    with pytest.raises(ValueError, match="not after"):
        await writer.write_version(spec, 3, *night.step(), data_time=_at(3))


async def test_a_version_not_after_the_live_one_is_refused_as_overtaken_with_its_facts(writer: FileSetWriter) -> None:
    """Flips if a full's or a delta's write at or below the live version is refused as a plain ``ValueError`` (a
    caller cannot tell "another writer got there first" from any other refusal but by the text), if it loses the
    versions offered and live on its way back from the worker, or if it stops being a ``ValueError``."""
    spec = _spec("overtaken")
    night = _Night(7)
    await writer.write_full(spec, 5, night.tables(), data_time=_at(5))
    with pytest.raises(VersionOvertakenError) as delta:
        await writer.write_version(spec, 3, *night.step(), data_time=_at(3))
    with pytest.raises(VersionOvertakenError) as full:
        await writer.write_full(spec, 4, night.tables(), data_time=_at(4))
    for refused, offered in ((delta.value, 3), (full.value, 4)):
        assert isinstance(refused, ValueError)
        assert (refused.set_name, refused.cut, refused.version, refused.live) == ("overtaken", "TX", offered, 5)
        assert str(refused) == f"file set overtaken/TX: version {offered} is not after the live 5"


def test_another_refusal_of_the_same_writes_is_not_overtaken(root: Path) -> None:
    """Flips if a refusal that is not "a newer version is live" is raised as :class:`VersionOvertakenError` (a caller
    catching it would hand a broken write to the index as another writer's): a delta clearing prefixes of a table it
    names no change to, and a full of a set whose name is not well formed, stay plain ``ValueError``."""
    spec = _spec("not-overtaken")
    stamp = file_set_time(_at(0))
    as_the_pool(write_file_set_full_job, str(root), spec.set_name, spec.cut, 0, stamp, spec.plans(), (), None)
    with pytest.raises(ValueError, match="which no change names") as cleared:
        # positionally, as the pool sends them: lent, start, reached, then the clears
        as_the_pool(
            write_file_set_version_job,
            *(str(root), spec.set_name, spec.cut, 1, stamp, spec.plans(), (), 10, 2, 0.5, None),
            *((), None, None, (("counts", ()),)),
        )
    with pytest.raises(ValueError, match="segments") as named:
        as_the_pool(write_file_set_full_job, str(root), "a/b/c/d/e", spec.cut, 6, stamp, spec.plans(), (), None)
    for refused in (cleared.value, named.value):
        assert not isinstance(refused, VersionOvertakenError), refused


def test_an_overtaken_refusal_round_trips_a_pickle_whole() -> None:
    """Flips if the error cannot cross a worker as itself with its facts (the pool's result thread rebuilds it)."""
    error = VersionOvertakenError("a", "TX", 3, 5)
    again = pickle.loads(pickle.dumps(error))
    assert type(again) is VersionOvertakenError
    assert (again.set_name, again.cut, again.version, again.live, again.args) == ("a", "TX", 3, 5, error.args)


async def test_a_key_both_deleted_and_written_in_one_version_ends_written(writer: FileSetWriter, root: Path) -> None:
    """Flips if a version that deletes a key and writes it is refused, or leaves the key deleted: a version applies its
    clears, then its deletes, then its upserts, so the key ends written with the version's row, its delta holding no
    marker for it; a key only deleted still goes. The same through a full the writer rebuilds by merge."""
    for spec in (_spec("deleted-and-written", full_share=1e9), _spec("deleted-and-written-merged", full_share=1e-9)):
        night = _Night(6)
        first = await writer.write_full(spec, 0, night.tables(), data_time=_at(0))
        both, only = ("r00", 1), ("r01", 2)
        row = {"race_id": "r00", "county": 1, "votes": 99, "pct": 0.5, "name": "again"}
        record = await writer.write_version(
            spec,
            1,
            {"counts": _table({both: row}, _COUNTS)},
            {"counts": _keys_table([both, only], "counts")},
            data_time=_at(1),
        )
        (delta,) = [entry for entry in record.written if entry["kind"] == "d"]
        markers = _keyed((await asyncio.to_thread(_read, root, spec, delta))["counts"], "counts")
        assert markers[both]["_deleted"] is False and markers[only]["_deleted"] is True
        held = _held(await asyncio.to_thread(_read, root, spec, first.written[0]))
        _apply(held, await asyncio.to_thread(_read, root, spec, delta))
        assert held["counts"][both] == row
        assert only not in held["counts"]
        fulls = [entry for entry in record.written if entry["kind"] == "full"]
        if spec.full_share < 1:
            (full,) = fulls
            assert _held(await asyncio.to_thread(_read, root, spec, full)) == held
        else:
            assert not fulls


def _measured(cost: JobCost | None) -> None:
    """a cost a worker job that did work reports: CPU above zero, its memory measured with bytes, or said not measured
    with none (never 0 bytes for "not measured")."""
    assert cost is not None
    assert cost.cpu_seconds > 0 and cost.wall_seconds > 0, cost
    if cost.memory is MemoryMeasure.NOT_MEASURED:
        assert cost.start_bytes is None and cost.peak_bytes is None, cost
    else:
        assert cost.peak_bytes is not None and cost.peak_bytes > 0 and cost.added_bytes is not None, cost


async def test_each_write_answers_its_jobs_cost_and_a_refused_write_carries_it_on_its_error(
    writer: FileSetWriter,
) -> None:
    """Flips if a write's record does not carry the one worker job that wrote it, measured in the worker (CPU above
    zero, memory measured or said not measured, never 0 bytes), so a caller cannot account for its write stage; if a
    record read back claims a job; if the cost changes the record's equality; or if a write its job refused loses that
    job's cost (``job_cost``)."""
    spec = _spec("costed")
    night = _Night(5)
    with pytest.raises(LookupError) as refused:
        await writer.write_version(spec, 1, *night.step(), data_time=_at(1))
    _measured(job_cost(refused.value))
    full = await writer.write_full(spec, 0, night.tables(), data_time=_at(0))
    assert len(full.costs) == 1
    _measured(full.costs[0])
    delta = await writer.write_version(spec, 1, *night.step(), data_time=_at(1))
    assert len(delta.costs) == 1
    _measured(delta.costs[0])
    first = await writer.write_first(spec, 1, {"view": pa.table({"n": [1, 2]})})
    assert len(first.costs) == 1
    _measured(first.costs[0])
    again = await writer.record(spec.set_name, spec.cut, 1)
    assert again is not None and again.costs == ()
    assert again == first, "the cost is not part of the record"


def _gzip_of(root: Path, spec: FileSetSpec, entry: Any) -> Path:
    return file_set_gzip_path(root, spec.set_name, spec.cut, entry["kind"], entry["from"], entry["to"])


async def test_every_file_has_its_gzip_beside_it(writer: FileSetWriter, root: Path) -> None:
    """every full, delta and bundle any version wrote has ``<name>.gz`` beside it, whose un-gzipped bytes are the
    plain file's exactly, with no timestamp in its header; each entry, written and live, counts the gzip's bytes."""
    bundled = _spec("gzipped", fan_out=2, levels=2, full_share=1e9)
    rebuilt = FileSetSpec(set_name="gzipped", cut="CA", tables=_TABLES, full_share=1e-9)
    runs = [
        (bundled, await _night(writer, bundled, _Night(3), 8)),
        (rebuilt, await _night(writer, rebuilt, _Night(4), 3)),
    ]
    assert {entry["kind"] for _, records in runs for record in records for entry in record.written} == {
        "full",
        "d",
        "b1",
        "b2",
    }
    assert sum(entry["kind"] == "full" for record in runs[1][1] for entry in record.written) == 4
    for spec, records in runs:
        await _gzips_match(writer, root, spec, records)


async def _gzips_match(writer: FileSetWriter, root: Path, spec: FileSetSpec, records: list[FileSetVersion]) -> None:
    written = [entry for record in records for entry in record.written]
    for entry in [*written, *(entry for record in records for entry in record.live["files"])]:
        plain = _files(root, spec) / entry["name"]
        stored = _gzip_of(root, spec, entry)
        assert stored == plain.parent / f"{plain.name}.gz"
        packed = await asyncio.to_thread(stored.read_bytes)
        assert packed[4:8] == b"\x00\x00\x00\x00", "no timestamp in the gzip header"
        assert (
            hashlib.sha256(gzip.decompress(packed)).digest()
            == hashlib.sha256(await asyncio.to_thread(plain.read_bytes)).digest()
        )
        assert entry["gzip_bytes"] == len(packed)
    live = await writer.live(spec.set_name, spec.cut)
    assert live is not None
    assert all(entry["gzip_bytes"] == _gzip_of(root, spec, entry).stat().st_size for entry in live["files"])
    # the browser's block is unchanged by it
    assert {key for file in live_files(live, "/x")["files"] for key in file} == {"kind", "from", "to", "path"}


async def test_a_gzip_is_the_same_bytes_from_every_writer(tmp_path: Path, root: Path) -> None:
    """two writers of one version side by side leave one gzip a file and no temporary name; the same version written
    from scratch elsewhere gzips to the same bytes, so whichever replica wrote it, the edge serves one copy."""
    workers = ProcessWorkers(workers=2, name="test file set gzips")
    first = FileSetWriter(root, workers=workers, handoff=SharedArrowStore(tmp_path / "shm-a", max_bytes=1 << 30))
    second = FileSetWriter(root, workers=workers, handoff=SharedArrowStore(tmp_path / "shm-b", max_bytes=1 << 30))
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    third = FileSetWriter(elsewhere, workers=workers, handoff=SharedArrowStore(tmp_path / "shm-c", max_bytes=1 << 30))
    try:
        spec = _spec("gzip-twice", fan_out=2, full_share=1e9)
        night = _Night(5)
        tables = night.tables()
        await asyncio.gather(
            first.write_full(spec, 0, tables, data_time=_at(0)),
            second.write_full(spec, 0, tables, data_time=_at(0)),
            third.write_full(spec, 0, tables, data_time=_at(0)),
        )
        for version in (1, 2):
            rows, deletes = night.step()
            await asyncio.gather(
                first.write_version(spec, version, rows, deletes, data_time=_at(version)),
                second.write_version(spec, version, rows, deletes, data_time=_at(version)),
                third.write_version(spec, version, rows, deletes, data_time=_at(version)),
            )
    finally:
        await workers.close()
    files = sorted(str(path.relative_to(_files(root, spec))) for path in _files(root, spec).rglob("*"))
    assert [name for name in files if name.endswith(".partial") or "/." in f"/{name}"] == []
    gzips = sorted(name for name in files if name.endswith(".gz"))
    assert gzips == [
        "b1/0-2.arrow.gz",
        "d/0-1.arrow.gz",
        "d/1-2.arrow.gz",
        "full/0-0.arrow.gz",
        "versions/0.json.gz",
        "versions/1.json.gz",
        "versions/2.json.gz",
    ]
    for name in gzips:
        assert await asyncio.to_thread((_files(root, spec) / name).read_bytes) == await asyncio.to_thread(
            (_files(elsewhere, spec) / name).read_bytes
        )


async def test_a_record_without_gzips_still_loads_and_the_next_version_builds_on_it(
    writer: FileSetWriter, root: Path
) -> None:
    """a cut written before gzips were stored (no ``.gz`` beside its files, no ``gzip_bytes`` in its records) still
    loads, and the next version writes its own files with their gzips; the old files are left as they are."""
    spec = _spec("older", fan_out=2, full_share=1e9)
    night = _Night(6)
    await _night(writer, spec, night, 1)
    directory = _files(root, spec)
    for stored in directory.rglob("*.gz"):
        stored.unlink()
    for record in [*directory.glob("versions/*.json"), directory / "live.json"]:
        body = json.loads(await asyncio.to_thread(record.read_bytes))
        for entry in [*body.get("written", []), *body["live"]["files"]]:
            entry.pop("gzip_bytes", None)
        record.write_text(json.dumps(body, sort_keys=True))
    old = await writer.record(spec.set_name, spec.cut, 1)
    assert old is not None
    assert all("gzip_bytes" not in entry for entry in old.written)
    newer = await writer.write_version(spec, 2, *night.step(), data_time=_at(2))
    assert [entry["kind"] for entry in newer.written] == ["d", "b1"]
    for entry in newer.written:
        assert _gzip_of(root, spec, entry).is_file()
        assert entry["gzip_bytes"] == _gzip_of(root, spec, entry).stat().st_size
    assert not (directory / "full" / "0-0.arrow.gz").exists()
    assert "gzip_bytes" not in newer.live["files"][0]


@pytest.mark.parametrize(
    ("set_name", "cut", "kind", "start", "end"),
    [
        ("..", "TX", "d", 0, 1),
        ("a/../b", "TX", "d", 0, 1),
        ("set", "../TX", "d", 0, 1),
        ("set", "", "d", 0, 1),
        ("set", "TX", "..", 0, 1),
        ("set", "TX", "versions", 0, 1),
        ("set", "TX", "d/../full", 0, 1),
        ("set", "TX", "d", "0/../1", 1),
        ("set", "TX", "d", 0, "../../x"),
        ("set", "TX", "d", -1, 1),
        ("set", "TX", "d", "", 1),
        ("set", "TX", "d", "1.5", 2),
    ],
)
def test_a_gzip_path_refuses_names_that_could_leave_its_directory(
    root: Path, set_name: str, cut: str, kind: str, start: int | str, end: int | str
) -> None:
    """a set, cut, kind or version that is not plain is refused, never joined into a path."""
    with pytest.raises(ValueError):
        file_set_gzip_path(root, set_name, cut, kind, start, end)


def test_a_gzip_path_names_the_stored_gzip(root: Path) -> None:
    """``<root>/.file-sets/<set>/<cut>/<kind>/<from>-<to>.arrow.gz``, versions given as numbers or as a record's
    strings alike."""
    expected = root / ".file-sets" / "overview" / "TX" / "b1" / "10-20.arrow.gz"
    assert file_set_gzip_path(root, "overview", "TX", "b1", 10, 20) == expected
    assert file_set_gzip_path(root, "overview", "TX", "b1", "10", "20") == expected


def test_a_gzip_path_names_a_first_views_gzip(root: Path) -> None:
    """a ``first`` file's gzip is named like every other kind's: ``first/<v>-<v>.arrow.gz``."""
    expected = root / ".file-sets" / "overview" / "TX" / "first" / "7-7.arrow.gz"
    assert file_set_gzip_path(root, "overview", "TX", "first", 7, "7") == expected


def _nested_tables(root: Path, set_name: str, entry: Any) -> dict[str, Rows]:
    """a file's rows, read from where the set's name puts it."""
    whole = (file_set_dir(root, set_name, "TX") / entry["name"]).read_bytes()
    reader = pa.BufferReader(whole)
    tables = {}
    while reader.tell() < len(whole):
        table = pa_ipc.open_stream(reader).read_all()
        name = table.schema.metadata[b"table"].decode()
        tables[name] = _keyed(table, name)
    return tables


def test_a_set_name_is_a_path_of_plain_segments_nested_under_a_marker(root: Path) -> None:
    """a set's name is one to four segments, each one plain name; the first segment is a directory under
    ``.file-sets/`` as a one-segment name's always was, and each further one sits under a ``.sets`` directory, a name
    no cut can take."""
    assert file_set_dir(root, "overview", "TX") == root / ".file-sets" / "overview" / "TX"
    assert file_set_dir(root, "cat/s1/r", "TX") == root / ".file-sets" / "cat" / ".sets" / "s1" / ".sets" / "r" / "TX"
    deepest = root / ".file-sets" / "a" / ".sets" / "b-1" / ".sets" / "C_2" / ".sets" / "d" / "whole"
    assert file_set_dir(root, "a/b-1/C_2/d", "whole") == deepest
    assert FileSetSpec(set_name="cat/s1/r", cut="TX", tables=_TABLES).set_name == "cat/s1/r"
    expected = root / ".file-sets" / "cat" / ".sets" / "s1" / ".sets" / "r" / "TX" / "b1" / "10-20.arrow.gz"
    assert file_set_gzip_path(root, "cat/s1/r", "TX", "b1", 10, "20") == expected


_BAD_SET_NAMES = [
    "",
    "/",
    "/a",
    "a/",
    "/a/b",
    "a/b/",
    "a//b",
    "a/./b",
    "a/../b",
    "./a",
    "a/.",
    "..",
    ".",
    "a/..",
    "a b/c",
    "a/b c",
    "a\\b",
    "a/b\\c",
    "a/b\n",
    "a\n/b",
    "a\n",
    "a/é",
    "a/b:c",
    "a/*",
    "a/.sets/b",
    ".sets/a",
    "a/b/c/d/e",
    "a/b/c/d/e/f/g/h",
]


@pytest.mark.parametrize("set_name", _BAD_SET_NAMES)
async def test_a_set_name_that_is_not_a_short_path_of_plain_segments_is_refused(
    writer: FileSetWriter, root: Path, set_name: str
) -> None:
    """an empty, ``.`` or ``..`` segment, one holding ``/``, ``\\``, a space or any character but letters, digits,
    ``-`` and ``_``, a leading, trailing or doubled slash, and more than four segments: refused by every call that
    takes a set's name, before any path is joined."""
    with pytest.raises(ValueError):
        file_set_dir(root, set_name, "TX")
    with pytest.raises(ValueError):
        file_set_gzip_path(root, set_name, "TX", "d", 0, 1)
    with pytest.raises(ValueError):
        FileSetSpec(set_name=set_name, cut="TX", tables=_TABLES)
    with pytest.raises(ValueError):
        await writer.record(set_name, "TX", 0)
    with pytest.raises(ValueError):
        await writer.live(set_name, "TX")
    with pytest.raises(ValueError):
        await writer.record_at(set_name, "TX", _at(0))
    assert not (root / ".file-sets").exists()


@pytest.mark.parametrize("cut", ["", ".", "..", "a/b", "TX\n", "T X", "TX\\", ".sets"])
def test_a_cut_stays_one_plain_name(root: Path, cut: str) -> None:
    """a cut is one name of letters, digits, ``-`` and ``_``, nothing after it, not even a newline."""
    with pytest.raises(ValueError):
        file_set_dir(root, "cat/s1/r", cut)
    with pytest.raises(ValueError):
        file_set_dir(root, "overview", cut)


def test_no_set_and_cut_directory_lies_inside_or_on_another() -> None:
    """every set name of one to four segments over two letters, with every cut of those letters and ``TX``: no two
    directories are the same and none is inside another, so a name's last segment is never a shorter name's cut
    (``a/b`` cut ``TX`` against ``a`` cut ``b``) nor a cut's kind directory (``a/b`` cut ``d`` against ``a`` cut ``b``'s
    ``d/``)."""
    letters = ("a", "b", "d")
    names = ["/".join(parts) for depth in range(1, 5) for parts in itertools.product(letters, repeat=depth)]
    root = Path("/v")
    directories = [file_set_dir(root, name, cut) for name in names for cut in (*letters, "TX")]
    held = set(directories)
    assert len(held) == len(directories)
    for directory in directories:
        assert not held & set(directory.parents), directory


async def test_two_sets_of_one_report_never_share_files_records_or_chains(writer: FileSetWriter, root: Path) -> None:
    """``cat/s1/r`` and ``cat/s2/r``, one report in two sets with different data: two directories, neither in the
    other; each set's records, live chain, first view and time lookup are its own."""
    one, two = _spec("cat/s1/r", full_share=1e9), _spec("cat/s2/r", full_share=1e9)
    night_one, night_two = _Night(1), _Night(2, races=3)
    first_one = await writer.write_full(one, 0, night_one.tables(), data_time=_at(0))
    first_two = await writer.write_full(two, 0, night_two.tables(), data_time=_at(0))
    truth_one = {name: dict(rows) for name, rows in night_one.truth.items()}
    stepped = await writer.write_version(one, 1, *night_one.step(), data_time=_at(1))
    view = await writer.write_first(two, 0, _first_view(4))
    where_one, where_two = file_set_dir(root, "cat/s1/r", "TX"), file_set_dir(root, "cat/s2/r", "TX")
    assert where_one == root / ".file-sets" / "cat" / ".sets" / "s1" / ".sets" / "r" / "TX"
    assert where_two == root / ".file-sets" / "cat" / ".sets" / "s2" / ".sets" / "r" / "TX"
    assert where_one.is_dir() and where_two.is_dir()
    assert not where_one.is_relative_to(where_two) and not where_two.is_relative_to(where_one)
    # each set's full holds its own rows, the two differing
    assert await asyncio.to_thread(_nested_tables, root, "cat/s1/r", first_one.written[0]) == truth_one
    assert (
        await asyncio.to_thread(_nested_tables, root, "cat/s2/r", first_two.written[0]) == night_two.truth != truth_one
    )
    # records: each set's own, the other's version absent
    assert await writer.record("cat/s1/r", "TX", 0) == first_one
    assert await writer.record("cat/s1/r", "TX", 1) == stepped
    assert await writer.record("cat/s2/r", "TX", 0) == view
    assert await writer.record("cat/s2/r", "TX", 1) is None
    # live chains: s1 at its delta, s2 at its full with its first view; neither names the other's
    live_one = await writer.live("cat/s1/r", "TX")
    live_two = await writer.live("cat/s2/r", "TX")
    assert live_one is not None and live_two is not None
    assert (live_one["version"], [entry["kind"] for entry in live_one["files"]]) == ("1", ["full", "d"])
    assert (live_two["version"], [entry["kind"] for entry in live_two["files"]]) == ("0", ["full", "first"])
    old_one = await writer.record("cat/s1/r", "TX", 0)
    assert old_one is not None and "first" not in {entry["kind"] for entry in old_one.written}
    # the time lookup: s2 has no version 1, so at version 1's time its version 0 was live
    at_one = await writer.record_at("cat/s1/r", "TX", _at(1))
    at_two = await writer.record_at("cat/s2/r", "TX", _at(1))
    assert at_one is not None and at_one.version == 1
    assert at_two is not None and at_two.version == 0
    # every file each chain names is under its own set's directory, and its gzip beside it
    for set_name, live in (("cat/s1/r", live_one), ("cat/s2/r", live_two)):
        for entry in live["files"]:
            stored = file_set_gzip_path(root, set_name, "TX", entry["kind"], entry["from"], entry["to"])
            assert stored.is_file() and stored.is_relative_to(file_set_dir(root, set_name, "TX"))


async def test_a_name_ending_where_a_shorter_names_cut_is_never_mistaken_for_it(
    writer: FileSetWriter, root: Path
) -> None:
    """set ``a`` cut ``b`` and set ``a/b`` cut ``TX`` (and cut ``d``, a kind's directory's name) write and read apart:
    each one's live chain and records are its own."""
    short = FileSetSpec(set_name="a", cut="b", tables=_TABLES, full_share=1e9)
    long_tx = FileSetSpec(set_name="a/b", cut="TX", tables=_TABLES, full_share=1e9)
    long_d = FileSetSpec(set_name="a/b", cut="d", tables=_TABLES, full_share=1e9)
    night = _Night(5)
    await writer.write_full(short, 0, night.tables(), data_time=_at(0))
    await writer.write_version(short, 1, *night.step(), data_time=_at(1))
    await writer.write_version(short, 2, *night.step(), data_time=_at(2))
    await writer.write_full(long_tx, 5, _Night(6).tables(), data_time=_at(5))
    await writer.write_full(long_d, 7, _Night(7).tables(), data_time=_at(7))
    assert file_set_dir(root, "a", "b") == root / ".file-sets" / "a" / "b"
    assert file_set_dir(root, "a/b", "TX") == root / ".file-sets" / "a" / ".sets" / "b" / "TX"
    live_short = await writer.live("a", "b")
    live_tx = await writer.live("a/b", "TX")
    live_d = await writer.live("a/b", "d")
    assert live_short is not None and live_tx is not None and live_d is not None
    assert (live_short["version"], live_tx["version"], live_d["version"]) == ("2", "5", "7")
    assert [entry["kind"] for entry in live_short["files"]] == ["full", "d", "d"]
    assert await writer.record("a/b", "TX", 1) is None
    assert await writer.record("a", "b", 5) is None
    assert await writer.record("a/b", "d", 2) is None
    assert sorted(path.name for path in (root / ".file-sets" / "a").iterdir()) == [".sets", "b"]


def _first_view(seed: int) -> dict[str, pa.Table]:
    """a first view's tables: the caller's own, not the set's declared ones."""
    rng = random.Random(seed)
    view = pa.table(
        {
            "race_id": pa.array([f"r{n:02d}" for n in range(5)]),
            "leader": pa.array([rng.choice(["a", "b", None]) for _ in range(5)]),
            "margin": pa.array([rng.random() for _ in range(5)], pa.float64()),
        }
    )
    totals = pa.table({"reported": pa.array([rng.randrange(100)], pa.int64())})
    return {"view": view, "totals": totals}


async def test_a_first_view_is_stored_like_a_full_with_its_gzip(writer: FileSetWriter, root: Path) -> None:
    """a first view at the live version lands at ``first/<v>-<v>.arrow``: one plain IPC stream per given table, in
    name order, each naming its table, no ``_deleted``, the rows as given; its gzip beside it un-gzips to it; the
    version's record and the live chain name it, and the SDK block lists it as ``first``."""
    spec = _spec("first")
    await writer.write_full(spec, 0, _Night(2).tables(), data_time=_at(0))
    given = _first_view(1)
    record = await writer.write_first(spec, 0, given)
    (entry,) = [entry for entry in record.written if entry["kind"] == "first"]
    assert (entry["from"], entry["to"], entry["name"]) == ("0", "0", "first/0-0.arrow")
    whole = await asyncio.to_thread((_files(root, spec) / entry["name"]).read_bytes)
    reader = pa.BufferReader(whole)
    found = []
    while reader.tell() < len(whole):
        start = reader.tell()
        table = pa_ipc.open_stream(reader).read_all()
        sink = pa.BufferOutputStream()
        with pa_ipc.new_stream(sink, table.schema) as stream:
            stream.write_table(table)
        assert whole[start : reader.tell()] == bytes(sink.getvalue().to_pybytes()), "plain IPC, nothing compressed"
        found.append(table)
    assert [table.schema.metadata for table in found] == [{b"table": b"totals"}, {b"table": b"view"}]
    for table in found:
        name = table.schema.metadata[b"table"].decode()
        assert "_deleted" not in table.column_names
        assert table.column_names == given[name].column_names
        assert table.to_pylist() == given[name].to_pylist()
    stored = file_set_gzip_path(root, spec.set_name, spec.cut, "first", 0, 0)
    assert gzip.decompress(await asyncio.to_thread(stored.read_bytes)) == whole
    assert entry["bytes"] == len(whole) and entry["gzip_bytes"] == stored.stat().st_size
    assert await writer.record(spec.set_name, spec.cut, 0) == record
    live = await writer.live(spec.set_name, spec.cut)
    assert live is not None
    assert entry in live["files"] and live["files"][0]["kind"] == "full"
    assert record.live == live
    block = live_files(live, "/x")
    assert {"kind": "first", "from": "0", "to": "0", "path": "/x/first/0-0"} in block["files"]
    # write-once: a second first for the version is answered with the stored one, its bytes unchanged
    again = await writer.write_first(spec, 0, _first_view(2))
    assert again == record
    assert await asyncio.to_thread((_files(root, spec) / entry["name"]).read_bytes) == whole


async def test_the_live_chain_lists_the_newest_first_at_or_before_its_version(
    writer: FileSetWriter, root: Path
) -> None:
    """the live chain names the first written for the live version when there is one, else the newest written before
    it, carried by name (a version with none never lists none once one was written); only one, last; the older first
    stays on disk, named by its version's record, and in no version's ``written`` but its own."""
    spec = _spec("first-live", fan_out=2, full_share=1e9)
    night = _Night(3)
    await writer.write_full(spec, 0, night.tables(), data_time=_at(0))
    zero = await writer.write_first(spec, 0, _first_view(1))
    (kept,) = [entry for entry in zero.written if entry["kind"] == "first"]
    one = await writer.write_version(spec, 1, *night.step(), data_time=_at(1))
    assert [entry["kind"] for entry in one.live["files"]] == ["full", "d", "first"]
    assert one.live["files"][-1] == kept and "first" not in {entry["kind"] for entry in one.written}
    live = await writer.live(spec.set_name, spec.cut)
    assert live is not None
    assert [entry["kind"] for entry in live["files"]] == ["full", "d", "first"]
    old = await writer.record(spec.set_name, spec.cut, 0)
    assert old is not None
    assert [entry for entry in old.written if entry["kind"] == "first"] == [kept]
    assert (_files(root, spec) / kept["name"]).is_file()
    two = await writer.write_version(spec, 2, *night.step(), data_time=_at(2))
    assert [entry for entry in two.live["files"] if entry["kind"] == "first"] == [kept]
    second = await writer.write_first(spec, 2, _first_view(2))
    live = await writer.live(spec.set_name, spec.cut)
    assert live is not None
    assert [entry for entry in live["files"] if entry["kind"] == "first"] == [
        entry for entry in second.written if entry["kind"] == "first"
    ]
    assert [(entry["from"], entry["to"]) for entry in live["files"] if entry["kind"] == "first"] == [("2", "2")]
    # the next version carries the newer first forward, never the older beside it
    three = await writer.write_version(spec, 3, *night.step(), data_time=_at(3))
    assert [(entry["from"], entry["to"]) for entry in three.live["files"] if entry["kind"] == "first"] == [("2", "2")]


def _firsts_of(files: Iterable[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    """the first-view entries a chain's files name."""
    return [entry for entry in files if entry["kind"] == "first"]


async def test_a_version_without_its_own_first_view_carries_the_one_before(writer: FileSetWriter, root: Path) -> None:
    """Flips if a version that writes no first view of its own lists none (a page left with nothing to paint, less
    than was live), lists it in ``written`` (it wrote no such file), or names any other entry than the one the version
    before wrote, field for field; or if the stored chain names it under ``files`` (a chain built from it would carry
    a file as its own) rather than the carried key."""
    spec = _spec("first-carried", fan_out=2, full_share=1e9)
    night = _Night(11)
    await writer.write_full(spec, 0, night.tables(), data_time=_at(0))
    zero = await writer.write_first(spec, 0, _first_view(1))
    (own,) = _firsts_of(list(zero.written))
    one = await writer.write_version(spec, 1, *night.step(), data_time=_at(1))
    assert one.first_view is None and _firsts_of(list(one.written)) == []
    assert [entry["kind"] for entry in one.live["files"]] == ["full", "d", "first"]
    assert one.live["files"][-1] == own
    live = await writer.live(spec.set_name, spec.cut)
    assert live is not None and live["files"][-1] == own and live["version"] == "1"
    assert "carried_first" not in live, "an answer names the first view in one place, last in files"
    assert await writer.record(spec.set_name, spec.cut, 1) == one
    block = live_files(live, "/x")
    assert block["files"][-1] == {"kind": "first", "from": "0", "to": "0", "path": "/x/first/0-0"}
    for name in ("versions/1.json", "live.json"):
        stored = json.loads(await asyncio.to_thread((_files(root, spec) / name).read_bytes))
        assert _firsts_of(stored["live"]["files"]) == [], name
        assert stored["live"]["carried_first"] == own, name
    # the rows a reader holds after the chain are the set's alone: the carried view is no file of the chain
    version, _ = read_live_merged(root, spec.set_name, spec.cut, spec.plans())
    assert version == 1


async def test_a_versions_own_first_view_replaces_the_carried_one(writer: FileSetWriter, root: Path) -> None:
    """Flips if a version's own first view, once written, is not the one its answers list (the carried one listed
    beside or in place of it), or if the next version carries the older one rather than the newer."""
    spec = _spec("first-replaced", fan_out=2, full_share=1e9)
    night = _Night(12)
    await writer.write_full(spec, 0, night.tables(), data_time=_at(0))
    await writer.write_first(spec, 0, _first_view(1))
    await writer.write_version(spec, 1, *night.step(), data_time=_at(1))
    mine = await writer.write_first(spec, 1, _first_view(2))
    (own,) = _firsts_of(list(mine.written))
    assert (own["from"], own["to"]) == ("1", "1")
    assert _firsts_of(mine.live["files"]) == [own]
    live = await writer.live(spec.set_name, spec.cut)
    assert live is not None and _firsts_of(live["files"]) == [own]
    two = await writer.write_version(spec, 2, *night.step(), data_time=_at(2))
    assert _firsts_of(two.live["files"]) == [own]


@pytest.mark.parametrize(
    ("name", "tiering", "expected"),
    [
        ("first-bundled", {"fan_out": 2, "levels": 2, "full_share": 1e9}, {"d", "b1", "b2"}),
        ("first-rebuilt", {"full_share": 1e-9}, {"d", "full"}),
    ],
)
async def test_a_first_view_is_carried_across_many_versions_bundles_and_rebuilt_fulls(
    writer: FileSetWriter, root: Path, name: str, tiering: dict[str, Any], expected: set[str]
) -> None:
    """Flips if the carried first view is lost after several versions, a bundle, or a full rebuilt by merge (a new
    chain, the old full no longer in it); or if its file is not on the volume, at its listed size, while any chain
    names it: no writer prunes a first view a chain still carries."""
    spec = _spec(name, **tiering)
    night = _Night(13)
    await writer.write_full(spec, 0, night.tables(), data_time=_at(0))
    zero = await writer.write_first(spec, 0, _first_view(3))
    (own,) = _firsts_of(list(zero.written))
    kinds: set[str] = set()
    for version in range(1, 9):
        record = await writer.write_version(spec, version, *night.step(), data_time=_at(version))
        kinds.update(entry["kind"] for entry in record.written)
        assert _firsts_of(record.live["files"]) == [own], version
        assert record.live["files"][-1] == own, version
        held = _files(root, spec) / own["name"]
        assert held.is_file() and held.stat().st_size == own["bytes"], version
        packed = file_set_gzip_path(root, spec.set_name, spec.cut, "first", 0, 0)
        assert packed.is_file() and packed.stat().st_size == own["gzip_bytes"], version
    assert kinds == expected
    live = await writer.live(spec.set_name, spec.cut)
    assert live is not None and live["version"] == "8" and live["files"][-1] == own


async def test_a_reset_full_carries_and_a_removed_cut_carries_nothing(writer: FileSetWriter, root: Path) -> None:
    """Flips if a reset's full (a new full over a live chain) drops the first view before it, or if a cut removed and
    started afresh names a first view whose file went with it."""
    spec = _spec("first-reset", fan_out=2, full_share=1e9)
    night = _Night(14)
    await writer.write_full(spec, 0, night.tables(), data_time=_at(0))
    await writer.write_version(spec, 1, *night.step(), data_time=_at(1))
    one = await writer.write_first(spec, 1, _first_view(4))
    (own,) = _firsts_of(list(one.written))
    reset = await writer.write_full(spec, 5, _Night(15).tables(), data_time=_at(5))
    assert [entry["kind"] for entry in reset.live["files"]] == ["full", "first"]
    assert reset.live["files"][-1] == own
    removed = file_set_files.remove_cut(root, spec.set_name, spec.cut)
    assert removed.removed
    fresh = await writer.write_full(spec, 6, _Night(16).tables(), data_time=_at(6))
    assert _firsts_of(fresh.live["files"]) == []
    live = await writer.live(spec.set_name, spec.cut)
    assert live is not None and _firsts_of(live["files"]) == []
    stored = json.loads(await asyncio.to_thread((_files(root, spec) / "live.json").read_bytes))
    assert "carried_first" not in stored["live"]


async def test_a_chain_written_before_first_views_were_carried_reads_as_it_did(
    writer: FileSetWriter, root: Path
) -> None:
    """Flips if a record or ``live.json`` with no carried key (a writer from before) stops reading, lists a first view
    its version did not write, or makes the next version carry one: such a chain means what it meant."""
    spec = _spec("first-before", fan_out=2, full_share=1e9)
    night = _Night(17)
    await writer.write_full(spec, 0, night.tables(), data_time=_at(0))
    await writer.write_first(spec, 0, _first_view(5))
    await writer.write_version(spec, 1, *night.step(), data_time=_at(1))
    # what a writer from before wrote: the same chain, no carried key, the record's gzip beside it as written
    for name in ("versions/1.json", "live.json"):
        path = _files(root, spec) / name
        body = json.loads(await asyncio.to_thread(path.read_bytes))
        del body["live"]["carried_first"]
        path.write_bytes(json.dumps(body, sort_keys=True).encode())
    live = await writer.live(spec.set_name, spec.cut)
    assert live is not None and [entry["kind"] for entry in live["files"]] == ["full", "d"]
    record = await writer.record(spec.set_name, spec.cut, 1)
    assert record is not None and _firsts_of(list(record.live["files"])) == []
    two = await writer.write_version(spec, 2, *night.step(), data_time=_at(2))
    assert _firsts_of(two.live["files"]) == []
    assert (
        "carried_first"
        not in json.loads(await asyncio.to_thread((_files(root, spec) / "live.json").read_bytes))["live"]
    )


async def test_an_imported_record_carrying_a_first_view_not_there_is_refused(
    writer: FileSetWriter, root: Path, tmp_path: Path
) -> None:
    """Flips if a version's record or ``live.json`` brought from elsewhere lands while the first view its chain carries
    is not on the volume: a listing never names a file not there."""
    spec = _spec("first-import", fan_out=2, full_share=1e9)
    night = _Night(18)
    await writer.write_full(spec, 0, night.tables(), data_time=_at(0))
    await writer.write_first(spec, 0, _first_view(6))
    await writer.write_version(spec, 1, *night.step(), data_time=_at(1))
    source = _files(root, spec)
    target = tmp_path / "target"

    def bring(name: str) -> file_set_files.FileSetImport:
        data = (source / name).read_bytes()
        return file_set_files.import_file_set_part(
            target,
            spec.set_name,
            spec.cut,
            name,
            sha256=hashlib.sha256(data).hexdigest(),
            size=len(data),
            offset=0,
            data=data,
        )

    for name in ("full/0-0.arrow", "full/0-0.arrow.gz", "d/0-1.arrow", "d/0-1.arrow.gz", "versions/0.json"):
        assert (await asyncio.to_thread(bring, name)).state == "written", name
    with pytest.raises(file_set_files.FileSetImportMissingError):
        await asyncio.to_thread(bring, "versions/1.json")
    assert not (file_set_dir(target, spec.set_name, spec.cut) / "versions" / "1.json").exists()
    for name in ("first/0-0.arrow", "first/0-0.arrow.gz"):
        assert (await asyncio.to_thread(bring, name)).state == "written", name
    # its staged bytes were kept: asked again with no bytes, it lands now the first view is there
    staged = await asyncio.to_thread((source / "versions/1.json").read_bytes)
    landed = file_set_files.import_file_set_part(
        target,
        spec.set_name,
        spec.cut,
        "versions/1.json",
        sha256=hashlib.sha256(staged).hexdigest(),
        size=len(staged),
        offset=len(staged),
        data=b"",
    )
    assert landed.state == "written"
    assert (await asyncio.to_thread(bring, "live.json")).state == "written"
    imported = file_set_files.read_live_record(target, spec.set_name, spec.cut)
    assert imported == file_set_files.read_live_record(root, spec.set_name, spec.cut)
    assert imported is not None and imported["files"][-1]["kind"] == "first"


async def test_a_first_view_is_refused_unless_for_the_live_version_and_well_formed(
    writer: FileSetWriter, root: Path
) -> None:
    """before any full, for a version not live, with no tables, a table of no columns, a ``_deleted`` column, or
    rows that are not Arrow: each refused."""
    spec = _spec("first-refused")
    night = _Night(4)
    with pytest.raises(LookupError):
        await writer.write_first(spec, 0, _first_view(1))
    await writer.write_full(spec, 5, night.tables(), data_time=_at(5))
    for version in (4, 6):
        with pytest.raises(ValueError, match="live"):
            await writer.write_first(spec, version, _first_view(1))
    with pytest.raises(ValueError):
        await writer.write_first(spec, 5, {})
    with pytest.raises(ValueError):
        await writer.write_first(spec, 5, {"view": pa.table({})})
    with pytest.raises(ValueError, match="_deleted"):
        await writer.write_first(spec, 5, {"view": pa.table({"a": [1], "_deleted": [False]})})
    with pytest.raises(TypeError):
        await writer.write_first(spec, 5, {"view": [{"a": 1}]})
    assert not (_files(root, spec) / "first").exists()


async def test_each_version_carries_its_datas_time(writer: FileSetWriter, root: Path) -> None:
    """the time given with a full and a version is in its record and the live chain, as an ISO-8601 UTC string under
    ``data_time``; an aware time in another zone is stored as UTC; a naive or missing time is refused."""
    spec = _spec("timed", fan_out=2, full_share=1e9)
    night = _Night(8)
    full = await writer.write_full(spec, 0, night.tables(), data_time=_at(0))
    eastern = timezone(timedelta(hours=-5))
    one = await writer.write_version(spec, 1, *night.step(), data_time=_at(1).astimezone(eastern))
    assert full.data_time == _at(0) and one.data_time == _at(1)
    assert one.data_time is not None and one.data_time.utcoffset() == timedelta(0)
    body = json.loads(await asyncio.to_thread((_files(root, spec) / "versions" / "1.json").read_bytes))
    assert body["data_time"] == body["live"]["data_time"] == "2026-11-03T23:01:00.000000Z"
    live = await writer.live(spec.set_name, spec.cut)
    assert live is not None and live["data_time"] == "2026-11-03T23:01:00.000000Z"
    assert await writer.record(spec.set_name, spec.cut, 1) == one
    naive = datetime(2026, 11, 3, 23, 2)
    with pytest.raises(ValueError, match="naive"):
        await writer.write_version(spec, 2, *night.step(), data_time=naive)
    with pytest.raises(ValueError, match="naive"):
        await writer.write_full(_spec("timed-naive"), 0, night.tables(), data_time=naive)
    with pytest.raises(TypeError):
        await writer.write_version(spec, 2, *night.step())  # type: ignore[call-arg]
    assert await writer.record(spec.set_name, spec.cut, 2) is None


async def test_the_record_live_at_a_time_is_the_newest_at_or_before_it(writer: FileSetWriter) -> None:
    """versions 0..3 a minute apart: a time on a version's own gives it, one between two gives the older, one before
    the first gives none, one after the last gives the last; the answer is that version's whole record."""
    spec = _spec("at-time", fan_out=2, full_share=1e9)
    records = await _night(writer, spec, _Night(9), 3)
    await writer.write_first(spec, 3, _first_view(3))
    for version in range(4):
        found = await writer.record_at(spec.set_name, spec.cut, _at(version))
        assert found == await writer.record(spec.set_name, spec.cut, version)
        between = await writer.record_at(spec.set_name, spec.cut, _at(version) + timedelta(seconds=30))
        assert between is not None and between.version == version
    assert (await writer.record_at(spec.set_name, spec.cut, _at(0) - timedelta(microseconds=1))) is None
    last = await writer.record_at(spec.set_name, spec.cut, _at(100))
    assert last is not None and last.version == 3 and "first" in {entry["kind"] for entry in last.written}
    assert records[0] == await writer.record_at(
        spec.set_name, spec.cut, _at(0).astimezone(timezone(timedelta(hours=2)))
    )
    assert await writer.record_at("at-time", "CA", _at(1)) is None
    with pytest.raises(ValueError, match="naive"):
        await writer.record_at(spec.set_name, spec.cut, datetime(2026, 11, 3, 23, 1))


async def test_a_record_without_a_time_still_loads(writer: FileSetWriter, root: Path) -> None:
    """a cut written before times were recorded (no ``data_time`` in its records or ``live.json``) loads with no time,
    the time lookup passes over it, and the next version builds on it with its own time."""
    spec = _spec("untimed", fan_out=2, full_share=1e9)
    night = _Night(10)
    await _night(writer, spec, night, 1)
    directory = _files(root, spec)
    for stored in [*directory.glob("versions/*.json"), directory / "live.json"]:
        body = json.loads(await asyncio.to_thread(stored.read_bytes))
        body.pop("data_time", None)
        body["live"].pop("data_time", None)
        stored.write_text(json.dumps(body, sort_keys=True))
    old = await writer.record(spec.set_name, spec.cut, 1)
    assert old is not None and old.data_time is None
    assert await writer.record_at(spec.set_name, spec.cut, _at(5)) is None
    newer = await writer.write_version(spec, 2, *night.step(), data_time=_at(2))
    assert newer.data_time == _at(2)
    found = await writer.record_at(spec.set_name, spec.cut, _at(5))
    assert found is not None and found.version == 2


#: a night long enough for two filled time blocks and an open one, whatever the block size up to 128
_TIMED_VERSIONS = 300


async def _timed_night(
    writer: FileSetWriter, spec: FileSetSpec, versions: int, *, reset: tuple[int, int] | None = None
) -> list[FileSetVersion]:
    """a full at 0 and a version a minute after each other to ``versions``; with ``reset`` ``(after, at)``, the
    versions after ``after`` stop and a reset's new full lands at ``at``, versions resuming after it."""
    night = _Night(21, races=2, counties=2)
    records = [await writer.write_full(spec, 0, night.tables(), data_time=_at(0))]
    version = 0
    while version < versions:
        version += 1
        if reset is not None and version == reset[0] + 1:
            version = reset[1]
            records.append(await writer.write_full(spec, version, night.tables(), data_time=_at(version)))
            continue
        rows, deletes = night.step()
        records.append(await writer.write_version(spec, version, rows, deletes, data_time=_at(version)))
    return records


def _stored_records_name_their_chains(root: Path, spec: FileSetSpec, records: list[FileSetVersion]) -> None:
    """each version's stored record names the chain live at it (file reads: run on a thread, never on the loop)."""
    for record in records:
        stored = json.loads(
            (file_set_dir(root, spec.set_name, spec.cut) / "versions" / f"{record.version}.json").read_bytes()
        )
        assert stored["live"] == dict(record.live)


def _time_block(root: Path, spec: FileSetSpec, block: Any) -> list[dict[str, Any]]:
    """a time block as a browser fetches it: its stored gzip, at the address its index entry names."""
    start, end = block["path"].rsplit("/", 1)[1].split("-")
    stored = file_set_gzip_path(root, spec.set_name, spec.cut, "times", start, end)
    body = json.loads(gzip.decompress(stored.read_bytes()))
    return list(body["versions"])


def _browser_version_at(root: Path, spec: FileSetSpec, index: Any, at: datetime) -> tuple[int | None, int]:
    """the version live at ``at`` as a browser finds it from the index's ``times`` alone, and how many immutable files
    it fetched for that: the newest open entry at or before it; else the newest named block whose earliest time is at
    or before it, fetched, and its newest entry at or before it. Times compare as their fixed-width strings."""
    wanted = file_set_time(at)
    times = index["times"]
    held = [entry for entry in times["open"] if entry["data_time"] is not None and entry["data_time"] <= wanted]
    if held:
        return max(int(entry["version"]) for entry in held), 0
    for block in reversed(times["blocks"]):
        if block["earliest"] is not None and block["earliest"] <= wanted:
            entries = _time_block(root, spec, block)
            found = [entry for entry in entries if entry["data_time"] is not None and entry["data_time"] <= wanted]
            return max(int(entry["version"]) for entry in found), 1
    return None, 0


def _probe_times(records: list[FileSetVersion]) -> list[datetime]:
    """before the first version, exactly on and between versions at each block's edges and a spread between, and
    after the last."""
    versions = [record.version for record in records]
    picked = {*versions[:3], *versions[-3:], *random.Random(4).sample(versions, k=12)}
    for edge in (126, 127, 128, 129, 130, 254, 255, 256, 257):
        picked |= {version for version in versions if version == edge}
    times = [_at(versions[0]) - timedelta(microseconds=1), _at(versions[-1] + 10_000)]
    for version in sorted(picked):
        times += [_at(version), _at(version) + timedelta(seconds=30), _at(version) - timedelta(microseconds=1)]
    return times


async def _lookup_matches_record_at(
    writer: FileSetWriter, root: Path, spec: FileSetSpec, records: list[FileSetVersion]
) -> None:
    """for every probe time: the block lookup's version and that version's stored record answer what ``record_at``
    does, in at most two fetches of immutable files (a block, then the record)."""
    live = await writer.live(spec.set_name, spec.cut, with_times=True)
    assert live is not None
    index = live_files(live, "/x")
    for at in _probe_times(records):
        expected = await writer.record_at(spec.set_name, spec.cut, at)
        version, fetched = await asyncio.to_thread(_browser_version_at, root, spec, index, at)
        assert fetched <= 1
        if expected is None:
            assert version is None, at
            continue
        assert version == expected.version, at
        stored = json.loads(
            await asyncio.to_thread(
                (file_set_dir(root, spec.set_name, spec.cut) / "versions" / f"{version}.json").read_bytes
            )
        )
        assert stored["live"] == dict(expected.live), at
        assert await writer.record(spec.set_name, spec.cut, version) == expected


@pytest.mark.parametrize("set_name", ["timeline", "cat/s1/r"])
async def test_a_time_found_by_its_block_and_record_is_what_record_at_finds(
    writer: FileSetWriter, root: Path, set_name: str
) -> None:
    """a night of filled time blocks and an open one: for a time before the first version, exactly on one, between two
    and after the last, the index's open entries or one fetched block name the version, and its record the chain,
    exactly as ``record_at`` answers; a nested set's name works as a one-segment one. Each version's stored record
    names the chain live at it."""
    spec = _spec(set_name, full_share=1e9)
    records = await _timed_night(writer, spec, _TIMED_VERSIONS)
    # on a thread: the 301 records read and parsed in one turn held the loop 0.06 s of its CPU on the reference runner
    # (monad-1) and 0.41 s on a loaded one (markpace-mbp, 2026-12-10), past the loop-stall limit
    await asyncio.to_thread(_stored_records_name_their_chains, root, spec, records)
    live = await writer.live(set_name, spec.cut, with_times=True)
    assert live is not None
    times = live_files(live, f"/files/{set_name}")["times"]
    sizes = {len(await asyncio.to_thread(_time_block, root, spec, block)) for block in times["blocks"]}
    assert len(times["blocks"]) >= 2 and len(sizes) == 1, "every filled block holds the same number of versions"
    (size,) = sizes
    assert 2 <= size and len(times["open"]) < size
    for block in times["blocks"]:
        assert set(block) == {"kind", "from", "to", "path", "earliest"}
        assert block["kind"] == "times"
        assert block["path"] == f"/files/{set_name}/times/{block['from']}-{block['to']}"
        entries = await asyncio.to_thread(_time_block, root, spec, block)
        assert (entries[0]["version"], entries[-1]["version"]) == (block["from"], block["to"])
        assert block["earliest"] == min(entry["data_time"] for entry in entries)
        stored = file_set_dir(root, set_name, spec.cut) / "times" / f"{block['from']}-{block['to']}.json"
        assert gzip.decompress(
            await asyncio.to_thread(
                file_set_gzip_path(root, set_name, spec.cut, "times", block["from"], block["to"]).read_bytes
            )
        ) == await asyncio.to_thread(stored.read_bytes)
    # every version in order, each once, with its data's time: the filled blocks then the open entries
    listed = [
        entry for block in times["blocks"] for entry in await asyncio.to_thread(_time_block, root, spec, block)
    ] + times["open"]
    assert listed == [
        {"version": str(record.version), "data_time": file_set_time(_at(record.version))} for record in records
    ]
    await _lookup_matches_record_at(writer, root, spec, records)


async def test_a_written_time_block_never_changes(writer: FileSetWriter, root: Path) -> None:
    """a time block's bytes and its gzip's, once written, are the same after every later version; the index names
    each block it named before, unchanged, and a block is never named before it fills."""
    spec = _spec("blocks-kept", full_share=1e9)
    night = _Night(22, races=2, counties=2)
    await writer.write_full(spec, 0, night.tables(), data_time=_at(0))
    seen: dict[str, tuple[bytes, bytes]] = {}
    named: list[Any] = []
    directory = file_set_dir(root, spec.set_name, spec.cut)
    for version in range(1, _TIMED_VERSIONS):
        await writer.write_version(spec, version, *night.step(), data_time=_at(version))
        live = await writer.live(spec.set_name, spec.cut, with_times=True)
        assert live is not None
        blocks = live_files(live, "/x")["times"]["blocks"]
        assert blocks[: len(named)] == named
        named = blocks
        for block in blocks:
            plain = directory / "times" / f"{block['from']}-{block['to']}.json"
            packed = file_set_gzip_path(root, spec.set_name, spec.cut, "times", block["from"], block["to"])
            now = (await asyncio.to_thread(plain.read_bytes), await asyncio.to_thread(packed.read_bytes))
            assert seen.setdefault(block["path"], now) == now
        on_disk = (
            sorted(path.name for path in (directory / "times").glob("*.json")) if (directory / "times").exists() else []
        )
        assert on_disk == sorted(f"{block['from']}-{block['to']}.json" for block in blocks)
    assert len(seen) >= 2


async def test_a_resets_full_continues_the_time_blocks(writer: FileSetWriter, root: Path) -> None:
    """a reset's new full, at a later version after a gap, is one more entry in the blocks: the blocks before it stay
    named, the next block holds versions from both sides of it, and the lookup still answers as ``record_at``."""
    spec = _spec("reset-times", full_share=1e9)
    records = await _timed_night(writer, spec, _TIMED_VERSIONS, reset=(140, 150))
    versions = [record.version for record in records]
    assert 141 not in versions and 150 in versions
    live = await writer.live(spec.set_name, spec.cut, with_times=True)
    assert live is not None
    times = live_files(live, "/x")["times"]
    listed = [
        entry for block in times["blocks"] for entry in await asyncio.to_thread(_time_block, root, spec, block)
    ] + times["open"]
    assert [int(entry["version"]) for entry in listed] == versions
    spanning = [block for block in times["blocks"] if int(block["from"]) <= 140 and int(block["to"]) >= 150]
    assert len(spanning) == 1
    await _lookup_matches_record_at(writer, root, spec, records)


# -- the rows a reader holds after the live chain (read_live_merged) ---------------------------------------------------


def _live_rows(root: Path, spec: FileSetSpec) -> tuple[int, dict[str, pa.Table]]:
    return read_live_merged(root, spec.set_name, spec.cut, spec.plans())


async def test_the_live_rows_of_a_full_alone_are_its_rows(writer: FileSetWriter, root: Path) -> None:
    """a cut whose chain is its full alone answers the full's rows, every declared table, declared schema, the
    full's own order; a table the full holds no row of is there, empty."""
    spec = _spec("alone")
    night = _Night(4)
    record = await writer.write_full(spec, 3, {"counts": night.tables()["counts"]}, data_time=_at(3))
    version, tables = _live_rows(root, spec)
    assert version == 3
    assert sorted(tables) == ["counts", "snaps"]
    assert tables["snaps"].num_rows == 0
    assert tables["snaps"].schema.equals(_SNAPS)
    written = await asyncio.to_thread(_read, root, spec, record.written[0])
    assert tables["counts"].equals(written["counts"])
    assert _held({"counts": tables["counts"]}) == {"counts": night.truth["counts"]}


@pytest.mark.parametrize(("seed", "levels"), [(1, 1), (2, 2), (3, 2)])
async def test_the_live_rows_are_the_truth_and_the_full_a_fold_writes(
    writer: FileSetWriter, root: Path, seed: int, levels: int
) -> None:
    """full + deltas + bundles (updates, deletes, an old snapshot rewritten, both tables), read as a reader loads
    them, are the night's truth; and exactly (rows and order) the full the writer folds the same night into, which is
    in turn its own cut's live rows."""
    chain = _spec("chain", fan_out=3, levels=levels, full_share=1e9)
    night = _Night(seed)
    records = await _night(writer, chain, night, 13)
    assert {entry["kind"] for entry in records[-1].live["files"]} >= {"full", "b1", "d"}
    version, tables = _live_rows(root, chain)
    assert version == 13
    assert _held(tables) == night.truth
    folded = _spec("folded", full_share=1e-9)
    again = _Night(seed)
    refolded = await _night(writer, folded, again, 13)
    (full,) = refolded[-1].live["files"]
    assert full["kind"] == "full"
    written = await asyncio.to_thread(_read, root, folded, full)
    for name in ("counts", "snaps"):
        assert tables[name].equals(written[name]), name
    folded_version, folded_tables = _live_rows(root, folded)
    assert folded_version == 13
    for name in ("counts", "snaps"):
        assert folded_tables[name].equals(written[name]), name


async def test_the_live_rows_take_a_delta_of_delete_markers_alone(writer: FileSetWriter, root: Path) -> None:
    """a version that only deletes (its delta's rows stream is markers alone, the format's only keys-only change)
    removes its keys; one that changes one table leaves the other as it was."""
    spec = _spec("deletes", fan_out=10, full_share=1e9)
    night = _Night(6)
    await writer.write_full(spec, 0, night.tables(), data_time=_at(0))
    gone = sorted(night.truth["counts"])[:5]
    await writer.write_version(spec, 1, {}, {"counts": _keys_table(gone, "counts")}, data_time=_at(1))
    for key in gone:
        night.truth["counts"].pop(key)
    _, tables = _live_rows(root, spec)
    assert _held(tables) == night.truth


async def test_the_live_rows_read_only_the_files_a_reader_takes(writer: FileSetWriter, root: Path) -> None:
    """the singles a bundle covers are not read (gone, the answer is the same), and nothing outside the live chain
    is (a stray file in a kind's directory changes nothing)."""
    spec = _spec("cover", fan_out=3, full_share=1e9)
    night = _Night(8)
    records = await _night(writer, spec, night, 4)
    live = records[-1].live["files"]
    assert [entry["kind"] for entry in live] == ["full", "d", "d", "d", "b1", "d"]
    for entry in live[1:4]:
        (_files(root, spec) / entry["name"]).unlink()
    (_files(root, spec) / "d" / "9-10.arrow").write_bytes(b"not a file set file")
    assert _held(_live_rows(root, spec)[1]) == night.truth


async def test_the_live_rows_refuse_each_broken_chain_by_its_own_type(writer: FileSetWriter, root: Path) -> None:
    """no live chain: LookupError; a file named but not there: FileNotFoundError; one there but cut short or not this
    format: DeltaFileUnreadableError; a chain that does not connect: a ValueError that is not one of those."""
    spec = _spec("broken", fan_out=10, full_share=1e9)
    with pytest.raises(LookupError, match="no live chain"):
        _live_rows(root, spec)
    night = _Night(9)
    records = await _night(writer, spec, night, 3)
    directory = _files(root, spec)
    live_path = directory / "live.json"
    held = await asyncio.to_thread(live_path.read_bytes)
    delta = directory / records[2].written[0]["name"]
    data = await asyncio.to_thread(delta.read_bytes)

    delta.unlink()
    with pytest.raises(FileNotFoundError):
        _live_rows(root, spec)
    delta.write_bytes(data[: len(data) // 2])
    with pytest.raises(DeltaFileUnreadableError, match="listed"):
        _live_rows(root, spec)
    delta.write_bytes(b"\x07" * len(data))
    with pytest.raises(DeltaFileUnreadableError, match="not a file set file"):
        _live_rows(root, spec)
    delta.write_bytes(data)
    assert _held(_live_rows(root, spec)[1]) == night.truth

    body = json.loads(held)
    body["live"]["files"] = [entry for entry in body["live"]["files"] if entry["from"] != "1"]
    live_path.write_text(json.dumps(body))
    with pytest.raises(ValueError, match="does not connect version 0 to 3") as refused:
        _live_rows(root, spec)
    assert not isinstance(refused.value, DeltaFileUnreadableError)
    body["live"]["files"] = body["live"]["files"][1:]
    live_path.write_text(json.dumps(body))
    with pytest.raises(ValueError, match="does not start with a full"):
        _live_rows(root, spec)
    live_path.write_bytes(held)
    assert _held(_live_rows(root, spec)[1]) == night.truth


def _live_times(root: Path, spec: FileSetSpec) -> dict[str, Any]:
    """the cut's time index exactly as ``live.json`` holds it on the volume."""
    return dict(json.loads((_files(root, spec) / "live.json").read_bytes())["times"])


async def test_a_writes_answer_carries_the_time_index_live_json_holds(writer: FileSetWriter, root: Path) -> None:
    """Flips if a write's answer does not carry the cut's time index exactly as ``live.json`` holds it once the write
    ends (a full, a delta, the same delta written again, a first view), so a caller handing the chain on would have to
    read ``live.json`` back; or if the index enters the record's equality, a stored record, or a record read back."""
    spec = _spec("answered-times", full_share=1e9)
    night = _Night(23, races=2, counties=2)
    full = await writer.write_full(spec, 0, night.tables(), data_time=_at(0))
    assert full.times == await asyncio.to_thread(_live_times, root, spec)
    assert full.times == {"blocks": [], "open": [{"version": "0", "data_time": file_set_time(_at(0))}]}
    rows, deletes = night.step()
    delta = await writer.write_version(spec, 1, rows, deletes, data_time=_at(1))
    assert delta.times == await asyncio.to_thread(_live_times, root, spec)
    assert delta.times is not None and [entry["version"] for entry in delta.times["open"]] == ["0", "1"]
    again = await writer.write_version(spec, 1, rows, deletes, data_time=_at(1))
    assert again.already_existed is True and again.times == await asyncio.to_thread(_live_times, root, spec)
    first = await writer.write_first(spec, 1, {"view": pa.table({"n": [1, 2]})})
    assert first.times == await asyncio.to_thread(_live_times, root, spec)
    live = await writer.live(spec.set_name, spec.cut, with_times=True)
    assert live is not None and live["times"] == first.times
    # handed on with its chain, the answer's index shapes exactly as the index read back does
    assert live_files({**first.live, "times": first.times}, "/x") == live_files(live, "/x")
    read_back = await writer.record(spec.set_name, spec.cut, 1)
    assert read_back is not None and read_back.times is None and read_back == first
    for name in ("versions/0.json", "versions/1.json"):
        assert "times" not in json.loads(await asyncio.to_thread((_files(root, spec) / name).read_bytes)), name


async def test_a_writes_answer_carries_the_index_as_a_block_fills(writer: FileSetWriter, root: Path) -> None:
    """Flips if, across the write that fills a time block and the writes either side of it, any write's answer's
    index differs from ``live.json``'s after it: the filling write answers the block named and no open entry, the
    next ones the block and their own open entries."""
    spec = _spec("answered-block", full_share=1e9)
    night = _Night(24, races=2, counties=2)
    answers = [await writer.write_full(spec, 0, night.tables(), data_time=_at(0))]
    # 129 versions after the full: past the first block's fill at any block size up to 128
    for version in range(1, 130):
        answers.append(await writer.write_version(spec, version, *night.step(), data_time=_at(version)))
        assert answers[-1].times == await asyncio.to_thread(_live_times, root, spec), version
    indexes = [answer.times for answer in answers]
    assert all(index is not None for index in indexes)
    filled_at = next(at for at, index in enumerate(indexes) if index is not None and index["blocks"])
    filled = indexes[filled_at]
    assert filled is not None and filled_at < len(answers) - 1
    assert [(block["from"], block["to"]) for block in filled["blocks"]] == [("0", str(filled_at))]
    assert filled["open"] == []
    before = indexes[filled_at - 1]
    assert before is not None and before["blocks"] == [] and len(before["open"]) == filled_at
    last = indexes[-1]
    assert last is not None and last["blocks"] == filled["blocks"]
    assert [entry["version"] for entry in last["open"]] == [str(v) for v in range(filled_at + 1, len(answers))]


async def test_a_resets_full_answers_the_index_it_carries_on(writer: FileSetWriter, root: Path) -> None:
    """Flips if a reset's new full (a later version after a gap) answers an index other than ``live.json``'s after
    it, or one that drops the versions before the reset; the version after it likewise."""
    spec = _spec("answered-reset", full_share=1e9)
    night = _Night(25, races=2, counties=2)
    await writer.write_full(spec, 0, night.tables(), data_time=_at(0))
    for version in (1, 2, 3):
        await writer.write_version(spec, version, *night.step(), data_time=_at(version))
    reset = await writer.write_full(spec, 10, night.tables(), data_time=_at(10))
    assert reset.times == await asyncio.to_thread(_live_times, root, spec)
    assert reset.times is not None
    assert [entry["version"] for entry in reset.times["open"]] == ["0", "1", "2", "3", "10"]
    after = await writer.write_version(spec, 11, *night.step(), data_time=_at(11))
    assert after.times == await asyncio.to_thread(_live_times, root, spec)


def test_writing_versions_lists_no_directory(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Flips if writing a full or a version lists a directory, a time block filling among them included: each write
    finds what it needs by name. The jobs run in this process (as the race test above runs them), so every
    ``os.listdir`` and ``os.scandir`` (which ``Path.iterdir``, ``Path.glob`` and ``os.walk`` go through) is counted."""
    # no bundle and no rebuilt full: the versions change nothing, so their deltas are empty files, which a merge never
    # meets elsewhere; the record, live.json and time block writes are what is watched here
    spec = _spec("unlisted", fan_out=1000, full_share=1e9)
    plans = spec.plans()
    listed: list[str] = []
    real_listdir, real_scandir = os.listdir, os.scandir

    def counted_listdir(path: Any = ".") -> Any:
        listed.append(str(path))
        return real_listdir(path)

    def counted_scandir(path: Any = ".") -> Any:
        listed.append(str(path))
        return real_scandir(path)

    monkeypatch.setattr(os, "listdir", counted_listdir)
    monkeypatch.setattr(os, "scandir", counted_scandir)
    answers = [
        as_the_pool(
            write_file_set_full_job, str(root), spec.set_name, spec.cut, 0, file_set_time(_at(0)), plans, (), None
        )
    ]
    for version in range(1, 131):
        answers.append(
            as_the_pool(
                write_file_set_version_job,
                str(root),
                spec.set_name,
                spec.cut,
                version,
                file_set_time(_at(version)),
                plans,
                (),
                spec.fan_out,
                spec.levels,
                spec.full_share,
                None,
            )
        )
    monkeypatch.undo()
    assert listed == []
    times = FileSetVersion.decode(answers[-1]).times
    assert times is not None and times["blocks"], "a time block filled among the writes"
    for version in (0, 1, 130):
        assert file_set_gzip_path(root, spec.set_name, spec.cut, "versions", version, version).is_file(), version


async def test_a_version_record_is_served_as_one_unchanging_gzip(writer: FileSetWriter, root: Path) -> None:
    """Flips if a version's record has no gzip beside it, if the gzip un-gzips to anything but the record as stored
    (no first view in it, no timestamp in its header), or if it changes when the version's first view is written later
    or the version is written again."""
    spec = _spec("record-gzips", fan_out=2, full_share=1e9)
    night = _Night(26)
    records = await _night(writer, spec, night, 3)
    directory = _files(root, spec)
    for record in records:
        packed = file_set_gzip_path(root, spec.set_name, spec.cut, "versions", record.version, str(record.version))
        assert packed == directory / "versions" / f"{record.version}.json.gz"
        raw = await asyncio.to_thread(packed.read_bytes)
        assert raw[4:8] == b"\x00\x00\x00\x00", "no timestamp in the gzip header"
        assert gzip.decompress(raw) == await asyncio.to_thread(
            (directory / "versions" / f"{record.version}.json").read_bytes
        )
        body = json.loads(gzip.decompress(raw))
        assert body["version"] == str(record.version) and body["live"] == dict(record.live)
        assert [entry for entry in [*body["written"], *body["live"]["files"]] if entry["kind"] == "first"] == []
    gzipped = file_set_gzip_path(root, spec.set_name, spec.cut, "versions", 3, 3)
    before = await asyncio.to_thread(gzipped.read_bytes)
    first = await writer.write_first(spec, 3, {"view": pa.table({"n": [1, 2]})})
    assert first.live["files"][-1]["kind"] == "first", "the record as answered names the first view"
    assert await asyncio.to_thread(gzipped.read_bytes) == before, "the stored gzip never takes the first view"
    assert "first" not in {entry["kind"] for entry in json.loads(gzip.decompress(before))["written"]}
    again = await writer.write_version(spec, 3, *_Night(26).step(), data_time=_at(3))
    assert again.already_existed is True
    assert await asyncio.to_thread(gzipped.read_bytes) == before


async def test_a_record_written_before_its_gzip_was_stored_has_none(writer: FileSetWriter, root: Path) -> None:
    """Flips if a record written before record gzips were stored is given one after the fact by a later version's
    write or a read: its gzip's path names nothing (a server answers not found), and the next version's record has
    its own."""
    spec = _spec("record-gzip-older", full_share=1e9)
    night = _Night(27)
    await _night(writer, spec, night, 1)
    older = file_set_gzip_path(root, spec.set_name, spec.cut, "versions", 1, 1)
    older.unlink()
    assert await writer.record(spec.set_name, spec.cut, 1) is not None
    await writer.write_version(spec, 2, *night.step(), data_time=_at(2))
    assert not older.exists()
    with pytest.raises(FileNotFoundError):
        await asyncio.to_thread(older.read_bytes)
    assert file_set_gzip_path(root, spec.set_name, spec.cut, "versions", 2, 2).is_file()


def test_a_gzip_path_names_a_version_records_gzip(root: Path) -> None:
    """a version record's gzip is ``versions/<v>.json.gz``, named by one version given as both ends (numbers or a
    record's strings alike), under a nested set's directory as any file's; a span whose ends differ is refused."""
    expected = root / ".file-sets" / "overview" / "TX" / "versions" / "7.json.gz"
    assert file_set_gzip_path(root, "overview", "TX", "versions", 7, "7") == expected
    nested = root / ".file-sets" / "cat" / ".sets" / "s1" / ".sets" / "r" / "TX" / "versions" / "0.json.gz"
    assert file_set_gzip_path(root, "cat/s1/r", "TX", "versions", "0", 0) == nested
    for start, end in ((7, 8), (8, 7), ("7", "07x")):
        with pytest.raises(ValueError):
            file_set_gzip_path(root, "overview", "TX", "versions", start, end)


def _wide(rows: int, seed: int, start: int = 0) -> pa.Table:
    """a wide newest-value table at real size: an LSF-like row of text keys and numbers. Blocking: on a thread."""
    rng = np.random.default_rng(seed)
    at = np.arange(start, start + rows)
    labels = pa.array([f"label-{n:04d}" for n in range(1000)])
    columns: dict[str, Any] = {
        "race_id": pa.array([f"race-{n:05d}" for n in range(at[-1] // 50 + 1)]).take(pa.array(at // 50)),
        "county": pa.array(at % 50, pa.int32()),
    }
    for index in range(8):
        columns[f"v{index}"] = pa.array(rng.random(rows), pa.float64())
    for index in range(4):
        columns[f"n{index}"] = pa.array(rng.integers(0, 1 << 40, rows), pa.int64())
    for index in range(3):
        columns[f"t{index}"] = labels.take(pa.array(rng.integers(0, 1000, rows)))
    return pa.table(columns)


def _wide_spec(rows: pa.Table, **tiering: Any) -> FileSetSpec:
    schema = pa.schema([field.with_nullable(field.name not in ("race_id", "county")) for field in rows.schema])
    return FileSetSpec(
        set_name="speed",
        cut="TX",
        tables={"lsf": FileSetTable(schema=schema, key=("race_id", "county"), kind="newest")},
        **tiering,
    )


#: one version's delta, written in this or less, from the worker's hand-off to its record: the design's peak delta,
#: 1.8 MB of rows (Race Detail's LSF newest rows, ``build-plan-frontend-full-and-delta-loads.md`` "Numbers the budgets
#: come from", measured 2026-11-08 on the election-night capture), against PLAN 2 chunk 06's budget of 1 s
_DELTA_SECONDS = 1.0
_DELTA_BYTES = int(1.8e6)
#: a full rebuilt by merge, in this or less: the design's largest one-load report, 13 MB as Arrow (same table, "8 of
#: 11 reports fit as one load: 1-13 MB"), against chunk 06's budget of 2 s
_FULL_SECONDS = 2.0
_FULL_BYTES = int(13e6)


@pytest.fixture
def quiet_writer(tmp_path: Path, root: Path) -> Iterator[tuple[ProcessWorkers, FileSetWriter]]:
    workers = ProcessWorkers(workers=1, name="test file set speed")
    store = SharedArrowStore(tmp_path / "shm", max_bytes=4 << 30)
    yield workers, FileSetWriter(root, workers=workers, handoff=store)


@pytest.mark.loop_timing
async def test_a_peak_delta_is_written_within_its_budget(
    quiet_writer: tuple[ProcessWorkers, FileSetWriter], capsys: pytest.CaptureFixture[str]
) -> None:
    """one version's 1.8 MB of changed rows, written as its delta in the worker, in 1 s or less."""
    workers, writer = quiet_writer
    try:
        per_row = (await asyncio.to_thread(_wide, 1000, 1)).nbytes / 1000
        full = await asyncio.to_thread(_wide, int(_FULL_BYTES / per_row), 2)
        spec = _wide_spec(full, full_share=1e9)
        await writer.write_full(spec, 0, {"lsf": full}, data_time=_at(0))
        changed = await asyncio.to_thread(_wide, int(_DELTA_BYTES / per_row), 3, full.num_rows // 2)
        await writer.write_version(
            spec, 1, {"lsf": await asyncio.to_thread(_wide, 10, 4)}, {}, data_time=_at(1)
        )  # the worker warm, as on the night
        began = asyncio.get_running_loop().time()
        record = await writer.write_version(spec, 2, {"lsf": changed}, {}, data_time=_at(2))
        took = asyncio.get_running_loop().time() - began
    finally:
        await workers.close()
    with capsys.disabled():
        print(
            f"\nfile set delta: {changed.nbytes / 1e6:.2f} MB of rows, {record.written[0]['bytes'] / 1e6:.2f} MB "
            f"file, {took * 1000:.0f} ms (budget {_DELTA_SECONDS * 1000:.0f} ms)"
        )
    assert changed.nbytes >= _DELTA_BYTES * 0.95
    assert took <= _DELTA_SECONDS


@pytest.mark.loop_timing
async def test_a_full_rebuilt_by_merge_is_within_its_budget(
    quiet_writer: tuple[ProcessWorkers, FileSetWriter], capsys: pytest.CaptureFixture[str]
) -> None:
    """a 13 MB full plus the deltas since it (each 1.8 MB, half its size in all) merged into a new full, in the
    version's own write, in 2 s or less."""
    workers, writer = quiet_writer
    try:
        per_row = (await asyncio.to_thread(_wide, 1000, 1)).nbytes / 1000
        full = await asyncio.to_thread(_wide, int(_FULL_BYTES / per_row), 2)
        spec = _wide_spec(full)
        await writer.write_full(spec, 0, {"lsf": full}, data_time=_at(0))
        step = int(_DELTA_BYTES / per_row)
        version = 0
        record = None
        took = 0.0
        while record is None or not any(entry["kind"] == "full" for entry in record.written):
            version += 1
            changed = await asyncio.to_thread(_wide, step, 10 + version, (version * step) % full.num_rows)
            began = asyncio.get_running_loop().time()
            record = await writer.write_version(spec, version, {"lsf": changed}, {}, data_time=_at(version))
            took = asyncio.get_running_loop().time() - began
    finally:
        await workers.close()
    rebuilt = [entry for entry in record.written if entry["kind"] == "full"][0]
    with capsys.disabled():
        print(
            f"\nfile set full by merge: {full.nbytes / 1e6:.2f} MB of rows, {version} deltas, "
            f"{rebuilt['bytes'] / 1e6:.2f} MB file, {took * 1000:.0f} ms (budget {_FULL_SECONDS * 1000:.0f} ms)"
        )
    assert full.nbytes >= _FULL_BYTES * 0.95
    assert took <= _FULL_SECONDS


# -- a definition changed under existing files: rebuilt whole, never patched (the owner's ruling, 2026-12-10) ----------

#: ``counts`` as an older definition declared it: without ``name`` (the definition then gained the column)
_COUNTS_BEFORE = pa.schema([field for field in _COUNTS if field.name != "name"])


def _redefined_spec(set_name: str, counts: pa.Schema, **tiering: Any) -> FileSetSpec:
    """a set of ``counts`` alone, its columns ``counts``; tiered as given."""
    table = FileSetTable(schema=counts, key=("race_id", "county"), kind="newest")
    return FileSetSpec(set_name=set_name, cut="TX", tables={"counts": table}, **tiering)


def _counts(schema: pa.Schema, races: Iterable[str]) -> pa.Table:
    """one row a race in county 1, every declared column filled."""
    rows = [{"race_id": race, "county": 1, "votes": 10, "pct": 0.5, "name": f"n-{race}"} for race in races]
    return pa.Table.from_pylist([{field.name: row[field.name] for field in schema} for row in rows], schema=schema)


#: the key a file's entry says the definition it was written under by (the listing's format, as a reader sees it)
_DEFINED = "defined"


def _opens(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """every file this process memory-maps from now on, by name: a file-set job reads a listed file's streams only
    that way (the job run here, ``as_the_pool``)."""
    opened: list[str] = []
    mapping = pa.memory_map

    def counted(path: str, *args: Any, **kwargs: Any) -> Any:
        opened.append(Path(path).name)
        return mapping(path, *args, **kwargs)

    monkeypatch.setattr(pa, "memory_map", counted)
    return opened


def _live_json(root: Path, spec: FileSetSpec) -> dict[str, Any]:
    return dict(json.loads((_files(root, spec) / "live.json").read_bytes()))


async def test_a_version_onto_a_full_of_an_older_narrower_definition_is_refused_whole_and_the_old_full_stays_live(
    writer: FileSetWriter, root: Path
) -> None:
    """Flips if a version whose table gained a column is written onto the full written before (its delta appended,
    then the full rebuilt by merge failing its cast: the 2026-12-10 dev pass, 252 cuts), if a refused version leaves a
    delta saved and unlisted, if the old full stops being served before the new one is whole, or if the whole rewrite
    does not hold the new column. A full share this small rebuilds the full at the first version, where the old code
    cast the narrower full and failed."""
    before = _redefined_spec("redefined", _COUNTS_BEFORE, full_share=1e-9)
    after = _redefined_spec("redefined", _COUNTS, full_share=1e-9)
    directory = _files(root, before)
    await writer.write_full(before, 0, {"counts": _counts(_COUNTS_BEFORE, ["r1", "r2"])}, data_time=_at(0))
    with pytest.raises(Exception) as refused:
        await writer.write_version(after, 1, {"counts": _counts(_COUNTS, ["r3"])}, {}, data_time=_at(1))
    assert not (directory / "d").exists(), "the refused version left a delta saved and unlisted"
    assert not (directory / "versions" / "1.json").exists()
    assert type(refused.value).__name__ == "FileSetRedefinedError", refused.value
    assert "counts" in str(refused.value)
    live = await asyncio.to_thread(_live_json, root, before)
    assert live["version"] == "0" and [entry["name"] for entry in live["live"]["files"]] == ["full/0-0.arrow"], (
        "the old full stopped being served before the new one was whole"
    )
    # the caller's whole rewrite, at a version above the live one: the new definition, every row
    whole = await writer.write_full(after, 1, {"counts": _counts(_COUNTS, ["r1", "r2", "r3"])}, data_time=_at(1))
    assert [entry["name"] for entry in whole.live["files"]] == ["full/1-1.arrow"]
    rewritten = (await asyncio.to_thread(_read, root, after, whole.live["files"][0]))["counts"]
    assert rewritten.column_names == _COUNTS.names and rewritten.num_rows == 3
    assert rewritten["name"].to_pylist() == ["n-r1", "n-r2", "n-r3"]
    # and the next version, under the definition its full was written with, is a version as ever
    after_whole = await writer.write_version(after, 2, {"counts": _counts(_COUNTS, ["r4"])}, {}, data_time=_at(2))
    assert after_whole.version == 2 and {entry["kind"] for entry in after_whole.written} >= {"d"}


def _no_change_version(root: Path, spec: FileSetSpec, version: int) -> dict[str, Any]:
    """a version that changes nothing, the job run here (``as_the_pool``): what the chain's check costs alone."""
    return dict(
        json.loads(
            as_the_pool(
                write_file_set_version_job,
                str(root),
                spec.set_name,
                spec.cut,
                version,
                file_set_time(_at(version)),
                spec.plans(),
                (),
                spec.fan_out,
                spec.levels,
                spec.full_share,
                None,
            )
        )
    )


def test_an_unchanged_definition_opens_no_listed_file_and_records_the_definition_on_each_entry(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a version written under the definition its chain was written with reads any listed file to check it
    (the check is the entries' digests in the ``live.json`` the job reads already; the owner: "costing nothing extra
    for a cut whose definition is unchanged"), or if the entries a write lists stop saying the definition they were
    written under. Plan-style: the job's opens of listed files are counted (``_streams_in``, every read of a file's
    streams), as the night-size change cost (``test_cut_updates``' ``test_a_five_key_change_at_night_size_...``)
    holds the whole pass to the change's size."""
    spec = _spec("defined-unchanged", full_share=1e9)
    as_the_pool(
        write_file_set_full_job, str(root), spec.set_name, spec.cut, 0, file_set_time(_at(0)), spec.plans(), (), None
    )
    opened = _opens(monkeypatch)
    for version in (1, 2, 3):
        record = _no_change_version(root, spec, version)
        assert all(_DEFINED in entry for entry in record["live"]["files"]), record["live"]
    assert opened == [], f"a version under an unchanged definition read listed files: {opened}"
    full = _live_json(root, spec)["live"]["files"][0]
    assert set(full[_DEFINED]) == set(spec.tables), "the full does not say every table it holds"


def test_an_entry_listed_before_the_definition_was_recorded_is_read_once_and_carried_on(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if an entry from a writer before the definition was recorded (no ``defined``: the upgrade, or an older
    pod in a rollout) is taken as a new definition (a whole rebuild of every cut at the upgrade) or is read again by
    every later writer, or if such a chain of an older definition is not refused: its full's own streams say what it
    was written with, read once, and the next chain carries it."""
    spec = _spec("defined-legacy", full_share=1e9)
    as_the_pool(
        write_file_set_full_job, str(root), spec.set_name, spec.cut, 0, file_set_time(_at(0)), spec.plans(), (), None
    )
    live_path = _files(root, spec) / "live.json"
    held = json.loads(live_path.read_bytes())
    for entry in held["live"]["files"]:
        entry.pop(_DEFINED, None)
    live_path.write_bytes(json.dumps(held, sort_keys=True).encode())
    opened = _opens(monkeypatch)
    _no_change_version(root, spec, 1)
    _no_change_version(root, spec, 2)
    assert opened == ["0-0.arrow"], f"the older entry was not read exactly once: {opened}"
    # the same older chain under a narrower declaration of counts: refused, nothing written
    narrower = FileSetSpec(
        set_name="defined-legacy-narrower",
        cut="TX",
        tables={**_TABLES, "counts": FileSetTable(schema=_COUNTS_BEFORE, key=("race_id", "county"), kind="newest")},
        full_share=1e9,
    )
    as_the_pool(
        write_file_set_full_job,
        str(root),
        narrower.set_name,
        narrower.cut,
        0,
        file_set_time(_at(0)),
        spec.plans(),
        (),
        None,
    )
    other = _files(root, narrower) / "live.json"
    stripped = json.loads(other.read_bytes())
    for entry in stripped["live"]["files"]:
        entry.pop(_DEFINED, None)
    other.write_bytes(json.dumps(stripped, sort_keys=True).encode())
    with pytest.raises(file_set_files.FileSetRedefinedError):
        _no_change_version(root, narrower, 1)
    assert not (_files(root, narrower) / "d").exists()


# -- a full at a version already listed is that full, or refused (the owner's ruling, 2026-12-10) ----------------------


async def test_a_full_at_a_version_a_delta_listed_is_refused_and_the_listing_stands(
    writer: FileSetWriter, root: Path
) -> None:
    """Flips if a full asked at a version its cut already listed by a delta (a reset's whole rewrite at the number the
    cut stood at, other positions) is answered with the delta's record as "already there" and writes nothing: its
    caller then takes its rewrite for landed while the cut serves the pre-reset files (the 2026-12-10 dev log, 128
    ``AdvanceNotListedError``). Refused, a ``VersionOvertakenError`` naming both positions; the listing unchanged and
    nothing deleted. A full of the version retried is still found, with the listed positions (the owner's 2026-12-09
    takeover rule, which ``test_cut_claims`` holds)."""
    spec = _spec("listed-otherwise")
    night = _Night(31)
    tables = night.tables()
    first = await writer.write_full(spec, 4, tables, data_time=_at(4), reached={"results": "inc:10"})
    rows, deletes = night.step()
    delta = await writer.write_version(
        spec, 5, rows, deletes, data_time=_at(5), start={"results": "inc:10"}, reached={"results": "inc:11"}
    )
    cut_dir = _files(root, spec)
    # every file of the cut, its bytes and its write time: the version's own job may have rebuilt its full by merge
    # (a ``full/5-5`` of the delta's record), so "writes nothing" is that no file is added, changed, touched or gone
    before = {
        path.relative_to(cut_dir): (await asyncio.to_thread(path.read_bytes), path.stat().st_mtime_ns)
        for path in cut_dir.rglob("*")
        if path.is_file()
    }
    with pytest.raises(VersionOvertakenError) as refused:
        await writer.write_full(spec, 5, night.tables(), data_time=_at(5), reached={"results": "inc:20"})
    assert type(refused.value).__name__ == "VersionListedOtherwiseError", "answered the delta's record as this full's"
    assert "inc:11" in str(refused.value) and "inc:20" in str(refused.value), refused.value
    after = {
        path.relative_to(cut_dir): (await asyncio.to_thread(path.read_bytes), path.stat().st_mtime_ns)
        for path in cut_dir.rglob("*")
        if path.is_file()
    }
    assert after.keys() == before.keys(), f"files added or gone: {sorted(map(str, after.keys() ^ before.keys()))}"
    assert after == before, "the refused full wrote over a file of the cut (the listing, a record or a data file)"
    assert all((cut_dir / entry["name"]).exists() for entry in delta.live["files"]), "a listed file went"
    # a full of a version a full listed: found, its positions the listed ones (a claim judges them)
    again = await writer.write_full(spec, 4, tables, data_time=_at(4), reached={"results": "inc:30"})
    assert again.already_existed is True and again == first
    assert again.positions.reached == {"results": "inc:10"}


# -- a file's key is part of its definition (the owner's ruling, 2026-12-11 06:06Z: rebuilt whole, never refused) -----


def _keyed_spec(set_name: str, key: tuple[str, ...]) -> FileSetSpec:
    """a set of ``counts`` alone, keyed ``key``; its full never rebuilt by merge (only the definition decides)."""
    table = FileSetTable(schema=_COUNTS, key=key, kind="newest")
    return FileSetSpec(set_name=set_name, cut="TX", tables={"counts": table}, full_share=1e9)


#: the counts key before, and the keys a definition may change it to: reordered, or a key column gained
_KEY_BEFORE = ("race_id", "county")
_KEYS_AFTER = {"reordered": ("county", "race_id"), "gains_a_column": ("race_id", "county", "votes")}


#: what a digest holding the key starts with, as the entries on the volumes spell it: the keyed form's prefix
_KEYED_FORM = "k1:"


def _columns_only_form(schema: pa.Schema) -> str:
    """a table's columns-only digest as every entry before the key was recorded spells it on the volumes: 16 hex
    characters of the columns' names and types, the delete marker left out."""
    columns = [[field.name, str(field.type)] for field in schema if field.name != file_set_files.DELETED_COLUMN]
    return hashlib.sha256(json.dumps(columns, separators=(",", ":")).encode()).hexdigest()[:16]


async def _recorded_digest(writer: FileSetWriter, root: Path, set_name: str, key: tuple[str, ...]) -> str:
    """the digest a full of ``counts`` keyed ``key`` records for it in ``live.json``, written as any caller writes one."""
    spec = _keyed_spec(set_name, key)
    await writer.write_full(spec, 0, {"counts": _counts(_COUNTS, ["r1"])}, data_time=_at(0))
    return str((await asyncio.to_thread(_live_json, root, spec))["live"]["files"][0][_DEFINED]["counts"])


async def test_the_digest_holds_the_key_in_order_and_says_its_form(writer: FileSetWriter, root: Path) -> None:
    """Flips if a file's recorded definition leaves its key out (a reordered key, or one that gained a column, read as
    the same definition: the cut patched by deltas keyed the new way onto a full keyed the old way), if it stops
    saying its form (a record from before the key was recorded then compared as a keyed one: every cut rebuilt at
    the roll), or if the columns-only form recorded before drifts from the bytes already on the volumes: a full whose
    entry holds that form, the columns unchanged, takes the next version as a delta, never rebuilt."""
    keyed = await _recorded_digest(writer, root, "digest-before", _KEY_BEFORE)
    assert keyed.startswith(_KEYED_FORM)
    assert keyed == await _recorded_digest(writer, root, "digest-again", _KEY_BEFORE), "one key, two digests"
    for change, key in _KEYS_AFTER.items():
        assert await _recorded_digest(writer, root, f"digest-{change}", key) != keyed, key
    # the columns-only form as every entry before this recorded it, read by the writer as the same columns
    before = _columns_only_form(_COUNTS)
    assert not before.startswith(_KEYED_FORM)
    spec = _keyed_spec("digest-columns-only", _KEY_BEFORE)
    await writer.write_full(spec, 0, {"counts": _counts(_COUNTS, ["r1"])}, data_time=_at(0))
    live_path = _files(root, spec) / "live.json"
    held = json.loads(await asyncio.to_thread(live_path.read_bytes))
    for entry in held["live"]["files"]:
        entry[_DEFINED] = {"counts": before}
    live_path.write_bytes(json.dumps(held, sort_keys=True).encode())
    moved = await writer.write_version(spec, 1, {"counts": _counts(_COUNTS, ["r2"])}, {}, data_time=_at(1))
    assert [entry["kind"] for entry in moved.written] == ["d"], "the columns-only form read as another definition"
    assert moved.live["files"][0]["name"] == "full/0-0.arrow"


@pytest.mark.parametrize("change", sorted(_KEYS_AFTER))
async def test_a_version_onto_a_full_keyed_otherwise_is_refused_whole_and_the_old_full_stays_live(
    writer: FileSetWriter, root: Path, change: str
) -> None:
    """Flips if a version whose table's key changed (reordered, or a key column gained) is written onto the full keyed
    the old way (a delta keyed the new way merged over rows sorted and keyed the old way), if the refusal leaves a
    delta saved and unlisted, if the old full stops being served before the new one is whole, or if the cut written
    whole under the new key does not advance by versions after: the key is part of the definition, and the cut takes
    the road a changed column takes."""
    before = _keyed_spec(f"rekeyed-{change}", _KEY_BEFORE)
    after = _keyed_spec(f"rekeyed-{change}", _KEYS_AFTER[change])
    directory = _files(root, before)
    await writer.write_full(before, 0, {"counts": _counts(_COUNTS, ["r1", "r2"])}, data_time=_at(0))
    with pytest.raises(file_set_files.FileSetRedefinedError) as refused:
        await writer.write_version(after, 1, {"counts": _counts(_COUNTS, ["r3"])}, {}, data_time=_at(1))
    assert "counts" in str(refused.value) and refused.value.unfit, refused.value
    assert not (directory / "d").exists(), "the refused version left a delta saved and unlisted"
    live = await asyncio.to_thread(_live_json, root, before)
    assert live["version"] == "0" and [entry["name"] for entry in live["live"]["files"]] == ["full/0-0.arrow"], (
        "the old full stopped being served before the new one was whole"
    )
    whole = await writer.write_full(after, 1, {"counts": _counts(_COUNTS, ["r1", "r2", "r3"])}, data_time=_at(1))
    assert [entry["name"] for entry in whole.live["files"]] == ["full/1-1.arrow"]
    assert (await asyncio.to_thread(_read, root, after, whole.live["files"][0]))["counts"].num_rows == 3
    next_one = await writer.write_version(after, 2, {"counts": _counts(_COUNTS, ["r4"])}, {}, data_time=_at(2))
    assert next_one.version == 2 and [entry["kind"] for entry in next_one.written] == ["d"]


async def test_an_entry_recording_the_columns_only_form_is_compared_in_that_form(
    writer: FileSetWriter, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a set written before the key was recorded (each entry's digest the columns-only form) is rebuilt at the
    first version after the roll though nothing changed (every cut of every set written whole for no change of
    definition), if such a chain is read from its files to tell, or if its columns are no longer checked: the next
    versions under the same columns and key keep the full and add deltas, no listed file opened, each new entry
    recording the keyed form; the same chain under other columns is refused."""
    spec = _spec("defined-columns-only", full_share=1e9)
    night = _Night(7)
    await writer.write_full(spec, 0, night.tables(), data_time=_at(0))
    live_path = _files(root, spec) / "live.json"
    held = json.loads(await asyncio.to_thread(live_path.read_bytes))
    old_form = {name: _columns_only_form(table.schema) for name, table in spec.tables.items()}
    for entry in held["live"]["files"]:
        entry[_DEFINED] = old_form
    live_path.write_bytes(json.dumps(held, sort_keys=True).encode())
    opened = _opens(monkeypatch)
    record = _no_change_version(root, spec, 1)
    assert opened == [], f"a columns-only record was read from its files: {opened}"
    assert record["live"]["files"][0]["name"] == "full/0-0.arrow", "a set of an unchanged definition was rebuilt"
    assert record["live"]["files"][0][_DEFINED] == old_form, "the full's own record was rewritten"
    rows, deletes = night.step()
    moved = await writer.write_version(spec, 2, rows, deletes, data_time=_at(2))
    files = moved.live["files"]
    assert files[0]["name"] == "full/0-0.arrow" and [entry["kind"] for entry in moved.written] == ["d"], moved.written
    assert all(digest.startswith(_KEYED_FORM) for digest in files[-1][_DEFINED].values())
    # the same old-form full under a narrower declaration of counts is still refused
    narrower = FileSetSpec(
        set_name=spec.set_name,
        cut=spec.cut,
        tables={**_TABLES, "counts": FileSetTable(schema=_COUNTS_BEFORE, key=("race_id", "county"), kind="newest")},
        full_share=1e9,
    )
    with pytest.raises(file_set_files.FileSetRedefinedError):
        _no_change_version(root, narrower, 3)
