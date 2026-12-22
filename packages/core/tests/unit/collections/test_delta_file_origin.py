"""every delta file says how it was made: ``write`` when a write saved it, ``l3`` when the writer wrote it from L3.

Why (the decision "the copy applies finished loads under a write"): a copy may apply a finished load's file while
another load still runs on its states only when the file holds that write's own rows. A file the writer wrote from L3
(recreated by key for a lost or unreadable file, or confirmed for a failed load request, empty or not) holds the rows
as L3 held them when read, which may include the running load's half-written rows; it keeps the older rule. The key
is ``threetears.delta.origin``, read as :attr:`DeltaKeys.origin`. The contract this pins:

- a file a write saves says ``write``, through :func:`write_delta_file` and through :func:`build_file_table` as the
  save's worker process calls it;
- a file the writer recreates by key, confirms from L3, or confirms empty says ``l3``;
- a file without the key (an older writer's) reads None, and reads otherwise as before;
- expand only: a reader that knows no ``origin`` key reads a file carrying it, and an unknown key beside it, exactly
  as a file without them: the reads check only format, table and write.
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

pa = pytest.importorskip("pyarrow")
duckdb = pytest.importorskip("duckdb")

from threetears.core.cache.duckdb_binds import run_bound  # noqa: E402
from threetears.core.collections.copy_follower import FollowedTable  # noqa: E402
from threetears.core.collections.delta_files import (  # noqa: E402
    OWN_DELTA_SAVES,
    TableDelta,
    build_file_table,
    read_delta_file_keys,
    read_delta_table,
    write_delta_file,
    write_table_file,
)
from threetears.core.collections.delta_recreate import DeltaRecreator  # noqa: E402
from threetears.core.collections.epoch_change import ChangedRow, EpochChange, EpochWalk, walk_by_count  # noqa: E402
from threetears.core.collections.schema_backed import BIGINT_TYPE, STRING_TYPE, Column, rail_arrow_types  # noqa: E402
from threetears.core.testing.delta_files import read_delta_file  # noqa: E402

_TABLE = "origin_results"
_KEY = ("state", "geo_id")
_COLUMNS = (
    Column(name="state", column_type=STRING_TYPE),
    Column(name="geo_id", column_type=BIGINT_TYPE),
    Column(name="votes", column_type=BIGINT_TYPE),
)
_NAMES = tuple(column.name for column in _COLUMNS)
_TYPES = rail_arrow_types(_COLUMNS)
_ORIGIN = b"threetears.delta.origin"
_NOTHING_LANDED = {
    "rows_committed": 0,
    "whole_files": 0,
    "stopped_file": 0,
    "stopped_file_rows": 0,
    "rows_in_doubt": 0,
    "not_started_from": 1,
}


class _L3:
    """L3's rows of the one table, in a DuckDB, answering the writer's ``fetch``."""

    def __init__(self) -> None:
        self.db = duckdb.connect(":memory:")
        self.db.execute(
            f"CREATE TABLE {_TABLE} (state VARCHAR, geo_id BIGINT, votes BIGINT, PRIMARY KEY (state, geo_id))"
        )

    def insert(self, rows: Sequence[tuple[str, int, int]]) -> None:
        self.db.executemany(f"INSERT OR REPLACE INTO {_TABLE} VALUES (?, ?, ?)", [list(row) for row in rows])  # noqa: S608

    async def fetch(self, sql: str, *params: Any) -> list[dict[str, Any]]:
        def rows(result: Any) -> list[dict[str, Any]]:
            names = [column[0] for column in result.description]
            return [dict(zip(names, row, strict=True)) for row in result.fetchall()]

        return run_bound(self.db.cursor(), sql, params, rows)


class _Log:
    """the epoch change log: each record by its epoch."""

    def __init__(self) -> None:
        self.records: dict[str, EpochChange] = {}

    def add(self, **fields: Any) -> str:
        token = f"{_TABLE}-inc:{len(self.records) + 1}"
        self.records[token] = EpochChange(table=_TABLE, token=token, **fields)
        return token

    async def change(self, table_name: str, token: str) -> EpochChange | None:
        assert table_name == _TABLE
        return self.records.get(token)

    async def changes_after(self, table_name: str, after: str, upto: str) -> EpochWalk:
        return await walk_by_count(self, table_name, after, upto)


def _recreator(l3: _L3, log: _Log, root: Path) -> DeltaRecreator:
    table = FollowedTable(name=_TABLE, key=_KEY, columns=_COLUMNS, scope=("state", "state:"), delta_files=True)
    return DeltaRecreator([table], l3, log, root=root, page_size=50)


def _saved(root: Path, write: str, rows: Sequence[tuple[str, int, int]]) -> str:
    delta = TableDelta(name=_TABLE, types=_TYPES, key=_KEY)
    delta.rows([dict(zip(_NAMES, row, strict=True)) for row in rows], list(_NAMES))
    return write_delta_file(root, delta, write)


def _built(write: str) -> Any:
    """a file's table as the save's worker process builds it (``delta_save``: :func:`build_file_table` direct)."""
    rows = pa.table(
        {"state": ["VA", "VA"], "geo_id": [1, 2], "votes": [11, 12]}, schema=pa.schema(list(_TYPES.items()))
    )
    return build_file_table(_TABLE, _TYPES, _KEY, {}, [], [("arrow", rows, list(_NAMES))], write)


def test_a_file_a_write_saves_says_write(tmp_path: Path) -> None:
    """Flips if a file a write saved is not marked ``write``: the copy could then never apply a finished load's file
    under a running one."""
    name = _saved(tmp_path, "w1", [("VA", 1, 11)])
    assert read_delta_file_keys(tmp_path / name, table=_TABLE).origin == "write"

    worker = write_table_file(tmp_path, _TABLE, "w2", _built("w2"))
    assert read_delta_file_keys(tmp_path / worker, table=_TABLE).origin == "write"
    assert _built("w3").schema.metadata[_ORIGIN] == b"write"


async def test_a_file_the_writer_recreates_by_key_says_l3(tmp_path: Path) -> None:
    """Flips if a file the writer recreated from L3 by key (decision 29) is marked anything but ``l3``: its rows are
    L3's now, perhaps a running load's, and must never be applied as a finished write's own."""
    l3, log = _L3(), _Log()
    l3.insert([("VA", 1, 11), ("VA", 2, 12)])
    name = f"{_TABLE}/lost.arrow"
    epoch = log.add(rows=[ChangedRow(ids=["VA", "1"]), ChangedRow(ids=["VA", "2"])], delta_file=name)

    assert await _recreator(l3, log, tmp_path).recreate(_TABLE, name, epoch) == "recreated"

    keys = read_delta_file_keys(tmp_path / name, table=_TABLE)
    assert (keys.origin, keys.confirmed) == ("l3", False)


