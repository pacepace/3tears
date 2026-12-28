"""A lost epoch log's recovery (decision 28) runs no Arrow kernel of its own on the event loop.

Prod's watchdog saw the serving loop held 55, 56, 62 and 212 ms inside a pyarrow kernel in ``delta_fold._reach_pages``
under ``_recovery_delta`` (3tears 0.96.7, 2026-12-09, cause "not the collector"): the loop picked the keys to read by
key out of each memory-mapped page of the reach file itself, three kernels a page of 999 keys, so the loop's kernels
grew with the keys a recovery reaches. The worker that makes the reach now picks them into a keys file; the loop only
reads its batches, in a thread. This recovers a leftover file of 30,000 keys (31 pages: a night's state of a large
table) through ``DeltaFolds.start`` against a DuckDB L3 and counts every ``pyarrow.compute`` call the loop thread makes
inside ``_recovery_delta``, leaving out the shared keyed read (``read_keyed_arrow``, whose own binding has its own
off-loop rule, ``key_chunks_off_loop``).
"""

from __future__ import annotations

import asyncio
import inspect
import threading
import types
from collections import Counter
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest

pa = pytest.importorskip("pyarrow")
pc = pytest.importorskip("pyarrow.compute")
duckdb = pytest.importorskip("duckdb")

from threetears.core.collections.delta_files import (  # noqa: E402
    TableDelta,
    read_volume_file,
    versioned_write_id,
    write_delta_file,
)
from threetears.core.collections.delta_fold import DeltaFolds, FoldedTable  # noqa: E402
from threetears.core.collections.epoch_change import EpochChange, EpochWalk, walk_by_count  # noqa: E402
from threetears.core.collections.schema_backed import (  # noqa: E402
    BIGINT_TYPE,
    STRING_TYPE,
    Column,
    TableSchema,
    rail_arrow_types,
)
from threetears.core.collections.volume_fulls import FullTable, current_full_manifest, publish_full_manifest  # noqa: E402
from threetears.core.exceptions import GenerationUnavailableError  # noqa: E402
from threetears.core.keyed import ThreadedDuckDB  # noqa: E402
from threetears.core.process_workers import ProcessWorkers  # noqa: E402
from threetears.core.testing.delta_copies import NO_COPIES  # noqa: E402
from threetears.core.testing.l1_tables import TEST_L1_TABLE  # noqa: E402

_SCOPE = ("state", "state:")
_KEY = ("state", "race", "run", "geo_id")
_COLUMNS = (*_KEY, "votes")
#: a night's state of a large table: 31 pages of the recovery's 999 keys
_NIGHT_KEYS = 30_000
#: the recovery's own frames, and the shared keyed read whose binding is not this test's
_RECOVERY = "_recovery_delta"
_KEYED_READ = "read_keyed_arrow"


def _schema() -> TableSchema:
    return TableSchema(
        name="proj",
        primary_key=_KEY,
        columns=[
            Column("state", STRING_TYPE),
            Column("race", STRING_TYPE),
            Column("run", BIGINT_TYPE),
            Column("geo_id", BIGINT_TYPE),
            Column("votes", BIGINT_TYPE, nullable=True),
        ],
        l1_eviction=TEST_L1_TABLE,
        delta_files=True,
    )


def _rows(geo_ids: range, votes: int) -> list[dict[str, Any]]:
    return [{"state": "TX", "race": "pres", "run": 2, "geo_id": g, "votes": votes} for g in geo_ids]


class _L3(ThreadedDuckDB):
    """L3 as a DuckDB holding ``rows``."""

    def __init__(self, rows: Sequence[Mapping[str, Any]]) -> None:
        conn = duckdb.connect()
        conn.execute(
            "CREATE TABLE proj (state VARCHAR, race VARCHAR, run BIGINT, geo_id BIGINT, votes BIGINT, "
            "PRIMARY KEY (state, race, run, geo_id))"
        )
        held = pa.Table.from_pylist(
            [{column: row[column] for column in _COLUMNS} for row in rows],
            schema=pa.schema(
                [
                    ("state", pa.string()),
                    ("race", pa.string()),
                    ("run", pa.int64()),
                    ("geo_id", pa.int64()),
                    ("votes", pa.int64()),
                ]
            ),
        )
        conn.register("held", held)
        conn.execute("INSERT INTO proj SELECT * FROM held")
        conn.unregister("held")
        super().__init__(conn)


class _Generations:
    def __init__(self, tokens: Mapping[str, str]) -> None:
        self.tokens = dict(tokens)

    async def current(self, table_name: str) -> str:
        token = self.tokens.get(table_name)
        if token is None:
            raise GenerationUnavailableError(f"no write generation exists yet for {table_name!r}")
        return token

    async def advance(self, table_name: str) -> str | None:
        raise AssertionError("a recovery advances nothing")


