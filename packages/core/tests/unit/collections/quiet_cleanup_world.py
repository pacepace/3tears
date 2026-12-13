"""the world the quiet-cleanup tests run in: a results table and an LSF table, the run markers, cleanup's progress and
the owed files, in an in-process DuckDB behind a spy that keeps every statement, and the scope epochs cleanup listens
to. A support module under plain names: ``test_quiet_cleanup_withheld`` runs in ``test_quiet_cleanup``'s world and
imports it from here, never from another test module.

The tables' ``TableSchema`` is declared by each test module that cleans them (:data:`RESULTS_COLUMNS`,
:data:`PROJECTIONS_COLUMNS`), never here: a test module's declarations reach its own tests alone
(``threetears.core.testing.declaration_isolation``).
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from typing import Any, Final, cast

import duckdb

from threetears.core.backends.broker_generation import stamp_fields
from threetears.core.collections.cleanup_progress import CLEANUP_PROGRESS_TABLE
from threetears.core.collections.owed_holds import OWED_FILES_TABLE
from threetears.core.collections.quiet_cleanup import LoadGate, QuietCleanup
from threetears.core.collections.schema_backed import INT_TYPE, STRING_TYPE, Column, TableSchema
from threetears.core.collections.scope_epochs import WHOLE, EpochSnapshot, ScopeEpochs
from threetears.core.ddl.run_markers import RUN_MARKERS_TABLE
from threetears.core.keyed import ThreadedDuckDB

#: a results table as reports declares one: its scope (the state) is not in its key
RESULTS_TABLE: Final = "cl_results"
RESULTS_KEY: Final = ("office_key", "candidate")
RESULTS_COLUMNS: Final = (
    Column("office_key", STRING_TYPE),
    Column("candidate", STRING_TYPE),
    Column("join_state_code", STRING_TYPE),
    Column("votes", INT_TYPE, nullable=True),
)

#: an LSF table: its key leads with the scope, then the run (a whole run deleted is one run marker)
PROJECTIONS_TABLE: Final = "cl_projections"
PROJECTIONS_KEY: Final = ("join_state_code", "run_id", "geo_id")
PROJECTIONS_COLUMNS: Final = (
    Column("join_state_code", STRING_TYPE),
    Column("run_id", INT_TYPE),
    Column("geo_id", STRING_TYPE),
    Column("value", INT_TYPE, nullable=True),
)

#: both tables' scope column
SCOPE_COLUMN: Final = "join_state_code"

MODULE: Final = "packages/core/src/threetears/core/collections/quiet_cleanup.py"

#: the tables as a migration declares them, for the no-whole-reads judge: keys, and the purposed (scope, epoch, key)
#: indexes cleanup pages by
DDL: Final = f"""
CREATE TABLE cl_results (office_key TEXT, candidate TEXT, join_state_code TEXT, votes BIGINT, epoch BIGINT NOT NULL,
    gone BOOLEAN NOT NULL DEFAULT false, PRIMARY KEY (office_key, candidate, epoch));
-- purpose: {MODULE}::QuietCleanup._candidates
CREATE INDEX cl_results_scope_epoch ON cl_results (join_state_code, epoch, office_key, candidate);
CREATE TABLE cl_projections (join_state_code TEXT, run_id BIGINT, geo_id TEXT, value BIGINT, epoch BIGINT NOT NULL,
    gone BOOLEAN NOT NULL DEFAULT false, PRIMARY KEY (join_state_code, run_id, geo_id, epoch));
-- purpose: {MODULE}::QuietCleanup._candidates
CREATE INDEX cl_projections_scope_epoch ON cl_projections (join_state_code, epoch, run_id, geo_id);
CREATE TABLE {RUN_MARKERS_TABLE} (table_name TEXT, scope TEXT, prefix TEXT, epoch BIGINT,
    PRIMARY KEY (table_name, scope, prefix, epoch));
CREATE TABLE {CLEANUP_PROGRESS_TABLE} (table_name TEXT, scope TEXT, cleaned_to BIGINT, PRIMARY KEY (table_name, scope));
CREATE TABLE {OWED_FILES_TABLE} (table_name TEXT, s_min BIGINT, file TEXT, s_max BIGINT,
    PRIMARY KEY (table_name, s_min, file));
