"""the world the committed-reads tests run in: a writer's record, L3 and the delta files of one versioned table.

One table keyed ``(state, geo_id)``, each row its write's ``source_version``, in an in-process DuckDB behind a reader
naming no dialect (so every keyed helper takes it for L3), every statement and the rows it answered kept. The writer's
record is a real ``ScopeEpochs`` over :mod:`scope_epochs_db`, on the LSF lane.

The table's ``TableSchema`` is declared by each test module that reads it (:data:`COLUMNS`), never here: a test
module's declarations reach its own tests alone (``threetears.core.testing.declaration_isolation``), so a versioned read
of the table needs its module's own declaration.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import duckdb
import pyarrow as pa  # type: ignore[import-untyped]

from threetears.core.collections.caller_transaction import CallerTransaction
from threetears.core.collections.delta_files import TableDelta, versioned_write_id, write_delta_file
from threetears.core.collections.delta_fold import DeltaFolds
from threetears.core.collections.epoch_change import EpochChange, EpochWalk, walk_by_count
from threetears.core.collections.schema_backed import BIGINT_TYPE, BOOL_TYPE, STRING_TYPE, Column, rail_arrow_types
from threetears.core.collections.scope_epochs import ScopeEpochs, WriterLease
from threetears.core.ddl.run_markers import record_table_reset, run_marker_insert_sql
from threetears.core.exceptions import GenerationUnavailableError
from threetears.core.keyed import ThreadedDuckDB
from threetears.interfaces.keyed.keys import RUN_MARKER_VERSION

from packages.core.tests.unit.collections.scope_epochs_db import EpochsCollection, EpochsDb

TABLE = "cv_votes"
KEY = ("state", "geo_id")
#: the table's columns, for each test module's own ``TableSchema`` of it
COLUMNS = (
    Column("state", STRING_TYPE),
    Column("geo_id", BIGINT_TYPE),
    Column("votes", BIGINT_TYPE, nullable=True),
    Column("source_version", BIGINT_TYPE, nullable=True),
)
#: the columns as the versioned table stores them (``row_versions`` adds each write's epoch and its gone flag): what
#: the table's delta files carry
TYPES = rail_arrow_types((*COLUMNS, Column("epoch", BIGINT_TYPE), Column("gone", BOOL_TYPE)))
ARROW = pa.schema(list(TYPES.items()))
SCOPE = ("state", "state:")
_TABLE_DDL = (
    f"CREATE TABLE {TABLE} (state VARCHAR, geo_id BIGINT, votes BIGINT, source_version BIGINT, "
    "epoch BIGINT, gone BOOLEAN NOT NULL DEFAULT false, PRIMARY KEY (state, geo_id, epoch))"
)
LSF = "lsf"
IL, VA = "state:IL", "state:VA"
#: the votes a dead write's rows carry
DEAD = 999
#: IL's keys only write A wrote, untouched by D: a state's part the recovery must never read
BYSTANDERS = range(10, 2010)
#: the five keys D changed: two it rewrote and three it added
D_KEYS = (1, 2, 7, 8, 9)


class HeldLease:
    async def held(self, key: str) -> str | None:
        return "pod-a"


class CountedL3:
    """L3 as a DuckDB, naming no dialect; keeps every statement, its parameters and the rows it answered."""

    def __init__(self) -> None:
        self.db = duckdb.connect()
        self.db.execute(_TABLE_DDL)
        self.db.execute(
            "CREATE TABLE threetears_run_markers (table_name VARCHAR, scope VARCHAR, prefix VARCHAR, epoch BIGINT, "
            "source_version BIGINT)"
        )
        self._inner = ThreadedDuckDB(self.db)
        self.statements: list[tuple[str, tuple[Any, ...], int]] = []
        self.epoch = 0

    def write(self, rows: Sequence[Mapping[str, Any]], version: int) -> None:
        self.epoch += 1
        held = pa.table(
            {
                "state": [row["state"] for row in rows],
                "geo_id": pa.array([row["geo_id"] for row in rows], pa.int64()),
                "votes": pa.array([row["votes"] for row in rows], pa.int64()),
                "source_version": pa.array([version] * len(rows), pa.int64()),
                "epoch": pa.array([self.epoch] * len(rows), pa.int64()),
            }
        )
        self.db.register("held", held)
        self.db.execute(f"INSERT INTO {TABLE} SELECT *, false FROM held")
        self.db.unregister("held")

    async def operator_reset(self, *, recreate: bool = False) -> None:
        """an operator empties the table as the hub does: its reset marker by 3tears' own ``record_table_reset``, then
        the ``TRUNCATE``; ``recreate``, a table-list upgrade that drops and creates the table, then writes the marker.
        The run-marker table, never emptied by either, keeps every marker."""
        self.epoch += 1
        if recreate:
            self.db.execute(f"DROP TABLE {TABLE}")
            self.db.execute(_TABLE_DDL)
            assert await record_table_reset(_OperatorConnection(self.db), TABLE, self.epoch)
        else:
            assert await record_table_reset(_OperatorConnection(self.db), TABLE, self.epoch)
            self.db.execute(f"TRUNCATE {TABLE}")

    def clear(self, state: str, version: int) -> None:
        """a run marker of ``state``'s whole prefix, written by ``version``."""
        self.epoch += 1
        self.db.execute(run_marker_insert_sql(["text"], 0, stamped=True), [TABLE, self.epoch, state, version])

    async def fetch(self, query: str, *params: Any) -> list[dict[str, Any]]:
        rows = await self._inner.fetch(query, *params)
        self.statements.append((query, params, len(rows)))
        return rows

    async def fetch_arrow(
        self, query: str, *params: Any, types: Mapping[str, Any] | None, size: int | None = None
    ) -> Any:
        rows = await self._inner.fetch_arrow(query, *params, types=types, size=size)
        self.statements.append((query, params, rows.num_rows))
        return rows

    def reads(self) -> list[tuple[str, tuple[Any, ...], int]]:
        return [statement for statement in self.statements if TABLE in statement[0]]


