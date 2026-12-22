"""The writer names the units a keep rule lets go (:mod:`~threetears.core.collections.writer_drops`): from its own
copy's held units, read by the groups a load writes as key prefixes, its note of commits the copy has not applied, and
the load's rows; a scope named for only once its copy is ready (at the log's head, not held back, derived). No L3.

The rule is LSF county projections' (as ``test_keep_units``): a group is a state, a race and a model's family; a unit
is a run's rows of a race (``state, run_id, office_key``); its order value its largest ``data_time``.
"""

from __future__ import annotations

import asyncio
import fcntl
import time
from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
import pyarrow as pa
import pyarrow.compute as pc
import pytest
from prometheus_client import REGISTRY

from threetears.core.collections.caller_transaction import CallerTransaction
from threetears.core.collections.complete_copy import Unsettled
from threetears.core.collections.copy_follower import PartialStamp
from threetears.core.collections.copy_parts import PartRule
from threetears.core.collections.delta_files import LoadDelta
from threetears.core.collections.delta_fold import FoldedTable
from threetears.core.collections.delta_keep import HELD_ORDER, KeepNewestUnits
from threetears.core.collections.keep_units import held_units_of, held_units_schema, units_let_go
from threetears.core.collections.moved_rows import CopyAt
from threetears.core.collections.schema_backed import (
    BIGINT_TYPE,
    DATETIMETZ_TYPE,
    STRING_TYPE,
    Column,
    TableSchema,
    rail_arrow_types,
)
from threetears.core.collections.scope_epochs import EpochSnapshot, ScopeEpochs, WriterLease
from threetears.core.collections.shared_copy import KEYS, ROWS, ChangePage, SharedCopyBackend
from threetears.core.arrow_keys import distinct_keys, rows_named, rows_not_named
from threetears.core.collections.writer_drops import (
    Decided,
    Deciding,
    DropCounts,
    NamedDrops,
    ScopeNotReadyError,
    WriterCopy,
    WriterDecision,
    WriterDrops,
    WriterStanding,
)
from threetears.core.shared_arrow import (
    JobContext,
    Parts,
    ResultFileTooBigError,
    SharedArrowPool,
    SharedArrowStore,
    read_version,
)
from threetears.core.testing.l1_tables import TEST_L1_TABLE
from threetears.core.testing.l3_tripwire import install, tripwires, uses

from packages.core.tests.unit.collections.scope_epochs_db import EpochsCollection, EpochsDb

_NO_MODEL = "(no model) run (none)"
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
SCHEMA = pa.schema(list(rail_arrow_types(COLUMNS).items()))
HELD_SCHEMA = held_units_schema(RULE, SCHEMA)
TABLE_SCHEMA = TableSchema(
    name=TABLE,
    primary_key=KEY,
    columns=list(COLUMNS),
    l1_eviction=TEST_L1_TABLE,
    delta_files=True,
    delta_state_scope=SCOPE,
    delta_keep_units=RULE,
)
PART_RULES = {
    TABLE: PartRule(TABLE, KEY, scope_column="state"),
    HELD: PartRule(HELD, RULE.held_key, scope_column="state"),
}

Row = tuple[str, int, str, str | None, str | None]


def _rows(*rows: Row, geo: int = 0) -> pa.Table:
    """rows of the table: each ``(state, run, office, model_version, data_time)``, geos numbered from ``geo``."""
    return pa.table(
        {
            "state": [row[0] for row in rows],
            "run_id": pa.array([row[1] for row in rows], pa.int64()),
            "office_key": [row[2] for row in rows],
            "geo_id": [str(geo + at) for at in range(len(rows))],
            "model_version": pa.array([row[3] for row in rows], pa.string()),
            "data_time": pa.array([row[4] for row in rows], pa.string()),
            "votes": pa.array([1] * len(rows), pa.int64()),
        },
        schema=SCHEMA,
    )


def _units(named: NamedDrops) -> list[tuple[Any, ...]]:
    return sorted(tuple(prefix[column] for column in RULE.unit) for prefix in named.copy_only_prefixes)


class _Head:
    """the change log's head for the table, as the writer's generation source answers it (NATS, here a value):
    ``token`` its newest record of any kind, ``data`` its newest record that is not quiet-time cleanup's (``token``
    when none is given: the newest record is a data record)."""

    def __init__(self, token: str, data: str | None = None) -> None:
        self.token = token
        self.data = data
        self.reads = 0

    async def current(self, table_name: str) -> str:
        assert table_name == TABLE
        self.reads += 1
        return self.token

    async def current_data(self, table_name: str) -> str:
        assert table_name == TABLE
        self.reads += 1
        return self.token if self.data is None else self.data


class _World:
    """a writer's copy (a shared Arrow store kept by a copy backend with the held-units table) and its worker pool,
    L3 rigged to fail in the pool's worker and in this process."""

    def __init__(self, store: SharedArrowStore, backend: SharedCopyBackend, pool: SharedArrowPool) -> None:
        self.store, self.backend, self.pool = store, backend, pool
        self.started = False

    async def apply(self, rows: pa.Table) -> None:
        """the copy applies a commit's rows."""
        whole = None if self.started else {TABLE}
        self.started = True
        if whole:
            await self.backend.apply([ChangePage(ROWS, TABLE, rows)], whole=whole)
        else:
            await self.backend.apply([ChangePage(ROWS, TABLE, rows)])

    async def drop(self, rows: pa.Table) -> None:
        """the copy applies a copy-only drop of the units ``rows`` are of: their keys deleted."""
        await self.backend.apply([ChangePage(KEYS, TABLE, rows.select(list(KEY)))])

    @contextmanager
    def at(
        self,
        applied: str | None,
        *,
        held: frozenset[str] = frozenset(),
        derived: bool = True,
        withheld: frozenset[str] = frozenset(),
        labelled: str | None = None,
    ) -> Iterator[WriterCopy]:
        """the copy's current version, leased, as the writer hands it in: with the backend's rules of the moment, as
        the reports pod hands them (``followed_copy.writer_copy``); ``labelled`` the label's position past the table's
        mark (``HeldMarks.labelled``), None for the mark."""
        current = self.store.current
        assert current is not None
        with self.store.lease(current.name):
            copy = CopyAt(root=str(self.store.root), version=current.name, rules=self.backend.rules, schemas={})
            yield WriterCopy(
                copy=copy,
                applied=applied,
                held=held | withheld,
                derived=derived,
                withheld=withheld,
                labelled=labelled,
            )


