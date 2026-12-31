"""a copy follower's pass past its bound (``PASS_STAGE_KEYS``) takes whole states across every table: one load of a
state is in every table after a pass, or in none, and the copy's label, its status and what its listeners are told
never say a state is current while any table still holds a change of it in a file.

Why (2026-12-07, ``diagnosis-pass-bound-splits-a-state-across-tables``): a pass took the changes held by file name file
by file, oldest first, table by table, until its bound was used. One IL load's 3 keys in a table whose key names the
state applied while the same load's 3 keys in a table keyed without its state stayed in their file, and the copy was
labelled current to that load, so a reader (the reports' compare, which reads a state's live and geography rows once
its epoch is reached) read one load in one table and not the other. The contract this pins, with the bound made small:

- a state's changes are taken in every table in one pass, or left in every table (a state past the bound alone is
  staged a slice a pass and applied once, whole), whether each table's key names the state or only its rows do;
- every state left held is held back in the label, the status and what listeners are told;
- the states of a change held of a table keyed without its state are looked up only when the backlog is past the
  bound, each file once however many passes it takes, from its state column alone, and kept as states and a count,
  never as keys. Public surface only: the copy's rows, ``stamp``, ``status()``, ``on_change``, the files read and the
  process's memory report.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from prometheus_client import REGISTRY

pytest.importorskip("pyarrow")
pytest.importorskip("duckdb")

import threetears.core.collections.copy_follower as copy_follower  # noqa: E402
import threetears.core.collections.copy_key_work as copy_key_work  # noqa: E402
from packages.core.tests.unit.collections.pass_bound_world import (  # noqa: E402
    KEYS,
    NAMES,
    NOTES,
    OPENED,
    SNAPS,
    TYPES,
    VOTES,
    HereWorkers,
    World,
    geos,
)
from threetears.core.collections.copy_follower import PartialStamp  # noqa: E402
from threetears.core.collections.delta_files import (  # noqa: E402
    TableDelta,
    read_delta_file_key_scopes,
    read_delta_file_states,
    write_delta_file,
)
from threetears.core.process_memory import MemoryReporter  # noqa: E402

#: a second table keyed by state and geo: its key names its state, as the tallies'
_COUNTS = "counts"

#: the copy follower's holders of keys heard as Arrow, as the process's memory report names them
_KEY_HOLDERS = (
    "copy_follower.heard",
    "copy_follower.put_back",
    "copy_follower.write_parked",
    "copy_follower.light_parked",
    "copy_follower.after_files",
)


@pytest.fixture(autouse=True)
def _close_what_the_test_opened() -> Iterator[None]:
    yield
    while OPENED:
        OPENED.pop()()


@pytest.fixture(autouse=True)
def _volume(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("THREETEARS_DELTA_FILES_DIR", str(tmp_path))
    return tmp_path


class _Reads:
    """each delta file read, by name: for its state column alone, and for its key and state columns."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.states: list[str] = []
        self.key_states: list[str] = []

        def states(path: Path, **kwargs: Any) -> Any:
            self.states.append(Path(path).name)
            return read_delta_file_states(path, **kwargs)

        def key_states(path: Path, **kwargs: Any) -> Any:
            self.key_states.append(Path(path).name)
            return read_delta_file_key_scopes(path, **kwargs)

        monkeypatch.setattr(copy_key_work, "read_delta_file_states", states)
        monkeypatch.setattr(copy_key_work, "read_delta_file_key_scopes", key_states)

    @property
    def every(self) -> list[str]:
        return [*self.states, *self.key_states]


def _one_load(
    world: World,
    state: str,
    rows_by_table: dict[str, list[tuple[str, int, int]]],
    keys: dict[str, tuple[str, ...]] = KEYS,
) -> int:
    """one committed load of ``state`` over several tables (each keyed as ``keys`` says): each table's rows in L3,
    its delta file saved and its change record written, then ONE commit of the writer's stamp for the state (one
    version)."""
    for table, rows in rows_by_table.items():
        world.l3.put(table, rows)
        world.writes += 1
        delta = TableDelta(name=table, types=TYPES, key=keys[table])
        delta.rows([dict(zip(NAMES, row, strict=True)) for row in rows], list(NAMES))
        delta_file = write_delta_file(world.volume, delta, f"w{world.writes}")
        at = [NAMES.index(column) for column in keys[table]]
        world.log.commit(table, [[row[i] for i in at] for row in rows], delta_file=delta_file)
    world.lock.commit(f"state:{state}")
    return world.lock.version


