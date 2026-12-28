"""a file set version that clears key prefixes (:meth:`FileSetWriter.write_version`'s ``cleared``): every key starting
with given values gone, applied before the version's rows. What a browser rebuilds from the files is the truth through
singles, bundles of one and two levels and a full rebuilt by merge; the file is listed under a marked kind and the
chain's listing in format 2, so a reader from before clears refuses it; the bytes are the format's; the cost is the
prefixes' and the rows', never another table's; and the shared vectors (``file_set_clears_vectors``, shipped in the wheel,
:mod:`threetears.core.testing.shared_vectors`, and run by the SDK's ``web-report/test``) hold, so the two readers agree.

The browser's reading is modelled here in plain Python (:func:`_apply`), from the format alone, so the writer's Arrow
merges are checked against an independent reading of the same rule. Run this file as a script with
``--write-vectors`` to write the vectors again after a deliberate change of format (raise their ``format`` when a key's
meaning changes; the SDK takes them from the 3tears it installs).
"""

from __future__ import annotations

import asyncio
import base64
import json
import sys
import tempfile
from collections.abc import AsyncIterator, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.ipc as pa_ipc
import pytest

from threetears.core.arrow_keys import PREFIX_WIDTH, KeyPrefixError, prefix_table_schema
from threetears.core.collections.file_sets import (
    FILE_SET_KINDS,
    FileSetSpec,
    FileSetTable,
    FileSetVersion,
    FileSetWriter,
    live_files,
)
from threetears.core.collections.file_set_files import file_set_dir, read_live_merged
from threetears.core.process_workers import ProcessWorkers
from threetears.core.shared_arrow import SharedArrowStore
from threetears.core.testing.shared_vectors import VECTORS_FORMATS, load_vectors, vectors_bytes

#: the vectors' source, where ``--write-vectors`` writes them; the tests read what the installed package ships
_VECTORS = (
    Path(__file__).resolve().parents[3] / "src/threetears/core/testing/shared_vectors/file_set_clears_vectors.json"
)
_T0 = datetime(2026, 11, 3, 23, 0, tzinfo=UTC)
_TYPES = {"int64": pa.int64(), "string": pa.string()}
#: what the served paths of a vector's files start with (``live_files``' ``url_prefix``)
_PREFIX = "set"

Rows = dict[tuple[Any, ...], dict[str, Any]]


def _at(version: int) -> datetime:
    return _T0 + timedelta(minutes=version)


@pytest.fixture
def root(tmp_path: Path) -> Path:
    made = tmp_path / "volume"
    made.mkdir()
    return made


@pytest.fixture
async def writer(tmp_path: Path, root: Path) -> AsyncIterator[FileSetWriter]:
    workers = ProcessWorkers(workers=2, name="test file set clears")
    store = SharedArrowStore(tmp_path / "shm", max_bytes=1 << 30)
    try:
        yield FileSetWriter(root, workers=workers, handoff=store)
    finally:
        await workers.close()


# -- the cases, shared with the SDK --------------------------------------------------------------------------------

_ROWS_TABLE = {
    "columns": [["g", "int64", False], ["k", "string", False], ["v", "int64", True]],
    "key": ["g", "k"],
    "kind": "newest",
}
_OTHER_TABLE = {"columns": [["id", "int64", False], ["v", "string", True]], "key": ["id"], "kind": "newest"}


def _grid(groups: Sequence[int], keys: str, value: int = 0) -> list[dict[str, Any]]:
    return [{"g": g, "k": k, "v": value + g * 10 + n} for g in groups for n, k in enumerate(keys)]


