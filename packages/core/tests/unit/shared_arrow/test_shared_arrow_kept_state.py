"""What a job holds over a mapped version goes with the mapping: the connections :meth:`MappedTables.connect` made and
the state a job keeps on it (:meth:`MappedTables.kept`) are closed when the mapping closes, before its files are
unmapped -- so a worker moved off a superseded version while idle (:class:`_KeptVersions`) maps none of the files the
store unlinked.

Why (2026-12-06): reports' compute workers kept a DuckDB connection over their last job's version in their own module.
3tears moved the idle worker onto each newer version and closed the old mapping, which let the version's lock go; the
connection still held the tables, so the store unlinked files that stayed mapped -- 2.1 GiB outside the store's count.
"""

from __future__ import annotations

import gc
import sys
import weakref
from pathlib import Path
from typing import Any

import duckdb
import numpy as np
import pyarrow as pa
import pytest

from threetears.core.shared_arrow import MappedTables, MappedVersion, SharedArrowStore, read_version

TABLE = "t"
ROWS = 1_000


def _table(value: int) -> pa.Table:
    """a table whose column ``a`` is ``value`` in every row.

    :return: the table
    :rtype: pa.Table
    """
    return pa.table({"a": pa.array(np.full(ROWS, value, dtype=np.int64))})


@pytest.fixture
def store(tmp_path: Path) -> SharedArrowStore:
    """a store with room for a handful of versions.

    :return: the store
    :rtype: SharedArrowStore
    """
    return SharedArrowStore(tmp_path / "shm", max_bytes=16 << 20)


def _is_closed(connection: Any) -> bool:
    """whether a DuckDB connection is closed: a closed one refuses every statement.

    :return: whether it is
    :rtype: bool
    """
    try:
        connection.execute("SELECT 1")
    except duckdb.ConnectionException:
        return True
    return False


def _deleted_maps_under(root: Path) -> list[str]:
    """this process's maps of files under ``root`` that are unlinked (Linux ``/proc/self/maps``).

    :return: the map lines
    :rtype: list[str]
    """
    where = str(root.resolve())
    with open("/proc/self/maps") as maps:
        return [line.strip() for line in maps if where in line and line.rstrip().endswith("(deleted)")]


class _State:
    """a job's state over a mapping, as a worker keeps one: a connection, closed with the mapping."""

    def __init__(self, mapped: MappedTables) -> None:
        self.connection = mapped.connect()
        self.closed = False

    def close(self) -> None:
        self.closed = True
        self.connection.close()


class TestAConnectionGoesWithItsMapping:
    def test_a_connection_connect_made_is_closed_when_the_mapping_closes(self, store: SharedArrowStore) -> None:
        store.publish("v1", {TABLE: _table(1)})
        with store.lease("v1"):
            mapped = MappedVersion(store.root, "v1")
            connection = mapped.connect()
            assert connection.execute(f"SELECT sum(a) FROM {TABLE}").fetchone() == (ROWS,)
            closed_by_its_job = mapped.connect()
            closed_by_its_job.close()
            mapped.close()
        assert _is_closed(connection), "the mapping's close closed the connection it made"
        mapped.close()  # harmless twice, the connections closed already


class TestAJobsStateLivesOnTheMapping:
    def test_state_is_built_once_returned_again_and_closed_with_the_mapping(self, store: SharedArrowStore) -> None:
        store.publish("v1", {TABLE: _table(1)})
        made: list[_State] = []

        def make(mapped: MappedTables) -> _State:
            made.append(_State(mapped))
            return made[-1]

        with store.lease("v1"), read_version(store.root, "v1") as mapped:
            first = mapped.kept("job", make)
            assert first.connection.execute(f"SELECT sum(a) FROM {TABLE}").fetchone() == (ROWS,)
        with store.lease("v1"), read_version(store.root, "v1") as again:
            assert again is mapped, "the worker's kept mapping, read again"
            assert again.kept("job", make) is first, "the same state, not built again"
        assert len(made) == 1
        assert not first.closed
        store.publish("v2", {TABLE: _table(2)})
        store.settle()
        assert store.versions() == ("v2",), "the kept mapping moved onto v2 and let v1 go"
        assert first.closed, "v1's state closed with v1's mapping"
        assert _is_closed(first.connection)
        with pytest.raises(ValueError, match="closed"):
            mapped.kept("job", make)
        with store.lease("v2"), read_version(store.root, "v2") as moved:
            second = moved.kept("job", make)
            assert second is not first, "a new mapping starts with no state"
            assert second.connection.execute(f"SELECT sum(a) FROM {TABLE}").fetchone() == (2 * ROWS,)


class TestAnIdleWorkerMovedOnMapsNoDeletedFile:
    def test_a_connection_kept_past_the_job_lets_the_superseded_version_go(self, store: SharedArrowStore) -> None:
        # the real state: a worker's job maps v1 and makes a connection it keeps past the job (as reports' compute
        # workers did); the worker sits idle; v2 is published, replacing v1's only file, which the store unlinks once
        # the idle worker's kept mapping has moved onto v2
        store.publish("v1", {TABLE: _table(1)})
        with store.lease("v1"), read_version(store.root, "v1") as mapped:
            connection = mapped.connect()
            assert connection.execute(f"SELECT sum(a) FROM {TABLE}").fetchone() == (ROWS,)
            table = weakref.ref(mapped.tables[TABLE])
        store.publish("v2", {TABLE: _table(2)})
        store.settle()
        assert store.versions() == ("v2",), "the idle worker's kept mapping moved onto v2 and v1 was retired"
        assert _is_closed(connection), "the move closed the connection over v1"
        gc.collect()
        assert table() is None, "nothing holds v1's table, and so nothing maps its unlinked file"
        if sys.platform == "linux":
            assert _deleted_maps_under(store.root) == []