def _said(world: World, state: str) -> dict[str, Any]:
    """what the copy says of ``state``: its label's epoch for it, the states the label holds back, and the status."""
    stamp = world.follower.stamp
    status = world.follower.status()
    return {
        "epoch": dict(getattr(stamp, "epochs", {}) or {}).get(f"state:{state}"),
        "stamp_held": sorted(getattr(stamp, "held", ()) or ()),
        "detail": status.detail,
        "pending": dict(status.pending),
        "held_files": dict(status.held_files),
    }


def _told_epochs(told: list[Any], state: str) -> list[Any]:
    return [dict(getattr(stamp, "epochs", {}) or {}).get(f"state:{state}") for stamp in told]


async def _one_load_over_two_tables(
    world: World, tables: tuple[str, str], keys: dict[str, tuple[str, ...]] = KEYS
) -> None:
    """IL's one load writes 3 keys to each of ``tables``, against a bound of 5: after every pass both tables are at
    the same load of IL, and while either is not at it nothing says IL is current at it."""
    await world.started([])
    told: list[Any] = []
    world.follower.on_change(told.append)
    new = {tables[0]: geos("IL", 100, 3, 10), tables[1]: geos("IL", 400, 3, 10)}
    version = _one_load(world, "IL", new, keys)

    seen: list[dict[str, Any]] = []
    for _ in range(6):
        await world.follower.catch_up()
        assert world.follower.status().failures == 0, world.follower.status()
        applied = [world.copy(table) == sorted(new[table]) for table in tables]
        said = {"applied": applied, **_said(world, "IL"), "told": _told_epochs(told, "IL")}
        seen.append(said)
        assert applied[0] == applied[1], f"IL's one load split across {tables} after pass {len(seen)}: {seen}"
        if not all(applied):
            assert said["epoch"] != version, f"labelled current to IL's load with none of it applied: {seen}"
            assert said["detail"] != "current", f"said current with IL's load not applied: {seen}"
            assert version not in said["told"], f"listeners told IL's load with none of it applied: {seen}"
        elif world.same():
            break
    assert world.same(), seen
    assert world.follower.stamp.epochs.get("state:IL") == version
    assert sum(world.l3.statements.values()) == 0, world.l3.statements


async def test_one_load_of_a_state_is_in_every_table_or_in_none_after_each_pass(
    _volume: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a pass past its bound applies one load of a state in one table and leaves its change in another's
    file: IL's one load writes 3 keys to the tallies (key names the state) and 3 to the snapshots (state in its rows
    only), bound 5. A pass took the tallies' file (3) and left the snapshots' (3 > 2 left), and labelled the copy
    current to the load, its listeners told so. Each delta file is read for its states at most once, and L3 never."""
    monkeypatch.setattr(copy_follower, "PASS_STAGE_KEYS", 5)
    reads = _Reads(monkeypatch)
    await _one_load_over_two_tables(World(_volume, workers=HereWorkers()), (VOTES, SNAPS))
    assert len(reads.every) == len(set(reads.every)), f"a file read again for its states: {reads.every}"


async def test_one_load_over_two_tables_that_name_the_state_is_in_both_or_in_neither(
    _volume: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a pass past its bound applies one load of a state in one table whose key names it and leaves the
    same load in another such table's file: IL's 3 keys in the tallies and 3 in the counts, bound 5. The label held IL
    back, but the copy's version held IL's new rows in the tallies under IL's old epoch. Settles the diagnosis's guess:
    the split happened for two tables naming the state too."""
    monkeypatch.setattr(copy_follower, "PASS_STAGE_KEYS", 5)
    keys = {**KEYS, _COUNTS: ("state", "geo_id")}
    world = World(
        _volume,
        workers=HereWorkers(),
        tables=(VOTES, _COUNTS, SNAPS, NOTES),
        opted=(VOTES, _COUNTS, SNAPS),
        keys=keys,
    )
    await _one_load_over_two_tables(world, (VOTES, _COUNTS), keys)