#: each case: its tables, tiering, full rows, and each version's rows, deletes and cleared prefixes (a table -> a list
#: of prefix tables, each one width's prefixes as rows)
_CASES: list[dict[str, Any]] = [
    {
        "name": "a delta, a clear, then an upsert under the cleared prefix, folded in one bundle",
        "tables": {"rows": _ROWS_TABLE, "other": _OTHER_TABLE},
        "fan_out": 3,
        "levels": 1,
        "full_share": 1e9,
        "full": {"rows": _grid([1, 2, 3], "ab"), "other": [{"id": n, "v": f"o{n}"} for n in range(4)]},
        "versions": [
            {"rows": {"rows": [{"g": 1, "k": "c", "v": 100}, {"g": 2, "k": "a", "v": 101}]}},
            {"cleared": {"rows": [[{"g": 1}]]}},
            {"rows": {"rows": [{"g": 1, "k": "a", "v": 102}]}},
        ],
    },
    {
        "name": "two widths cleared beside rows under them, a delete before and after",
        "tables": {"rows": _ROWS_TABLE},
        "fan_out": 3,
        "levels": 1,
        "full_share": 1e9,
        "full": {"rows": _grid([1, 2, 3], "abc")},
        "versions": [
            {"deletes": {"rows": [{"g": 2, "k": "a"}]}, "rows": {"rows": [{"g": 3, "k": "d", "v": 200}]}},
            {
                "cleared": {"rows": [[{"g": 3}], [{"k": "b", "g": 2}, {"g": 1, "k": "c"}]]},
                "rows": {"rows": [{"g": 3, "k": "z", "v": 201}, {"g": 2, "k": "b", "v": 202}]},
            },
            {
                # (1, b) both deleted and written: deletes apply before upserts, so it ends written
                "deletes": {"rows": [{"g": 3, "k": "z"}, {"g": 1, "k": "b"}]},
                "rows": {"rows": [{"g": 1, "k": "c", "v": 203}, {"g": 1, "k": "b", "v": 205}]},
            },
            {"rows": {"rows": [{"g": 4, "k": "a", "v": 204}]}},
        ],
    },
    {
        "name": "a reset (the empty prefix) and the rows written after it, between two deltas, in one bundle",
        "tables": {"rows": _ROWS_TABLE, "other": _OTHER_TABLE},
        "fan_out": 3,
        "levels": 1,
        "full_share": 1e9,
        "full": {"rows": _grid([1, 2, 3], "abc"), "other": [{"id": n, "v": f"o{n}"} for n in range(3)]},
        "versions": [
            {"rows": {"rows": [{"g": 1, "k": "d", "v": 500}], "other": [{"id": 9, "v": "o9"}]}},
            {
                "cleared": {"rows": [[{}]]},
                "rows": {
                    "rows": [{"g": 7, "k": "a", "v": 501}, {"g": 7, "k": "b", "v": 502}, {"g": 8, "k": "a", "v": 503}]
                },
            },
            {"rows": {"rows": [{"g": 9, "k": "a", "v": 504}]}},
        ],
    },
    {
        "name": "clears folded through bundles of two levels",
        "tables": {"rows": _ROWS_TABLE},
        "fan_out": 2,
        "levels": 2,
        "full_share": 1e9,
        "full": {"rows": _grid([1, 2, 3, 4], "ab")},
        "versions": [
            {"cleared": {"rows": [[{"g": 1}]]}, "rows": {"rows": [{"g": 1, "k": "x", "v": 300}]}},
            {"rows": {"rows": [{"g": 2, "k": "a", "v": 301}, {"g": 1, "k": "y", "v": 302}]}},
            {"cleared": {"rows": [[{"g": 1}, {"g": 2}]]}},
            {"rows": {"rows": [{"g": 2, "k": "q", "v": 303}]}, "deletes": {"rows": [{"g": 4, "k": "b"}]}},
            {"rows": {"rows": [{"g": 5, "k": "a", "v": 304}]}},
        ],
    },
    {
        "name": "a full rebuilt by merge over a clear",
        "tables": {"rows": _ROWS_TABLE},
        "fan_out": 10,
        "levels": 1,
        "full_share": 1e-9,
        "full": {"rows": _grid([1, 2], "abc")},
        "versions": [
            {"cleared": {"rows": [[{"g": 2}]]}, "rows": {"rows": [{"g": 2, "k": "n", "v": 400}]}},
            {"rows": {"rows": [{"g": 1, "k": "a", "v": 401}]}},
        ],
    },
    {
        # the full's first stream (``other``, first in name order) holds no row, and the clear-only version's rows
        # stream holds none: each is one batch of no row, which a reader must take as that table's and read on
        "name": "an empty table first in the full, then a version that only clears, then rows in both tables",
        "tables": {"rows": _ROWS_TABLE, "other": _OTHER_TABLE},
        "fan_out": 3,
        "levels": 1,
        "full_share": 1e9,
        "full": {"rows": _grid([1, 2], "ab")},
        "versions": [
            {"cleared": {"rows": [[{}]]}},
            {"rows": {"rows": [{"g": 6, "k": "a", "v": 600}], "other": [{"id": 1, "v": "o1"}]}},
        ],
    },
]


def _schema(table: Mapping[str, Any]) -> pa.Schema:
    return pa.schema([pa.field(name, _TYPES[kind], nullable=nullable) for name, kind, nullable in table["columns"]])


def _spec(case: Mapping[str, Any], set_name: str) -> FileSetSpec:
    tables = {
        name: FileSetTable(schema=_schema(table), key=tuple(table["key"]), kind=table["kind"])
        for name, table in case["tables"].items()
    }
    return FileSetSpec(
        set_name=set_name,
        cut="whole",
        tables=tables,
        fan_out=case["fan_out"],
        levels=case["levels"],
        full_share=case["full_share"],
    )


def _arrow(rows: list[dict[str, Any]], table: Mapping[str, Any], columns: Sequence[str] | None = None) -> pa.Table:
    schema = _schema(table)
    named = list(columns) if columns is not None else schema.names
    return pa.Table.from_pylist(rows, schema=pa.schema([schema.field(name) for name in named]))


def _key_of(row: Mapping[str, Any], key: Sequence[str]) -> tuple[Any, ...]:
    return tuple(row[name] for name in key)