class _NoLog:
    """the epoch log lost: no record of any commit."""

    async def change(self, table_name: str, token: str) -> EpochChange | None:
        return None

    async def changes_after(self, table_name: str, after: str, upto: str) -> EpochWalk:
        return await walk_by_count(self, table_name, after, upto)


@pytest.fixture
async def workers() -> AsyncIterator[ProcessWorkers]:
    made = ProcessWorkers(workers=1, name="test recovery off the loop")
    try:
        yield made
    finally:
        await made.close()


def _save(root: Path, schema: TableSchema, name: str, version: int, rows: Sequence[Mapping[str, Any]]) -> str:
    delta = TableDelta(name=schema.name, types=rail_arrow_types(schema.columns), key=_KEY)
    delta.rows(list(rows), ["votes"])
    return write_delta_file(root, delta, versioned_write_id(version, name))


class _LoopKernels:
    """every ``pyarrow.compute`` function called on the loop's thread with ``_recovery_delta`` on the stack and no
    ``read_keyed_arrow`` between them, counted by the innermost delta_fold function that called it."""

    def __init__(self, loop_thread: int) -> None:
        self.loop_thread = loop_thread
        self.calls: Counter[str] = Counter()

    def wrap(self, name: str, function: Callable[..., Any]) -> Callable[..., Any]:
        def recorded(*args: Any, **kwargs: Any) -> Any:
            if threading.get_ident() == self.loop_thread:
                self._note(name)
            return function(*args, **kwargs)

        return recorded

    def _note(self, name: str) -> None:
        frame = inspect.currentframe()
        caller: str | None = None
        while frame is not None:
            code = frame.f_code
            if code.co_name == _KEYED_READ:
                return
            if code.co_filename.endswith("delta_fold.py"):
                caller = caller or code.co_name
                if code.co_name == _RECOVERY:
                    self.calls[f"{caller}: pc.{name}"] += 1
                    return
            frame = frame.f_back


async def test_a_recovery_of_a_night_s_keys_runs_no_arrow_kernel_on_the_loop(
    tmp_path: Path, workers: ProcessWorkers, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if the recovery's loop runs any pyarrow compute kernel of its own while it reads a leftover file's
    30,000 keys from L3 by key (the old ``_reach_pages`` ran three a page: 93 here), or if the keys read, and so the
    part recovered, change."""
    schema = _schema()
    baseline = _rows(range(3), 1)
    publish_full_manifest(tmp_path, term=1, tables={schema.name: FullTable(version="inc:0")})
    folds = DeltaFolds(
        tmp_path, [FoldedTable.of(schema, scope=_SCOPE)], retention="delete", copies=NO_COPIES, workers=workers
    )
    file = _save(tmp_path, schema, "w0001", 5, baseline)
    folds.committed({schema.name: file}, {schema.name: "inc:1"}, version=5, in_flight_from=None)
    await folds.wait()
    await folds.close()

    def left_over() -> _L3:
        """the file the lost log left, a night's 30,000 keys, and the L3 that holds their rows."""
        night = _rows(range(_NIGHT_KEYS), 7)
        _save(tmp_path, schema, "w0002", 6, night)
        return _L3(night)

    # made on a thread: the test's setup, 60 ms of CPU on a quiet host, is never a turn of the loop it watches
    l3 = await asyncio.to_thread(left_over)

    kernels = _LoopKernels(threading.get_ident())
    for name in dir(pc):
        function = getattr(pc, name)
        if not name.startswith("_") and isinstance(function, types.FunctionType):
            monkeypatch.setattr(pc, name, kernels.wrap(name, function))
    recovering = DeltaFolds(
        tmp_path, [FoldedTable.of(schema, scope=_SCOPE)], retention="delete", copies=NO_COPIES, workers=workers
    )
    assert await recovering.start(l3, _Generations({schema.name: "inc:2"}), changes=_NoLog(), version=8) == (
        schema.name,
    )
    await recovering.wait()
    await recovering.close()
    monkeypatch.undo()

    assert kernels.calls == Counter(), f"Arrow kernels the recovery ran on the loop: {dict(kernels.calls)}"
    manifest = current_full_manifest(tmp_path)
    assert manifest is not None
    held = 0
    for part in manifest.tables[schema.name].parts:
        rows = read_volume_file(tmp_path / part.whole_file)
        if "_3tears_deleted" in rows.column_names:
            rows = rows.filter(pc.invert(rows.column("_3tears_deleted")))
        held += rows.num_rows
    assert held == _NIGHT_KEYS, "every key the leftover file wrote read from L3 by key into the part"
