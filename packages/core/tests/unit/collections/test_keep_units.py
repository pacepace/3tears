"""A keep rule declared as data (:class:`~threetears.core.collections.delta_keep.KeepNewestUnits`,
:mod:`~threetears.core.collections.keep_units`): the one decision of which units a rule stops keeping, used by the
writer's fold and by a writer naming copy-only drops, and the held-units table a copy keeps beside a table declaring
one, per change by key.

The rule here is LSF county projections' (the reports' ``LsfCountyKeep``, ``Retention(minutes=0)`` by office and
model): a group is a state, a race and a model's family (computed from ``model_version``); a unit is a run's rows of
a race (``state, run_id, office_key``, a key prefix); its order value its largest ``data_time``; each group keeps its
newest units, ties and units of no time included.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Sequence
from pathlib import Path
from typing import Any

import duckdb
import numpy as np
import pyarrow as pa
import pyarrow.compute as pc
import pytest

from packages.core.tests.unit.collections import copy_hooks
from threetears.core import arrow_keys
from threetears.core.collections.copy_follower import FollowedTable
from threetears.core.collections.copy_parts import PartRule
from threetears.core.collections.delta_files import TableDelta, read_volume_file, versioned_write_id, write_delta_file
from threetears.core.collections.delta_fold import DeltaFolds, FoldedTable
from threetears.core.collections.delta_keep import HELD_ORDER, HELD_UNORDERED, DeltaKeepRule, KeepNewestUnits
from threetears.core.collections.keep_units import check_rule, held_units_of, held_units_schema, units_let_go
from threetears.core.collections.schema_backed import (
    BIGINT_TYPE,
    DATETIMETZ_TYPE,
    NUMERIC_TYPE,
    STRING_TYPE,
    Column,
    TableSchema,
    rail_arrow_types,
)
from threetears.core.collections.shared_copy import KEYS, ROWS, ChangePage, SharedCopyBackend, keyed_version_prefix_rows
from threetears.core.collections.volume_fulls import FullTable, current_full_manifest, publish_full_manifest
from threetears.core.process_workers import ProcessWorkers
from threetears.core.shared_arrow import SharedArrowStore, read_version
from threetears.core.testing.delta_copies import NO_COPIES
from threetears.core.testing.l1_tables import TEST_L1_TABLE

#: what a run naming no model groups as (the reports' ``lsf_model.NO_MODEL``)
_NO_MODEL = "(no model) run (none)"

#: LSF county projections' rule, as the reports declare it
RULE = KeepNewestUnits(
    unit=("state", "run_id", "office_key"),
    group=("state", "office_key", "model"),
    order="instant",
    computed=(
        ("model", "string", f"coalesce(split_part(model_version, ' run ', 1), '{_NO_MODEL}')"),
        ("instant", "bigint", "epoch_us(CAST(data_time AS TIMESTAMPTZ))"),
    ),
)

TABLE = "county"
HELD = KeepNewestUnits.held_name(TABLE)
KEY = ("state", "run_id", "office_key", "geo_id")
SCOPE = ("state", "state:")
COLUMNS = (
    Column("state", STRING_TYPE),
    Column("run_id", BIGINT_TYPE),
    Column("office_key", STRING_TYPE),
    Column("geo_id", STRING_TYPE),
    Column("model_version", STRING_TYPE, nullable=True),
    Column("data_time", DATETIMETZ_TYPE, nullable=True),
    Column("votes", BIGINT_TYPE, nullable=True),
)
#: the rows as the rail and the copy hold them: a time as its text
SCHEMA = pa.schema(list(rail_arrow_types(COLUMNS).items()))
HELD_SCHEMA = held_units_schema(RULE, SCHEMA)


class LsfCountyCodeRule(DeltaKeepRule):
    """the same rule as code, as the reports' settle decides it (``settle_rules.let_go_step``'s window of 0 minutes):
    each run's largest time within its state, race and model; a run older than its group's newest let go, its timed
    rows; a row with no time kept. Written in DuckDB SQL apart from the rule as data, as its reference."""

    @classmethod
    def keep(cls, rows: Any) -> Any:
        numbered = rows.append_column("__row", pa.array(np.arange(rows.num_rows), pa.int64()))
        connection = duckdb.connect(config={"threads": 1})
        try:
            connection.register("t", numbered)
            kept = connection.execute(
                f"""
                WITH a AS (
                    SELECT __row, state, run_id, office_key,
                           coalesce(split_part(model_version, ' run ', 1), '{_NO_MODEL}') AS model,
                           epoch_us(CAST(data_time AS TIMESTAMPTZ)) AS instant
                    FROM t),
                runs AS (SELECT state, office_key, model, run_id, max(instant) AS instant FROM a GROUP BY ALL),
                newest AS (SELECT state, office_key, model, max(instant) AS newest FROM runs GROUP BY ALL),
                gone AS (
                    SELECT r.state, r.office_key, r.model, r.run_id FROM runs r
                    JOIN newest n ON r.state = n.state AND r.office_key = n.office_key AND r.model = n.model
                    WHERE r.instant < n.newest)
                SELECT a.__row FROM a WHERE NOT EXISTS (
                    SELECT 1 FROM gone g WHERE g.state = a.state AND g.office_key = a.office_key
                    AND g.model = a.model AND g.run_id = a.run_id AND a.instant IS NOT NULL)
                ORDER BY a.__row
                """
            ).to_arrow_table()
        finally:
            connection.close()
        return rows.take(kept.column("__row"))


def _schema(*, data: bool) -> TableSchema:
    return TableSchema(
        name=TABLE,
        primary_key=KEY,
        columns=list(COLUMNS),
        l1_eviction=TEST_L1_TABLE,
        delta_files=True,
        delta_state_scope=SCOPE,
        delta_keep_units=RULE if data else None,
        delta_keep=None if data else LsfCountyCodeRule,
    )


def _night(
    seed: int, *, states: int, offices: int, runs: int, geos: int, first_run: int = 0, prefix: str = "S"
) -> pa.Table:
    """a generated night: each state's races' runs, each run one model (two families, a redeploy's builds, and runs
    naming none), each run's rows one time (pairs of runs tied; about a tenth of runs with no time). In key order."""
    rng = np.random.default_rng(seed)
    state = np.repeat(np.arange(states), offices * runs * geos)
    office = np.tile(np.repeat(np.arange(offices), runs * geos), states)
    run = np.tile(np.repeat(np.arange(first_run, first_run + runs), geos), states * offices)
    geo = np.tile(np.arange(geos), states * offices * runs)
    family = rng.integers(0, 3, states * offices * (first_run + runs))
    untimed = rng.random(states * offices * (first_run + runs)) < 0.1
    unit = (state * offices + office) * (first_run + runs) + run
    families = np.array(["lsf aaaa run 1", "lsf bbbb run 2", ""], dtype=object)[family[unit]]
    model = pa.array(families, pa.string())
    model = pc.if_else(pc.equal(model, ""), pa.nulls(len(model), pa.string()), model)
    seconds = 1_793_750_000 + (run // 2) * 60  # two runs a minute: ties
    times = pc.strftime(pa.array(seconds * 1_000_000, pa.timestamp("us", tz="UTC")), format="%Y-%m-%dT%H:%M:%SZ")
    times = pc.if_else(pa.array(untimed[unit]), pa.nulls(len(times), pa.string()), times)
    return pa.table(
        {
            "state": pa.array([f"{prefix}{value:02d}" for value in range(states)], pa.string()).take(pa.array(state)),
            "run_id": pa.array(run, pa.int64()),
            "office_key": pc.cast(pa.array(office), pa.string()),
            "geo_id": pc.cast(pa.array(geo), pa.string()),
            "model_version": model,
            "data_time": times,
            "votes": pa.array(rng.integers(0, 1000, len(state)), pa.int64()),
        },
        schema=SCHEMA,
    )


def _sorted(rows: pa.Table, key: Sequence[str]) -> pa.Table:
    return rows.sort_by([(column, "ascending") for column in key]).combine_chunks()


def _held(rule: KeepNewestUnits, rows: pa.Table) -> pa.Table:
    """a table's held units derived from scratch, as the held-units table holds them."""
    return _sorted(held_units_of(rule, rows).select(HELD_SCHEMA.names).cast(HELD_SCHEMA), rule.held_key)


def _units(rows: pa.Table) -> list[tuple[Any, ...]]:
    return sorted(zip(*(rows.column(c).to_pylist() for c in RULE.unit), strict=True))


# -- the rule's one decision ------------------------------------------------------------------------------------------


def _written(*units: tuple[str, int, str, str | None, str | None]) -> pa.Table:
    """held units of rows: each ``(state, run, office, model_version, data_time)`` one row."""
    rows = pa.table(
        {
            "state": [unit[0] for unit in units],
            "run_id": pa.array([unit[1] for unit in units], pa.int64()),
            "office_key": [unit[2] for unit in units],
            "geo_id": ["1"] * len(units),
            "model_version": pa.array([unit[3] for unit in units], pa.string()),
            "data_time": pa.array([unit[4] for unit in units], pa.string()),
            "votes": pa.array([1] * len(units), pa.int64()),
        },
        schema=SCHEMA,
    )
    return held_units_of(RULE, rows)


def test_two_units_of_one_group_in_one_batch_let_the_older_go() -> None:
    """Flips if a load writing two runs of one race and model cannot drop the older one it wrote itself."""
    written = _written(
        ("GA", 1, "r", "lsf a run 1", "2026-11-03T20:00:00Z"), ("GA", 2, "r", "lsf a run 2", "2026-11-03T21:00:00Z")
    )
    gone = units_let_go(RULE, written.schema.empty_table(), written)
    assert _units(gone) == [("GA", 1, "r")]


def test_a_tie_at_the_newest_keeps_every_unit_of_it() -> None:
    """Flips if a tie at a group's newest time lets one of the tied runs go."""
    held = _written(("GA", 1, "r", "lsf a run 1", "2026-11-03T20:00:00Z"))
    written = _written(
        ("GA", 2, "r", "lsf a run 2", "2026-11-03T20:00:00+00"), ("GA", 3, "r", "lsf a", "2026-11-03T19:00:00Z")
    )
    assert _units(units_let_go(RULE, held, written)) == [("GA", 3, "r")]


def test_a_unit_with_no_order_value_is_never_let_go() -> None:
    """Flips if a run of no time is let go, or decides its group's newest."""
    held = _written(("GA", 1, "r", "lsf a", None), ("GA", 2, "r", "lsf a", "2026-11-03T18:00:00Z"))
    written = _written(("GA", 3, "r", "lsf a", "2026-11-03T20:00:00Z"))
    assert _units(units_let_go(RULE, held, written)) == [("GA", 2, "r")]


def test_a_group_nothing_is_held_of_is_decided_by_the_written_units_alone() -> None:
    """Flips if a group the copy holds nothing of lets a written newest go, or another group's units decide it."""
    held = _written(("GA", 1, "other", "lsf a", "2026-11-03T23:00:00Z"))
    written = _written(("GA", 5, "r", "lsf a", "2026-11-03T20:00:00Z"))
    assert _units(units_let_go(RULE, held, written)) == []
    newer = _written(("GA", 5, "r", "lsf a", "2026-11-03T20:00:00Z"), ("GA", 6, "r", "lsf a", "2026-11-03T20:30:00Z"))
    assert _units(units_let_go(RULE, held, newer)) == [("GA", 5, "r")]


def test_a_written_unit_newer_than_the_held_lets_the_held_go_and_a_model_keeps_its_own() -> None:
    """Flips if a held run older than a written one of its race and model is kept, or a run of another model (or of
    no model) is let go by it; or a unit in both is decided by one side's value alone."""
    held = _written(
        ("GA", 1, "r", "lsf a run 1", "2026-11-03T20:00:00Z"),
        ("GA", 2, "r", "lsf b run 1", "2026-11-03T19:00:00Z"),
        ("GA", 3, "r", None, "2026-11-03T18:00:00Z"),
    )
    written = _written(
        ("GA", 4, "r", "lsf a run 9", "2026-11-03T21:00:00Z"), ("GA", 1, "r", "lsf a run 1", "2026-11-03T22:00:00Z")
    )
    # run 1 holds rows at 20:00 and (written now) 22:00: its largest is the newest of model a, so run 4 goes
    assert _units(units_let_go(RULE, held, written)) == [("GA", 4, "r")]


def test_a_declaration_the_rule_cannot_keep_by_is_refused() -> None:
    """Flips if a rule off the key's lead, a scoped table's unit without its scope, SQL that is no row-local
    expression, or a text order value is taken where it is declared."""
    with pytest.raises(ValueError, match="leading slice of the key"):
        TableSchema(
            name=TABLE,
            primary_key=KEY,
            columns=list(COLUMNS),
            l1_eviction=TEST_L1_TABLE,
            delta_files=True,
            delta_keep_units=KeepNewestUnits(unit=("run_id",), group=("state",), order="votes"),
        )
    with pytest.raises(ValueError, match="holds its scope column 'state' in its unit and its group"):
        KeepNewestUnits(unit=("state", "run_id"), group=("office_key",), order="votes").checked_against(
            KEY, frozenset(SCHEMA.names), "state"
        )
    with pytest.raises(ValueError, match="no ';' and no window"):
        KeepNewestUnits(unit=("state",), group=("state",), order="o", computed=(("o", "bigint", "max(votes) OVER ()"),))
    with pytest.raises(ValueError, match="Aggregates cannot be present in a Project"):
        check_rule(
            KeepNewestUnits(unit=("state",), group=("state",), order="o", computed=(("o", "bigint", "max(votes)"),)),
            SCHEMA,
        )
    with pytest.raises(ValueError, match="is an integer"):
        check_rule(KeepNewestUnits(unit=("state",), group=("office_key",), order="data_time"), SCHEMA)
    with pytest.raises(ValueError, match="do not evaluate"):
        check_rule(
            KeepNewestUnits(unit=("state",), group=("state",), order="o", computed=(("o", "bigint", "no_column + 1"),)),
            SCHEMA,
        )


# -- the fold: the rule as data keeps what the code rule keeps --------------------------------------------------------


def test_the_rule_as_data_keeps_the_rows_the_code_rule_keeps_on_a_generated_night() -> None:
    """Flips if the rule as data and the same rule as code keep different rows of a night of thousands of units over
    many groups, ties and runs of no time among them."""
    night = _night(1, states=10, offices=15, runs=20, geos=5)
    assert night.num_rows == 15_000
    data = FoldedTable.of(_schema(data=True), scope=SCOPE)
    code = FoldedTable.of(_schema(data=False), scope=SCOPE)
    kept = data.kept(night)
    assert kept.equals(code.kept(night))
    assert 0 < kept.num_rows < night.num_rows, "the night lets some runs go and keeps others"
    assert pc.sum(pc.is_null(kept["data_time"])).as_py() > 0, "runs of no time are kept"


def test_a_table_with_a_numeric_column_folds_under_a_rule_as_data() -> None:
    """Flips if a table holding a ``NUMERIC`` column (LSF county projections' estimates) cannot be folded under a keep
    rule as data: the rule's check at the declaration built each column from its type tag alone, which a ``NUMERIC``
    refuses for want of its precision and scale, so the writer did not start."""
    columns = [*COLUMNS, Column("estimate", NUMERIC_TYPE, nullable=True, precision=20, scale=6)]
    schema = TableSchema(
        name=TABLE,
        primary_key=KEY,
        columns=columns,
        l1_eviction=TEST_L1_TABLE,
        delta_files=True,
        delta_state_scope=SCOPE,
        delta_keep_units=RULE,
    )
    folded = FoldedTable.of(schema, scope=SCOPE)
    assert folded.keep_units == RULE
    assert dict(folded.kinds)["estimate"] == NUMERIC_TYPE


def test_the_rule_as_data_is_monotone() -> None:
    """Flips if the rule over the rows it kept plus later runs keeps other rows than the rule over every row: a fold of
    the old part plus the deltas since would then differ from the copy."""
    rule = FoldedTable.of(_schema(data=True), scope=SCOPE)
    first = _night(2, states=6, offices=10, runs=12, geos=3)
    later = _night(2, states=6, offices=10, runs=12, geos=3, first_run=12)
    every = pa.concat_tables([first, later])
    folded = rule.kept(pa.concat_tables([rule.kept(first), later]))
    assert _sorted(folded, KEY).equals(_sorted(rule.kept(every), KEY))
    assert rule.kept(first).num_rows < first.num_rows, "the first rows let some runs go"


class _Commits:
    """a writing load's commits of the table: each saves its delta file and tells the fold, as a commit does."""

    def __init__(self, root: Path, schema: TableSchema, folds: DeltaFolds) -> None:
        self.root, self.schema, self.folds = root, schema, folds
        self.count = 0

    async def commit(self, rows: pa.Table) -> None:
        self.count += 1
        delta = TableDelta(name=TABLE, types=rail_arrow_types(COLUMNS), key=KEY)
        delta.rows(rows.to_pylist(), [column for column in SCHEMA.names if column not in KEY])
        file = write_delta_file(self.root, delta, versioned_write_id(5, f"w{self.count:04d}"))
        self.folds.committed({TABLE: file}, {TABLE: f"inc:{self.count}"}, version=5, in_flight_from=5)
        await self.folds.wait()


@pytest.fixture
async def workers() -> AsyncIterator[ProcessWorkers]:
    made = ProcessWorkers(workers=1, name="test keep units")
    try:
        yield made
    finally:
        await made.close()


async def test_the_fold_keeps_by_the_rule_as_data_what_it_keeps_by_the_code_rule(
    tmp_path: Path, workers: ProcessWorkers
) -> None:
    """Flips if the writer's fold, in its worker process, keeps a state's part by the rule as data otherwise than the
    code rule keeps every row its deltas wrote so far."""
    publish_full_manifest(tmp_path, term=1, tables={TABLE: FullTable(version="inc:0")})
    schema = _schema(data=True)
    folds = DeltaFolds(
        tmp_path, [FoldedTable.of(schema, scope=SCOPE)], retention="delete", workers=workers, copies=NO_COPIES
    )
    commits = _Commits(tmp_path, schema, folds)
    night = await asyncio.to_thread(_night, 3, states=1, offices=6, runs=16, geos=4)
    written: list[pa.Table] = []
    try:
        for run in range(16):
            rows = night.filter(pc.equal(night["run_id"], run))
            written.append(rows)
            await commits.commit(rows)
            await asyncio.to_thread(_part_kept_by_the_code_rule, tmp_path, written, run)
    finally:
        await folds.close()


def _part_kept_by_the_code_rule(root: Path, written: Sequence[pa.Table], run: int) -> None:
    """the state's part the fold published holds what the code rule keeps of every row written through its version.
    Blocking, CPU: off the loop."""
    manifest = current_full_manifest(root)
    assert manifest is not None
    part = next(p for p in manifest.tables[TABLE].parts if p.scope == "state:S00")
    through = int(part.version.split(":")[1])
    stored = read_volume_file(root / part.whole_file)
    if "_3tears_deleted" in stored.column_names:
        stored = stored.filter(pc.invert(pc.fill_null(stored.column("_3tears_deleted"), False)))
    held = stored.select(SCHEMA.names).cast(SCHEMA)
    expected = FoldedTable.of(_schema(data=False), scope=SCOPE).kept(pa.concat_tables(written[:through]))
    assert _sorted(held, KEY).equals(_sorted(expected, KEY)), f"after run {run}"


# -- the copy's held-units table --------------------------------------------------------------------------------------


def _version_rows(store: SharedArrowStore, table: str, schema: pa.Schema) -> pa.Table:
    current = store.current
    assert current is not None
    with read_version(store.root, current.name) as mapped:
        rows = mapped.tables.get(table, schema.empty_table())
        return pa.table({name: rows[name].combine_chunks() for name in schema.names}, schema=schema)


def _held_is_from_scratch(store: SharedArrowStore) -> None:
    """the held-units table the copy kept equals its table's held units derived from scratch. Blocking, CPU: off the
    loop."""
    rows = _version_rows(store, TABLE, SCHEMA)
    assert _sorted(_version_rows(store, HELD, HELD_SCHEMA), RULE.held_key).equals(_held(RULE, rows))


def _followed() -> FollowedTable:
    return FollowedTable(name=TABLE, key=KEY, columns=COLUMNS, scope=SCOPE, delta_files=True, keep_units=RULE)


def _backend(store: SharedArrowStore, **kwargs: Any) -> SharedCopyBackend:
    held = _followed().held_units
    assert held is not None
    return SharedCopyBackend(
        store,
        {TABLE: SCHEMA, held.name: HELD_SCHEMA},
        {
            TABLE: PartRule(TABLE, KEY, scope_column="state"),
            held.name: PartRule(held.name, tuple(held.key), scope_column="state"),
        },
        keeps={TABLE: RULE},
        pack_below=0,
        **kwargs,
    )


def test_the_held_units_table_is_declared_beside_the_table() -> None:
    """Flips if the held-units table is not named, keyed (group, then unit) and scoped as the copy holds it."""
    held = _followed().held_units
    assert held is not None
    assert (held.name, tuple(held.key), held.scope) == (HELD, ("state", "office_key", "model", "run_id"), SCOPE)
    assert [column.name for column in held.columns] == [*HELD_SCHEMA.names]
    assert FollowedTable.of(_schema(data=True)).keep_units == RULE


@pytest.fixture
def store(tmp_path: Path) -> SharedArrowStore:
    return SharedArrowStore(tmp_path / "shm", max_bytes=1 << 30)


async def test_the_held_units_after_each_change_equal_a_derive_from_scratch(store: SharedArrowStore) -> None:
    """Flips if the held-units table, kept per change by key (rows written, keys deleted as a copy-only drop is,
    rows rewritten, a new state), differs from its table's held units derived from scratch, or a change reads more
    of the table than its units' rows."""
    backend = _backend(store)
    try:
        night = await asyncio.to_thread(_night, 4, states=4, offices=5, runs=8, geos=3)
        await backend.apply([ChangePage(ROWS, TABLE, night)], whole={TABLE})
        new_run = await asyncio.to_thread(_night, 4, states=1, offices=2, runs=1, geos=3, first_run=8)
        new_state = await asyncio.to_thread(_night, 5, states=1, offices=2, runs=2, geos=2, prefix="N")
        changes: list[list[ChangePage]] = [
            # a new run of one race, and of another model
            [ChangePage(ROWS, TABLE, new_run)],
            # a unit dropped from the copy, as a copy-only drop is applied: its keys deleted
            [ChangePage(KEYS, TABLE, night.filter(pc.equal(night["run_id"], 7)).slice(0, 3).select(list(KEY)))],
            # a unit's rows rewritten, one of them now of no time
            [
                ChangePage(
                    ROWS,
                    TABLE,
                    night.filter(pc.equal(night["run_id"], 3))
                    .slice(0, 2)
                    .set_column(5, "data_time", pa.array([None, "2026-11-04T01:00:00Z"], pa.string())),
                )
            ],
            # a state the copy held nothing of
            [ChangePage(ROWS, TABLE, new_state)],
        ]
        for pages in changes:
            applied = await backend.apply(pages)
            await asyncio.to_thread(_held_is_from_scratch, store)
            assert applied.held_rows_read <= 3 * 3, "a change reads its units' rows, no more"
    finally:
        await backend.close()


async def test_a_whole_settle_derives_every_scopes_held_units_and_a_change_after_keeps_them_by_key(
    store: SharedArrowStore,
) -> None:
    """Flips if a copy keeping held units and no hooks cannot defer to a whole settle after a start that read L3 whole,
    derives held units before it, or after it does not keep them per change by key."""
    backend = _backend(store)
    try:
        assert backend.derives_whole
        backend.defer_hooks_until_whole()
        night = await asyncio.to_thread(_night, 6, states=3, offices=4, runs=6, geos=2)
        started = await backend.apply([ChangePage(ROWS, TABLE, night)], whole={TABLE})
        assert started.held_rows_written == 0, "nothing is derived before the whole settle"
        settled = await backend.settle_whole()
        assert settled is not None and settled.held_rows_read == night.num_rows
        await asyncio.to_thread(_held_is_from_scratch, store)
        more = await asyncio.to_thread(_night, 6, states=1, offices=1, runs=1, geos=2, first_run=6)
        applied = await backend.apply([ChangePage(ROWS, TABLE, more)])
        await asyncio.to_thread(_held_is_from_scratch, store)
        assert applied.held_rows_read == 0 and applied.held_rows_written == 1
    finally:
        await backend.close()


async def test_a_hook_letting_rows_of_a_table_kept_by_its_rule_go_is_refused(store: SharedArrowStore) -> None:
    """Flips if a hook may let rows of a table keeping by a rule as data go behind its held units."""
    backend = _backend(
        store,
        hooks=copy_hooks.LetsGoWith(TABLE, ("state",), (("S00",),), when=TABLE),
        preload=(copy_hooks.__name__,),
    )
    try:
        rows = await asyncio.to_thread(_night, 7, states=1, offices=1, runs=1, geos=1)
        with pytest.raises(ValueError, match=r"the hooks let go rows of \['county'\]"):
            await backend.apply([ChangePage(ROWS, TABLE, rows)])
    finally:
        await backend.close()


def test_a_copy_without_its_held_units_table_is_refused_at_its_start(store: SharedArrowStore) -> None:
    """Flips if a copy keeping by a rule as data starts without its held-units table, or with one of other columns."""
    with pytest.raises(ValueError, match="the copy holds its held-units table 'county__held_units'"):
        SharedCopyBackend(
            store, {TABLE: SCHEMA}, {TABLE: PartRule(TABLE, KEY, scope_column="state")}, keeps={TABLE: RULE}
        )


# -- at night size: a change costs its units' rows and its group's -----------------------------------------------------

#: 51 states of 20 races, 20 runs a race, 49 counties a run: 999,600 rows
_STATES, _OFFICES, _RUNS, _GEOS = 51, 20, 20, 49


@pytest.fixture(scope="module")
def million() -> pa.Table:
    return _night(8, states=_STATES, offices=_OFFICES, runs=_RUNS, geos=_GEOS)


async def test_a_five_row_change_beside_a_million_rows_reads_and_writes_its_units_rows_alone(
    store: SharedArrowStore, million: pa.Table
) -> None:
    """Flips if a 5-row change of one unit beside 999,600 rows in 51 scopes reads more of the table than that unit's
    rows, maps a part of another scope, writes held units of another unit, or publishes a part of another scope. The
    copy has no L3: the upkeep is the apply worker's alone. A group's held units are one key-prefix read of one part."""
    backend = _backend(store)
    try:
        first = await backend.apply([ChangePage(ROWS, TABLE, million)], whole={TABLE})
        assert first.held_rows_read == million.num_rows == 999_600
        changed = await asyncio.to_thread(_five_rows_of_one_unit, million)
        applied = await backend.apply([ChangePage(ROWS, TABLE, changed)])
        assert applied.held_rows_read == _GEOS, "the unit's 49 rows, read by its key prefix"
        assert applied.held_parts_read == 1, "the unit's scope's part alone"
        assert applied.held_rows_written == 2, "the unit's held row: its keys page, then its row"
        assert {table: sorted(parts) for table, parts in applied.parts.items()} == {TABLE: ["S17"], HELD: ["S17"]}
        await asyncio.to_thread(_held_is_from_scratch, store)
        await asyncio.to_thread(_a_group_is_read_by_its_prefix, store, changed)
    finally:
        await backend.close()


def _five_rows_of_one_unit(million: pa.Table) -> pa.Table:
    """5 rows of one run of one race (S17, run 5, race 3), their votes changed. Blocking, CPU: off the loop."""
    unit = pc.and_(
        pc.and_(pc.equal(million["state"], "S17"), pc.equal(million["run_id"], 5)), pc.equal(million["office_key"], "3")
    )
    changed = million.filter(unit).slice(0, 5)
    return changed.set_column(6, "votes", pa.array([-1] * 5, pa.int64()))


def _a_group_is_read_by_its_prefix(store: SharedArrowStore, changed: pa.Table) -> None:
    """a group's held units are one read by the group's key prefix, of one part, its rows the group's; and the rule's
    decision over them lets go what the code rule lets go of the group. Blocking, CPU: off the loop."""
    rows = _version_rows(store, TABLE, SCHEMA)
    group = changed.slice(0, 1).select(["state", "office_key"])
    family = held_units_of(RULE, changed.slice(0, 1)).column("model")
    prefix = group.append_column("model", family)
    current = store.current
    assert current is not None
    read = keyed_version_prefix_rows(
        store.root, current.name, PartRule(HELD, RULE.held_key, scope_column="state"), prefix
    )
    held = _version_rows(store, HELD, HELD_SCHEMA)
    in_group = pc.and_(
        pc.and_(pc.equal(held["state"], "S17"), pc.equal(held["office_key"], "3")),
        pc.equal(held["model"], family[0]),
    )
    assert read.counts.taken == pc.sum(in_group).as_py() <= _RUNS
    assert read.counts.parts_mapped == 1
    assert read.rows.column_names == HELD_SCHEMA.names and read.rows.schema.field(HELD_ORDER).type == pa.int64()
    assert HELD_UNORDERED in read.rows.column_names
    # the step-3 decision over that read: the group's runs the code rule lets go, and no other unit
    gone = units_let_go(RULE, read.rows, held_units_of(RULE, changed))
    race = rows.filter(pc.and_(pc.equal(rows["state"], "S17"), pc.equal(rows["office_key"], "3")))
    in_family = held_units_of(RULE, race)
    runs = in_family.filter(pc.equal(in_family["model"], family[0]))["run_id"]
    race = race.filter(pc.is_in(race["run_id"], value_set=runs.combine_chunks()))
    kept = LsfCountyCodeRule.keep(race)
    let_go = set(_units(arrow_keys.distinct_keys(race, RULE.unit))) - set(
        _units(arrow_keys.distinct_keys(kept, RULE.unit))
    )
    assert set(_units(gone)) == let_go