def _truth(case: Mapping[str, Any]) -> dict[str, Rows]:
    """the rows after every version, from the case's own words: each version's prefixes clear first, then its
    deletes, then its upserts."""
    keys = {name: table["key"] for name, table in case["tables"].items()}
    held: dict[str, Rows] = {
        name: {_key_of(row, keys[name]): dict(row) for row in case["full"].get(name, [])} for name in case["tables"]
    }
    for version in case["versions"]:
        for name, widths in version.get("cleared", {}).items():
            prefixes = [prefix for width in widths for prefix in width]
            held[name] = {
                key: row
                for key, row in held[name].items()
                if not any(all(row[c] == v for c, v in prefix.items()) for prefix in prefixes)
            }
        for name, rows in version.get("deletes", {}).items():
            for row in rows:
                held[name].pop(_key_of(row, keys[name]), None)
        for name, rows in version.get("rows", {}).items():
            for row in rows:
                held[name][_key_of(row, keys[name])] = dict(row)
    return held


def _sorted_rows(held: Mapping[str, Rows]) -> dict[str, list[dict[str, Any]]]:
    return {name: [rows[key] for key in sorted(rows)] for name, rows in sorted(held.items())}


async def _write_case(writer: FileSetWriter, case: Mapping[str, Any], set_name: str) -> list[FileSetVersion]:
    spec = _spec(case, set_name)
    full = {name: _arrow(rows, case["tables"][name]) for name, rows in case["full"].items()}
    records = [await writer.write_full(spec, 0, full, data_time=_at(0))]
    for number, version in enumerate(case["versions"], start=1):
        tables = case["tables"]
        rows = {name: _arrow(given, tables[name]) for name, given in version.get("rows", {}).items()}
        deletes = {
            name: _arrow(given, tables[name], tables[name]["key"]) for name, given in version.get("deletes", {}).items()
        }
        cleared = {
            name: [_arrow(width, tables[name], list(width[0])) for width in widths]
            for name, widths in version.get("cleared", {}).items()
        }
        records.append(
            await writer.write_version(spec, number, rows, deletes, data_time=_at(number), cleared=cleared or None)
        )
    return records


# -- the browser's reading, modelled from the format ----------------------------------------------------------------


def _streams(data: bytes) -> list[tuple[dict[str, str], pa.Table]]:
    """a file's streams, each its schema metadata and rows, as ``catchUp.ts`` reads them."""
    reader = pa.BufferReader(data)
    found = []
    while reader.tell() < len(data):
        table = pa_ipc.open_stream(reader).read_all()
        metadata = {key.decode(): value.decode() for key, value in (table.schema.metadata or {}).items()}
        found.append((metadata, table))
    return found


def _apply(held: dict[str, Rows], data: bytes, keys: Mapping[str, Sequence[str]], *, full: bool = False) -> None:
    """a file applied as the browser applies it: per table, every held row under one of its cleared prefixes dropped,
    then its rows put over by key and its markers' keys removed. A full's tables are taken as they are."""
    clears: dict[str, list[dict[str, Any]]] = {}
    rows: dict[str, list[dict[str, Any]]] = {}
    for metadata, table in _streams(data):
        name = metadata["table"]
        if "clears" in metadata:
            assert not full, "a full holds no cleared prefixes"
            # the empty prefix has its own word and no column: every row is under it
            prefixes = [{}] if metadata["clears"] == "all" else table.to_pylist()
            assert metadata["clears"] == "true" or table.num_rows == 0
            clears.setdefault(name, []).extend(prefixes)
        else:
            rows[name] = table.to_pylist()
    for name in sorted({*clears, *rows}):
        if full:
            held[name] = {_key_of(row, keys[name]): row for row in rows[name]}
            continue
        prefixes = clears.get(name, [])
        kept = {
            key: row
            for key, row in held[name].items()
            if not any(all(row[c] == v for c, v in prefix.items()) for prefix in prefixes)
        }
        for row in rows.get(name, []):
            if row.pop("_deleted"):
                kept.pop(_key_of(row, keys[name]), None)
            else:
                kept[_key_of(row, keys[name])] = row
        held[name] = kept


