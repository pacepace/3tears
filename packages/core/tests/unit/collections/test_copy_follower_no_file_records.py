"""a copy follower holding several records that name no file (an older writer's, mid-roll) on one table reaches
current by itself: a pass that takes one and leaves the rest asks for the next pass, and a pass that takes nothing
never asks for one.

Why (reports pod tests, 2026-12-08, ``diagnosis-schema-change-settle-reads-more``): a pass takes at most one such
record a table (taken alone, so its keys are heard in order with the files'), and the take's stop asked for no next
pass. A copy with two or more queued stayed one or more changes short until something outside woke it: the writer's
copy there held 2 of 3 runs, its checkpoint written that way. Public surface only: the copy's rows, ``status()``,
``poke`` and ``run``.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from pathlib import Path

from typing import Any

import pytest

pytest.importorskip("pyarrow")
pytest.importorskip("duckdb")

import packages.core.tests.unit.collections.pass_bound_world as pass_bound_world  # noqa: E402
from packages.core.tests.unit.collections.pass_bound_world import (  # noqa: E402
    NAMES,
    OPENED,
    VOTES,
    HereWorkers,
    Row,
    World,
    Scopes,
    geos,
)
from threetears.core.collections.complete_copy import Unsettled  # noqa: E402

#: how long a test waits before it calls the follower hung: a cap, never a bound on speed. A pass of these few rows
#: took 2.93 s on a busy runner, past the 3 s this was; what each test claims is the passes it counts.
_HUNG_S = 20


@pytest.fixture(autouse=True)
def _close_what_the_test_opened() -> Iterator[None]:
    yield
    while OPENED:
        OPENED.pop()()


@pytest.fixture(autouse=True)
def _volume(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("THREETEARS_DELTA_FILES_DIR", str(tmp_path))
    return tmp_path


def _older_write(world: World, rows: list[Row]) -> None:
    """a commit of ``rows`` to the tallies by a writer before delta files: L3 changed and a record naming no file."""
    world.l3.put(VOTES, rows)
    at = [NAMES.index(column) for column in world.keys[VOTES]]
    world.log.commit(VOTES, [[row[i] for i in at] for row in rows])
    world.lock.commit(*{f"state:{row[0]}" for row in rows})


class _WriteScopes(Scopes):
    """the writer's record, with a write in progress holding ``held`` while it is set."""

    def __init__(self) -> None:
        super().__init__()
        self.held: frozenset[str] | None = None

    async def settled(self) -> Any:
        if self.held is None:
            return await super().settled()
        return Unsettled("a long write", epochs=dict(self.epochs), pending=self.held, version=self.version)


class _Counted:
    """the follower's passes, counted, while it runs on its own (``run``): woken only by what it hears or asks."""

    def __init__(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
        self.n = 0
        catch_up = world.follower.catch_up

        async def counted() -> bool:
            self.n += 1
            return await catch_up()

        monkeypatch.setattr(world.follower, "catch_up", counted)


async def test_several_records_naming_no_file_on_one_table_reach_current_with_no_outside_wake(
    _volume: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a pass that takes one record naming no file and leaves others of the table does not ask for the next
    pass: one outside wake (the writer's stamp moved) must bring the copy equal to L3, one pass a record at most, with
    nothing left pending; and then nothing asks again."""
    world = World(_volume, workers=HereWorkers())
    await world.started([])
    for at, state in enumerate(("AK", "IL", "TX")):
        _older_write(world, geos(state, 100 * (at + 1), 4, 10))
    passes = _Counted(world, monkeypatch)
    running = asyncio.create_task(world.follower.run())
    try:
        world.follower.poke()
        try:
            async with asyncio.timeout(_HUNG_S):
                while not world.same(VOTES) or world.follower.status().pending:
                    await asyncio.sleep(0.01)
        except TimeoutError:
            raise AssertionError(
                f"not current with no outside wake after {passes.n} passes: copy {len(world.copy(VOTES))} rows of "
                f"{len(world.l3.held(VOTES))}, {world.follower.status()}"
            ) from None
        assert passes.n <= 3, f"{passes.n} passes for 3 records"
        done = passes.n
        # a pass asking for itself again runs within milliseconds; none may come once current
        await asyncio.sleep(0.5)
        assert passes.n == done, f"{passes.n - done} passes after the copy was current"
        assert world.follower.status().failures == 0, world.follower.status()
    finally:
        running.cancel()
        with pytest.raises(asyncio.CancelledError):
            await running


async def test_a_pass_that_takes_nothing_and_leaves_records_behind_does_not_ask_for_the_next(
    _volume: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a pass that takes nothing asks for the next pass itself because changes of the table are left behind a
    record naming no file: the next would be this one again (local run 18, 2026-12-08,
    ``diagnosis-copy-spins-past-bound-run18``). A write in progress holds AK and IL while AK's change (its file then
    lost) and IL's record naming no file are heard, so both stay held by name. The write ends (one wake, the stamp
    moved): that pass hears nothing new, its take stops at the lost file (the table waits for it, decision 29) before
    the record naming no file, and takes nothing. One wake, one pass."""
    monkeypatch.setattr(pass_bound_world, "Scopes", _WriteScopes)
    world = World(_volume, workers=HereWorkers())
    await world.started([])
    lock = world.lock
    assert isinstance(lock, _WriteScopes)
    lock.held = frozenset({"state:AK", "state:IL"})
    world.write(VOTES, geos("AK", 100, 4, 10))
    gone = _volume / str(world.log.records[(VOTES, f"inc:{world.log.count[VOTES]}")].delta_file)
    _older_write(world, geos("IL", 200, 4, 10))
    await world.follower.catch_up()
    await world.follower.catch_up()
    assert world.follower.status().held_files == {VOTES: 2}, world.follower.status()
    gone.unlink()
    lock.held = None
    lock.commit("state:AK", "state:IL")
    passes = _Counted(world, monkeypatch)
    running = asyncio.create_task(world.follower.run())
    try:
        world.follower.poke()
        async with asyncio.timeout(_HUNG_S):
            while passes.n == 0 or not world.follower.status().waiting_for_file:
                await asyncio.sleep(0.01)
        # a pass asking for itself again runs within milliseconds; none may come
        await asyncio.sleep(0.5)
        assert passes.n == 1, f"{passes.n} passes for one wake: a pass that took nothing asked for the next"
        assert world.copy(VOTES) == [], "a change was applied past a lost file"
        assert world.follower.status().held_files == {VOTES: 2}, world.follower.status()
        assert world.follower.status().failures == 0, world.follower.status()
    finally:
        running.cancel()
        with pytest.raises(asyncio.CancelledError):
            await running
