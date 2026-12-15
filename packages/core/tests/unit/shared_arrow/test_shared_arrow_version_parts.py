"""a version's part files by table, and the parts two versions do not share (:func:`~threetears.core.shared_arrow.
version_parts`, :func:`~threetears.core.shared_arrow.parts_apart`), and a table's parts by the scope each holds
(:func:`~threetears.core.collections.copy_parts.parts_by_scope`): so no reader parses the store's file names."""

from __future__ import annotations

from pathlib import Path

import pyarrow as pa
import pyarrow.ipc as ipc
import pytest

from threetears.core.collections.copy_parts import (
    WHOLE_PART,
    pack_name,
    part_name,
    part_scope,
    parts_by_scope,
    tier_part,
)
from threetears.core.shared_arrow import (
    Parts,
    SharedArrowStore,
    TablePartFiles,
    VersionFile,
    parts_apart,
    table_parts,
    version_parts,
)

_SCHEMA = pa.schema([pa.field("state", pa.string()), pa.field("votes", pa.int64())])


def _rows(state: str, votes: int) -> pa.Table:
    return pa.table({"state": [state], "votes": [votes]}, schema=_SCHEMA)


@pytest.fixture
def store(tmp_path: Path) -> SharedArrowStore:
    return SharedArrowStore(tmp_path / "shm", max_bytes=1 << 30)


def test_a_version_answers_each_tables_parts_whole_and_columns(store: SharedArrowStore) -> None:
    store.publish(
        "v1",
        {
            "results": Parts(schema=_SCHEMA, parts={"VA": _rows("VA", 1), "NC": _rows("NC", 2)}),
            "marks": _rows("VA", 0),
        },
    )
    found = version_parts(store.root, "v1")
    assert sorted(found) == ["marks", "results"]
    results = found["results"]
    assert sorted(results.parts) == ["NC", "VA"]
    assert results.whole is None and results.columns is not None
    with pa.memory_map(str(results.parts["VA"].path)) as source:
        assert ipc.open_file(source).read_all().equals(_rows("VA", 1))
    # a table written whole is not split by any part: one file, no parts, no columns-only file
    marks = found["marks"]
    assert marks.whole is not None and marks.parts == {} and marks.columns is None


def test_parts_apart_names_only_what_a_change_rewrote(store: SharedArrowStore) -> None:
    """v1 is read after v2 is current, so the test holds it, as :func:`version_files` asks: the sweep a publish leaves
    retires every superseded version nobody holds, on the store's thread, so an unheld v1 was there or gone by when
    that thread ran (the pool, 2026-12-14: FileNotFoundError). The sweep is waited for, so a v1 not held fails every
    run."""
    store.publish("v1", {"results": Parts(schema=_SCHEMA, parts={"VA": _rows("VA", 1), "NC": _rows("NC", 2)})})
    with store.lease("v1"):
        store.publish(
            "v2",
            {"results": Parts(schema=_SCHEMA, parts={"VA": _rows("VA", 3), "NC": None, "GA": _rows("GA", 4)})},
            base="v1",
        )
        store.settle()
        before = version_parts(store.root, "v1")["results"]
        now = version_parts(store.root, "v2")["results"]
    added, dropped = parts_apart(now, before)
    assert sorted(added.parts) == ["GA", "VA"]
    assert sorted(dropped.parts) == ["NC", "VA"]
    # the same version against itself: nothing apart
    same_now, same_before = parts_apart(now, now)
    assert same_now == TablePartFiles() and same_before == TablePartFiles()


def test_parts_apart_of_a_table_written_whole_and_of_none() -> None:
    old = TablePartFiles(whole=VersionFile(Path("/s/parts/a/marks.arrow"), 10))
    new = TablePartFiles(whole=VersionFile(Path("/s/parts/b/marks.arrow"), 12))
    added, dropped = parts_apart(new, old)
    assert added.whole == new.whole and dropped.whole == old.whole
    assert parts_apart(new, new) == (TablePartFiles(), TablePartFiles())
    # a table the older version lacked is all added; none on either side, nothing apart
    assert parts_apart(new, None) == (TablePartFiles(whole=new.whole), TablePartFiles())
    assert parts_apart(None, None) == (TablePartFiles(), TablePartFiles())


def test_names_that_are_not_a_tables_file_are_left_out() -> None:
    held = VersionFile(Path("/x"), 1)
    files = {
        "results@VA.arrow": held,
        "results@.arrow": held,
        "MANIFEST": held,
        ".lock": held,
        ".results@NC.arrow": held,
        "@VA.arrow": held,
        "results@VA.parquet": held,
    }
    found = table_parts(files)
    assert list(found) == ["results"]
    assert dict(found["results"].parts) == {"VA": held}
    assert found["results"].columns == held
    assert table_parts({}) == {}


def test_parts_split_by_the_scope_each_holds() -> None:
    parts = {
        part_name("VA"): "va",
        tier_part("VA", 1, 1, 10): "va tier",
        part_name("St. Mary's"): "escaped",
        pack_name("AK"): "pack",
        WHOLE_PART: "whole",
        tier_part("NC", 0, 11, 11): "nc tier",
    }
    split = parts_by_scope(parts)
    assert set(split) == {"NC", None, "St. Mary's", "VA"}
    assert sorted(split["VA"].values()) == ["va", "va tier"]
    assert split["St. Mary's"] == {part_name("St. Mary's"): "escaped"}
    # the parts of many: their rows' scope column says which values they hold
    assert sorted(split[None].values()) == ["pack", "whole"]
    assert part_scope(WHOLE_PART) is None and part_scope(pack_name("AK")) is None
    assert parts_by_scope({}) == {}
    # a table not split by scope is its one part, of many
    assert parts_by_scope({WHOLE_PART: "whole"}) == {None: {WHOLE_PART: "whole"}}