async def test_a_backlog_that_fits_the_bound_reads_no_file_for_its_states(
    _volume: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a pass whose changes held all fit its bound looks up their states: IL's load of 2 keys in the tallies
    and 2 in the snapshots, and TX's 2 in the snapshots, against a bound of 10. One pass applies all of it, and no
    file is read for its states (the take's own read of each file's keys is the only one, as before)."""
    monkeypatch.setattr(copy_follower, "PASS_STAGE_KEYS", 10)
    reads = _Reads(monkeypatch)
    world = World(_volume, workers=HereWorkers())
    await world.started([])
    _one_load(world, "IL", {VOTES: geos("IL", 100, 2, 10), SNAPS: geos("IL", 400, 2, 10)})
    world.write(SNAPS, geos("TX", 500, 2, 10))

    passes = await world.passes()

    assert passes == 1, f"{passes} passes"
    assert reads.every == [], f"files read for their states with the backlog within the bound: {reads.every}"
    assert world.follower.status().detail == "current"
    assert sum(world.l3.statements.values()) == 0, world.l3.statements


async def test_a_backlog_past_the_bound_reads_each_file_for_its_states_once_and_holds_back_what_it_leaves(
    _volume: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a change held of a table keyed without its state is left in its file with its state not held back, or
    its file is read for its states more than once: IL, TX and VA loads of 4 keys each in the snapshots, bound 5. The
    first pass looks up all three files' states (once each), applies IL, and holds TX and VA back in the label, the
    status and what listeners are told; the later passes read no file again for them."""
    monkeypatch.setattr(copy_follower, "PASS_STAGE_KEYS", 5)
    reads = _Reads(monkeypatch)
    world = World(_volume, workers=HereWorkers())
    await world.started([])
    told: list[Any] = []
    world.follower.on_change(told.append)
    versions = {}
    for at, state in enumerate(("IL", "TX", "VA")):
        world.write(SNAPS, geos(state, 100 * (at + 1), 4, 10))
        versions[state] = world.lock.version

    await world.follower.catch_up()

    first = world.follower.stamp
    assert isinstance(first, PartialStamp), first
    assert {"state:TX", "state:VA"} <= set(first.held), first
    assert first.epochs.get("state:TX") != versions["TX"] and first.epochs.get("state:VA") != versions["VA"], first
    assert world.follower.status().detail != "current"
    assert versions["TX"] not in _told_epochs(told, "TX") and versions["VA"] not in _told_epochs(told, "VA"), told
    assert len(reads.states) == len(set(reads.states)) == 3, f"each file looked up once: {reads.states}"

    passes = await world.passes()

    assert passes >= 2, f"{passes} more passes"
    assert len(reads.every) == len(set(reads.every)) == 3, f"each file read for its states once: {reads.every}"
    assert world.follower.status().detail == "current"
    assert sum(world.l3.statements.values()) == 0, world.l3.statements


def _report_holders() -> dict[str, Any]:
    reporter = MemoryReporter("serving", read=lambda path: "", heap=lambda: None)
    return dict(reporter.report().holders)


async def _key_bytes() -> int:
    """the bytes the process's copy followers keep alive as keys heard, as the memory report measures them."""
    holders = await asyncio.to_thread(_report_holders)
    return sum((holders[name].nbytes or 0) if name in holders else 0 for name in _KEY_HOLDERS)


async def test_a_change_left_in_its_file_is_held_as_its_states_and_a_count_never_its_keys(
    _volume: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a change a pass past its bound leaves in its file is held without its states (so its state is not held
    back), or as its keys: TX and VA loads of 4 keys each in the snapshots, left in their files while IL applies,
    bound 5. Each is held as one entry, its keys counted (the status's held files, held file keys and pending), its
    states held back in the label, and no key of it is held in memory."""
    monkeypatch.setattr(copy_follower, "PASS_STAGE_KEYS", 5)
    since = await _key_bytes()
    world = World(_volume, workers=HereWorkers())
    await world.started([])
    for at, state in enumerate(("IL", "TX", "VA")):
        world.write(SNAPS, geos(state, 100 * (at + 1), 4, 10))

    await world.follower.catch_up()

    status = world.follower.status()
    assert dict(status.held_files) == {SNAPS: 2}, status
    assert dict(status.held_file_keys) == {SNAPS: 8}, status
    assert dict(status.pending) == {SNAPS: 8}, status
    stamp = world.follower.stamp
    assert isinstance(stamp, PartialStamp) and {"state:TX", "state:VA"} <= set(stamp.held), stamp
    assert await _key_bytes() <= since, "a key of a change left in its file was held in memory"
    assert world.copy(SNAPS) == sorted(geos("IL", 100, 4, 10))
    assert sum(world.l3.statements.values()) == 0, world.l3.statements


async def test_a_state_held_back_as_keys_with_a_newer_change_in_its_file_is_taken_never_spun_on(
    _volume: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a pass past its bound stages nothing, publishes an empty change and pokes the next pass, which does the
    same, for ever: the shape of local run 18 (2026-12-08, ``diagnosis-copy-spins-past-bound-run18``), where 337,116
    keys were taken and put back and 51 states held back every pass, about twice a second, with nothing applied.

    One snapshots change writes IL's 4 keys and TX's 4 (one file, both states), bound 5. The first pass takes the file
    whole and applies IL; TX's 4 keys stay heard, held back for the bound. Then TX's next load (4 keys) is held in its
    file. The keys heard used the room, so the pass took no file and held TX back as a state left in a file, and the
    same pass's split skipped TX's keys heard as a state left in a file: no state could be taken, ever. A pass must take
    TX whole (its keys heard and its file), and every version the copy publishes must hold rows."""
    monkeypatch.setattr(copy_follower, "PASS_STAGE_KEYS", 5)
    world = World(_volume, workers=HereWorkers())
    await world.started([])
    world.counted(monkeypatch)
    world.write(SNAPS, [*geos("IL", 100, 4, 10), *geos("TX", 200, 4, 10)])

    await world.follower.catch_up()

    assert world.copy(SNAPS) == sorted(geos("IL", 100, 4, 10)), "the first pass applies IL alone"
    assert dict(world.follower.status().pending) == {SNAPS: 4}, world.follower.status()
    world.write(SNAPS, geos("TX", 200, 4, 50))

    # each pass's rows staged and the copy's applies, after it: a pass that staged nothing applies nothing
    seen: list[tuple[int, int]] = []

    def staged_and_applied() -> None:
        seen.append((world.staged_now, world.follower.status().applied))

    applied = world.follower.status().applied
    await world.passes(most=6, between=staged_and_applied)

    assert world.copy(SNAPS) == sorted([*geos("IL", 100, 4, 10), *geos("TX", 200, 4, 50)])
    for staged, now in seen:
        assert staged or now == applied, f"a pass staged nothing and still applied a change: {seen}"
        applied = now
    assert sum(world.l3.statements.values()) == 0, world.l3.statements


async def test_a_pass_past_the_bound_that_stages_nothing_publishes_nothing_and_asks_again_only_for_a_change(
    _volume: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Flips if a pass that holds states back for the bound and stages nothing publishes a change, raises the mark, says
    those states are held by a write, goes unwarned, or asks for passes that change nothing: any way of reaching it then
    spins, an empty change twice a second, as local run 18 did (2026-12-08, ``diagnosis-copy-spins-past-bound-run18``).
    Also flips if it waits when it changed what the next pass plans from: the state behind it is then stranded.

    TX is held back as keys heard in the snapshots with a newer change in its file, as in the run. The one state the
    first pass takes is AK, whose tallies file left the volume: the tallies wait for it (decision 29) and nothing is
    staged. That pass publishes nothing, warns and counts once, and says TX is left for the bound. It began a wait, so
    the next pass comes by itself and plans without the waiting tallies: TX is taken (a slice a pass, past the bound
    alone) and applied. Then nothing asks again."""
    monkeypatch.setattr(copy_follower, "PASS_STAGE_KEYS", 5)
    world = World(_volume, workers=HereWorkers())
    await world.started([])
    world.write(SNAPS, [*geos("IL", 100, 4, 10), *geos("TX", 200, 4, 10)])
    await world.follower.catch_up()
    assert world.copy(SNAPS) == sorted(geos("IL", 100, 4, 10)), "the first pass applies IL alone"
    world.write(VOTES, geos("AK", 300, 4, 10))
    gone = _volume / str(world.log.records[(VOTES, f"inc:{world.log.count[VOTES]}")].delta_file)
    world.write(SNAPS, geos("TX", 200, 4, 50))
    gone.unlink()
    applies: list[int | None] = []
    apply_staged = world.published.apply_staged

    async def counted_apply(changes: Any, *, mark: int | None = None) -> int:
        applies.append(mark)
        return await apply_staged(changes, mark=mark)

    monkeypatch.setattr(world.published, "apply_staged", counted_apply)
    applied = world.follower.status().applied
    stamp = world.follower.stamp
    counted = REGISTRY.get_sample_value("copy_follower_bound_passes_staged_nothing_total") or 0.0
    caplog.set_level(logging.WARNING, logger=copy_follower.log.name)

    await world.follower.catch_up()

    assert applies == [], f"a pass that staged nothing applied a change: marks {applies}"
    assert world.follower.status().applied == applied, world.follower.status()
    assert world.follower.stamp.epochs == stamp.epochs, (stamp, world.follower.stamp)
    detail = world.follower.status().detail
    assert "1 left for the next pass (backlog bound)" in detail, detail
    assert "held by a write" not in detail, detail
    warned = [r for r in caplog.records if r.levelno == logging.WARNING and "staged nothing" in r.getMessage()]
    assert len(warned) == 1, [r.getMessage() for r in caplog.records]
    assert REGISTRY.get_sample_value("copy_follower_bound_passes_staged_nothing_total") == counted + 1

    passes = {"n": 0}
    catch_up = world.follower.catch_up

    async def counted_pass() -> bool:
        passes["n"] += 1
        return await catch_up()

    monkeypatch.setattr(world.follower, "catch_up", counted_pass)
    running = asyncio.create_task(world.follower.run())
    try:
        async with asyncio.timeout(10):
            while world.copy(SNAPS) != world.l3.held(SNAPS):
                await asyncio.sleep(0.01)
        done = passes["n"]
        # a pass asking for itself again runs within milliseconds; none may come
        await asyncio.sleep(0.5)
        assert passes["n"] == done, f"{passes['n'] - done} passes after the one that applied TX's load"
        assert world.follower.status().failures == 0, world.follower.status()
        assert REGISTRY.get_sample_value("copy_follower_bound_passes_staged_nothing_total") == counted + 1
    finally:
        running.cancel()
        with pytest.raises(asyncio.CancelledError):
            await running


async def test_a_state_left_in_its_file_keeps_its_keys_heard_untaken_never_read_and_put_back(
    _volume: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Flips if the keys heard of a state the pass leaves in its file for the bound are taken, their rows read and put
    back, pass after pass: local run 18 (2026-12-08, ``diagnosis-copy-spins-past-bound-run18``) read 337,116 such keys
    a pass. TX's 4 keys are heard in the snapshots (a table whose state is only in its rows) and its newer change is in
    a file; AK's change is the one the pass takes, bound 5. TX is left for the bound, so the pass takes AK's 4 keys
    alone: TX's stay heard, untaken, as a state held back for the bound always has."""
    monkeypatch.setattr(copy_follower, "PASS_STAGE_KEYS", 5)
    world = World(_volume, workers=HereWorkers())
    await world.started([])
    world.write(SNAPS, [*geos("IL", 100, 4, 10), *geos("TX", 200, 4, 10)])
    await world.follower.catch_up()
    assert world.copy(SNAPS) == sorted(geos("IL", 100, 4, 10)), "the first pass applies IL alone"
    world.write(VOTES, geos("AK", 300, 4, 10))
    world.write(SNAPS, geos("TX", 200, 4, 50))
    # the lines of the pass below alone, whatever level the process's logging was at before it
    caplog.clear()
    caplog.set_level(logging.INFO, logger=copy_follower.log.name)

    await world.follower.catch_up()

    assert world.copy(VOTES) == sorted(geos("AK", 300, 4, 10)), "the pass applies AK"
    lines = [r for r in caplog.records if r.getMessage() == "copy follower pass applied"]
    taken = [getattr(r, "extra_data", {}).get("taken", {}).get("keys") for r in lines]
    assert taken == [4], f"keys taken by the pass, AK's 4 alone: {taken}"
    passes = await world.passes()
    assert passes <= 3, f"{passes} passes"
    assert sum(world.l3.statements.values()) == 0, world.l3.statements