def _plan(listing: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    """the files a browser holding nothing takes (``plan.ts``): the full, then at each version the file reaching
    furthest."""
    files = listing["files"]
    full = next(entry for entry in files if entry["kind"] == "full")
    steps = [full]
    at = int(full["to"])
    while at != int(listing["version"]):
        leaving = [entry for entry in files if entry["kind"] != "full" and int(entry["from"]) == at]
        step = max(leaving, key=lambda entry: int(entry["to"]))
        steps.append(step)
        at = int(step["to"])
    return steps


def _case_vector(root: Path, case: Mapping[str, Any], records: list[FileSetVersion], set_name: str) -> dict[str, Any]:
    """the case as the SDK reads it: its inputs, the truth, the live chain's listing, every version's single, and the
    bytes of each file either names."""
    directory = file_set_dir(root, set_name, "whole")
    listing = live_files(records[-1].live, _PREFIX)
    singles = [
        live_files({"version": "0", "files": [entry]}, _PREFIX)["files"][0]
        for record in records[1:]
        for entry in record.written
        if entry["kind"] in ("d", "md")
    ]
    first_full = live_files({"version": "0", "files": [records[0].written[0]]}, _PREFIX)["files"][0]
    named = [first_full, *listing["files"], *singles]
    files = {
        entry["path"]: base64.b64encode(
            (directory / f"{entry['path'].removeprefix(_PREFIX + '/')}.arrow").read_bytes()
        ).decode()
        for entry in named
    }
    return {
        **case,
        "expected": _sorted_rows(_truth(case)),
        "full_path": first_full["path"],
        "listing": listing,
        "singles": singles,
        "files": dict(sorted(files.items())),
    }


async def _vectors(writer: FileSetWriter, root: Path) -> dict[str, Any]:
    cases = []
    for index, case in enumerate(_CASES):
        set_name = f"vector{index}"
        records = await _write_case(writer, case, set_name)
        cases.append(await asyncio.to_thread(_case_vector, root, case, records, set_name))
    return {
        "format": VECTORS_FORMATS["file_set_clears_vectors"],
        "about": (
            "Shared vectors for file set versions that clear key prefixes. 3tears owns this file and ships it in its "
            'wheel (threetears.core.testing.shared_vectors, load_vectors("file_set_clears_vectors")): written by '
            "packages/core/tests/unit/collections/test_file_set_clears.py (run it with --write-vectors), which checks "
            "on every run that 3tears' writer still writes these files and that they apply to expected; read by the "
            "SDK's web-report/test/localData.clears.test.ts from the 3tears it installs. Each case's files are the "
            "writer's bytes, base64; expected is every table's rows after the last version, sorted by key. Within a "
            "version, cleared prefixes apply first, then deletes, then upserts, so a key both deleted and written "
            "ends written."
        ),
        "cases": cases,
    }


def _decoded(files: Mapping[str, str]) -> dict[str, list[tuple[dict[str, str], list[dict[str, Any]]]]]:
    return {
        path: [(metadata, table.to_pylist()) for metadata, table in _streams(base64.b64decode(data))]
        for path, data in files.items()
    }


def _rebuilt(vector: Mapping[str, Any], paths: Sequence[str]) -> dict[str, list[dict[str, Any]]]:
    keys = {name: table["key"] for name, table in vector["tables"].items()}
    held: dict[str, Rows] = {}
    for index, path in enumerate(paths):
        _apply(held, base64.b64decode(vector["files"][path]), keys, full=index == 0)
    return _sorted_rows(held)


# -- the tests -----------------------------------------------------------------------------------------------------


async def test_the_shared_vectors_hold(writer: FileSetWriter, root: Path) -> None:
    """the vectors the SDK reads are the writer's own today (each file decodes to the same streams, the listings and
    the truth the same), and the files they hold, applied as the browser applies them, give the truth: from nothing
    through the live chain's plan, and through every single."""
    held = load_vectors("file_set_clears_vectors")
    made = await _vectors(writer, root)
    assert {name: held[name] for name in ("format", "about")} == {name: made[name] for name in ("format", "about")}
    assert [case["name"] for case in held["cases"]] == [case["name"] for case in _CASES]
    for case, kept, fresh in zip(_CASES, held["cases"], made["cases"], strict=True):
        assert _decoded(kept["files"]) == _decoded(fresh["files"]), kept["name"]
        assert {name: kept[name] for name in ("expected", "full_path", "listing", "singles", "versions")} == {
            name: fresh[name] for name in ("expected", "full_path", "listing", "singles", "versions")
        }, kept["name"]
        planned = [entry["path"] for entry in _plan(kept["listing"])]
        assert _rebuilt(kept, planned) == kept["expected"], kept["name"]
        singles = [kept["full_path"], *[entry["path"] for entry in kept["singles"]]]
        assert _rebuilt(kept, singles) == kept["expected"], kept["name"]
        # the inputs the file names are the case's own, so a reader of the file sees what was written
        assert {name: kept[name] for name in _INPUTS} == {name: case[name] for name in _INPUTS}, kept["name"]


#: a case's inputs, held in the file as given
_INPUTS = ("name", "tables", "fan_out", "levels", "full_share", "full", "versions")


def test_the_shipped_vectors_are_the_source_written_by_write_vectors() -> None:
    """the installed package's bytes are the source file's (an editable or a built install alike ships what
    ``--write-vectors`` wrote), and the file ends in its newline, as written."""
    assert vectors_bytes("file_set_clears_vectors") == _VECTORS.read_bytes()
    assert (
        _VECTORS.read_text(encoding="utf-8")
        == json.dumps(load_vectors("file_set_clears_vectors"), indent=1, sort_keys=True) + "\n"
    )


async def test_an_empty_first_table_and_a_clear_only_version_hold_one_batch_each(
    writer: FileSetWriter, root: Path
) -> None:
    """the vectors' empty-stream case: the full's empty ``other`` stream, first, and the clear-only version's empty
    rows stream each hold one batch of no row; the reset's stream holds the key's columns and no row."""
    case = _CASES[5]
    records = await _write_case(writer, case, "empties")
    vector = await asyncio.to_thread(_case_vector, root, case, records, "empties")
    full = base64.b64decode(vector["files"][vector["full_path"]])
    assert _batches_per_stream(full) == [("other", 1, 0), ("rows", 1, 4)]
    clear_only = base64.b64decode(vector["files"][vector["singles"][0]["path"]])
    assert _batches_per_stream(clear_only) == [("rows", 1, 0), ("rows", 1, 0)]
    assert [metadata for metadata, _ in _streams(clear_only)] == [{"table": "rows", "clears": "all"}, {"table": "rows"}]
    assert vector["expected"] == {"other": [{"id": 1, "v": "o1"}], "rows": [{"g": 6, "k": "a", "v": 600}]}


async def test_a_bundle_over_a_clear_then_an_upsert_under_it_is_its_singles(writer: FileSetWriter, root: Path) -> None:
    """[delta, clear, upsert under the prefix] folded in one bundle: the bundle is marked (``mb1``) and carries the
    clear, and applied to the full it gives the rows its three singles give, which are the truth."""
    case = _CASES[0]
    records = await _write_case(writer, case, "fold")
    kinds = [[entry["kind"] for entry in record.written] for record in records[1:]]
    assert kinds == [["d"], ["md"], ["d", "mb1"]]
    vector = await asyncio.to_thread(_case_vector, root, case, records, "fold")
    bundle = next(entry for entry in vector["listing"]["files"] if entry["kind"] == "mb1")
    streams = _decoded({bundle["path"]: vector["files"][bundle["path"]]})[bundle["path"]]
    assert [metadata for metadata, _ in streams] == [
        {"table": "rows", "clears": "true"},
        {"table": "rows"},
    ]
    assert streams[0][1] == [{"g": 1}]
    # the bundle's rows: the first delta's g=2 row, its g=1 row gone under the clear, the upsert after it
    assert sorted((row["g"], row["k"]) for row in streams[1][1]) == [(1, "a"), (2, "a")]
    assert _rebuilt(vector, [vector["full_path"], bundle["path"]]) == vector["expected"]
    assert _rebuilt(vector, [vector["full_path"], *[s["path"] for s in vector["singles"]]]) == vector["expected"]
    assert "other" in vector["expected"] and len(vector["expected"]["other"]) == 4


async def test_a_reset_and_its_rows_between_two_deltas_folds_to_exactly_them(writer: FileSetWriter, root: Path) -> None:
    """[delta, every row cleared + 3 upserts, delta]: the middle file is marked and carries the empty prefix
    (``{table, clears: "all"}``, the key's columns, no row) before its 3 rows; the bundle over the three carries only it and
    exactly those 3 rows plus the later delta's (the first delta's row gone under it), and the other table's first
    delta untouched; applied to the full, through the bundle or the singles, the table is exactly those 4 rows."""
    case = _CASES[2]
    records = await _write_case(writer, case, "reset")
    assert [[entry["kind"] for entry in record.written] for record in records[1:]] == [["d"], ["md"], ["d", "mb1"]]
    vector = await asyncio.to_thread(_case_vector, root, case, records, "reset")
    middle = vector["singles"][1]["path"]
    streams = _decoded({middle: vector["files"][middle]})[middle]
    assert [metadata for metadata, _ in streams] == [{"table": "rows", "clears": "all"}, {"table": "rows"}]
    assert streams[0][1] == []
    bundle = next(entry for entry in vector["listing"]["files"] if entry["kind"] == "mb1")
    streams = _decoded({bundle["path"]: vector["files"][bundle["path"]]})[bundle["path"]]
    assert [metadata for metadata, _ in streams] == [
        {"table": "other"},
        {"table": "rows", "clears": "all"},
        {"table": "rows"},
    ]
    assert sorted((row["g"], row["k"]) for row in streams[2][1]) == [(7, "a"), (7, "b"), (8, "a"), (9, "a")]
    expected = vector["expected"]
    assert [(row["g"], row["k"]) for row in expected["rows"]] == [(7, "a"), (7, "b"), (8, "a"), (9, "a")]
    assert len(expected["other"]) == 4
    assert _rebuilt(vector, [vector["full_path"], bundle["path"]]) == expected
    assert _rebuilt(vector, [vector["full_path"], *[entry["path"] for entry in vector["singles"]]]) == expected


async def test_clears_fold_through_two_bundle_levels_and_mark_each(writer: FileSetWriter, root: Path) -> None:
    """a second-level bundle over a marked first-level one is marked (``mb2``); bundles over no clear stay unmarked;
    every file applied in the planner's order gives the truth."""
    case = _CASES[3]
    records = await _write_case(writer, case, "levels")
    written = [entry["kind"] for record in records[1:] for entry in record.written]
    assert written == ["md", "d", "mb1", "md", "d", "mb1", "mb2", "d"]
    vector = await asyncio.to_thread(_case_vector, root, case, records, "levels")
    planned = [entry["path"] for entry in _plan(vector["listing"])]
    assert [path.split("/")[1] for path in planned] == ["full", "mb2", "d"]
    assert _rebuilt(vector, planned) == vector["expected"]


@pytest.mark.parametrize("index", range(len(_CASES)))
async def test_the_live_rows_after_clears_are_the_truth_and_the_folded_full(
    writer: FileSetWriter, root: Path, index: int
) -> None:
    """``read_live_merged`` over each case's live chain (prefix clears of every width, the empty prefix, deletes and
    upserts under a cleared prefix, through bundles of one and two levels) is the case's truth, and exactly the full
    the writer folds the same versions into."""
    case = _CASES[index]
    await _write_case(writer, case, "chain")
    spec = _spec(case, "chain")
    version, tables = read_live_merged(root, "chain", "whole", spec.plans())
    assert version == len(case["versions"])
    keys = {name: tuple(table["key"]) for name, table in case["tables"].items()}
    held = {name: {_key_of(row, keys[name]): row for row in rows.to_pylist()} for name, rows in tables.items()}
    assert _sorted_rows(held) == _sorted_rows(_truth(case))
    folded = {**case, "full_share": 1e-9}
    records = await _write_case(writer, folded, "folded")
    (full,) = records[-1].live["files"]
    whole = await asyncio.to_thread((file_set_dir(root, "folded", "whole") / full["name"]).read_bytes)
    written = {metadata["table"]: rows for metadata, rows in _streams(whole)}
    assert sorted(written) == sorted(tables)
    for name, rows in written.items():
        assert tables[name].equals(rows), name


async def test_a_full_rebuilt_over_a_clear_applies_it(writer: FileSetWriter, root: Path) -> None:
    """a full rebuilt by merge over a marked delta holds the truth (the clear applied before the rows), carries no
    clear, and its chain is listed in format 1 again."""
    case = _CASES[4]
    records = await _write_case(writer, case, "rebuilt")
    assert [entry["kind"] for entry in records[1].written] == ["md", "full"]
    directory = file_set_dir(root, "rebuilt", "whole")
    full = records[-1].live["files"][0]
    assert full["kind"] == "full"
    held: dict[str, Rows] = {}
    _apply(held, await asyncio.to_thread((directory / full["name"]).read_bytes), {"rows": ("g", "k")}, full=True)
    assert _sorted_rows(held) == _sorted_rows(_truth(case))
    assert json.loads(await asyncio.to_thread((directory / "live.json").read_text))["format"] == 1
    # the version that wrote the marked delta names it in its record, so the record is format 2
    assert json.loads(await asyncio.to_thread((directory / "versions" / "1.json").read_text))["format"] == 2


async def test_a_chain_naming_a_marked_file_is_listed_in_format_2_until_a_full(
    writer: FileSetWriter, root: Path
) -> None:
    """``live.json`` and each record are format 2 while the live chain names a marked file, so a 3tears reader from
    before clears refuses them (it reads format 1 only); a chain with no clear is format 1, as ever; every kind
    written is one :data:`FILE_SET_KINDS` names."""
    case = _CASES[0]
    spec = _spec(case, "formats")
    directory = file_set_dir(root, "formats", "whole")
    full = {name: _arrow(rows, case["tables"][name]) for name, rows in case["full"].items()}
    await writer.write_full(spec, 0, full, data_time=_at(0))
    upsert = {"rows": _arrow([{"g": 1, "k": "q", "v": 1}], case["tables"]["rows"])}
    await writer.write_version(spec, 1, upsert, {}, data_time=_at(1))
    assert json.loads(await asyncio.to_thread((directory / "live.json").read_text))["format"] == 1
    clear = {"rows": [_arrow([{"g": 2}], case["tables"]["rows"], ["g"])]}
    record = await writer.write_version(spec, 2, {}, {}, data_time=_at(2), cleared=clear)
    assert [entry["kind"] for entry in record.written] == ["md"]
    assert json.loads(await asyncio.to_thread((directory / "live.json").read_text))["format"] == 2
    assert json.loads(await asyncio.to_thread((directory / "versions" / "2.json").read_text))["format"] == 2
    assert json.loads(await asyncio.to_thread((directory / "versions" / "1.json").read_text))["format"] == 1
    # the next version, with no clear, still lists the marked file in its chain, so it stays format 2
    await writer.write_version(spec, 3, upsert, {}, data_time=_at(3))
    assert json.loads(await asyncio.to_thread((directory / "live.json").read_text))["format"] == 2
    assert {entry["kind"] for entry in record.live["files"]} <= FILE_SET_KINDS
    assert {"md", "mb1", "mb2"} <= FILE_SET_KINDS
    # a writer of this version reads both formats: the record answers as written
    assert await writer.record("formats", "whole", 2) == record


async def test_a_delta_files_cleared_prefixes_are_taken_whole_as_one_table_of_their_widths(
    writer: FileSetWriter, root: Path
) -> None:
    """Flips if ``cleared=`` does not take a delta file's cleared prefixes as ``read_delta_key_rows`` answers them (one
    typed table of several widths, ``arrow_keys.prefix_table_schema``) exactly as the same prefixes given one table a
    width: every version's single holds the same streams, and the files rebuild the truth. A consumer hands the
    file's prefixes (or a slice of them) on as they are, never converting them."""
    case = _CASES[1]
    split = await asyncio.to_thread(_case_vector, root, case, await _write_case(writer, case, "split"), "split")
    table = case["tables"]["rows"]
    schema = _schema(table)
    tagged_schema = prefix_table_schema([schema.field(column) for column in table["key"]])
    spec = _spec(case, "tagged")
    records = [await writer.write_full(spec, 0, {"rows": _arrow(case["full"]["rows"], table)}, data_time=_at(0))]
    for number, version in enumerate(case["versions"], start=1):
        rows = {name: _arrow(given, table) for name, given in version.get("rows", {}).items()}
        deletes = {name: _arrow(given, table, table["key"]) for name, given in version.get("deletes", {}).items()}
        cleared = {
            name: [
                pa.Table.from_pylist(
                    [
                        {**dict.fromkeys(table["key"]), **prefix, PREFIX_WIDTH: len(prefix)}
                        for width in widths
                        for prefix in width
                    ],
                    schema=tagged_schema,
                )
            ]
            for name, widths in version.get("cleared", {}).items()
        }
        records.append(
            await writer.write_version(spec, number, rows, deletes, data_time=_at(number), cleared=cleared or None)
        )
    tagged = await asyncio.to_thread(_case_vector, root, case, records, "tagged")
    assert [entry["kind"] for entry in tagged["singles"]] == [entry["kind"] for entry in split["singles"]]
    for one, other in zip(tagged["singles"], split["singles"], strict=True):
        assert _decoded({"f": tagged["files"][one["path"]]}) == _decoded({"f": split["files"][other["path"]]})
    singles = [tagged["full_path"], *[entry["path"] for entry in tagged["singles"]]]
    assert _rebuilt(tagged, singles) == tagged["expected"] == split["expected"]


async def test_a_clear_that_is_no_leading_slice_or_holds_a_null_is_refused_and_nothing_written(
    writer: FileSetWriter, root: Path
) -> None:
    """a prefix naming a column past the key's first, a column the key lacks, or holding a null, or cleared from a
    table the set does not declare, or given as one table rather than a sequence: refused, nothing written."""
    case = _CASES[0]
    spec = _spec(case, "refused")
    full = {name: _arrow(rows, case["tables"][name]) for name, rows in case["full"].items()}
    await writer.write_full(spec, 0, full, data_time=_at(0))
    table = case["tables"]["rows"]
    with pytest.raises(KeyPrefixError):
        await writer.write_version(
            spec, 1, {}, {}, data_time=_at(1), cleared={"rows": [_arrow([{"k": "a"}], table, ["k"])]}
        )
    with pytest.raises(KeyPrefixError):
        await writer.write_version(
            spec, 1, {}, {}, data_time=_at(1), cleared={"rows": [_arrow([{"g": 1, "v": 2}], table, ["g", "v"])]}
        )
    nullable = pa.table({"g": pa.array([None], pa.int64())})
    with pytest.raises(ValueError, match="null"):
        await writer.write_version(spec, 1, {}, {}, data_time=_at(1), cleared={"rows": [nullable]})
    with pytest.raises(ValueError, match="declares no table"):
        await writer.write_version(spec, 1, {}, {}, data_time=_at(1), cleared={"nope": [nullable]})
    with pytest.raises(TypeError):
        await writer.write_version(
            spec, 1, {}, {}, data_time=_at(1), cleared={"rows": _arrow([{"g": 1}], table, ["g"])}
        )
    assert not (file_set_dir(root, "refused", "whole") / "versions" / "1.json").exists()
    assert not list((file_set_dir(root, "refused", "whole")).glob("md/*"))


def _batches_per_stream(data: bytes) -> list[tuple[str, int, int]]:
    reader = pa.BufferReader(data)
    found = []
    while reader.tell() < len(data):
        stream = pa_ipc.open_stream(reader)
        batches = list(stream)
        found.append((stream.schema.metadata[b"table"].decode(), len(batches), sum(b.num_rows for b in batches)))
    return found


async def test_every_stream_holds_a_batch_even_with_no_row(writer: FileSetWriter, root: Path) -> None:
    """a full's empty table (first in name order, before a table with rows), a clear-only delta's empty rows stream and
    the empty prefix's stream each hold one batch of no row: a stream with none is read by Arrow JS (17) on into the
    stream after it, so the browser took the next table's rows under it."""
    case = _CASES[0]
    spec = _spec(case, "batches")
    directory = file_set_dir(root, "batches", "whole")
    rows = {"rows": _arrow(case["full"]["rows"], case["tables"]["rows"])}
    full = await writer.write_full(spec, 0, rows, data_time=_at(0))
    assert _batches_per_stream(await asyncio.to_thread((directory / full.written[0]["name"]).read_bytes)) == [
        ("other", 1, 0),
        ("rows", 1, 6),
    ]
    reset = {"rows": [pa.table({})]}
    record = await writer.write_version(spec, 1, {}, {}, data_time=_at(1), cleared=reset)
    found = _batches_per_stream(await asyncio.to_thread((directory / record.written[0]["name"]).read_bytes))
    assert found == [("rows", 1, 0), ("rows", 1, 0)]


def _stream_bytes(metadata: Mapping[str, str], table: pa.Table) -> int:
    sink = pa.BufferOutputStream()
    schema = table.schema.with_metadata(dict(metadata))
    with pa_ipc.new_stream(sink, schema) as stream:
        stream.write_table(table.replace_schema_metadata(schema.metadata))
    return int(sink.getvalue().size)


async def test_a_clear_writes_bytes_sized_to_its_prefixes_and_rows(
    writer: FileSetWriter, root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """a version clearing one group of a 1,000-row table and writing its 200 rows back, in a cut whose other table
    holds 100,000 rows: its file is the 200 rows' delta, the same bytes as the delta writing them without the clear,
    plus the clear's one stream (one prefix), and names no other table. The bound: those 200 rows' delta plus one
    prefix stream; nothing of the other 99,800 + 100,000 rows."""
    tables = {"rows": _ROWS_TABLE, "other": _OTHER_TABLE}
    case = {"tables": tables, "fan_out": 10, "levels": 1, "full_share": 1e9}
    big = pa.table({"id": pa.array(range(100_000), pa.int64()), "v": pa.array([f"o{n}" for n in range(100_000)])})
    small = _arrow([{"g": g, "k": f"k{n:03d}", "v": n} for g in range(5) for n in range(200)], tables["rows"])
    back = _arrow([{"g": 2, "k": f"k{n:03d}", "v": n + 1} for n in range(200)], tables["rows"])
    prefix = _arrow([{"g": 2}], tables["rows"], ["g"])
    sizes = {}
    for name, cleared in (("cleared", {"rows": [prefix]}), ("plain", None)):
        spec = _spec(case, f"cost-{name}")
        await writer.write_full(spec, 0, {"rows": small, "other": _arrow_other(big)}, data_time=_at(0))
        record = await writer.write_version(spec, 1, {"rows": back}, {}, data_time=_at(1), cleared=cleared)
        (entry,) = record.written
        sizes[name] = int(entry["bytes"])
        streams = _streams(
            await asyncio.to_thread((file_set_dir(root, spec.set_name, "whole") / entry["name"]).read_bytes)
        )
        assert {metadata["table"] for metadata, _ in streams} == {"rows"}
        full_bytes = int(record.live["files"][0]["bytes"])
    clear_stream = _stream_bytes(
        {"table": "rows", "clears": "true"},
        pa.table({"g": pa.array([2], pa.int64())}).cast(pa.schema([pa.field("g", pa.int64(), nullable=False)])),
    )
    with capsys.disabled():
        print(
            f"\nfile set clear: {sizes['cleared']} bytes (200 rows' delta {sizes['plain']} + clear stream "
            f"{clear_stream}); the cut's full {full_bytes} bytes"
        )
    assert sizes["cleared"] == sizes["plain"] + clear_stream
    assert sizes["cleared"] < full_bytes / 100


def _arrow_other(table: pa.Table) -> pa.Table:
    return table.cast(_schema(_OTHER_TABLE))


async def _write_vectors() -> None:
    with tempfile.TemporaryDirectory() as scratch:
        root = Path(scratch) / "volume"
        root.mkdir()
        workers = ProcessWorkers(workers=1, name="write file set clear vectors")
        try:
            writer = FileSetWriter(
                root, workers=workers, handoff=SharedArrowStore(Path(scratch) / "shm", max_bytes=1 << 28)
            )
            vectors = await _vectors(writer, root)
        finally:
            await workers.close()
    _VECTORS.write_text(json.dumps(vectors, indent=1, sort_keys=True) + "\n", encoding="utf-8")


if __name__ == "__main__":
    if sys.argv[1:] != ["--write-vectors"]:
        raise SystemExit("usage: python test_file_set_clears.py --write-vectors")
    asyncio.run(_write_vectors())