class _OperatorConnection:
    """the hub's connection for an operator's reset, over the world's DuckDB: the catalog read of the table reset
    answered as PostgreSQL's catalog would (the table carries a restore declaration, its schema holds the run-marker
    table, and whether that table holds the write-version column, read from DuckDB's own catalog); every other
    statement run as sent."""

    def __init__(self, db: duckdb.DuckDBPyConnection) -> None:
        self.db = db

    async def fetch(self, query: str, *params: Any) -> list[dict[str, Any]]:
        assert "pg_class" in query, f"an operator's reset read other than the catalog: {query}"
        columns = {
            str(row[0])
            for row in self.db.execute(
                "SELECT column_name FROM information_schema.columns WHERE table_name = 'threetears_run_markers'"
            ).fetchall()
        }
        return [
            {
                "table_schema": "main",
                "table_name": TABLE,
                "declared": True,
                "run_markers": True,
                "stamps": RUN_MARKER_VERSION in columns,
            }
        ]

    async def execute(self, query: str, *params: Any) -> None:
        self.db.execute(query, list(params))


class Generations:
    def __init__(self, token: str | None) -> None:
        self.token = token

    async def current(self, table_name: str) -> str:
        if self.token is None:
            raise GenerationUnavailableError(table_name)
        return self.token

    async def advance(self, table_name: str) -> str | None:
        raise AssertionError("a fold advances nothing")


class EpochLog:
    """the epoch log: the records told; ``lost`` empties it (a lost log)."""

    def __init__(self) -> None:
        self.records: dict[str, EpochChange] = {}

    async def change(self, table_name: str, token: str) -> EpochChange | None:
        return self.records.get(token)

    async def changes_of(self, table_name: str, tokens: Sequence[str]) -> tuple[EpochChange | None, ...]:
        return tuple(self.records.get(token) for token in tokens)

    async def changes_after(self, table_name: str, after: str, upto: str) -> EpochWalk:
        return await walk_by_count(self, table_name, after, upto)


