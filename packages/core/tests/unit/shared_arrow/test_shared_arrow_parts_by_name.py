"""A mapping keeps each table's parts by name, with the run list each part's footer carries decoded once per mapping.

The contracts. :attr:`MappedTables.parts` names every part of a table held in parts (sorted, the schema file not one
of them), each the very table the concatenated :attr:`MappedTables.tables` joins, and each part's run list
(:data:`RUN_LIST_KEY`) decoded. The concatenated read is as it was. A part's list is decoded once as the mapping is
made, never on a read, and a mapping made over another takes the other's decoded lists for the same files. A footer
that is not a run list fails the mapping. Closed, the mapping holds no part.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.ipc as ipc
import pytest

from threetears.core.shared_arrow import (
    COLUMN_TOKENS_KEY,
    RUN_LIST_KEY,
    RUN_LIST_SCHEMA,
    MappedTables,
    MappedVersion,
    Parts,
    SharedArrowStore,
    run_list_of,
    version_files,
)

TABLE = "t"


def _run_list(runs: list[int]) -> pa.Table:
    """a run list of ``runs``, one row each, ``at`` the run's number.

    :return: the list
    :rtype: pa.Table
    """
    return pa.table(
        {
            "run": pa.array(runs, pa.int64()),
            "rows": pa.array([1] * len(runs), pa.int64()),
            "at": pa.array([float(run) for run in runs], pa.float64()),
        },
        schema=RUN_LIST_SCHEMA,
    )


def _footer(runs: pa.Table) -> bytes:
    """``runs`` as the footer carries it: Arrow IPC stream bytes.

    :return: the bytes
    :rtype: bytes
    """
    sink = pa.BufferOutputStream()
    with ipc.new_stream(sink, runs.schema) as writer:
        writer.write_table(runs)
    return bytes(sink.getvalue().to_pybytes())


def _schema(runs: list[int] | None) -> pa.Schema:
    """the part's columns, carrying ``runs`` in its footer when given.

    :return: the schema
    :rtype: pa.Schema
    """
    schema = pa.schema([("a", pa.int64())])
    return schema if runs is None else schema.with_metadata({RUN_LIST_KEY: _footer(_run_list(runs))})


def _write(path: Path, schema: pa.Schema, values: list[int]) -> None:
    """one table file, as a version's directory holds it.

    :return: nothing
    :rtype: None
    """
    table = pa.table({"a": pa.array(values, pa.int64())}).cast(schema)
    with pa.OSFile(str(path), "wb") as sink, ipc.new_file(sink, schema) as writer:
        writer.write_table(table)


def _counting(calls: list[int]) -> Callable[[Any], Any]:
    """the production decoder, counting each call in ``calls``.

    :return: the decoder
    :rtype: Callable[[pa.Schema], pa.Table | None]
    """

    def runs(metadata: Any) -> Any:
        calls.append(1)
        return run_list_of(metadata)

    return runs


@pytest.fixture
def directory(tmp_path: Path) -> Path:
    """a directory holding a table in parts (sorted by file name in another order than by part name), its schema
    file, one part without a run list, and a table held whole.

    :return: the directory
    :rtype: Path
    """
    _write(tmp_path / f"{TABLE}@.arrow", _schema(None), [])
    _write(tmp_path / f"{TABLE}@a.arrow", _schema([1, 2]), [1, 2])
    # "a-x" sorts before "a.arrow" as a file and after "a" as a part
    _write(tmp_path / f"{TABLE}@a-x.arrow", _schema([3]), [3])
    _write(tmp_path / f"{TABLE}@b.arrow", _schema(None), [4])
    _write(tmp_path / "whole.arrow", _schema(None), [5, 6])
    return tmp_path


def test_parts_by_name_with_their_run_lists(directory: Path) -> None:
    """each part by its name, sorted, the same table the concatenated read joins, and its run list decoded."""
    with MappedTables("v", directory, lock=False) as mapped:
        parts = mapped.parts[TABLE]
        assert parts.names == ("a", "a-x", "b")
        assert set(parts.rows) == {"a", "a-x", "b"}
        assert parts.rows["a"]["a"].to_pylist() == [1, 2]
        assert parts.runs["a"].equals(_run_list([1, 2]))
        assert parts.runs["a-x"].equals(_run_list([3]))
        # a part carrying no list has none
        assert "b" not in parts.runs
        # the concatenated read is as before: every part's rows, in file-name order
        assert mapped.tables[TABLE]["a"].to_pylist() == [3, 1, 2, 4]
        # the same tables, no copy: each part's chunks are the concatenated table's
        joined = {chunk.buffers()[1].address for chunk in mapped.tables[TABLE]["a"].chunks}
        assert all(
            chunk.buffers()[1].address in joined for name in parts.names for chunk in parts.rows[name]["a"].chunks
        )
        # a table held whole has no parts
        assert "whole" not in mapped.parts
        assert mapped.tables["whole"]["a"].to_pylist() == [5, 6]


def test_run_lists_are_decoded_once_a_mapping(directory: Path) -> None:
    """decoded as the mapping is made, never on a read; a mapping over another decodes only its new files."""
    calls: list[int] = []
    with MappedTables("v1", directory, lock=False, runs=_counting(calls)) as first:
        # one decode a part (three), none for the schema file or the whole table
        assert len(calls) == 3
        for _ in range(100):
            assert first.parts[TABLE].runs["a"].num_rows == 2
        assert len(calls) == 3
        _write(directory / f"{TABLE}@c.arrow", _schema([7]), [7])
        calls.clear()
        with MappedTables(
            "v2",
            directory,
            lock=False,
            reuse=first.by_inode,
            reuse_runs=first.runs_by_inode,
            runs=_counting(calls),
        ) as second:
            assert len(calls) == 1
            assert second.parts[TABLE].names == ("a", "a-x", "b", "c")
            assert second.parts[TABLE].runs["c"].equals(_run_list([7]))
            # the same decoded list, taken as it is
            assert second.parts[TABLE].runs["a"] is first.parts[TABLE].runs["a"]


def test_a_footer_that_is_not_a_run_list_fails_the_mapping(tmp_path: Path) -> None:
    """bytes under the key that are not a run list are refused, never read as no list."""
    _write(tmp_path / f"{TABLE}@a.arrow", pa.schema([("a", pa.int64())]).with_metadata({RUN_LIST_KEY: b"no"}), [1])
    with pytest.raises(ValueError, match="not Arrow"):
        MappedTables("v", tmp_path, lock=False)
    wrong = pa.table({"run": pa.array([1], pa.int32())})
    _write(
        tmp_path / f"{TABLE}@a.arrow", pa.schema([("a", pa.int64())]).with_metadata({RUN_LIST_KEY: _footer(wrong)}), [1]
    )
    with pytest.raises(ValueError, match="holds"):
        MappedTables("v", tmp_path, lock=False)


def test_closed_mapping_holds_no_part(directory: Path) -> None:
    """closed, the mapping lets go of its parts and their lists with its tables."""
    mapped = MappedTables("v", directory, lock=False)
    assert mapped.parts
    mapped.close()
    assert not mapped.parts
    assert not mapped.runs_by_inode


def test_published_version_maps_its_parts_by_name(tmp_path: Path) -> None:
    """a published version, mapped, keeps its parts by name with their run lists."""
    store = SharedArrowStore(tmp_path / "store", max_bytes=64 << 20)
    schema = _schema([9])
    rows = pa.table({"a": pa.array([1], pa.int64())}).cast(schema)
    store.publish("v1", {TABLE: Parts(schema=schema, parts={"s1": rows, "s2": rows})})
    with MappedVersion(store.root, "v1") as mapped:
        assert mapped.parts[TABLE].names == ("s1", "s2")
        assert mapped.parts[TABLE].runs["s2"].equals(_run_list([9]))
        assert mapped.tables[TABLE].num_rows == 2


def test_a_part_given_as_rows_keeps_its_own_footer(tmp_path: Path) -> None:
    """a part's own run list, set on its rows, reaches its written file with the same bytes, and a mapping of the
    version decodes it once a part."""
    store = SharedArrowStore(tmp_path / "store", max_bytes=64 << 20)
    plain = pa.schema([("a", pa.int64())])
    footers = {"s1": _footer(_run_list([1, 2])), "s2": _footer(_run_list([3]))}
    parts = {
        part: pa.table({"a": pa.array(values, pa.int64())}).replace_schema_metadata({RUN_LIST_KEY: footers[part]})
        for part, values in {"s1": [1, 2], "s2": [3]}.items()
    }
    store.publish("v1", {TABLE: Parts(schema=plain, parts=parts)})
    files = version_files(store.root, "v1")
    for part, footer in footers.items():
        with pa.memory_map(str(files[f"{TABLE}@{part}.arrow"].path), "r") as source:
            written = ipc.open_file(source).schema
        assert (written.metadata or {})[RUN_LIST_KEY] == footer
    calls: list[int] = []
    with MappedVersion(store.root, "v1", runs=_counting(calls)) as mapped:
        assert len(calls) == 2
        assert mapped.parts[TABLE].runs["s1"].equals(_run_list([1, 2]))
        assert mapped.parts[TABLE].runs["s2"].equals(_run_list([3]))
        assert mapped.parts[TABLE].runs["s1"] is mapped.parts[TABLE].runs["s1"]
        assert len(calls) == 2


def test_a_part_without_a_footer_writes_what_it_wrote_before(tmp_path: Path) -> None:
    """a part's rows carrying no metadata (or only column tokens, which are never carried) are written byte for
    byte as the table's schema with the part's batches, as every publish wrote them before."""
    store = SharedArrowStore(tmp_path / "store", max_bytes=64 << 20)
    schema = pa.schema([("a", pa.int64())]).with_metadata({b"table": b"meta"})
    bare = pa.table({"a": pa.array([1, 2, 3], pa.int64())})
    tokened = bare.replace_schema_metadata({COLUMN_TOKENS_KEY: b'{"rows": "r", "columns": {}}'})
    store.publish("v1", {TABLE: Parts(schema=schema, parts={"bare": bare, "tokened": tokened})})
    files = version_files(store.root, "v1")
    sink = pa.BufferOutputStream()
    with ipc.new_file(sink, schema, options=ipc.IpcWriteOptions(compression=None)) as writer:
        for batch in bare.to_batches():
            writer.write_batch(batch)
    expected = sink.getvalue().to_pybytes()
    for part in ("bare", "tokened"):
        assert files[f"{TABLE}@{part}.arrow"].path.read_bytes() == expected


def test_rows_cut_from_a_part_never_carry_its_list(tmp_path: Path) -> None:
    """rows filtered from a part keep its run list in their metadata; published with it, the part is refused by
    name, and the publish keeps nothing. With a list of its own rows, it is published."""
    store = SharedArrowStore(tmp_path / "store", max_bytes=64 << 20)
    plain = pa.schema([("a", pa.int64())])
    old = pa.table({"a": pa.array([1, 2, 3], pa.int64())}).replace_schema_metadata(
        {RUN_LIST_KEY: _footer(_run_list([1, 2, 3]))}
    )
    cut = old.filter(pa.array([True, False, True]))
    assert (cut.schema.metadata or {})[RUN_LIST_KEY] == (old.schema.metadata or {})[RUN_LIST_KEY]
    with pytest.raises(ValueError, match=r"table 't' part 's1': its run list counts 3 rows and it holds 2"):
        store.publish("v1", {TABLE: Parts(schema=plain, parts={"s1": cut})})
    assert store.versions() == ()
    own = pa.table({"a": pa.array([1, 3], pa.int64())}).replace_schema_metadata(
        {RUN_LIST_KEY: _footer(_run_list([1, 3]))}
    )
    store.publish("v2", {TABLE: Parts(schema=plain, parts={"s1": own})})
    with MappedVersion(store.root, "v2") as mapped:
        assert mapped.parts[TABLE].runs["s1"].equals(_run_list([1, 3]))
