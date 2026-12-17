"""a copy follower's pass bound (``PASS_STAGE_KEYS``) counts every table's keys heard, not only those whose key names
their state.

Why (local start, 2026-12-06): the bound counted only tables whose key names the state, so the reports' tables keyed by
race alone (their state only in their rows) were passed over; one pass took 1,824,868 keys against 250,000 and staged
1.44M rows at once, and the serving process reached 4.96 GiB. The contract this pins, with the bound made small:

- a table whose state is only in its rows is taken a few whole states a pass, each key's state read off its epoch's
  delta file; the rest stay heard for the next passes, every key applied once, and the copy ends equal to L3 with no
  L3 read;
- a state larger than the bound alone is staged a slice a pass and applied once, whole: readers see it wholly old,
  then wholly new;
- the bound is over the sum of every table's keys: a table whose key names its state, one whose state is in its rows,
  and one of no scope (taken whole, its keys counted first); the pass's log line names the states it held back.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("pyarrow")
pytest.importorskip("duckdb")

import threetears.core.collections.copy_follower as copy_follower  # noqa: E402
import threetears.core.collections.copy_key_work as copy_key_work  # noqa: E402
from packages.core.tests.unit.collections.pass_bound_world import (  # noqa: E402
    NOTES,
    OPENED,
    SNAPS,
    VOTES,
    HereWorkers,
    World,
    geos,
)
from threetears.core.collections.delta_files import read_delta_file_key_scopes  # noqa: E402


@pytest.fixture(autouse=True)
def _close_what_the_test_opened() -> Iterator[None]:
    yield
    while OPENED:
        OPENED.pop()()


@pytest.fixture(autouse=True)
def _volume(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """the shared volume the delta files are saved on and read off."""
    monkeypatch.setenv("THREETEARS_DELTA_FILES_DIR", str(tmp_path))
    return tmp_path


async def test_a_table_whose_state_is_only_in_its_rows_is_taken_a_few_states_a_pass(
    _volume: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a pass takes every key heard of a table whose key does not name its state, past the bound: 12 keys of
    three states against a bound of 5 were one pass. Each pass takes whole states up to the bound (a state of 4 keys a
    pass), the others stay heard for the next; every key is staged once, and the copy ends equal to L3 with no L3
    read of the table."""
    monkeypatch.setattr(copy_follower, "PASS_STAGE_KEYS", 5)
    world = World(_volume)
    await world.started([])
    world.counted(monkeypatch)
    for at, state in enumerate(("IL", "TX", "VA")):
        world.write(SNAPS, geos(state, 100 * (at + 1), 4, 10))

    passes = await world.passes()

    assert world.peak <= 5, f"{world.peak} rows staged in one pass; the bound is 5"
    assert passes >= 3, f"a state a pass: {passes} passes"
    assert world.staged[SNAPS] == 12, f"each key staged once: {world.staged}"
    assert world.l3.statements[SNAPS] == 0


async def test_a_state_past_the_bound_alone_is_staged_in_slices_and_applied_once_whole(
    _volume: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if one state of a table whose key does not name it, larger than the bound alone, is staged in one pass
    (12 keys against 5), or if readers see it partly applied. The rule, as for a table whose key names its state: the
    first state is staged a slice of the bound a pass, kept beside the copy, and applied in one change once every key
    of it is staged."""
    monkeypatch.setattr(copy_follower, "PASS_STAGE_KEYS", 5)
    world = World(_volume)
    old = geos("VA", 100, 12, 10)
    await world.started(old)
    world.counted(monkeypatch)
    new = geos("VA", 100, 12, 500)
    world.write(SNAPS, new)
    seen: list[str] = []

    def judged() -> None:
        rows = world.copy(SNAPS)
        seen.append("old" if rows == sorted(old) else "new" if rows == sorted(new) else f"mixed: {rows}")

    passes = await world.passes(between=judged)

    assert world.peak <= 5, f"{world.peak} rows staged in one pass; the bound is 5"
    assert passes >= 3, f"a slice a pass: {passes} passes"
    assert all(view in ("old", "new") for view in seen), f"a reader saw the state partly applied: {seen}"
    assert world.staged[SNAPS] == 12, f"each key staged once: {world.staged}"
    assert world.l3.statements[SNAPS] == 0


async def test_the_bound_is_over_every_tables_keys_together(
    _volume: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Flips if the bound counts only the tables whose key names their state: here they hold 6 of the 16 keys heard
    against a bound of 10, and the whole 16 were one pass. Counted together, the table of no scope's 4 keys first
    (always taken whole), IL's 6 keys over two tables fill the rest; TX (its key) and VA (its rows only) wait for the
    next pass, and the pass's line says two states were held back."""
    monkeypatch.setattr(copy_follower, "PASS_STAGE_KEYS", 10)
    world = World(_volume)
    await world.started([])
    world.counted(monkeypatch)
    world.write(VOTES, geos("IL", 100, 3, 10))
    world.write(VOTES, geos("TX", 200, 3, 10))
    world.write(SNAPS, geos("VA", 300, 3, 10))
    world.write(SNAPS, geos("IL", 400, 3, 10))
    world.write(NOTES, geos("CA", 500, 4, 10))

    with caplog.at_level(logging.INFO, logger=copy_follower.__name__):
        passes = await world.passes()

    assert world.peak <= 10, f"{world.peak} rows staged in one pass; the bound is 10"
    assert passes == 2, f"{passes} passes"
    assert world.staged == {VOTES: 6, SNAPS: 6, NOTES: 4}, f"each key staged once: {world.staged}"
    held_back = [
        record.extra_data["deferred"]  # type: ignore[attr-defined]
        for record in caplog.records
        if record.getMessage().startswith("copy follower pass took part of a backlog past its bound")
    ]
    assert held_back == [2], held_back
    assert world.l3.statements[VOTES] == world.l3.statements[SNAPS] == 0


async def test_a_delta_file_is_read_for_its_keys_states_once_however_many_passes_the_backlog_takes(
    _volume: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if each pass reads the named delta files' key and state columns again for keys already resolved: a
    backlog of three states of a table whose key does not name its state, against a bound of 5, takes a state a pass,
    and the pass before kept each batch's states with it. Each file is read for its keys' states at most once in all,
    and the passes cut as before: a state a pass, each key staged once, the copy equal to L3."""
    monkeypatch.setattr(copy_follower, "PASS_STAGE_KEYS", 5)
    world = World(_volume, workers=HereWorkers())
    await world.started([])
    world.counted(monkeypatch)
    reads: list[str] = []

    def counted_read(path: Path, **kwargs: Any) -> Any:
        reads.append(Path(path).name)
        return read_delta_file_key_scopes(path, **kwargs)

    monkeypatch.setattr(copy_key_work, "read_delta_file_key_scopes", counted_read)
    # one commit of two states (a batch the bound splits), then a third state's
    world.write(SNAPS, [*geos("IL", 100, 4, 10), *geos("TX", 200, 4, 10)])
    world.write(SNAPS, geos("VA", 300, 4, 10))

    passes = await world.passes()

    assert world.peak <= 5, f"{world.peak} rows staged in one pass; the bound is 5"
    assert passes >= 3, f"a state a pass: {passes} passes"
    assert world.staged[SNAPS] == 12, f"each key staged once: {world.staged}"
    assert reads, "the states were never looked up"
    assert len(reads) == len(set(reads)), f"a file read again for keys already resolved: {reads}"
    assert world.l3.statements[SNAPS] == 0