@pytest.fixture
def record(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    written = str(tmp_path / "l3-used.log")
    for owner, name, replacement in tripwires(written):
        monkeypatch.setattr(owner, name, replacement)
    return written


@pytest.fixture
async def world(tmp_path: Path, record: str) -> AsyncIterator[_World]:
    store = SharedArrowStore(tmp_path / "shm", max_bytes=1 << 30)
    backend = SharedCopyBackend(
        store, {TABLE: SCHEMA, HELD: HELD_SCHEMA}, dict(PART_RULES), keeps={TABLE: RULE}, pack_below=0
    )
    pool = SharedArrowPool(
        store, workers=1, private_bytes=1 << 30, name="writer-drops-test", initializer=install, initargs=(record,)
    )
    made = _World(store, backend, pool)
    try:
        yield made
    finally:
        await pool.close()
        await backend.close()
    assert uses(record) == [], "naming drops sent no L3 statement and opened no connection"


def _writer(world: _World, head: _Head) -> WriterDrops:
    return WriterDrops(TABLE_SCHEMA, pool=world.pool, head=head)


async def _named(writer: WriterDrops, world: _World, rows: pa.Table, applied: str, **at: Any) -> NamedDrops:
    with world.at(applied, **at) as copy:
        assert await writer.ready(copy, {writer.scope_of("GA")}) == {"state:GA"}
        return await writer.name(rows, copy)


# -- the decision, from the copy, the note and the load ---------------------------------------------------------------


async def test_two_units_of_one_group_in_one_load_drop_the_older_in_the_same_commit(world: _World) -> None:
    """Flips if a load writing two runs of one race and model does not name the older, which it writes itself, as a
    copy-only drop its own commit carries."""
    await world.apply(_rows(("CA", 1, "r", "lsf a run 1", "2026-11-03T20:00:00Z")))
    writer = _writer(world, _Head("inc:3"))
    rows = _rows(
        ("GA", 1, "r", "lsf a run 1", "2026-11-03T20:00:00Z"), ("GA", 2, "r", "lsf a run 2", "2026-11-03T21:00:00Z")
    )
    named = await _named(writer, world, rows, "inc:3")
    assert _units(named) == [("GA", 1, "r")]
    delta = LoadDelta(rows=[rows], copy_only_prefixes=named.copy_only_prefixes, copy_only_scope=named.copy_only_scope)
    assert list(delta.copy_only_prefixes) == [{"state": "GA", "run_id": 1, "office_key": "r"}]
    assert named.counts.groups == 1 and named.counts.units_named == 1


async def test_a_table_the_backend_re_ruled_is_read_by_the_rule_its_version_recorded(world: _World) -> None:
    """Flips if the drops' job reads the copy's table by the backend's rule of the moment (``CopyAt.rules``) and not
    the rule its version's parts were cut by (``shared_copy.recorded_rule``): after ``use_rules`` tiers the table and
    before any change re-cuts it, the read of the unit let go is refused (``MisshapenTableError``: a part a state read
    as tiers) and the load cannot name its drops, where it must name the older run, read from the one part."""
    await world.apply(_rows(("GA", 1, "r", "lsf a run 1", "2026-11-03T20:00:00Z")))
    tiered = PartRule(TABLE, KEY, scope_column="state", run_column="run_id")
    world.backend.use_rules({**PART_RULES, TABLE: tiered})
    with world.at("inc:3") as copy:
        assert copy.copy.rules[TABLE] == tiered, "the window: the backend tiers the table, the version does not"
    writer = _writer(world, _Head("inc:3"))
    named = await _named(writer, world, _rows(("GA", 2, "r", "lsf a run 2", "2026-11-03T21:00:00Z")), "inc:3")
    assert _units(named) == [("GA", 1, "r")]
    assert named.counts.unit_rows_read == 1 and named.counts.held_rows_read == 1


async def test_an_empty_held_units_table_its_version_records_no_rule_for_names_no_drops(world: _World) -> None:
    """Flips if the drops' job refuses a held-units table (or its table) that holds no part and records no rule: the
    copy's first version as a consumer publishes it, every table empty before the copy's writer cut it, raised
    ``_UnrecordedRuleError: <table>__held_units`` and the load could not commit. With no part there is nothing a rule
    could mis-read: no unit is held, so a load names no drops and reads no row; a load writing two runs of one group
    still drops the older from its own rows."""
    world.store.publish("c-0", {TABLE: Parts(SCHEMA, {}), HELD: Parts(HELD_SCHEMA, {})})
    writer = _writer(world, _Head("inc:3"))
    named = await _named(writer, world, _rows(("GA", 2, "r", "lsf a run 2", "2026-11-03T21:00:00Z")), "inc:3")
    assert _units(named) == []
    assert named.counts.groups == 1 and named.counts.held_rows_read == 0 and named.counts.held_parts_read == 0
    both = _rows(
        ("GA", 1, "r", "lsf a run 1", "2026-11-03T20:00:00Z"), ("GA", 2, "r", "lsf a run 2", "2026-11-03T21:00:00Z")
    )
    named = await _named(writer, world, both, "inc:3")
    assert _units(named) == [("GA", 1, "r")]
    assert named.counts.held_parts_read == 0 and named.counts.unit_parts_read == 0


async def test_a_unit_written_before_and_not_yet_applied_is_counted_from_the_note(world: _World) -> None:
    """Flips if a run this writer wrote in its last load, which its copy has not applied, is not counted: the next run
    of its race would not let it go."""
    await world.apply(_rows(("CA", 1, "r", "lsf a run 1", "2026-11-03T20:00:00Z")))
    writer = _writer(world, _Head("inc:3"))
    first = await _named(writer, world, _rows(("GA", 1, "r", "lsf a run 1", "2026-11-03T20:00:00Z")), "inc:3")
    assert _units(first) == []
    writer.committed(first, "inc:4")
    second = await _named(writer, world, _rows(("GA", 2, "r", "lsf a run 2", "2026-11-03T21:00:00Z")), "inc:3")
    assert _units(second) == [("GA", 1, "r")]
    assert second.counts.noted_units == 1 and second.counts.held_rows_read == 0
    assert writer.noted == ("inc:4",)


async def test_a_tie_at_the_newest_keeps_every_unit_of_it(world: _World) -> None:
    """Flips if a load tied with the copy's newest run lets either go."""
    await world.apply(_rows(("GA", 1, "r", "lsf a run 1", "2026-11-03T20:00:00Z")))
    writer = _writer(world, _Head("inc:3"))
    named = await _named(writer, world, _rows(("GA", 2, "r", "lsf a run 2", "2026-11-03T20:00:00+00")), "inc:3")
    assert _units(named) == []
    assert named.counts.held_rows_read == 1 and named.counts.held_parts_read == 1


async def test_a_unit_with_no_order_value_is_kept(world: _World) -> None:
    """Flips if a run of no time is let go, or decides its race's newest."""
    await world.apply(_rows(("GA", 1, "r", "lsf a", None), ("GA", 2, "r", "lsf a", "2026-11-03T18:00:00Z"), geo=0))
    writer = _writer(world, _Head("inc:3"))
    named = await _named(writer, world, _rows(("GA", 3, "r", "lsf a", "2026-11-03T20:00:00Z")), "inc:3")
    assert _units(named) == [("GA", 2, "r")]


async def test_a_unit_another_of_its_groups_keeps_is_not_dropped(world: _World) -> None:
    """Flips if a run older than the load's in one model's group is named though it is the newest of another model's
    group it also lies in (a group the load does not write), or a run of the first group alone is not named."""
    await world.apply(
        pa.concat_tables(
            [
                _rows(("GA", 1, "r", "lsf a run 1", "2026-11-03T20:00:00Z"), geo=0),
                _rows(("GA", 1, "r", "lsf b run 1", "2026-11-03T20:00:00Z"), geo=1),
                _rows(("GA", 3, "r", "lsf a run 3", "2026-11-03T19:00:00Z"), geo=0),
            ]
        )
    )
    writer = _writer(world, _Head("inc:3"))
    named = await _named(writer, world, _rows(("GA", 2, "r", "lsf a run 2", "2026-11-03T21:00:00Z")), "inc:3")
    assert _units(named) == [("GA", 3, "r")]
    # run 1's two rows and run 3's one read back by their key prefixes; model b's group read for run 1
    assert named.counts.unit_rows_read == 3
    assert named.counts.held_rows_read == 2 + 1


async def test_after_the_copy_applies_the_note_is_pruned_and_the_answer_is_the_same(world: _World) -> None:
    """Flips if the note keeps a commit its copy holds, lets one go while the copy's label holds its scope back, or
    the drops differ once the copy holds what the note held."""
    await world.apply(_rows(("CA", 1, "r", "lsf a run 1", "2026-11-03T20:00:00Z")))
    writer = _writer(world, _Head("inc:3"))
    first_rows = _rows(("GA", 1, "r", "lsf a run 1", "2026-11-03T20:00:00Z"))
    first = await _named(writer, world, first_rows, "inc:3")
    writer.committed(first, "inc:4")
    second_rows = _rows(("GA", 2, "r", "lsf a run 2", "2026-11-03T21:00:00Z"))
    before = await _named(writer, world, second_rows, "inc:3")
    await world.apply(first_rows)
    held_back = await _named(writer, world, second_rows, "inc:4", held=frozenset({"state:GA"}))
    assert writer.noted == ("inc:4",), "a commit whose scope the copy's label holds back stays noted"
    assert _units(held_back) == _units(before)
    after = await _named(writer, world, second_rows, "inc:4")
    assert not writer.noted, "pruned once the copy holds the commit and holds no scope of it back"
    assert _units(after) == _units(before) == [("GA", 1, "r")]
    assert after.counts.noted_units == 0 and after.counts.held_rows_read == 1


async def test_a_noted_drop_is_not_named_again_while_the_copy_still_holds_the_unit(world: _World) -> None:
    """Flips if a run this writer already dropped in a commit its copy has not applied is named again."""
    await world.apply(_rows(("GA", 1, "r", "lsf a run 1", "2026-11-03T20:00:00Z")))
    writer = _writer(world, _Head("inc:3"))
    first = await _named(writer, world, _rows(("GA", 2, "r", "lsf a run 2", "2026-11-03T21:00:00Z")), "inc:3")
    assert _units(first) == [("GA", 1, "r")]
    writer.committed(first, "inc:4")
    second = await _named(writer, world, _rows(("GA", 3, "r", "lsf a run 3", "2026-11-03T22:00:00Z")), "inc:3")
    assert _units(second) == [("GA", 2, "r")]


# -- this writer's own removals, noted until its copy applies them ----------------------------------------------------

_RUN_1 = ("GA", 1, "r", "lsf a run 1", "2026-11-03T20:00:00Z")
_RUN_2 = ("GA", 2, "r", "lsf a run 2", "2026-11-03T22:00:00Z")
_RUN_3 = ("GA", 3, "r", "lsf a run 3", "2026-11-03T21:00:00Z")


async def test_a_unit_this_writer_removed_does_not_outrank_an_older_load(world: _World) -> None:
    """Flips if a run this writer removed itself (its delete marker of a run the source let go), in a commit its copy
    has not applied, still outranks a load of an older run of its race and model: the load would be named as let go
    and the race left holding neither. Without the note the gap shows: the older run is named."""
    await world.apply(_rows(_RUN_1, _RUN_2))
    writer = _writer(world, _Head("inc:3"))
    load = _rows(_RUN_3, geo=5)
    gap = await _named(writer, world, load, "inc:3")
    assert _units(gap) == [("GA", 1, "r"), ("GA", 3, "r")], "without the note the removed run 2 outranks the load"
    writer.removed("inc:4", prefixes=[{"state": "GA", "run_id": 2}])
    named = await _named(writer, world, load, "inc:3")
    assert _units(named) == [("GA", 1, "r")]
    assert named.counts.removed_units == 1 and named.counts.held_rows_read == 2
    assert writer.noted == ("inc:4",)


async def test_a_noted_removal_falls_away_once_the_copy_applies_it(world: _World) -> None:
    """Flips if a noted removal stays once the copy's mark passes its token (and its scope is not held back), goes
    while the copy's label holds its scope back, or the drops differ once the copy holds the removal itself."""
    await world.apply(_rows(_RUN_1, _RUN_2))
    writer = _writer(world, _Head("inc:3"))
    load = _rows(_RUN_3, geo=5)
    writer.removed("inc:4", prefixes=[{"state": "GA", "run_id": 2}])
    before = await _named(writer, world, load, "inc:3")
    await world.drop(_rows(_RUN_2, geo=1))
    held_back = await _named(writer, world, load, "inc:4", held=frozenset({"state:GA"}))
    assert writer.noted == ("inc:4",), "a removal whose scope the copy's label holds back stays noted"
    after = await _named(writer, world, load, "inc:4")
    assert not writer.noted, "gone once the copy's mark is at its token and no scope of it is held back"
    assert _units(before) == _units(held_back) == _units(after) == [("GA", 1, "r")]
    assert after.counts.removed_units == 0 and after.counts.held_rows_read == 1


async def test_a_unit_removed_then_loaded_again_is_held_again(world: _World) -> None:
    """Flips if the note is not applied in the log's order: a run removed and then written again by a later commit
    of this writer is held again (it outranks an older load), and removed again by a still later one is not."""
    await world.apply(_rows(_RUN_1, _RUN_2))
    writer = _writer(world, _Head("inc:3"))
    writer.removed("inc:4", prefixes=[{"state": "GA", "run_id": 2, "office_key": "r"}])
    again = await _named(writer, world, _rows(_RUN_2, geo=1), "inc:3")
    assert _units(again) == [("GA", 1, "r")]
    writer.committed(again, "inc:5")
    load = _rows(_RUN_3, geo=5)
    held = await _named(writer, world, load, "inc:3")
    assert _units(held) == [("GA", 3, "r")], "run 2, written again at inc:5, outranks run 3"
    writer.removed("inc:6", prefixes=[{"state": "GA", "run_id": 2, "office_key": "r"}])
    gone = await _named(writer, world, load, "inc:3")
    assert _units(gone) == []
    assert writer.noted == ("inc:4", "inc:5", "inc:6")


async def test_a_commit_replacing_a_unit_removes_it_before_its_rows(world: _World) -> None:
    """Flips if a commit that both removes a run and writes it (an update replacing a run's rows: one token) is not
    applied as the commit is, its prefixes cleared first and its rows after: the run written must stay held."""
    await world.apply(_rows(_RUN_1, _RUN_2))
    writer = _writer(world, _Head("inc:3"))
    replaced = await _named(writer, world, _rows(_RUN_2, geo=1), "inc:3")
    writer.committed(replaced, "inc:4")
    writer.removed("inc:4", prefixes=[{"state": "GA", "run_id": 2, "office_key": "r"}])
    named = await _named(writer, world, _rows(_RUN_3, geo=5), "inc:3")
    assert _units(named) == [("GA", 3, "r")]
    assert writer.noted == ("inc:4",)


_UNIT_1 = {"state": "GA", "run_id": 1, "office_key": "r"}


async def _replacing(
    writer: WriterDrops, world: _World, rows: pa.Table, replaces: list[dict[str, Any]] | None
) -> NamedDrops:
    """the load's drops named with its replaced prefixes handed in, or (None) without them."""
    with world.at("inc:3") as copy:
        assert await writer.ready(copy, {writer.scope_of("GA")}) == {"state:GA"}
        if replaces is None:
            return await writer.name(rows, copy)
        return await writer.name(rows, copy, replaces=replaces)


async def test_a_load_replacing_a_unit_with_a_lower_order_value_lets_the_right_unit_go(world: _World) -> None:
    """Flips if a load replacing a run's rows (its ``LoadDelta.replaces``) with an older time than the copy holds for
    it is decided over the copy's old rows of that run: the run at 22:00 replaced by rows at 20:00, a run of its race
    and model at 21:00 is the newest after the commit, so the replaced run loses its place. Without ``replaces=`` the
    gap shows: the copy's old 22:00 counts as the run's order value and the 21:00 run is named wrongly."""
    await world.apply(_rows(("GA", 1, "r", "lsf a run 1", "2026-11-03T22:00:00Z"), _RUN_3))
    writer = _writer(world, _Head("inc:3"))
    load = _rows(("GA", 1, "r", "lsf a run 1", "2026-11-03T20:00:00Z"), geo=5)
    gap = await _replacing(writer, world, load, None)
    assert _units(gap) == [("GA", 3, "r")], "without replaces= the copy's old rows of run 1 outrank run 3"
    named = await _replacing(writer, world, load, [_UNIT_1])
    assert _units(named) == [("GA", 1, "r")]
    assert named.counts.removed_units == 1
    assert named.counts.held_rows_read == gap.counts.held_rows_read == 2, "no read of its own: a filter of the held"
    assert writer.noted == (), "name() notes nothing: the caller's removed() at the commit does"


async def test_a_replaced_unit_the_load_does_not_write_again_is_not_held(world: _World) -> None:
    """Flips if a unit under the load's replaced prefixes that the load does not write again still counts as held for
    its naming: run 1 at 22:00 replaced by nothing of its own, run 2 at 21:30 written, run 3 at 21:00 held: run 3 alone
    loses its place (with run 1 counted, run 2 and run 3 both would)."""
    await world.apply(_rows(("GA", 1, "r", "lsf a run 1", "2026-11-03T22:00:00Z"), _RUN_3))
    writer = _writer(world, _Head("inc:3"))
    load = _rows(("GA", 2, "r", "lsf a run 2", "2026-11-03T21:30:00Z"), geo=5)
    gap = await _replacing(writer, world, load, None)
    assert _units(gap) == [("GA", 2, "r"), ("GA", 3, "r")]
    named = await _replacing(writer, world, load, [{"state": "GA", "run_id": 1}])
    assert _units(named) == [("GA", 3, "r")]
    assert named.counts.removed_units == 1
    whole = await _replacing(writer, world, load, [{}])
    assert _units(whole) == [], "the empty prefix replaces the whole table: the load's run is the group's only one"
    assert whole.counts.removed_units == 2


async def test_a_replaced_prefix_that_does_not_name_whole_units_is_refused(world: _World) -> None:
    """Flips if ``name(replaces=)`` takes a prefix wider than the unit (the unit's other rows may still hold it) or
    one not leading the unit, as :meth:`WriterDrops.removed` refuses them."""
    await world.apply(_rows(_RUN_1))
    writer = _writer(world, _Head("inc:3"))
    load = _rows(_RUN_3, geo=5)
    for wrong in ([{**_UNIT_1, "geo_id": "0"}], [{"run_id": 1}]):
        with pytest.raises(ValueError):
            await _replacing(writer, world, load, wrong)


async def test_a_cleared_scope_holds_none_of_its_units_until_the_copy_applies_it(world: _World) -> None:
    """Flips if a state this writer cleared still outranks a load of it while its copy has not applied the clear, if
    the clear touches another state, or if a clear of the whole table (the empty prefix) does not count every state's
    units removed and stay noted while any state of the copy is held back."""
    await world.apply(_rows(_RUN_2, ("CA", 2, "r", "lsf a run 2", "2026-11-03T22:00:00Z")))
    writer = _writer(world, _Head("inc:3"))
    ga_load = _rows(_RUN_1, geo=5)
    ca_load = _rows(("CA", 1, "r", "lsf a run 1", "2026-11-03T20:00:00Z"), geo=5)
    every = {"state:GA", "state:CA"}
    with world.at("inc:3") as copy:
        assert await writer.ready(copy, every) == every
        assert _units(await writer.name(ga_load, copy)) == [("GA", 1, "r")], "without the note: the gap"
    writer.removed("inc:4", scopes=[writer.scope_of("GA")])
    with world.at("inc:3") as copy:
        ga = await writer.name(ga_load, copy)
        ca = await writer.name(ca_load, copy)
    assert _units(ga) == [] and ga.counts.removed_units == 1 and ga.counts.held_rows_read == 1
    assert _units(ca) == [("CA", 1, "r")] and ca.counts.removed_units == 0
    writer.removed("inc:5", prefixes=[{}])
    with world.at("inc:3") as copy:
        assert _units(await writer.name(ca_load, copy)) == []
    with world.at("inc:5", held=frozenset({"state:CA"})) as copy:
        await writer.ready(copy, every)
    assert writer.noted == ("inc:5",), "the GA clear falls away; the whole table's stays while CA is held back"


async def test_a_removal_that_does_not_name_whole_units_is_refused(world: _World) -> None:
    """Flips if a removal narrower than a unit (its other rows may still hold it), a prefix not leading the key, a
    scope of another table's naming, an empty call or a token not of the log is taken."""
    writer = _writer(world, _Head("inc:3"))
    for wrong in (
        {"prefixes": [{"state": "GA", "run_id": 2, "office_key": "r", "geo_id": "0"}]},
        {"prefixes": [{"run_id": 2}]},
        {"scopes": ["GA"]},
        {},
    ):
        with pytest.raises(ValueError):
            writer.removed("inc:4", **wrong)
    with pytest.raises(ValueError):
        writer.removed("4", scopes=["state:GA"])
    assert writer.noted == ()


# -- takeover and restart: a scope named for once its copy is ready ---------------------------------------------------


def _gauge(name: str, scope: str) -> float | None:
    return REGISTRY.get_sample_value(name, {"table": TABLE, "scope": scope})


async def test_a_takeover_with_its_copy_behind_skips_the_scope_and_names_the_other(world: _World) -> None:
    """Flips if a writer that just took the lease names drops for a state its copy holds back, or for any state while
    its copy is behind the log's head; or skips a state its copy is at the head of; or its gauges do not say it."""
    await world.apply(_rows(("CA", 1, "r", "lsf a run 1", "2026-11-03T20:00:00Z")))
    head = _Head("inc:9")
    writer = _writer(world, head)
    every = {"state:GA", "state:CA"}
    with world.at("inc:7") as copy:
        assert await writer.ready(copy, every) == frozenset()
    assert _gauge("threetears_keep_units_scope_skipped", "state:GA") == 1
    assert _gauge("threetears_keep_units_copy_behind", "state:CA") == 2
    with world.at("inc:9", held=frozenset({"state:GA"})) as copy:
        assert await writer.ready(copy, every) == {"state:CA"}
        with pytest.raises(ScopeNotReadyError, match="state:GA"):
            await writer.name(_rows(("GA", 2, "r", "lsf a run 2", "2026-11-03T21:00:00Z")), copy)
        ca = await writer.name(_rows(("CA", 2, "r", "lsf a run 2", "2026-11-03T21:00:00Z")), copy)
    assert _units(ca) == [("CA", 1, "r")]
    assert _gauge("threetears_keep_units_scope_skipped", "state:GA") == 1
    assert _gauge("threetears_keep_units_scope_skipped", "state:CA") == 0
    assert _gauge("threetears_keep_units_copy_behind", "state:CA") == 0
    with world.at("inc:9") as copy:
        assert await writer.ready(copy, every) == every
    assert _gauge("threetears_keep_units_scope_skipped", "state:GA") == 0
    reads = head.reads
    with world.at("inc:9") as copy:
        assert await writer.ready(copy, every) == every
    assert head.reads == reads, "the log's head is read only while a scope asked is not ready"


async def test_a_takeover_with_its_copy_at_the_head_is_ready_and_names_the_copys_units(world: _World) -> None:
    """Flips if a fresh writer whose copy is at the log's head is not ready, or names other drops than the units its
    copy holds make."""
    await world.apply(
        _rows(("GA", 1, "r", "lsf a run 1", "2026-11-03T20:00:00Z"), ("GA", 2, "r", "lsf a run 2", None), geo=0)
    )
    writer = _writer(world, _Head("inc:12"))
    named = await _named(writer, world, _rows(("GA", 3, "r", "lsf a run 3", "2026-11-03T21:00:00Z")), "inc:12")
    assert _units(named) == [("GA", 1, "r")]


async def test_a_takeover_whose_tables_newest_record_is_cleanups_is_ready_at_the_newest_data_record(
    world: _World,
) -> None:
    """Flips if a writer that just took the lease judges its copy by the table's newest record of any kind: past a
    copy's data mark, quiet-time cleanup's records (which no data write follows on a quiet table) kept every state
    behind for ever (prod 2026-12-19, lsf_county_projections: a history load stalled 8 hours, 35 states behind, both
    followers current). The copy's mark is its newest data record (``GenerationMarks.held_at``), so the head it is
    judged against is the table's newest data record (``LogHead.current_data``)."""
    await world.apply(_rows(("CA", 1, "r", "lsf a run 1", "2026-11-03T20:00:00Z")))
    head = _Head("inc:9", data="inc:7")
    writer = _writer(world, head)
    every = {"state:GA", "state:CA"}
    with world.at("inc:7") as copy:
        assert await writer.ready(copy, every) == every, "cleanup's records past the copy's data mark held it behind"
    assert _gauge("threetears_keep_units_copy_behind", "state:CA") == 0
    assert head.reads == 1, "the head read once"


async def test_a_takeover_with_a_data_record_past_its_copys_mark_is_still_behind(world: _World) -> None:
    """Flips if a data record past the copy's mark no longer holds a fresh writer back: the copy may not hold every
    commit another writer made, so it names no drops until it does (cleanup's records past that changing nothing)."""
    await world.apply(_rows(("CA", 1, "r", "lsf a run 1", "2026-11-03T20:00:00Z")))
    writer = _writer(world, _Head("inc:9", data="inc:8"))
    with world.at("inc:7") as copy:
        assert await writer.ready(copy, {"state:CA"}) == frozenset()
    assert _gauge("threetears_keep_units_copy_behind", "state:CA") == 1


async def test_a_scope_a_dead_write_withheld_is_ready_for_a_load_replacing_what_it_left(world: _World) -> None:
    """Flips if a state a dead write left withheld (the label's ``withheld``: no write in progress touched it) is never
    ready, so only a load of it could release it and none is sent (reports' dev pods, 2026-12-11); or if it is ready for
    a load that does not replace what the dead write left, or stays ready once that load is named. The dead write's run
    9 replaced by the load: the copy's run 1 is let go by the load's run 9, as for any replacing load."""
    await world.apply(_rows(("GA", 1, "r", "lsf a run 1", "2026-11-03T20:00:00Z")))
    head = _Head("inc:3")
    writer = _writer(world, head)
    ga = writer.scope_of("GA")
    load = _rows(("GA", 9, "r", "lsf a run 9", "2026-11-03T21:00:00Z"))
    with world.at("inc:3", withheld=frozenset({ga})) as copy:
        assert await writer.ready(copy, {ga}) == frozenset(), "a withheld state was ready for a load not replacing it"
        assert _gauge("threetears_keep_units_scope_skipped", ga) == 1
        assert await writer.ready(copy, {ga}, replacing={ga}) == {ga}
        assert _gauge("threetears_keep_units_scope_skipped", ga) == 0
        with pytest.raises(ScopeNotReadyError, match="state:GA"):
            await writer.name(load, copy)
        named = await writer.name(load, copy, replaces=[{"state": "GA", "run_id": 9}])
    assert _units(named) == [("GA", 1, "r")]
    writer.removed("inc:4", prefixes=[{"state": "GA", "run_id": 9}])
    writer.committed(named, "inc:4")
    with world.at("inc:3", withheld=frozenset({ga})) as copy:
        assert await writer.ready(copy, {ga}) == frozenset(), "a state answered as replacing was kept as ready"
    assert head.reads == 1


async def test_a_scope_held_by_a_write_or_the_copys_lag_is_not_ready_however_replaced(world: _World) -> None:
    """Flips if ``replacing`` makes ready a state held for any reason but a dead write's withhold: a write in progress
    holds it (the label's ``held`` alone), or the copy is behind this writer's own commit of it (still noted), or the
    copy is short of the takeover head, or its held units are not derived. Each is refused exactly as without it."""
    await world.apply(_rows(("GA", 1, "r", "lsf a run 1", "2026-11-03T20:00:00Z")))
    writer = _writer(world, _Head("inc:3"))
    ga = writer.scope_of("GA")
    with world.at("inc:3", held=frozenset({ga})) as copy:
        assert await writer.ready(copy, {ga}, replacing={ga}) == frozenset(), "a write in progress's state was ready"
    with world.at("inc:2", withheld=frozenset({ga})) as copy:
        assert await writer.ready(copy, {ga}, replacing={ga}) == frozenset(), "a copy short of the head was ready"
    with world.at("inc:3", withheld=frozenset({ga}), derived=False) as copy:
        assert await writer.ready(copy, {ga}, replacing={ga}) == frozenset(), "a copy not derived was ready"
    with world.at("inc:3", withheld=frozenset({ga})) as copy:
        assert await writer.ready(copy, {ga}, replacing={ga}) == {ga}
        named = await writer.name(
            _rows(("GA", 9, "r", "lsf a run 9", "2026-11-03T21:00:00Z")), copy, replaces=[{"state": "GA", "run_id": 9}]
        )
    writer.committed(named, "inc:4")
    # the copy has not applied this writer's own commit of GA: its label still says withheld, as of its last pass
    with world.at("inc:3", withheld=frozenset({ga})) as copy:
        assert await writer.ready(copy, {ga}, replacing={ga}) == frozenset(), "a state the copy is behind on was ready"


class _LeaseHeld:
    """the writer's lease, held throughout (the writer that abandons its own write keeps it)."""

    async def held(self, key: str) -> str | None:
        return "pod-a"


async def _in_transaction(db: EpochsDb, step: Any) -> Any:
    conn = db.connection()
    async with CallerTransaction(conn):
        return await step(conn)
    raise AssertionError("the caller's transaction swallowed what the step raised")


async def _settled(db: EpochsDb) -> EpochSnapshot:
    snapshot = await ScopeEpochs(EpochsCollection(db), lanes=()).settled()  # type: ignore[arg-type]
    assert not isinstance(snapshot, Unsettled)
    return snapshot


async def test_a_scope_ready_before_a_later_dead_write_withheld_it_is_refused_unless_replaced(world: _World) -> None:
    """Reports' builder, 2026-12-13: readiness was kept for the object's life and the withhold judged only at a scope's
    first ask. Flips if a state judged ready, then left withheld by this writer's own later write that died (closed by
    ``ScopeEpochs.abandon_own``, the process still up), is still ready for a load that does not replace what that write
    left: its rows are part way in L3 and the copy holds none of them, so the load's drops could be wrong and its
    commit would release the dead write's rows. Also flips if the load replacing them is refused, if the state is not
    ready again once the copy's label no longer withholds it, or if any of it reads the log's head again."""
    await world.apply(_rows(("GA", 1, "r", "lsf a run 1", "2026-11-03T20:00:00Z")))
    head = _Head("inc:3")
    writer = _writer(world, head)
    ga = writer.scope_of("GA")
    db = EpochsDb()
    epochs = ScopeEpochs(EpochsCollection(db), lanes=("lsf",), writer=WriterLease(_LeaseHeld(), "writer"))  # type: ignore[arg-type]
    first = await _in_transaction(db, lambda conn: epochs.begin(conn=conn, lane="lsf"))
    await _in_transaction(db, lambda conn: epochs.touch(first, [ga], conn=conn, lane="lsf"))
    await _in_transaction(db, lambda conn: epochs.commit(first, (), conn=conn, lane="lsf"))
    with world.at("inc:3") as at:
        copy = WriterCopy.of(at.copy, TABLE, await _settled(db), {TABLE: "inc:3"})
        assert copy.withheld == frozenset()
        assert await writer.ready(copy, {ga}) == {ga}
    # this writer's next update, begun withheld, touches GA and dies part way; the writer closes it itself
    dead = await _in_transaction(db, lambda conn: epochs.begin(conn=conn, lane="lsf", withheld=True))
    await _in_transaction(db, lambda conn: epochs.touch(dead, [ga], conn=conn, lane="lsf"))
    assert await _in_transaction(db, lambda conn: epochs.abandon_own(dead, conn=conn, lane="lsf")) is True
    load = _rows(("GA", 9, "r", "lsf a run 9", "2026-11-03T21:00:00Z"))
    with world.at("inc:3") as at:
        copy = WriterCopy.of(at.copy, TABLE, await _settled(db), {TABLE: "inc:3"})
        assert copy.withheld == {ga}
        assert await writer.ready(copy, {ga}) == frozenset(), "a state a later dead write withheld was still ready"
        assert _gauge("threetears_keep_units_scope_skipped", ga) == 1
        with pytest.raises(ScopeNotReadyError, match="state:GA"):
            await writer.name(load, copy)
        assert await writer.ready(copy, {ga}, replacing={ga}) == {ga}, "the load replacing what it left was refused"
        named = await writer.name(load, copy, replaces=[{"state": "GA", "run_id": 9}])
    assert _units(named) == [("GA", 1, "r")]
    writer.removed("inc:4", prefixes=[{"state": "GA", "run_id": 9}])
    writer.committed(named, "inc:4")
    # the copy has applied the replacing load's commit, which released GA: ready again, as it was
    with world.at("inc:4") as copy:
        assert await writer.ready(copy, {ga}) == {ga}, "a state was not ready again once no longer withheld"
    assert head.reads == 1, "the takeover head was read again"


async def test_an_applied_entry_whose_scopes_are_only_withheld_is_let_go_and_the_rescue_is_ready(world: _World) -> None:
    """Reports' dev, 2026-12-13 05:41Z, the forecast loader waiting on itself. Flips if a note entry the copy has
    applied stays noted because its scope is only withheld (a dead write's: no write in progress touches it): the
    loader leaves a noted state out of its loads, only a load of it releases the withhold, so it never loads again. Or
    if it is let go while a write in progress holds the scope (the label's ``held`` alone). Once let go, the rescue
    replacing what the dead write left is ready."""
    await world.apply(_rows(("GA", 1, "r", "lsf a run 1", "2026-11-03T20:00:00Z")))
    writer = _writer(world, _Head("inc:3"))
    ga = writer.scope_of("GA")
    dead = await _named(writer, world, _rows(("GA", 9, "r", "lsf a run 9", "2026-11-03T21:00:00Z")), "inc:3")
    # the dead update's landed commit
    writer.committed(dead, "inc:4")
    with world.at("inc:4", held=frozenset({ga})) as copy:
        assert await writer.ready(copy, ()) == frozenset()
    assert writer.noted == ("inc:4",), "an applied entry was let go while a write in progress holds its scope"
    # the update is abandoned: its scope is only withheld, and the copy has applied the commit
    with world.at("inc:4", withheld=frozenset({ga})) as copy:
        assert await writer.ready(copy, ()) == frozenset()
        assert not writer.noted, "an applied entry whose scope is only withheld stayed noted"
        assert writer.remembering == frozenset()
        assert await writer.ready(copy, {ga}, replacing={ga}) == {ga}, "the rescue was refused"


async def test_an_applied_removal_of_every_scope_is_let_go_when_the_held_scopes_are_only_withheld(
    world: _World,
) -> None:
    """The every-scope form of the case above. Flips if an applied removal spanning every scope (the empty prefix)
    stays noted while every held scope is only withheld, or is let go while a write in progress holds any scope."""
    await world.apply(_rows(("GA", 1, "r", "lsf a run 1", "2026-11-03T20:00:00Z")))
    writer = _writer(world, _Head("inc:3"))
    writer.removed("inc:4", prefixes=[{}])
    with world.at("inc:4", held=frozenset({"state:CA"}), withheld=frozenset({"state:GA"})) as copy:
        assert await writer.ready(copy, ()) == frozenset()
    assert writer.noted == ("inc:4",), "an every-scope removal was let go while a write in progress holds a scope"
    with world.at("inc:4", withheld=frozenset({"state:GA", "state:CA"})) as copy:
        assert await writer.ready(copy, ()) == frozenset()
    assert not writer.noted, "an applied every-scope removal stayed noted beside scopes only withheld"


async def test_an_entry_the_copy_has_not_applied_is_kept_whatever_its_scopes_are(world: _World) -> None:
    """Flips if the prune lets go an entry whose token the copy's mark has not reached because its scope is only
    withheld: the copy lacks that commit's rows, so the refusal of a rescue touching it must still hold (that refusal:
    test_a_scope_held_by_a_write_or_the_copys_lag_is_not_ready_however_replaced)."""
    await world.apply(_rows(("GA", 1, "r", "lsf a run 1", "2026-11-03T20:00:00Z")))
    writer = _writer(world, _Head("inc:3"))
    ga = writer.scope_of("GA")
    named = await _named(writer, world, _rows(("GA", 9, "r", "lsf a run 9", "2026-11-03T21:00:00Z")), "inc:3")
    writer.committed(named, "inc:4")
    writer.removed("inc:5", prefixes=[{}])
    with world.at("inc:3", withheld=frozenset({ga})) as copy:
        assert await writer.ready(copy, ()) == frozenset()
        assert writer.noted_why(copy).behind == {ga}
    assert writer.noted == ("inc:4", "inc:5"), "an entry the copy has not applied was let go"


#: the prod incident's write (reports' prod, 2026-12-20 02:11:55Z: abandoned as write 4296, then 4309 at 02:36:30Z)
_DEAD_WRITE = 4296


@pytest.mark.parametrize("requests", [2, 24])
async def test_an_abandoned_write_leaves_the_note_by_its_version_whatever_the_copys_label_says(
    world: _World, requests: int
) -> None:
    """Reports' prod, 2026-12-20 (writes 4296 and 4309; the class's fourth return, after dev's 12-13 twice and 12-14):
    an update's commits landed, the replaced prefixes' delete first, then its load's requests, the next statement timed
    out and the write was abandoned. The copy's label kept the write's scopes "held by a write in progress" after the
    close and its mark short of the dead commits, so the entries, named dead by a token list, waited for a label that
    never came, and the loader waited on its own last load for good. The owner's ruling of 2026-12-20: the abandon
    drops every entry of that write by its write version, at once. Flips if, after ``abandoned(version)``, any entry
    of that write is still noted, remembered or said behind or held, or the next load of the scope, replacing what the
    dead write left, is refused once the label calls it only withheld, or named with the dead write's rows counted; or a
    load not replacing it is let in (the owner's ruling of 2026-12-20: a dead write's scope goes only to the rescue); or if the abandon lets go any entry of another write. Two held sizes: a
    load of 2 requests and of 24 (prod's large loads), the abandon letting go exactly that write's tokens."""
    await world.apply(_rows(("GA", 1, "r", "lsf a run 1", "2026-11-03T20:00:00Z")))
    writer = _writer(world, _Head("inc:3"))
    ga, ca = writer.scope_of("GA"), writer.scope_of("CA")
    # another write's commit of CA, landed and noted, the copy not past it yet: kept by the dead write's abandon
    with world.at("inc:3") as copy:
        assert await writer.ready(copy, {ca}) == {ca}
        other = await writer.name(_rows(("CA", 5, "r", "lsf a run 5", "2026-11-03T21:00:00Z")), copy)
    writer.committed(other, "inc:4", write_version=_DEAD_WRITE - 1)
    # the dead update: its replaced prefixes' delete committed first (``_delete_replaced``), then its requests
    dead = await _named(writer, world, _rows(("GA", 9, "r", "lsf a run 9", "2026-11-03T21:00:00Z")), "inc:3")
    writer.removed("inc:5", prefixes=[{"state": "GA", "run_id": 9}], write_version=_DEAD_WRITE)
    tokens = [f"inc:{6 + at}" for at in range(requests)]
    for token in tokens:
        writer.committed(dead, token, write_version=_DEAD_WRITE)
    # prod's label: every scope of the write still held, the mark short of its commits
    with world.at("inc:3", held=frozenset({ga, ca})) as copy:
        assert writer.noted_why(copy).scopes == {ga, ca}
    gone = writer.abandoned(_DEAD_WRITE)
    assert gone == ("inc:5", *tokens), gone
    assert writer.noted == ("inc:4",), "an entry of the dead write was kept, or another write's was let go"
    assert writer.remembering == {ca}
    with world.at("inc:3", held=frozenset({ga, ca})) as copy:
        why = writer.noted_why(copy)
        assert why.behind == {ca} and not why.held, why
        # the owner's ruling of 2026-12-20 (one rule, per scope): a scope a dead write still holds is refused to a load
        # not replacing it, a scope ready before included, and the label not yet calling it only withheld is not
        # caught up on it, so the rescue waits for the copy too (late, never wrong)
        assert await writer.ready(copy, {ga}) == frozenset(), "a load not replacing the dead write's scope was let in"
        assert await writer.ready(copy, {ga}, replacing={ga}) == frozenset(), "the rescue ran ahead of the copy"
    with world.at("inc:3", held=frozenset({ga, ca}), withheld=frozenset({ga})) as copy:
        assert await writer.ready(copy, {ga}) == frozenset(), "a load not replacing the dead write's scope was let in"
        # the next load of GA, replacing what the dead write left: ready, named over the copy alone
        assert await writer.ready(copy, {ga}, replacing={ga}) == {ga}, (
            "the rescue of the dead write's scope was refused"
        )
        named = await writer.name(
            _rows(("GA", 9, "r", "lsf a run 9", "2026-11-03T21:00:00Z")), copy, replaces=[{"state": "GA", "run_id": 9}]
        )
    assert _units(named) == [("GA", 1, "r")], "the next load did not name its drops from the copy alone"
    # a commit of the dead write told after the abandon is not noted
    writer.committed(dead, f"inc:{6 + requests}", write_version=_DEAD_WRITE)
    writer.removed(f"inc:{7 + requests}", prefixes=[{"state": "GA", "run_id": 9}], write_version=_DEAD_WRITE)
    assert writer.noted == ("inc:4",), "a commit of the dead write told after its abandon was noted"


async def test_a_second_write_in_flight_is_not_dropped_by_the_first_writes_abandon(world: _World) -> None:
    """Flips if the abandon of one write lets go an entry of a second write in flight beside it (another lane's write,
    or the next write begun before the first's close), or an entry noted with no write version."""
    await world.apply(_rows(("GA", 1, "r", "lsf a run 1", "2026-11-03T20:00:00Z")))
    writer = _writer(world, _Head("inc:3"))
    first = await _named(writer, world, _rows(("GA", 9, "r", "lsf a run 9", "2026-11-03T21:00:00Z")), "inc:3")
    writer.committed(first, "inc:4", write_version=10)
    writer.removed("inc:5", prefixes=[{"state": "GA", "run_id": 7}], write_version=11)
    writer.removed("inc:6", prefixes=[{"state": "GA", "run_id": 8}])
    second = await _named(writer, world, _rows(("GA", 10, "r", "lsf a run 10", "2026-11-03T22:00:00Z")), "inc:3")
    writer.committed(second, "inc:7", write_version=11)
    assert writer.abandoned(10) == ("inc:4",)
    assert writer.noted == ("inc:5", "inc:6", "inc:7")
    assert writer.abandoned(12) == (), "a write with nothing noted let something go"
    assert writer.noted == ("inc:5", "inc:6", "inc:7")


async def test_a_dead_removal_of_every_scope_leaves_by_its_version_beside_a_write_in_progress(world: _World) -> None:
    """The every-scope form (a reset's empty prefix). Flips if the abandon of its write keeps it, whatever scopes the
    copy's label holds, or if a commit is noted under two write versions."""
    await world.apply(_rows(("GA", 1, "r", "lsf a run 1", "2026-11-03T20:00:00Z")))
    writer = _writer(world, _Head("inc:3"))
    writer.removed("inc:4", prefixes=[{}], write_version=7)
    with pytest.raises(ValueError, match="write 7"):
        writer.removed("inc:4", prefixes=[{}], write_version=8)
    with world.at("inc:3", held=frozenset({"state:CA"}), withheld=frozenset({"state:GA"})) as copy:
        assert await writer.ready(copy, ()) == frozenset()
    assert writer.noted == ("inc:4",)
    assert writer.abandoned(7) == ("inc:4",)
    with world.at("inc:3", held=frozenset({"state:CA"})) as copy:
        assert writer.noted_why(copy).scopes == frozenset()
    assert not writer.noted


@pytest.mark.parametrize("states", [3, 40])
async def test_a_dead_removal_of_every_scope_makes_every_scope_a_dead_writes(world: _World, states: int) -> None:
    """The per-scope rule's own report (2026-12-20): a dead write's removal spanning every scope (a reset's empty
    prefix) names no scope, so its abandon added no dead scope and every scope waited for the label's withheld alone. The owner's rule of 2026-12-20,
    closed for it: every scope it covers is a dead write's, refused to a load not replacing what it left (a scope ready
    before included, by ``ready`` and by ``name``), let in to the replacing load once the copy is caught up on it, and
    each a dead write's until a later commit of this writer's touches it (a later removal of every scope ends them
    all). Flips (old code) if a load not replacing it is let in on any scope the label does not withhold. Two sizes: 3
    states and 40 (prod's 51-state table), every one judged by set algebra over the scopes asked: the head read once
    and nothing else read (the fixture's L3 tripwire)."""
    await world.apply(_rows(("GA", 1, "r", "lsf a run 1", "2026-11-03T20:00:00Z")))
    head = _Head("inc:3")
    writer = _writer(world, head)
    names = ["GA", *(f"S{at:02d}" for at in range(states - 1))]
    scopes = frozenset(writer.scope_of(state) for state in names)
    ga = writer.scope_of("GA")
    with world.at("inc:3") as copy:
        assert await writer.ready(copy, scopes) == scopes, "the scopes were not ready before the dead write"
    writer.removed("inc:4", prefixes=[{}], write_version=7)
    assert writer.abandoned(7) == ("inc:4",)
    # the label says nothing of the dead write yet (prod: still held, never only withheld): the copy stands at the head
    with world.at("inc:3") as copy:
        assert await writer.ready(copy, scopes) == frozenset(), "a load not replacing the dead reset was let in"
        with pytest.raises(ScopeNotReadyError):
            await writer.name(_rows(("GA", 9, "r", "lsf a run 9", "2026-11-03T21:00:00Z")), copy)
        assert await writer.ready(copy, scopes, replacing=scopes) == scopes, "the rescue of the dead reset was refused"
        rescue = await writer.name(
            _rows(("GA", 9, "r", "lsf a run 9", "2026-11-03T21:00:00Z")), copy, replaces=[{"state": "GA", "run_id": 9}]
        )
    # the rescue of GA commits: GA is no longer the dead write's; every other scope still is
    writer.removed("inc:5", prefixes=[{"state": "GA", "run_id": 9}], write_version=8)
    writer.committed(rescue, "inc:6", write_version=8)
    with world.at("inc:6") as copy:
        assert await writer.ready(copy, scopes) == {ga}, "a later commit did not end the dead write's hold of its scope"
    # a later removal of every scope of this writer's own ends the dead write's hold on all of them
    writer.removed("inc:7", prefixes=[{}], write_version=9)
    with world.at("inc:7") as copy:
        assert await writer.ready(copy, scopes) == scopes, "a later every-scope removal left a scope the dead write's"
    assert head.reads == 1, "the head was read again"


def _parts(standing: WriterStanding) -> tuple[frozenset[str], ...]:
    """a standing's sets that part the scopes asked: each scope in exactly one."""
    return (
        standing.ready,
        standing.underived,
        standing.behind,
        standing.held,
        standing.withheld,
        standing.dead,
        standing.noted,
    )


async def agrees(
    judge: WriterDrops, copy: WriterCopy, scopes: frozenset[str], replacing: frozenset[str] = frozenset()
) -> WriterStanding:
    """the writer's standing of ``scopes`` on ``copy`` and its ready answer agree (``test_copy_follower`` asks it too), asked before it and after: every
    scope stood in exactly one set, those ready the ones ``ready`` answered."""
    before = await judge.standing(copy, scopes, replacing=replacing)
    parts = _parts(before)
    assert sum(len(part) for part in parts) == len(scopes) and frozenset().union(*parts) == scopes, before
    assert before.replacing <= before.ready, before
    answered = await judge.ready(copy, scopes, replacing=replacing)
    assert before.ready == answered, (before, answered)
    after = await judge.standing(copy, scopes, replacing=replacing)
    assert after == before, (before, after)
    return before


@pytest.mark.parametrize("states", [6, 51])
async def test_each_scope_not_ready_stands_for_the_reason_ready_refused_it(world: _World, states: int) -> None:
    """The owner's ruling of 2026-12-20 (one rule, per scope, no second rule anywhere): a caller says why each scope
    waits from ``standing``, the judgement ``ready`` answers by. Flips if a scope's standing and ready answer differ, or
    the reason is not the one ``ready`` refused it for: ``dead`` (a dead write of this writer's touched it, the label
    not saying so; the rescue let in as ``replacing``), ``withheld`` (the label's), ``noted`` (a withheld scope's rescue
    waiting for this writer's own commit there to apply), ``held`` and ``underived``. Two sizes: 6 states and prod's
    51; the head read once a writer, nothing else read (the fixture's L3 tripwire)."""
    await world.apply(_rows(("GA", 1, "r", "lsf a run 1", "2026-11-03T20:00:00Z")))
    head = _Head("inc:3")
    writer = _writer(world, head)
    names = ["GA", *(f"S{at:02d}" for at in range(states - 1))]
    every = frozenset(writer.scope_of(state) for state in names)
    cut = states // 3
    died = frozenset(writer.scope_of(state) for state in names[:cut])
    withheld, held = writer.scope_of(names[cut]), writer.scope_of(names[cut + 1])
    asked = every - {held}
    with world.at("inc:3") as copy:
        assert (await agrees(writer, copy, asked)).ready == asked
    writer.removed("inc:4", prefixes=[{"state": state, "run_id": 9} for state in names[:cut]], write_version=7)
    assert writer.abandoned(7) == ("inc:4",)
    # a commit of this writer's own touching the withheld scope, the copy not past it
    writer.removed("inc:5", prefixes=[{"state": names[cut], "run_id": 9}], write_version=8)
    with world.at("inc:3", held=frozenset({held}), withheld=frozenset({withheld})) as copy:
        plain = await agrees(writer, copy, every)
        assert plain.dead == died and plain.withheld == {withheld} and plain.held == {held}, plain
        assert plain.ready == every - died - {withheld, held} and not plain.behind and not plain.underived, plain
        rescue = await agrees(writer, copy, every, died | {withheld})
        assert rescue.replacing == died and rescue.noted == {withheld} and rescue.held == {held}, rescue
        assert rescue.ready == every - {withheld, held}, rescue
    assert head.reads == 1, "the standing read the head beyond the takeover's one read"
    fresh_head = _Head("inc:3")
    fresh = _writer(world, fresh_head)
    with world.at("inc:3", held=frozenset({held}), derived=False) as copy:
        underived = await agrees(fresh, copy, every)
    assert underived.underived == every - {held} and underived.held == {held} and not underived.ready, underived
    assert fresh_head.reads == 1


@pytest.mark.parametrize("states", [5, 51])
async def test_a_commit_the_label_holds_leaves_the_note_with_the_tables_mark_short(world: _World, states: int) -> None:
    """The boundary review of 2026-12-20 (reports' prod: write 4309 abandoned at 02:36:30Z, 4310 committing 119 of its
    560 scopes): the table's mark stays short of the head while the dead write's changes wait in the scopes no later
    commit touched, so a note judged by that mark kept this writer's own later commits noted as behind for good, the
    loader waited on its own load and never planned the rescue of the rest. The owner's ruling of 2026-12-20: one
    per-scope rule. Flips (old code) if an entry whose every scope the rule stands caught up (the label's position at
    or past its token, the scope not held) stays noted, or ``noted_why`` names a scope ``standing`` does not stand
    behind or held; or if an entry past the label's position is let go. Two sizes: 5 states and prod's 51; nothing
    read but the head once (the fixture's L3 tripwire)."""
    names = ["GA", *(f"S{at:02d}" for at in range(states - 1))]
    await world.apply(_rows(*((state, 1, "r", "lsf a run 1", "2026-11-03T20:00:00Z") for state in names)))
    head = _Head("inc:3")
    writer = _writer(world, head)
    every = frozenset(writer.scope_of(state) for state in names)
    with world.at("inc:3") as copy:
        assert await writer.ready(copy, every) == every
    # the dead write: its replaced prefixes' delete landed in every state, then it was abandoned
    writer.removed("inc:4", prefixes=[{"state": state, "run_id": 9} for state in names], write_version=7)
    assert writer.abandoned(7) == ("inc:4",)
    # this writer's own rescue of some states (prod's 4310: 119 of 560), its load naming drops there
    cut = max(states // 4, 1)
    first = names[:cut]
    rescued = frozenset(writer.scope_of(state) for state in first)
    load = _rows(*((state, 9, "r", "lsf a run 9", "2026-11-03T21:00:00Z") for state in first))
    with world.at("inc:3") as copy:
        assert await writer.ready(copy, rescued, replacing=rescued) == rescued
        named = await writer.name(load, copy, replaces=[{"state": state, "run_id": 9} for state in first])
    assert _units(named) == [(state, 1, "r") for state in first], "the rescue named no drops"
    writer.removed("inc:5", prefixes=[{"state": state, "run_id": 9} for state in first], write_version=8)
    writer.committed(named, "inc:6", write_version=8)
    rest = every - rescued
    # the copy applied the rescue: its states released, the rest only withheld by the dead write, the table's mark
    # short of the head (the dead write's changes wait there), the label's position past the rescue
    with world.at("inc:3", withheld=rest, labelled="inc:6") as copy:
        plan = await agrees(writer, copy, every, rest)
        why = writer.noted_why(copy)
    assert not writer.noted, f"a commit the label holds stayed noted with the table's mark short: {writer.noted}"
    assert why.scopes == frozenset(), why
    assert plan.ready == every and plan.replacing == rest and not plan.noted and not plan.behind, plan
    # a later commit recommitting only some of the rest, the label's position short of it: noted, behind alone
    second = names[cut : cut + max(cut // 2, 1)]
    again = frozenset(writer.scope_of(state) for state in second)
    with world.at("inc:3", withheld=rest, labelled="inc:6") as copy:
        named = await writer.name(
            _rows(*((state, 9, "r", "lsf a run 9", "2026-11-03T21:00:00Z") for state in second)),
            copy,
            replaces=[{"state": state, "run_id": 9} for state in second],
        )
    writer.committed(named, "inc:7", write_version=9)
    left = rest - again
    with world.at("inc:3", withheld=rest, labelled="inc:6") as copy:
        why = writer.noted_why(copy)
        standing = await agrees(writer, copy, left, left)
    assert writer.noted == ("inc:7",) and why.behind == again and not why.held, why
    assert standing.replacing == left, standing
    with world.at("inc:3", withheld=left, labelled="inc:7") as copy:
        why = writer.noted_why(copy)
        standing = await agrees(writer, copy, every, left)
    assert not writer.noted and why.scopes == frozenset(), why
    assert standing.ready == every and standing.replacing == left, standing
    assert head.reads == 1, "the head was read again"


async def test_the_note_says_why_each_scope_is_still_noted_from_memory(world: _World) -> None:
    """Reports' dev, 2026-12-13 05:41Z: the loader waited for its copy whenever a state was noted, never asking whether
    the wait could end. Flips if ``noted_why`` does not tell a scope the copy's next apply releases (``behind``: the
    entry's token past the copy's mark) from one only a write in progress releases (``held``: applied, its scope held
    for that write), names a scope in both kinds of entry as held, names an applied entry only withheld at all, or
    sends any statement (the fixture's tripwire)."""
    await world.apply(_rows(("GA", 1, "r", "lsf a run 1", "2026-11-03T20:00:00Z")))
    writer = _writer(world, _Head("inc:3"))
    ga, ca, tx = (writer.scope_of(state) for state in ("GA", "CA", "TX"))
    for state, token in (("GA", "inc:4"), ("TX", "inc:5"), ("CA", "inc:6"), ("GA", "inc:7")):
        with world.at("inc:3") as copy:
            scope = writer.scope_of(state)
            assert await writer.ready(copy, {scope}) == {scope}
            named = await writer.name(_rows((state, 9, "r", "lsf a run 9", "2026-11-03T21:00:00Z")), copy)
        writer.committed(named, token)
    with world.at("inc:3") as copy:
        assert writer.noted_why(copy).behind == {ga, ca, tx} and writer.noted_why(copy).held == frozenset()
    # the copy has applied through inc:6: GA's inc:4 and CA's are applied, held by a write; TX's only withheld goes;
    # GA's inc:7 is still past the mark, so GA is behind
    with world.at("inc:6", held=frozenset({ga, ca}), withheld=frozenset({tx})) as copy:
        why = writer.noted_why(copy)
    assert why.behind == {ga} and why.held == {ca} and why.scopes == {ga, ca}
    assert writer.noted == ("inc:4", "inc:6", "inc:7")
    with world.at("inc:7", withheld=frozenset({ga, ca, tx})) as copy:
        assert writer.noted_why(copy).scopes == frozenset()
    assert not writer.noted


async def test_with_nothing_withheld_replacing_changes_no_answer_and_reads_nothing_more(world: _World) -> None:
    """Flips if ``replacing`` changes readiness when no state is withheld: every answer, the head's reads and the
    naming's reads are those of the same calls without it."""
    await world.apply(_rows(("GA", 1, "r", "lsf a run 1", "2026-11-03T20:00:00Z")))
    every = {"state:GA", "state:CA"}
    answers: list[list[frozenset[str]]] = []
    counts: list[DropCounts] = []
    reads: list[int] = []
    for replacing in (frozenset(), frozenset(every)):
        head = _Head("inc:3")
        writer = _writer(world, head)
        seen = []
        with world.at("inc:2") as copy:
            seen.append(await writer.ready(copy, every, replacing=replacing))
        with world.at("inc:3", held=frozenset({"state:CA"})) as copy:
            seen.append(await writer.ready(copy, every, replacing=replacing))
            named = await writer.name(_rows(("GA", 2, "r", "lsf a run 2", "2026-11-03T21:00:00Z")), copy)
        answers.append(seen)
        counts.append(named.counts)
        reads.append(head.reads)
    assert answers[0] == answers[1] == [frozenset(), {"state:GA"}]
    assert counts[0] == counts[1] and reads[0] == reads[1] == 1


async def test_the_writers_copy_carries_the_labels_withheld_scopes_of_those_it_holds() -> None:
    """Flips if ``WriterCopy.of`` drops the label's ``withheld`` (a ``PartialStamp``'s, a settled record's), or keeps a
    scope as withheld that the label does not hold."""
    copy = CopyAt(root="/nowhere", version="v1", rules={}, schemas={})
    partial = PartialStamp(epochs={}, held=frozenset({"state:GA", "state:CA"}), withheld=frozenset({"state:GA"}))
    assert WriterCopy.of(copy, TABLE, partial, {TABLE: "inc:3"}).withheld == {"state:GA"}
    settled = SimpleNamespace(epochs={}, pending=frozenset({"state:GA"}), withheld=frozenset({"state:GA", "state:TX"}))
    assert WriterCopy.of(copy, TABLE, settled, {TABLE: "inc:3"}).withheld == {"state:GA"}
    assert WriterCopy.of(copy, TABLE, SimpleNamespace(epochs={}), {TABLE: "inc:3"}).withheld == frozenset()


async def test_a_copy_whose_whole_settle_is_due_is_not_ready(world: _World) -> None:
    """Flips if a copy whose held units are not derived yet (its whole settle due) counts as ready."""
    await world.apply(_rows(("GA", 1, "r", "lsf a run 1", "2026-11-03T20:00:00Z")))
    writer = _writer(world, _Head("inc:3"))
    with world.at("inc:3", derived=False) as copy:
        assert await writer.ready(copy, {"state:GA"}) == frozenset()


async def test_a_copy_of_a_restored_log_starts_the_writer_again(world: _World) -> None:
    """Flips if a note of one log's tokens is compared with a copy's mark of another (a restored log): the writer
    forgets its note and is ready only once the copy is at the new log's head."""
    await world.apply(_rows(("GA", 1, "r", "lsf a run 1", "2026-11-03T20:00:00Z")))
    head = _Head("inc:3")
    writer = _writer(world, head)
    first = await _named(writer, world, _rows(("GA", 2, "r", "lsf a run 2", "2026-11-03T21:00:00Z")), "inc:3")
    writer.committed(first, "inc:4")
    head.token = "new:2"
    with world.at("new:1") as copy:
        assert await writer.ready(copy, {"state:GA"}) == frozenset()
    assert writer.noted == ()


# -- at night size: a change costs its groups' held units -------------------------------------------------------------

#: 51 states of 20 races, 20 runs a race, 49 counties a run: 999,600 rows before the rule keeps them
_STATES, _OFFICES, _RUNS, _GEOS = 51, 20, 20, 49


def _night(seed: int) -> pa.Table:
    """a generated night (as ``test_keep_units``' ``_night``): each run one model of two families or none, each run's
    rows one time (pairs of runs tied; about a tenth of runs with no time)."""
    states, offices, runs, geos = _STATES, _OFFICES, _RUNS, _GEOS
    rng = np.random.default_rng(seed)
    state = np.repeat(np.arange(states), offices * runs * geos)
    office = np.tile(np.repeat(np.arange(offices), runs * geos), states)
    run = np.tile(np.repeat(np.arange(runs), geos), states * offices)
    geo = np.tile(np.arange(geos), states * offices * runs)
    family = rng.integers(0, 3, states * offices * runs)
    untimed = rng.random(states * offices * runs) < 0.1
    unit = (state * offices + office) * runs + run
    model = pa.array(np.array(["lsf aaaa run 1", "lsf bbbb run 2", ""], dtype=object)[family[unit]], pa.string())
    model = pc.if_else(pc.equal(model, ""), pa.nulls(len(model), pa.string()), model)
    seconds = 1_793_750_000 + (run // 2) * 60
    times = pc.strftime(pa.array(seconds * 1_000_000, pa.timestamp("us", tz="UTC")), format="%Y-%m-%dT%H:%M:%SZ")
    times = pc.if_else(pa.array(untimed[unit]), pa.nulls(len(times), pa.string()), times)
    return pa.table(
        {
            "state": pa.array([f"S{value:02d}" for value in range(states)], pa.string()).take(pa.array(state)),
            "run_id": pa.array(run, pa.int64()),
            "office_key": pc.cast(pa.array(office), pa.string()),
            "geo_id": pc.cast(pa.array(geo), pa.string()),
            "model_version": model,
            "data_time": times,
            "votes": pa.array(rng.integers(0, 1000, len(state)), pa.int64()),
        },
        schema=SCHEMA,
    )


def _kept_night() -> pa.Table:
    """the night as the writer's copy holds it once the rule kept it: every group's newest runs, and its runs of no
    time. Blocking, CPU: off the loop."""
    night = _night(8)
    assert night.num_rows == 999_600
    return FoldedTable.of(TABLE_SCHEMA, scope=SCOPE).kept(night)


def _expected(kept: pa.Table, load: pa.Table) -> tuple[int, set[tuple[Any, ...]], int]:
    """for a load of one unit of race S17/3: the group's held units, the units the rule (the fold's, over the race's
    rows and the load) lets go, and those units' rows in the copy. Blocking, CPU: off the loop."""
    race = kept.filter(pc.and_(pc.equal(kept["state"], "S17"), pc.equal(kept["office_key"], "3")))
    family = held_units_of(RULE, load)["model"][0].as_py()
    held = held_units_of(RULE, race)
    in_group = int(pc.sum(pc.equal(held["model"], family)).as_py())
    every = pa.concat_tables([race, load])
    kept_after = FoldedTable.of(TABLE_SCHEMA, scope=SCOPE).kept(every)

    def units(rows: pa.Table) -> set[tuple[Any, ...]]:
        return set(zip(*(rows[column].to_pylist() for column in RULE.unit), strict=True))

    gone = units(every) - units(kept_after)
    rows = sum(1 for unit in zip(*(race[column].to_pylist() for column in RULE.unit), strict=True) if unit in gone)
    return in_group, gone, rows


async def test_a_five_row_load_beside_a_night_reads_its_groups_held_units_alone(world: _World) -> None:
    """Flips if naming a 5-row load of one new run beside a night of 999,600 rows (51 states) reads more of the
    copy than its group's held units (one part) and the let-go runs' rows (one part), or names other runs than the
    rule lets go: exactly the runs of its race and model the new run makes lose their place. Named with an empty
    ``replaces=``: the replaced prefixes add no read."""
    kept = await asyncio.to_thread(_kept_night)
    await world.apply(kept)
    load = _rows(*[("S17", _RUNS, "3", "lsf aaaa run 9", "2026-12-01T00:00:00Z")] * 5)
    in_group, gone, gone_rows = await asyncio.to_thread(_expected, kept, load)
    assert gone, "the new run makes its race and model's newest lose its place"
    writer = _writer(world, _Head("inc:1"))
    with world.at("inc:1") as copy:
        assert await writer.ready(copy, {"state:S17"}) == {"state:S17"}
        named = await writer.name(load, copy, replaces=())
    assert set(_units(named)) == gone
    counts = named.counts
    assert counts.groups == 1
    assert counts.held_rows_read == in_group, "the group's held units, by its key prefix"
    assert counts.held_parts_read == 1, "the state's part alone"
    assert counts.unit_rows_read == gone_rows and counts.unit_parts_read == 1, "the let-go runs' rows, by their prefix"
    assert counts.units_named == len(gone)
    assert counts.noted_units == 0
    assert counts.removed_units == 0


def _newest_runs(kept: pa.Table, load: pa.Table) -> list[int]:
    """the runs at the newest order value of the load's group (race S17/3, its model's family) in the copy. Blocking,
    CPU: off the loop."""
    race = kept.filter(pc.and_(pc.equal(kept["state"], "S17"), pc.equal(kept["office_key"], "3")))
    family = held_units_of(RULE, load)["model"][0].as_py()
    held = held_units_of(RULE, race)
    group = held.filter(pc.and_(pc.equal(held["model"], family), pc.is_valid(held[HELD_ORDER])))
    newest = pc.max(group[HELD_ORDER])
    runs: list[int] = group.filter(pc.equal(group[HELD_ORDER], newest))["run_id"].to_pylist()
    return runs


def _expected_removed(kept: pa.Table, load: pa.Table, runs: list[int]) -> tuple[int, int, set[tuple[Any, ...]], int]:
    """for the load beside ``runs`` of state S17 removed by this writer (not yet applied by its copy): the group's held
    units in the copy, those of them the removal takes out, the units the rule lets go over the race without those
    runs plus the load, and their rows in the copy. Blocking, CPU: off the loop."""
    race = kept.filter(pc.and_(pc.equal(kept["state"], "S17"), pc.equal(kept["office_key"], "3")))
    family = held_units_of(RULE, load)["model"][0].as_py()
    units_held = held_units_of(RULE, race)
    held = units_held.filter(pc.equal(units_held["model"], family))
    taken = int(pc.sum(pc.is_in(held["run_id"], pa.array(runs, pa.int64()))).as_py())
    left = race.filter(pc.invert(pc.is_in(race["run_id"], pa.array(runs, pa.int64()))))
    every = pa.concat_tables([left, load])
    kept_after = FoldedTable.of(TABLE_SCHEMA, scope=SCOPE).kept(every)

    def units(rows: pa.Table) -> set[tuple[Any, ...]]:
        return set(zip(*(rows[column].to_pylist() for column in RULE.unit), strict=True))

    gone = units(every) - units(kept_after)
    rows = sum(1 for unit in zip(*(race[column].to_pylist() for column in RULE.unit), strict=True) if unit in gone)
    return held.num_rows, taken, gone, rows


async def test_a_load_beside_a_night_with_removals_noted_reads_its_groups_held_units_alone(world: _World) -> None:
    """Flips if, with this writer's removal of its race's newest runs (a delete marker a run, by the state and run)
    and its clear of another state noted and not yet applied, naming a 5-row load of an older run beside a night of
    999,600 rows reads more of the copy than its group's held units (one part), reads anything of the cleared state,
    or names other runs than the rule lets go over the race without the removed runs: the load, older than the removed
    runs and named as let go without the note, is not named, and the count of held units the note took out is exact."""
    kept = await asyncio.to_thread(_kept_night)
    await world.apply(kept)
    load = _rows(*[("S17", _RUNS, "3", "lsf aaaa run 9", "2026-11-01T00:00:00Z")] * 5)
    runs = await asyncio.to_thread(_newest_runs, kept, load)
    in_group, taken, gone, gone_rows = await asyncio.to_thread(_expected_removed, kept, load, runs)
    _, without_note, _ = await asyncio.to_thread(_expected, kept, load)
    assert runs and taken == len(runs) and ("S17", _RUNS, "3") in without_note, "the gap, at night size"
    writer = _writer(world, _Head("inc:1"))
    writer.removed("inc:2", prefixes=[{"state": "S17", "run_id": run} for run in runs])
    writer.removed("inc:3", scopes=[writer.scope_of("S20")])
    with world.at("inc:1") as copy:
        assert await writer.ready(copy, {"state:S17"}) == {"state:S17"}
        named = await writer.name(load, copy)
    assert set(_units(named)) == gone
    assert not {("S17", run, "3") for run in runs} & gone
    counts = named.counts
    assert counts.groups == 1
    assert counts.held_rows_read == in_group, "the group's held units, by its key prefix: the clear read nothing"
    assert counts.held_parts_read == 1, "the state's part alone"
    assert counts.unit_rows_read == gone_rows and counts.unit_parts_read == (1 if gone else 0), "by their prefix"
    assert counts.removed_units == taken, "the held units the note's removals took out of the group read"
    assert counts.units_named == len(gone)
    assert counts.noted_units == 0
    assert writer.noted == ("inc:2", "inc:3")


async def test_a_load_of_an_older_unit_names_that_unit(world: _World) -> None:
    """Flips if a load whose run is older than its race and model's newest is not named as its own drop."""
    await world.apply(_rows(("GA", 5, "r", "lsf a run 5", "2026-11-03T22:00:00Z")))
    writer = _writer(world, _Head("inc:3"))
    named = await _named(writer, world, _rows(("GA", 4, "r", "lsf a run 4", "2026-11-03T21:00:00Z")), "inc:3")
    assert _units(named) == [("GA", 4, "r")]


def _version_rows(store: SharedArrowStore, table: str) -> pa.Table:
    current = store.current
    assert current is not None
    with read_version(store.root, current.name) as mapped:
        return mapped.tables[table].combine_chunks()


def _held_rows(world: _World) -> int:
    rows: int = _version_rows(world.store, HELD).num_rows
    return rows


async def test_a_copy_dropping_a_named_unit_keeps_the_answer(world: _World) -> None:
    """Flips if, once the copy applies a commit's drop, the next load of the race names other runs than before."""
    await world.apply(_rows(("GA", 1, "r", "lsf a run 1", "2026-11-03T20:00:00Z")))
    writer = _writer(world, _Head("inc:3"))
    second = _rows(("GA", 2, "r", "lsf a run 2", "2026-11-03T21:00:00Z"), geo=5)
    first = await _named(writer, world, second, "inc:3")
    writer.committed(first, "inc:4")
    await world.apply(second)
    await world.drop(_rows(("GA", 1, "r", "lsf a run 1", "2026-11-03T20:00:00Z")))
    assert await asyncio.to_thread(_held_rows, world) == 1
    third = await _named(writer, world, _rows(("GA", 3, "r", "lsf a run 3", "2026-11-03T22:00:00Z")), "inc:4")
    assert writer.noted == ()
    assert _units(third) == [("GA", 2, "r")]


# -- the takeover head: read once, held fixed -------------------------------------------------------------------------


async def test_a_scope_asked_while_the_writer_keeps_loading_another_becomes_ready(world: _World) -> None:
    """Flips if a scope is judged against the live head this writer keeps moving: with GA ready and loaded every
    round, each load advancing the head, and the copy always one commit behind the live head but past the head as it
    stood at takeover, CA must become ready (judged against a live head it never would: starved for ever)."""
    await world.apply(_rows(("GA", 1, "r", "lsf a run 1", "2026-11-03T20:00:00Z")))
    head = _Head("inc:5")
    writer = _writer(world, head)
    with world.at("inc:5") as copy:
        assert await writer.ready(copy, {"state:GA"}) == {"state:GA"}
    ready: frozenset[str] = frozenset()
    for round_ in range(1, 6):
        live, applied = 5 + 2 * round_, 5 + 2 * round_ - 1
        # this writer's own GA load committed at the live head; its copy applied the one before
        named = await _named(
            writer, world, _rows(("GA", 1 + round_, "r", "lsf a", "2026-11-03T21:00:00Z")), f"inc:{applied}"
        )
        writer.committed(named, f"inc:{live}")
        head.token = f"inc:{live}"
        with world.at(f"inc:{applied}") as copy:
            ready = await writer.ready(copy, {"state:GA", "state:CA"})
        if "state:CA" in ready:
            break
    assert ready == {"state:GA", "state:CA"}, "CA is ready once the copy is past the takeover head"
    assert _gauge("threetears_keep_units_scope_skipped", "state:CA") == 0
    assert _gauge("threetears_keep_units_copy_behind", "state:CA") == 0


async def test_the_takeover_head_is_read_once_across_many_rounds(world: _World) -> None:
    """Flips if the log's head is read again after the first round that had a scope waiting: the NATS read is once
    an object's life, however many rounds a scope waits."""
    await world.apply(_rows(("GA", 1, "r", "lsf a run 1", "2026-11-03T20:00:00Z")))
    head = _Head("inc:9")
    writer = _writer(world, head)
    for applied in range(3, 9):
        # the live head moves on every round; the first read (inc:9) is the takeover head
        if applied > 3:
            head.token = f"inc:{applied + 20}"
        with world.at(f"inc:{applied}") as copy:
            assert await writer.ready(copy, {"state:GA"}) == frozenset()
    with world.at("inc:9") as copy:
        assert await writer.ready(copy, {"state:GA", "state:CA"}) == {"state:GA", "state:CA"}
    assert head.reads == 1


async def test_a_copy_behind_the_takeover_head_is_skipped_and_the_gauge_says_how_far(world: _World) -> None:
    """Flips if a scope is ready while the copy's mark is short of the takeover head, or the gauge does not say the
    distance to that head."""
    await world.apply(_rows(("GA", 1, "r", "lsf a run 1", "2026-11-03T20:00:00Z")))
    head = _Head("inc:20")
    writer = _writer(world, head)
    with world.at("inc:14") as copy:
        assert await writer.ready(copy, {"state:GA"}) == frozenset()
    assert _gauge("threetears_keep_units_scope_skipped", "state:GA") == 1
    assert _gauge("threetears_keep_units_copy_behind", "state:GA") == 6
    head.token = "inc:40"
    with world.at("inc:17") as copy:
        assert await writer.ready(copy, {"state:GA"}) == frozenset()
    assert _gauge("threetears_keep_units_copy_behind", "state:GA") == 3, "the distance to the takeover head"


async def test_a_restored_log_reads_the_takeover_head_once_more(world: _World) -> None:
    """Flips if, after the copy's mark moves to a restored log's incarnation, the takeover head is not read again
    (once) under it, or is read again every round after."""
    await world.apply(_rows(("GA", 1, "r", "lsf a run 1", "2026-11-03T20:00:00Z")))
    head = _Head("inc:3")
    writer = _writer(world, head)
    with world.at("inc:3") as copy:
        assert await writer.ready(copy, {"state:GA"}) == {"state:GA"}
    assert head.reads == 1
    head.token = "new:4"
    with world.at("new:2") as copy:
        assert await writer.ready(copy, {"state:GA"}) == frozenset()
    assert head.reads == 2
    head.token = "new:9"
    with world.at("new:4") as copy:
        assert await writer.ready(copy, {"state:GA"}) == {"state:GA"}
    assert head.reads == 2


# -- a product's own decision: the same note, head and readiness over a decision the product hands in -----------------

#: a product's decision as reports' forecast table needs one: whole runs let go (the unit ``(state, run_id)``), a run
#: let go only when none of its races keeps it, decided from the copy's held units of each race (the held-units table
#: stands in for reports' runs index), the note and the write
_RUN = ("state", "run_id")
PRODUCT_SCHEMA = TableSchema(
    name=TABLE,
    primary_key=KEY,
    columns=list(COLUMNS),
    l1_eviction=TEST_L1_TABLE,
    delta_files=True,
    delta_state_scope=SCOPE,
)


def _whole_runs(deciding: Deciding) -> Decided:
    """the runs none of whose races keeps them once the write is written: each race's held units read by the race
    (its key prefix), the note overlaid; each run a race lets go read back by ``(state, run_id)`` to find its other
    races, which are read and decided too. A module function: a worker runs it, pickled by name."""
    plain, held_table = deciding.arguments
    rule = KeepNewestUnits.of(plain)
    units = held_units_of(rule, deciding.rows)
    groups = distinct_keys(units, rule.group)
    read = deciding.read(held_table, groups)
    held = read.rows.combine_chunks()
    held_rows, held_parts = read.counts.taken, read.counts.parts_mapped
    combined, noted, taken = deciding.overlay(held, "units", among=(groups, rule.group))
    gone = units_let_go(rule, combined, units)
    runs = distinct_keys(gone, _RUN)
    run_rows = run_parts = 0
    if runs.num_rows:
        found = deciding.read(deciding.table, runs)
        run_rows, run_parts = found.counts.taken, found.counts.parts_mapped
        theirs, _, _ = deciding.overlay(
            held_units_of(rule, found.rows.combine_chunks()).cast(held.schema), "units", among=(runs, _RUN)
        )
        mine = units.take(pa.array(rows_named(units, runs, _RUN), pa.int64()))
        every_unit = pa.concat_tables([theirs, mine.select(theirs.schema.names).cast(theirs.schema)])
        others = distinct_keys(every_unit, rule.group)
        others = others.take(rows_not_named(others, groups, rule.group))
        if others.num_rows:
            more = deciding.read(held_table, others)
            held_rows, held_parts = held_rows + more.counts.taken, held_parts + more.counts.parts_mapped
            every = pa.concat_tables([groups, others.cast(groups.schema)])
            combined, noted, taken = deciding.overlay(
                pa.concat_tables([held, more.rows.combine_chunks().cast(held.schema)]),
                "units",
                among=(every, rule.group),
            )
            gone = units_let_go(rule, combined, units)
        kept = every_unit.take(rows_not_named(every_unit, gone, rule.unit))
        runs = runs.take(rows_not_named(runs, distinct_keys(kept, _RUN), _RUN))
    return Decided(
        drops=runs,
        remembered={"units": units},
        counts=DropCounts(
            groups=groups.num_rows,
            held_rows_read=held_rows,
            held_parts_read=held_parts,
            unit_rows_read=run_rows,
            unit_parts_read=run_parts,
            noted_units=noted,
            removed_units=taken,
            units_named=runs.num_rows,
        ),
    )


WHOLE_RUNS = WriterDecision(
    job=_whole_runs, unit=_RUN, remembered={"units": HELD_SCHEMA}, arguments=(RULE.plain(), HELD)
)


def _deciding(world: _World, head: _Head) -> WriterDrops:
    return WriterDrops(PRODUCT_SCHEMA, pool=world.pool, head=head, decision=WHOLE_RUNS)


def _runs(named: NamedDrops) -> list[tuple[Any, ...]]:
    return sorted(tuple(prefix[column] for column in _RUN) for prefix in named.copy_only_prefixes)


def _races(run: int, time: str, *offices: str) -> pa.Table:
    """one run's rows of each race of ``offices`` in GA, model a, at ``time``."""
    return _rows(*[("GA", run, office, f"lsf a run {run}", time) for office in offices], geo=10 * run)


_A = _races(2, "2026-11-03T21:00:00Z", "r", "s")
_B = _races(3, "2026-11-03T22:00:00Z", "r", "s")


async def test_a_product_decision_names_whole_runs_and_remembers_the_write(world: _World) -> None:
    """Flips if a product's decision is not run (its drops are not its whole-run prefixes), its remembered tables are
    not handed back for the note, or a run another race still keeps is named."""
    await world.apply(_races(1, "2026-11-03T20:00:00Z", "r", "s"))
    writer = _deciding(world, _Head("inc:3"))
    named = await _named(writer, world, _A, "inc:3")
    assert _runs(named) == [("GA", 1)]
    assert list(named.copy_only_prefixes) == [{"state": "GA", "run_id": 1}]
    assert named.units is None and named.remembered["units"].schema == HELD_SCHEMA
    assert named.remembered["units"].num_rows == 2
    partial = await _named(writer, world, _races(2, "2026-11-03T21:00:00Z", "r"), "inc:3")
    assert _runs(partial) == [], "run 1 is still race s's newest: no whole run goes"


async def test_a_writer_one_commit_behind_names_what_a_caught_up_writer_names(world: _World) -> None:
    """Flips if a product's decision made while the writer's copy has not applied the writer's own last commit misses
    a run that commit wrote: the next write's run 3 lets run 2 go, and the behind writer must name it from its note
    exactly as a writer whose copy holds the commit does. Without the note (a writer that knows nothing of it) the gap
    shows: run 2 is never named."""
    await world.apply(_races(1, "2026-11-03T20:00:00Z", "r", "s"))
    behind = _deciding(world, _Head("inc:3"))
    first = await _named(behind, world, _A, "inc:3")
    assert _runs(first) == [("GA", 1)]
    behind.committed(first, "inc:4")
    named = await _named(behind, world, _B, "inc:3")
    assert named.counts.noted_units == 2
    gap = await _named(_deciding(world, _Head("inc:3")), world, _B, "inc:3")
    assert _runs(gap) == [("GA", 1)], "without the note the run the last commit wrote is missed"
    await world.apply(_A)
    await world.drop(_races(1, "2026-11-03T20:00:00Z", "r", "s"))
    caught_up = await _named(_deciding(world, _Head("inc:4")), world, _B, "inc:4")
    assert _runs(named) == _runs(caught_up) == [("GA", 2)]


async def test_a_product_decision_counts_this_writers_removal_until_the_copy_applies_it(world: _World) -> None:
    """Flips if a run this writer removed (``removed`` by its whole-run prefix), in a commit its copy has not applied,
    still counts for a product's decision: run 3 removed, run 2 written is its races' newest and run 1 goes; counted,
    run 2 would go as well."""
    await world.apply(pa.concat_tables([_races(1, "2026-11-03T20:00:00Z", "r", "s"), _B]))
    writer = _deciding(world, _Head("inc:3"))
    assert _runs(await _named(writer, world, _A, "inc:3")) == [("GA", 1), ("GA", 2)], "the gap"
    writer.removed("inc:4", prefixes=[{"state": "GA", "run_id": 3}])
    named = await _named(writer, world, _A, "inc:3")
    assert _runs(named) == [("GA", 1)]
    assert named.counts.removed_units == 2


def _noted_rows() -> float | None:
    return REGISTRY.get_sample_value("threetears_writer_drops_noted_rows", {"table": TABLE})


async def test_a_product_decisions_note_is_released_when_the_copys_mark_passes(world: _World) -> None:
    """Flips if a product's note keeps a commit once the copy's mark passes it and holds none of its scopes back,
    lets it go before, keeps more than the write's own remembered rows and drops, or its gauge does not say so."""
    await world.apply(_races(1, "2026-11-03T20:00:00Z", "r", "s"))
    writer = _deciding(world, _Head("inc:3"))
    first = await _named(writer, world, _A, "inc:3")
    writer.committed(first, "inc:4")
    assert _noted_rows() == 2 + 1, "the write's two held units and its one run let go: the write's, not the copy's"
    await world.apply(_A)
    await world.drop(_races(1, "2026-11-03T20:00:00Z", "r", "s"))
    held_back = await _named(writer, world, _B, "inc:4", held=frozenset({"state:GA"}))
    assert writer.noted == ("inc:4",)
    released = await _named(writer, world, _B, "inc:4")
    assert not writer.noted and _noted_rows() == 0
    assert _runs(held_back) == _runs(released) == [("GA", 2)]
    assert released.counts.noted_units == 0


async def test_a_product_decisions_takeover_skips_a_scope_until_its_copy_is_ready(world: _World) -> None:
    """Flips if a writer that just took the lease runs a product's decision for a state while its copy is behind the
    takeover head or holds the state back, or is not ready once the copy is at the head: then it names what the
    commits before it make lose their place."""
    ca = _rows(("CA", 1, "r", "lsf a run 1", "2026-11-03T20:00:00Z"), geo=90)
    await world.apply(pa.concat_tables([_races(1, "2026-11-03T20:00:00Z", "r", "s"), ca]))
    writer = _deciding(world, _Head("inc:4"))
    every = {"state:GA", "state:CA"}
    with world.at("inc:3") as copy:
        assert await writer.ready(copy, every) == frozenset()
        with pytest.raises(ScopeNotReadyError):
            await writer.name(_B, copy)
    await world.apply(_A)
    await world.drop(_races(1, "2026-11-03T20:00:00Z", "r", "s"))
    with world.at("inc:4", held=frozenset({"state:CA"})) as copy:
        assert await writer.ready(copy, every) == {"state:GA"}
        named = await writer.name(_B, copy)
    assert _runs(named) == [("GA", 2)]
    assert _gauge("threetears_keep_units_scope_skipped", "state:CA") == 1


async def test_a_product_decision_refuses_what_it_cannot_decide(world: _World) -> None:
    """Flips if a decision is taken for a table that declares its rule as data, or whose unit is not a leading slice
    of the key holding the scope column, whose job is no module function, or whose remembered name is no identifier;
    or a commit's remembered table of a name not declared is noted."""
    bad = (
        (TABLE_SCHEMA, WHOLE_RUNS),
        (PRODUCT_SCHEMA, replace(WHOLE_RUNS, unit=("run_id",))),
        (PRODUCT_SCHEMA, replace(WHOLE_RUNS, unit=("state", "office_key"))),
        (PRODUCT_SCHEMA, replace(WHOLE_RUNS, job=lambda deciding: _whole_runs(deciding))),
        (PRODUCT_SCHEMA, replace(WHOLE_RUNS, remembered={"held units": HELD_SCHEMA})),
    )
    for schema, decision in bad:
        with pytest.raises(ValueError):
            WriterDrops(schema, pool=world.pool, head=_Head("inc:3"), decision=decision)
    writer = _deciding(world, _Head("inc:3"))
    stray = NamedDrops((), None, None, None, frozenset(), DropCounts(), remembered={"other": HELD_SCHEMA.empty_table()})
    with pytest.raises(ValueError):
        writer.committed(stray, "inc:4")


#: a remembered table of one wide column: a decision's result as large as the test asks
_WIDE = pa.schema([("text", pa.string())])
#: each remembered row's text: 1,000 bytes
_WIDE_ROW = 1_000


def _wide(rows: int) -> pa.Table:
    return pa.table({"text": pa.array([f"{at:08d}".ljust(_WIDE_ROW, "x") for at in range(rows)], pa.string())})


def _remembers_wide(deciding: Deciding) -> Decided:
    """a decision naming nothing and remembering ``rows`` rows of 1,000 bytes (its one argument), counting the rows
    the note hands it back of earlier writes as its noted units. A module function: a worker runs it."""
    (rows,) = deciding.arguments
    noted = sum(table.num_rows for table in deciding.noted("wide"))
    return Decided(
        drops=pa.table({"state": pa.array([], pa.string()), "run_id": pa.array([], pa.int64())}),
        remembered={"wide": _wide(rows)},
        counts=DropCounts(noted_units=noted),
    )


#: past one 1 MiB piece: 1,500 rows of 1,000 bytes (about 1.5 MB, as reports' first LSF pull of a large state was
#: 1,147,872 bytes); stated at 4 MiB
_WIDE_ROWS = 1_500
WIDE = WriterDecision(
    job=_remembers_wide, unit=_RUN, remembered={"wide": _WIDE}, arguments=(_WIDE_ROWS,), most_bytes=4 << 20
)


async def test_a_decision_remembering_more_than_a_piece_grows_its_result_to_its_stated_bound(world: _World) -> None:
    """Flips if a decision's remembered table past one 1 MiB result piece fails the write (``ResultFileTooBigError``,
    reports' first LSF pull of a large state, 2026-12-09) when the decision states a bound it is within, is read back
    other than written, or is not handed back whole to the next decision from the note."""
    await world.apply(_races(1, "2026-11-03T20:00:00Z", "r", "s"))
    writer = WriterDrops(PRODUCT_SCHEMA, pool=world.pool, head=_Head("inc:3"), decision=WIDE)
    named = await _named(writer, world, _A, "inc:3")
    remembered = named.remembered["wide"]
    assert remembered.nbytes > 1 << 20, "past one piece"
    assert remembered.equals(_wide(_WIDE_ROWS))
    writer.committed(named, "inc:4")
    again = await _named(writer, world, _B, "inc:3")
    assert again.counts.noted_units == _WIDE_ROWS, "the noted table handed back whole"


async def test_a_decision_result_past_its_stated_bound_or_the_store_is_refused_saying_how_to_fix(world: _World) -> None:
    """Flips if a result table past the decision's stated bound (1 MiB unstated, as before) does not fail the write
    naming the bound, or a stated bound past a quarter of the pool's store (1 GiB here: 256 MiB) is not refused before
    the job runs with what to do about it."""
    await world.apply(_races(1, "2026-11-03T20:00:00Z", "r", "s"))
    unstated = replace(WIDE, most_bytes=WriterDecision(job=_remembers_wide, unit=_RUN, remembered={}).most_bytes)
    for decision in (unstated, replace(WIDE, arguments=(5_000,))):
        writer = WriterDrops(PRODUCT_SCHEMA, pool=world.pool, head=_Head("inc:3"), decision=decision)
        with pytest.raises(ResultFileTooBigError, match=r"states at most \d+ bytes a result table .*WriterDecision"):
            await _named(writer, world, _A, "inc:3")
    assert world.pool.max_bytes == 1 << 30
    past = replace(WIDE, most_bytes=(1 << 28) + 1)
    writer = WriterDrops(PRODUCT_SCHEMA, pool=world.pool, head=_Head("inc:3"), decision=past)
    jobs = world.pool.jobs
    with pytest.raises(ValueError, match=r"a quarter of its 1073741824\. To fix: remember less a write"):
        await _named(writer, world, _A, "inc:3")
    assert world.pool.jobs == jobs, "refused before the job runs"
    with pytest.raises(ValueError, match="positive"):
        WriterDrops(PRODUCT_SCHEMA, pool=world.pool, head=_Head("inc:3"), decision=replace(WIDE, most_bytes=0))


def _whole_runs_expected(kept: pa.Table, load: pa.Table) -> set[tuple[Any, ...]]:
    """the whole runs of S17 the rule (the fold's) lets go once ``load`` is written beside the kept night: runs none of
    whose units is kept. Blocking, CPU: off the loop."""
    state = kept.filter(pc.equal(kept["state"], "S17"))
    every = pa.concat_tables([state, load])
    kept_after = FoldedTable.of(TABLE_SCHEMA, scope=SCOPE).kept(every)

    def units(rows: pa.Table) -> set[tuple[Any, ...]]:
        return set(zip(*(rows[column].to_pylist() for column in RULE.unit), strict=True))

    kept_runs = {unit[:2] for unit in units(kept_after)}
    return {unit[:2] for unit in units(every)} - kept_runs


async def test_a_product_decision_beside_a_night_costs_the_change_not_the_table(world: _World) -> None:
    """Flips if a product's decision for a 5-row write reads more of the copy as the table grows: the same write
    beside its own state's rows alone and beside the night of 999,600 rows (51 states) reads exactly the same rows and
    parts, names the same runs (those the fold's rule lets go whole: none here, each run kept by a race), and its note
    keeps the write's rows alone."""
    kept = await asyncio.to_thread(_kept_night)
    state = kept.filter(pc.equal(kept["state"], "S17"))
    rest = kept.filter(pc.not_equal(kept["state"], "S17"))
    load = _rows(*[("S17", _RUNS, str(office), "lsf aaaa run 9", "2026-12-01T00:00:00Z") for office in range(5)])
    expected = await asyncio.to_thread(_whole_runs_expected, kept, load)
    await world.apply(state)
    alone = _deciding(world, _Head("inc:1"))
    with world.at("inc:1") as copy:
        assert await alone.ready(copy, {"state:S17"}) == {"state:S17"}
        small = await alone.name(load, copy)
    await world.apply(rest)
    night = _deciding(world, _Head("inc:2"))
    with world.at("inc:2") as copy:
        assert await night.ready(copy, {"state:S17"}) == {"state:S17"}
        large = await night.name(load, copy)
    assert set(_runs(large)) == set(_runs(small)) == expected
    assert large.counts == small.counts, "the work is the change's: the other 50 states add no row and no part"
    assert large.counts.groups == 5 and large.counts.held_parts_read >= 1
    # the races let older runs go, so each such run's rows are read back by (state, run_id) to find its other races;
    # each keeps a unit of it (every run of the night holds a unit of no time in some race), so no run goes whole
    assert large.counts.unit_rows_read > 0 and large.counts.unit_parts_read >= 1
    assert large.counts.held_rows_read + large.counts.unit_rows_read < state.num_rows, "never the state's rows whole"
    night.committed(large, "inc:3")
    assert _noted_rows() == large.remembered["units"].num_rows + len(expected), "the note holds the write's rows alone"


# -- a load committing in several requests is noted once ----------------------------------------------------------------

_RUN_1_RACES = _races(1, "2026-11-03T20:00:00Z", "r", "s")


async def test_a_load_committed_in_several_requests_is_noted_once(world: _World) -> None:
    """Flips if a load the store tells at each of its four requests' commits is kept, or handed to the next decision,
    once a request: the note holds the load's two remembered units and its one drop once (not four times), the next
    decision counts two noted units (not eight) and names what it named with the load noted at one token, and every
    request's token stays noted, so the copy must pass each. The backfill's memory kill (2026-12-09): 24 requests a
    load, 3,276,624 noted rows for a load remembering 136,526."""
    await world.apply(_RUN_1_RACES)
    writer = _deciding(world, _Head("inc:3"))
    first = await _named(writer, world, _A, "inc:3")
    for token in ("inc:4", "inc:5", "inc:6", "inc:7"):
        writer.committed(first, token)
    assert writer.noted == ("inc:4", "inc:5", "inc:6", "inc:7")
    assert _noted_rows() == 2 + 1, "the load's units and its drop, once"
    assert writer.remembering == {"state:GA"}
    named = await _named(writer, world, _B, "inc:3")
    assert named.counts.noted_units == 2
    assert _runs(named) == [("GA", 2)]
    # the built-in decision: the same, its one remembered table the load's held units
    built_in = _writer(world, _Head("inc:3"))
    loaded = await _named(built_in, world, _rows(("GA", 2, "r", "lsf a run 2", "2026-11-03T21:00:00Z")), "inc:3")
    for token in ("inc:4", "inc:5", "inc:6"):
        built_in.committed(loaded, token)
    after = await _named(built_in, world, _rows(("GA", 3, "r", "lsf a run 3", "2026-11-03T22:00:00Z")), "inc:3")
    assert after.counts.noted_units == 1
    assert _units(after) == [("GA", 2, "r")]


async def test_a_copy_applying_a_loads_requests_one_by_one_lets_each_go_and_decides_exactly(world: _World) -> None:
    """Flips if, while the copy applies a two-request load one request at a time, the note lets a request's token go
    before the copy passes it, keeps one it passed, or a decision made between differs from a caught-up writer's (run
    2 let go by run 3: every race of it newer); or if a writer restarted between the requests is ready before its copy
    holds the whole load. The load's rows: race r at its first request, race s and the drop of run 1 at its last."""
    await world.apply(_RUN_1_RACES)
    writer = _deciding(world, _Head("inc:3"))
    first = await _named(writer, world, _A, "inc:3")
    assert _runs(first) == [("GA", 1)]
    writer.committed(first, "inc:4")
    writer.committed(first, "inc:5")
    assert _runs(await _named(writer, world, _B, "inc:3")) == [("GA", 2)]
    await world.apply(_A.slice(0, 1))
    between = await _named(writer, world, _B, "inc:4")
    assert writer.noted == ("inc:5",), "the first request's token goes as the copy passes it; the load's stays"
    assert between.counts.noted_units == 2 and _runs(between) == [("GA", 2)]
    restarted = _deciding(world, _Head("inc:5"))
    with world.at("inc:4") as copy:
        assert await restarted.ready(copy, {"state:GA"}) == frozenset(), "a restart waits for the load's last request"
    await world.apply(_A.slice(1, 1))
    await world.drop(_RUN_1_RACES)
    applied = await _named(writer, world, _B, "inc:5")
    assert not writer.noted and not writer.remembering and _noted_rows() == 0
    assert applied.counts.noted_units == 0
    caught_up = await _named(restarted, world, _B, "inc:5")
    assert _runs(applied) == _runs(caught_up) == [("GA", 2)]


async def test_a_request_told_out_of_order_keeps_the_load_at_the_newest_token(world: _World) -> None:
    """Flips if a load's later request told before an earlier one (requests side by side) leaves the load at the
    earlier token, where the copy passing it would let the load go before the copy holds it; or if a load whose noted
    token the copy already passed is not noted whole again at a later request."""
    await world.apply(_RUN_1_RACES)
    writer = _deciding(world, _Head("inc:3"))
    first = await _named(writer, world, _A, "inc:3")
    writer.committed(first, "inc:5")
    writer.committed(first, "inc:4")
    assert _noted_rows() == 3
    await world.apply(_A.slice(0, 1))
    held = await _named(writer, world, _B, "inc:4")
    assert writer.noted == ("inc:5",) and held.counts.noted_units == 2
    again = _deciding(world, _Head("inc:4"))
    loaded = await _named(again, world, _A, "inc:4")
    again.committed(loaded, "inc:5")
    with world.at("inc:5") as copy:
        assert await again.ready(copy, {"state:GA"}) == {"state:GA"}
    assert not again.noted, "the copy passed the token holding the load"
    again.committed(loaded, "inc:6")
    assert again.noted == ("inc:6",) and _noted_rows() == 3, "a later request notes the load whole once more"


async def test_a_loads_removal_at_its_first_request_applies_before_its_rows_at_its_last(world: _World) -> None:
    """Flips if the load's own removal, noted at its first request's token, is dropped when the load moves to its
    last, or applies after the rows: a replaced run 2 written again outranks run 3 and stays held."""
    await world.apply(_rows(_RUN_1, _RUN_2))
    writer = _writer(world, _Head("inc:3"))
    replaced = await _named(writer, world, _rows(_RUN_2, geo=1), "inc:3")
    writer.committed(replaced, "inc:4")
    writer.removed("inc:4", prefixes=[{"state": "GA", "run_id": 2, "office_key": "r"}])
    writer.committed(replaced, "inc:5")
    named = await _named(writer, world, _rows(_RUN_3, geo=5), "inc:3")
    assert _units(named) == [("GA", 3, "r")]
    assert named.counts.noted_units == 1 and named.counts.removed_units == 1
    assert writer.noted == ("inc:4", "inc:5")


# -- the naming's wait for a worker, timed -----------------------------------------------------------------------------


def _held_until_unlocked(context: JobContext, path: str) -> None:
    """a pool job holding its worker until the test lets go of its exclusive lock on ``path`` (a blocking ``flock``:
    no clock, no poll)."""
    with open(path, "rb") as file:
        fcntl.flock(file, fcntl.LOCK_SH)


async def test_naming_drops_says_how_long_it_waited_for_a_worker_and_how_long_its_job_took(
    world: _World, tmp_path: Path
) -> None:
    """Flips if :class:`DropCounts` does not time the naming: its wait for a worker of the pool (the pool's one worker
    held by another job, let go only after the naming asked) at least the span the test held it after the ask, and its
    job's own seconds in the worker, above 0. Ordering, not a bound: the wait covers the hold however loaded the host.
    WHY (reports' dev replay, 2026-12-11): the forecast's naming waited 5-34 s an update for a shared worker, counted
    only, and no number said so."""
    await world.apply(_rows(_RUN_1))
    writer = _writer(world, _Head("inc:3"))
    lock = tmp_path / "held.lock"
    lock.write_bytes(b"")
    with open(lock, "rb") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        holder = asyncio.ensure_future(world.pool.run(_held_until_unlocked, str(lock), read=False))
        try:
            # one turn of the loop: the holder asks its turn and is given the pool's one worker
            await asyncio.sleep(0)
            with world.at("inc:3") as copy:
                assert await writer.ready(copy, {"state:GA"}) == {"state:GA"}
                asked = time.monotonic()
                naming = asyncio.ensure_future(writer.name(_rows(_RUN_2, geo=1), copy))
                # one turn: the naming asks its turn (nothing in name awaits before the pool's run) and waits for it
                await asyncio.sleep(0)
                assert world.pool.waiting["background"] == 1, "the naming waits behind the held worker"
                released = time.monotonic()
                fcntl.flock(held, fcntl.LOCK_UN)
                named = await naming
        finally:
            fcntl.flock(held, fcntl.LOCK_UN)
            await holder
    assert _units(named) == [("GA", 1, "r")]
    assert named.counts.waited_seconds >= released - asked > 0
    assert named.counts.job_seconds > 0
    # a naming with the worker free is timed too
    with world.at("inc:3") as copy:
        free = await writer.name(_rows(_RUN_3, geo=5), copy)
    assert free.counts.job_seconds > 0
