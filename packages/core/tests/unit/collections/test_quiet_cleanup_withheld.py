"""Quiet-time cleanup never cleans a withheld scope (``quiet_cleanup``'s "Never a withheld scope"; the owner's ruling of
2026-12-13, design A of ``design-dead-write-rows-stay-out``).

Why: a withheld scope's keys hold a dead write's version as their newest, which no reader counts. Cleanup takes each
key's newest version as live and removes the versions under it below the floor, so a dead version older than the log
window deleted the committed version every reader reads, and the key read as nothing.

The world reuses ``test_quiet_cleanup``'s tables, run on an in-process DuckDB.
"""

from __future__ import annotations

from typing import cast

import duckdb

from threetears.core.collections.quiet_cleanup import LoadGate
from threetears.core.collections.scope_epochs import ScopeEpochs

from packages.core.tests.unit.collections.test_quiet_cleanup import _DDL, _Epochs, _Spy, _World, _at, _result


def _world() -> _World:
    conn = duckdb.connect()
    for statement in _DDL.split(";"):
        if statement.strip():
            conn.execute("\n".join(line for line in statement.splitlines() if not line.startswith("--")))
    epochs = _Epochs(("NC", "VA"))
    return _World(conn, _Spy(conn), epochs, LoadGate(cast(ScopeEpochs, epochs)))


async def test_cleanup_leaves_a_withheld_scope_untouched_and_still_cleans_the_others() -> None:
    """Flips if a withheld scope's committed version is removed under a dead write's newer version below the floor, or
    if a withheld scope stops cleanup of every other scope."""
    world = _world()
    # NC: a committed version, then a dead write's version over it, both below the floor
    _result(world.conn, ("o1", "a"), "NC", _at(10))
    _result(world.conn, ("o1", "a"), "NC", _at(20))
    # VA: a superseded version and its newest, below the floor
    _result(world.conn, ("o2", "a"), "VA", _at(10))
    _result(world.conn, ("o2", "a"), "VA", _at(30))
    world.epochs.change(pending=frozenset({"state:NC"}), withheld=frozenset({"state:NC"}))
    swept = await world.cleanup(_at(100)).clean()
    assert not swept.paused and swept.removed == 1
    held = world.rows("cl_results")
    assert {("o1", "a", _at(10), False), ("o1", "a", _at(20), False)} <= held, "NC untouched while withheld"
    assert ("o2", "a", _at(10), False) not in held and ("o2", "a", _at(30), False) in held, "VA cleaned"
    # once a write commits NC it is cleaned as any scope
    world.epochs.change(pending=frozenset(), withheld=frozenset())
    assert (await world.cleanup(_at(100)).clean()).removed == 1
    assert ("o1", "a", _at(10), False) not in world.rows("cl_results")