"""

#: an epoch a test writes at: its wall part far from 0, so a floor below it is a real one
BASE: Final = 1_000_000 << 15


def at(offset: int) -> int:
    return BASE + offset


class Epochs:
    """the scope epochs cleanup listens to: a snapshot the test sets, and its change listeners."""

    def __init__(self, scopes: tuple[str, ...]) -> None:
        self.snap = EpochSnapshot(
            version=1, writing=None, epochs={WHOLE: 1, **{f"state:{s}": 1 for s in scopes}}, previous={}
        )
        self._listeners: list[Callable[[], None]] = []
        self.looks = 0

    def on_change(self, listener: Callable[[], None]) -> Callable[[], None]:
        self._listeners.append(listener)
        return lambda: self._listeners.remove(listener)

    async def snapshot(self) -> EpochSnapshot:
        self.looks += 1
        return self.snap

    def change(self, **fields: Any) -> None:
        """a write began, touched or committed: the snapshot moves and every listener hears it."""
        self.snap = replace(self.snap, **fields)
        for listener in list(self._listeners):
            listener()


class Spy(ThreadedDuckDB):
    """the DuckDB cleanup runs on, recording every statement it is sent; ``after`` runs after each one."""

    def __init__(self, conn: Any) -> None:
        super().__init__(conn)
        self.statements: list[str] = []
        #: what each statement's request would say on the rail (stamp_fields, read as the proxy reads it)
        self.fields: list[dict[str, Any]] = []
        self.after: Callable[[str], None] | None = None
        #: each fetch's statement and the rows it answered
        self.answers: list[tuple[str, list[dict[str, Any]]]] = []

    async def answers_from_yugabyte(self) -> bool:
        return False

    def _seen(self, query: str) -> None:
        self.statements.append(query)
        self.fields.append(stamp_fields())
        if self.after is not None:
            self.after(query)

    async def fetch(self, query: str, /, *params: Any) -> list[dict[str, Any]]:
        answered = await super().fetch(query, *params)
        self.answers.append((query, answered))
        self._seen(query)
        return answered

    async def fetch_arrow(self, query: str, /, *params: Any, types: Any, size: int | None = None) -> Any:
        answered = await super().fetch_arrow(query, *params, types=types, size=size)
        self._seen(query)
        return answered

    async def execute(self, query: str, /, *params: Any) -> str:
        answered = await super().execute(query, *params)
        self._seen(query)
        return answered


@dataclass
class World:
    conn: Any
    spy: Spy
    epochs: Epochs
    gate: LoadGate
    #: the tables cleanup cleans, as the test module declared them
    tables: tuple[TableSchema, ...]

    def cleanup(self, floor: int | None, *, batch: int = 500) -> QuietCleanup:
        async def window() -> int | None:
            return floor

        return QuietCleanup(self.spy, self.tables, self.gate, window, scope_prefix="state:", batch=batch)

    def rows(self, table: str) -> set[tuple[Any, ...]]:
        columns = "office_key, candidate" if table == RESULTS_TABLE else "run_id, geo_id"
        return {tuple(row) for row in self.conn.execute(f"SELECT {columns}, epoch, gone FROM {table}").fetchall()}

    def markers(self) -> set[tuple[Any, ...]]:
        return {tuple(row) for row in self.conn.execute(f"SELECT prefix, epoch FROM {RUN_MARKERS_TABLE}").fetchall()}


def open_world(tables: Sequence[TableSchema]) -> World:
    """a fresh in-process DuckDB holding :data:`DDL`'s tables, with scopes NC and VA, cleaning ``tables``."""
    conn = duckdb.connect()
    for statement in DDL.split(";"):
        if statement.strip():
            conn.execute("\n".join(line for line in statement.splitlines() if not line.startswith("--")))
    epochs = Epochs(("NC", "VA"))
    gate = LoadGate(cast(ScopeEpochs, epochs))
    return World(conn, Spy(conn), epochs, gate, tuple(tables))


def result(conn: Any, key: tuple[str, str], state: str, epoch: int, *, gone: bool = False) -> None:
    conn.execute(
        "INSERT INTO cl_results VALUES (?, ?, ?, ?, ?, ?)",
        [key[0], key[1], state, None if gone else 1, epoch, gone],
    )