async def test_a_failed_loads_file_the_writer_confirms_from_l3_says_l3(tmp_path: Path) -> None:
    """Flips if a failed load request's file, once the writer confirmed it from L3 (decision 43), is marked anything
    but ``l3``: the write's own file said ``write``, the rewrite must not keep that."""
    l3, log = _L3(), _Log()
    l3.insert([("IL", 1, 21)])  # the request sent two rows; one landed
    name = _saved(tmp_path, "failed-load", [("IL", 1, 21), ("IL", 2, 22)])
    assert read_delta_file_keys(tmp_path / name, table=_TABLE).origin == "write"
    epoch = log.add(whole_table=True, prefixes=[{"state": "IL"}], delta_file=name, delta_file_unconfirmed=True)

    assert await _recreator(l3, log, tmp_path).recreate(_TABLE, name, epoch) == "recreated"

    keys = read_delta_file_keys(tmp_path / name, table=_TABLE)
    assert (keys.origin, keys.confirmed) == ("l3", True)


async def test_a_stopped_loads_file_the_writer_confirms_empty_says_l3(tmp_path: Path) -> None:
    """Flips if the file of a stopped load whose record says nothing landed, written again empty and confirmed, is
    marked anything but ``l3``."""
    l3, log = _L3(), _Log()
    name = _saved(tmp_path, "stopped-load", [("IL", 1, 21)])
    epoch = log.add(
        whole_table=True,
        prefixes=[{"state": "IL"}],
        delta_file=name,
        delta_file_unconfirmed=True,
        unconfirmed_outcome=dict(_NOTHING_LANDED),
    )
    try:
        assert await _recreator(l3, log, tmp_path).recreate(_TABLE, name, epoch) == "recreated"
    finally:
        OWN_DELTA_SAVES.take_landed_nothing([_TABLE])

    keys = read_delta_file_keys(tmp_path / name, table=_TABLE)
    assert (keys.origin, keys.confirmed, keys.keys.num_rows) == ("l3", True, 0)


def _without(table: Any, *names: bytes) -> Any:
    return table.replace_schema_metadata({k: v for k, v in table.schema.metadata.items() if k not in names})


def test_a_file_without_the_key_an_older_writers_reads_none_and_reads_as_before(tmp_path: Path) -> None:
    """Flips if a file an older writer wrote (no ``origin`` key) does not read, or reads as anything but None: it must
    keep the older rule, never be taken for a write's own rows."""
    old = write_table_file(tmp_path, _TABLE, "old", _without(_built("old"), _ORIGIN))
    new = write_table_file(tmp_path, _TABLE, "new", _built("new"))

    keys = read_delta_file_keys(tmp_path / old, table=_TABLE)
    assert keys.origin is None
    assert keys.keys.equals(read_delta_file_keys(tmp_path / new, table=_TABLE).keys)
    assert read_delta_table(tmp_path / old, table=_TABLE).rows.equals(
        read_delta_table(tmp_path / new, table=_TABLE).rows
    )


def test_an_older_reader_reads_a_file_carrying_the_key_and_an_unknown_one_as_one_without(tmp_path: Path) -> None:
    """Flips if the reads depend on the metadata set being exactly the keys they know: an older reader then could not
    read a newer writer's file. Uses no new name, so it runs on the reader from before the key: a file carrying
    ``origin`` and a key no reader knows reads, by every read, the same as one carrying neither."""
    plain = _without(_built("plain"), _ORIGIN)
    built = _built("carried")
    carried = built.replace_schema_metadata(
        {**built.schema.metadata, _ORIGIN: b"write", b"threetears.delta.someday": b"anything"}
    )
    first = write_table_file(tmp_path, _TABLE, "plain", plain)
    second = write_table_file(tmp_path, _TABLE, "carried", carried)

    def seen(name: str) -> tuple[Any, ...]:
        table = read_delta_table(tmp_path / name, table=_TABLE)
        keys = read_delta_file_keys(tmp_path / name, table=_TABLE)
        rows = read_delta_file(tmp_path / name, table=_TABLE)
        return (
            table.key,
            table.rows.to_pylist(),
            table.deleted.to_pylist(),
            table.sets,
            table.prefixes,
            table.confirmed,
            table.ordered,
            keys.keys.to_pylist(),
            keys.prefixes,
            keys.confirmed,
            [(change.row, change.deleted, change.written) for change in rows.changes],
        )

    assert seen(first) == seen(second)