def rows_of(state: str, geo_ids: Sequence[int] | range, votes: int) -> list[dict[str, Any]]:
    return [{"state": state, "geo_id": geo_id, "votes": votes} for geo_id in geo_ids]


class CommittedReadsWorld:
    """the writer's record, L3 and the delta files, written as the module's docstring says."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.db = EpochsDb()
        self.epochs = ScopeEpochs(
            EpochsCollection(self.db),  # type: ignore[arg-type]
            lanes=(LSF,),
            writer=WriterLease(HeldLease(), "writer"),  # type: ignore[arg-type]
        )
        self.l3 = CountedL3()
        self.log = EpochLog()
        self.count = 0

    async def begin(self, *, withheld: bool = False) -> int:
        conn = self.db.connection()
        async with CallerTransaction(conn):
            return await self.epochs.begin(conn=conn, lane=LSF, withheld=withheld)
        raise AssertionError("unreachable")

    async def touch(self, version: int, scopes: Sequence[str]) -> None:
        conn = self.db.connection()
        async with CallerTransaction(conn):
            await self.epochs.touch(version, scopes, conn=conn, lane=LSF)

    async def commit(self, version: int) -> Mapping[str, int]:
        conn = self.db.connection()
        async with CallerTransaction(conn):
            answer = await self.epochs.commit(version, (), conn=conn, lane=LSF)
        return answer.settled

    async def abandon(self, version: int) -> None:
        conn = self.db.connection()
        async with CallerTransaction(conn):
            assert await self.epochs.abandon_own(version, conn=conn, lane=LSF)

    def save(self, version: int, rows: Sequence[Mapping[str, Any]]) -> tuple[str, str]:
        """a data transaction of ``version``: its rows in L3 and its delta file, and its record in the log."""
        rows = [{**row, "source_version": version} for row in rows]
        self.l3.write(rows, version)
        delta = TableDelta(name=TABLE, types=TYPES, key=KEY, scope_column="state")
        delta.arrow(pa.Table.from_pylist(rows, schema=ARROW), list(ARROW.names))
        self.count += 1
        file = write_delta_file(self.root, delta, versioned_write_id(version, f"w{self.count:04d}"))
        token = f"inc:{self.count}"
        self.log.records[token] = EpochChange(table=TABLE, token=token, whole_table=True, delta_file=file)
        return file, token

    async def history(self, folds: DeltaFolds | None) -> int:
        """writes A, D (dead) and C, each told to ``folds`` when one runs; answers A's commit epoch."""
        a = await self.begin()
        await self.touch(a, (IL, VA))
        told = [self.save(a, rows_of("IL", [1, 2, 3, *BYSTANDERS], 1) + rows_of("VA", [1, 2], 1))]
        if folds is not None:
            folds.committed({TABLE: told[-1][0]}, {TABLE: told[-1][1]}, version=a, in_flight_from=a)
        settled = await self.commit(a)
        if folds is not None:
            folds.settled(settled)
            await folds.wait()
        dead = await self.begin(withheld=True)
        await self.touch(dead, (IL,))
        told.append(self.save(dead, rows_of("IL", D_KEYS, DEAD)))
        self.l3.clear("IL", dead)
        if folds is not None:
            folds.committed({TABLE: told[-1][0]}, {TABLE: told[-1][1]}, version=dead, in_flight_from=dead)
            await folds.wait()
        await self.abandon(dead)
        c = await self.begin()
        await self.touch(c, (VA,))
        told.append(self.save(c, rows_of("VA", [1], 3)))
        if folds is not None:
            folds.committed({TABLE: told[-1][0]}, {TABLE: told[-1][1]}, version=c, in_flight_from=c)
        settled = await self.commit(c)
        assert set(settled) == {VA}, "the later commit on the lane moved VA alone"
        if folds is not None:
            folds.settled(settled)
            await folds.wait()
        return a


IL_COMMITTED = {1: 1, 2: 1, 3: 1, **dict.fromkeys(BYSTANDERS, 1)}
