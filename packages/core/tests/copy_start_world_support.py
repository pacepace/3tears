"""the election-night copy start's world, shared by the copy start budgets and the catch-up's as-is tests: the two
tables (``lsf_projections`` and ``results``) at night size, their rows, an L3 never to be read, the log's change
records and the writer's settled scopes. The scale and why it is that size: ``test_copy_start_budget``.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

pa = pytest.importorskip("pyarrow")
pc = pytest.importorskip("pyarrow.compute")
duckdb = pytest.importorskip("duckdb")

import numpy as np  # noqa: E402

from threetears.core.cache.duckdb_binds import run_bound  # noqa: E402
from threetears.core.collections.copy_follower import FollowedTable  # noqa: E402
from threetears.core.collections.copy_parts import PartRule  # noqa: E402
from threetears.core.collections.delta_files import read_volume_file  # noqa: E402
from threetears.core.collections.epoch_change import EpochChange, EpochWalk, walk_by_count  # noqa: E402
from threetears.core.collections.schema_backed import (  # noqa: E402
    BIGINT_TYPE,
    DATETIMETZ_TYPE,
    STRING_TYPE,
    Column,
    rail_arrow_types,
)
from threetears.core.shared_arrow import read_version  # noqa: E402

LSF = "lsf_projections"
LSF_KEY = ("state", "run_id", "office_key", "geo_level", "geo_id", "quantity")
LSF_COLUMNS = (
    Column(name="state", column_type=STRING_TYPE),
    Column(name="run_id", column_type=BIGINT_TYPE),
    Column(name="office_key", column_type=STRING_TYPE),
    Column(name="geo_level", column_type=STRING_TYPE),
    Column(name="geo_id", column_type=STRING_TYPE),
    Column(name="quantity", column_type=STRING_TYPE),
    Column(name="office", column_type=STRING_TYPE),
    Column(name="estimate", column_type=STRING_TYPE),
    Column(name="lower_95", column_type=STRING_TYPE),
    Column(name="upper_95", column_type=STRING_TYPE),
    Column(name="model_version", column_type=STRING_TYPE),
    Column(name="run_finished_at", column_type=DATETIMETZ_TYPE),
)
RESULTS = "results"
RESULTS_KEY = ("state", "office", "geo_id")
RESULTS_COLUMNS = (
    Column(name="state", column_type=STRING_TYPE),
    Column(name="office", column_type=STRING_TYPE),
    Column(name="geo_id", column_type=BIGINT_TYPE),
    Column(name="candidate", column_type=STRING_TYPE),
    Column(name="party", column_type=STRING_TYPE),
    Column(name="votes", column_type=BIGINT_TYPE),
)
TABLES = (
    FollowedTable(name=LSF, key=LSF_KEY, columns=LSF_COLUMNS, scope=("state", "state:"), delta_files=True),
    FollowedTable(name=RESULTS, key=RESULTS_KEY, columns=RESULTS_COLUMNS, scope=("state", "state:"), delta_files=True),
)
SCHEMAS = {table.name: pa.schema(list(rail_arrow_types(table.columns).items())) for table in TABLES}
#: as reports holds them: ``lsf_projections`` cut by state and run (in tiers), ``results`` a part a state
RULES = {
    LSF: PartRule(LSF, LSF_KEY, scope_column="state", run_column="run_id"),
    RESULTS: PartRule(RESULTS, RESULTS_KEY, scope_column="state"),
}

STATES = 51
#: lsf_projections' rows, full: cobalt prod's 9,040,089 (2026-12-01), rounded
LSF_ROWS = 9_000_000
#: a run's rows in a state (an LSF run of a state commits once)
RUN_ROWS = 2_941
#: the runs each state's full holds, and the runs a night adds before the state folds (half its part, by rows)
LSF_FULL_RUNS = LSF_ROWS // STATES // RUN_ROWS
LSF_DELTA_RUNS = LSF_FULL_RUNS // 2
OFFICES = 30
GEOS = 2_876
#: the offices a night loads again in each state before it folds (half its part)
RESULTS_DELTA_OFFICES = OFFICES // 2
FIRST_RUN = 17_937_446_339_260

#: start to current at most, on the reference host (Pace, 2026-12-01: two minutes is the bar); printed and recorded
#: beside the start's own seconds, the number to read on a pod's hardware. The tests bound a start by
#: :func:`bare_start` instead.
START_SECONDS = 120.0
FULL_VERSION = "inc:1"
BORN = 1_700_000_000_000_000


def bare_start(volume: Path, tables: Sequence[FollowedTable]) -> float:
    """seconds the bare work of a start takes on this host now: every file the night left on the volume read off it
    (each table's full parts and its delta files), and each table's rows put in its key's order. Blocking.

    A start does at least this, and more (it applies each delta by key, publishes a version, maps it in its query
    workers). A slow host stretches both alike, so a start's time over this one is the code's, not the host's: the
    bound a budget test holds a start to on any host. A fixed 2 minutes scaled by a single-threaded CPU probe judged
    the host instead (a start is many threads, files and memory): on one dev host the start failed alone at 202 s and
    256 s against 153 s, and passed at 192 s when the probe read the host busier."""
    began = time.monotonic()
    for table in tables:
        names = list(rail_arrow_types(table.columns))
        files = sorted((volume / ".fulls" / "parts" / table.name).glob("*.arrow")) + sorted(
            (volume / table.name).glob("*.arrow")
        )
        assert files, f"no files of {table.name} on the volume"
        rows = pa.concat_tables([read_volume_file(path).select(names) for path in files])
        rows.take(pc.sort_indices(rows, sort_keys=[(column, "ascending") for column in table.key]))
    return time.monotonic() - began


def state_name(at: int) -> str:
    return f"S{at:02d}"


def lsf_runs(state: int, first_run: int, runs: int) -> Any:
    """a state's rows of ``runs`` runs from ``first_run``, each key once, in key order."""
    rows = runs * RUN_ROWS
    at = np.arange(rows, dtype=np.int64)
    run = FIRST_RUN + first_run + at // RUN_ROWS
    geo = at % RUN_ROWS
    estimate = pa.array(np.char.add("0.", (at % 1_000_003).astype("U7")))
    return pa.table(
        {
            "state": pa.array(np.full(rows, state_name(state))),
            "run_id": pa.array(run),
            "office_key": pa.array(np.full(rows, "2026-11-03-G-P")),
            "geo_level": pa.array(np.full(rows, "county")),
            "geo_id": pa.array(np.char.add("g", np.char.zfill(geo.astype("U4"), 4))),
            "quantity": pa.array(np.full(rows, "dem_share")),
            "office": pa.array(np.full(rows, "President")),
            "estimate": estimate,
            "lower_95": estimate,
            "upper_95": estimate,
            "model_version": pa.array(np.full(rows, "v12")),
            "run_finished_at": pa.array(np.full(rows, BORN), pa.timestamp("us", "UTC")),
        }
    ).cast(SCHEMAS[LSF])


def results_offices(state: int, offices: range, votes_from: int) -> Any:
    """a state's rows of ``offices``, each key once, in key order."""
    rows = len(offices) * GEOS
    at = np.arange(rows, dtype=np.int64)
    office = np.char.add("O", np.char.zfill((offices.start + at // GEOS).astype("U2"), 2))
    geo = at % GEOS
    return pa.table(
        {
            "state": pa.array(np.full(rows, state_name(state))),
            "office": pa.array(office),
            "geo_id": pa.array(geo),
            "candidate": pa.array(np.char.add("candidate ", (geo % 7).astype("U1"))),
            "party": pa.array(np.where(geo % 2 == 0, "DEM", "REP")),
            "votes": pa.array(votes_from + geo),
        }
    ).cast(SCHEMAS[RESULTS])


class UnreadL3:
    """L3, never to be read: its tables empty, every statement but the server's version counted."""

    def __init__(self) -> None:
        self.db = duckdb.connect(":memory:")
        self.db.execute("SET TimeZone = 'UTC'")
        for name, schema in SCHEMAS.items():
            self.db.register("_empty", schema.empty_table())
            self.db.execute(f"CREATE TABLE {name} AS SELECT * FROM _empty")
            self.db.unregister("_empty")
        self.statements = 0

    async def answers_from_yugabyte(self) -> bool:
        return False

    async def fetch(self, sql: str, *params: Any) -> list[dict[str, Any]]:
        if not sql.startswith("SELECT version()"):
            self.statements += 1

        def answered(result: Any) -> list[dict[str, Any]]:
            names = [d[0] for d in result.description]
            return [dict(zip(names, row, strict=True)) for row in result.fetchall()]

        return await asyncio.to_thread(run_bound, self.db.cursor(), sql, params, answered)


class NightLog:
    """each table's write generation and its change records."""

    def __init__(self) -> None:
        self.count = {table.name: 1 for table in TABLES}
        self.records: dict[tuple[str, str], EpochChange] = {}

    async def current(self, table: str) -> str:
        return f"inc:{self.count[table]}"

    def load(self, table: str, prefixes: list[dict[str, str]], delta_file: str) -> None:
        """a load's commit: the key prefixes it reached, its delta file named."""
        self.count[table] += 1
        token = f"inc:{self.count[table]}"
        self.records[(table, token)] = EpochChange(
            table=table, token=token, whole_table=True, prefixes=prefixes, delta_file=delta_file
        )

    async def change(self, table_name: str, token: str) -> EpochChange | None:
        return self.records.get((table_name, token))

    async def changes_of(self, table_name: str, tokens: Sequence[str]) -> tuple[EpochChange | None, ...]:
        return tuple(self.records.get((table_name, token)) for token in tokens)

    async def changes_after(self, table_name: str, after: str, upto: str) -> EpochWalk:
        return await walk_by_count(self, table_name, after, upto)


class SettledScopes:
    """the writer's record, settled: each scope's epoch."""

    def __init__(self) -> None:
        self.version = 1
        self.epochs = {f"state:{state_name(at)}": 1 for at in range(STATES)}

    async def settled(self) -> Any:
        return SimpleNamespace(version=self.version, epochs=dict(self.epochs), pending=frozenset())

    def commit(self, scope: str) -> None:
        self.version += 1
        self.epochs[scope] = self.version


def held_rows(store: Any) -> tuple[dict[str, int], int]:
    """each table's rows the copy's current version holds, and its ``results`` rows a night's load wrote again."""
    current = store.current
    assert current is not None
    with read_version(store.root, current.name) as mapped:
        counts = {name: mapped.tables[name].num_rows for name in SCHEMAS}
        votes = mapped.tables[RESULTS].column("votes")
        loaded = int(pc.sum(pc.greater_equal(votes, 1_000_000)).as_py() or 0)
    return counts, loaded
