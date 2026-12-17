"""Quiet-time cleanup never cleans a withheld scope (``quiet_cleanup``'s "Never a withheld scope"; the owner's ruling of
2026-12-13, design A of ``design-dead-write-rows-stay-out``).

Why: a withheld scope's keys hold a dead write's version as their newest, which no reader counts. Cleanup takes each
key's newest version as live and removes the versions under it below the floor, so a dead version older than the log
window deleted the committed version every reader reads, and the key read as nothing.

The world is ``test_quiet_cleanup``'s (``quiet_cleanup_world``), run on an in-process DuckDB.
"""

from __future__ import annotations

from threetears.core.collections.schema_backed import TableSchema
from threetears.core.ddl.row_epoch import row_versions
from threetears.core.testing.l1_tables import TEST_L1_TABLE

from packages.core.tests.unit.collections.quiet_cleanup_world import (
    PROJECTIONS_COLUMNS,
    PROJECTIONS_KEY,
    PROJECTIONS_TABLE,
    RESULTS_COLUMNS,
    RESULTS_KEY,
    RESULTS_TABLE,
    SCOPE_COLUMN,
    at,
    open_world,
    result,
)

_RESULTS = TableSchema(
    name=RESULTS_TABLE,
    primary_key=RESULTS_KEY,
    columns=list(RESULTS_COLUMNS),
    row_epoch=row_versions(SCOPE_COLUMN),
    l1_eviction=TEST_L1_TABLE,
)

_PROJECTIONS = TableSchema(
    name=PROJECTIONS_TABLE,
    primary_key=PROJECTIONS_KEY,
    columns=list(PROJECTIONS_COLUMNS),
    row_epoch=row_versions(SCOPE_COLUMN),
    l1_eviction=TEST_L1_TABLE,
)


async def test_cleanup_leaves_a_withheld_scope_untouched_and_still_cleans_the_others() -> None:
    """Flips if a withheld scope's committed version is removed under a dead write's newer version below the floor, or
    if a withheld scope stops cleanup of every other scope."""
    world = open_world((_RESULTS, _PROJECTIONS))
    # NC: a committed version, then a dead write's version over it, both below the floor
    result(world.conn, ("o1", "a"), "NC", at(10))
    result(world.conn, ("o1", "a"), "NC", at(20))
    # VA: a superseded version and its newest, below the floor
    result(world.conn, ("o2", "a"), "VA", at(10))
    result(world.conn, ("o2", "a"), "VA", at(30))
    world.epochs.change(pending=frozenset({"state:NC"}), withheld=frozenset({"state:NC"}))
    swept = await world.cleanup(at(100)).clean()
    assert not swept.paused and swept.removed == 1
    held = world.rows("cl_results")
    assert {("o1", "a", at(10), False), ("o1", "a", at(20), False)} <= held, "NC untouched while withheld"
    assert ("o2", "a", at(10), False) not in held and ("o2", "a", at(30), False) in held, "VA cleaned"
    # once a write commits NC it is cleaned as any scope
    world.epochs.change(pending=frozenset(), withheld=frozenset())
    assert (await world.cleanup(at(100)).clean()).removed == 1
    assert ("o1", "a", at(10), False) not in world.rows("cl_results")
