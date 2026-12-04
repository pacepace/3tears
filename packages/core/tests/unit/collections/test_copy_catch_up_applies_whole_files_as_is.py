"""A copy's catch-up applies a delta file whose rows are whole (in key order each key once, no delete marker, every
column written) as it is: staged by its name, read by the apply worker, no read of the copy's held rows and no keyed
merge (``copy_key_work.as_is_of``). A file that really edits held rows (a write of some columns, a delete) still goes
through the merge, and a load's cleared prefix still deletes the held rows its file no longer holds.

Why (decision 2026-12-01, built for the catch-up 2026-12-02): "a finished table (a full, or a single-state delta file)
loads straight into shared memory one state at a time, as is. Only real edit streams use the merge path." At
election-night size the catch-up's held rows read and merge took 46 s of its 76 s (``test_copy_start_newest_first_
budget``), for files that held new runs and whole replaced offices.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

pa = pytest.importorskip("pyarrow")
pc = pytest.importorskip("pyarrow.compute")
pytest.importorskip("duckdb")

import threetears.core.collections.copy_follower as copy_follower  # noqa: E402
from packages.core.tests.copy_workers_support import COPY_WORKERS  # noqa: E402
from packages.core.tests.copy_start_world_support import (  # noqa: E402
    FIRST_RUN,
    FULL_VERSION,
    UnreadL3,
    LSF,
    LSF_KEY,
    RESULTS,
    RESULTS_KEY,
    RULES,
    RUN_ROWS,
    SCHEMAS,
    TABLES,
    NightLog,
    lsf_runs,
    results_offices,
    SettledScopes,
    state_name,
)
from threetears.core.collections import CollectionRegistry  # noqa: E402
from threetears.core.collections.copy_follower import CopyFollower, PartialStamp  # noqa: E402
from threetears.core.collections.delta_files import TableDelta, write_delta_file  # noqa: E402
from threetears.core.collections.schema_backed import rail_arrow_types  # noqa: E402
from threetears.core.collections.volume_fulls import (  # noqa: E402
    FullTable,
    VolumeFulls,
    publish_full_manifest,
    write_full_part,
)
from threetears.core.shared_arrow import read_version  # noqa: E402
from threetears.core.testing.published_copy import SharedCopy  # noqa: E402

_STATES = 3
_FULL_RUNS = 2
_OFFICES = 3
_KEYS = {LSF: LSF_KEY, RESULTS: RESULTS_KEY}
_TYPES = {table.name: rail_arrow_types(table.columns) for table in TABLES}


@pytest.fixture
def _volume(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    volume = tmp_path / "volume"
    volume.mkdir()
    monkeypatch.setenv("THREETEARS_DELTA_FILES_DIR", str(volume))
    yield volume


def _sorted(rows: Any, table: str) -> Any:
    schema = SCHEMAS[table]
    return rows.select(schema.names).cast(schema).sort_by([(c, "ascending") for c in _KEYS[table]]).combine_chunks()


class _Night:
    """a full on the volume, then the night's delta files after it as the writer commits them, and the rows L3 holds
    once all apply (each table's truth, kept beside)."""

    def __init__(self, volume: Path) -> None:
        self.volume = volume
        self.log = NightLog()
        self.lock = SettledScopes()
        lsf, results = [], []
        self.truth: dict[str, Any] = {}
        for state in range(_STATES):
            scope = f"state:{state_name(state)}"
            lsf.append(write_full_part(volume, LSF, scope, lsf_runs(state, 0, _FULL_RUNS), FULL_VERSION, key=LSF_KEY))
            results.append(
                write_full_part(
                    volume,
                    RESULTS,
                    scope,
                    results_offices(state, range(_OFFICES), 0),
                    FULL_VERSION,
                    key=RESULTS_KEY,
                )
            )
        publish_full_manifest(
            volume,
            term=1,
            tables={
                LSF: FullTable(version=FULL_VERSION, parts=tuple(lsf)),
                RESULTS: FullTable(version=FULL_VERSION, parts=tuple(results)),
            },
        )
        self.truth[LSF] = pa.concat_tables([lsf_runs(state, 0, _FULL_RUNS) for state in range(_STATES)])
        self.truth[RESULTS] = pa.concat_tables([results_offices(state, range(_OFFICES), 0) for state in range(_STATES)])

    def _commit(self, table: str, state: int, prefix: dict[str, str], delta: TableDelta, label: str) -> None:
        file = write_delta_file(self.volume, delta, label)
        self.log.load(table, [prefix], file)
        self.lock.commit(f"state:{state_name(state)}")

    def _delta(self, table: str) -> TableDelta:
        return TableDelta(name=table, types=_TYPES[table], key=_KEYS[table])

    def _replaced(self, table: str, prefix: dict[str, Any], rows: Any) -> None:
        """the truth with every row under ``prefix`` replaced by ``rows``."""
        held = self.truth[table]
        under = pc.and_(*(pc.equal(held.column(column), value) for column, value in prefix.items()))
        self.truth[table] = pa.concat_tables([held.filter(pc.invert(under)), rows])

    def new_runs(self) -> None:
        """each state's next run (an LSF load: new runs only), whole rows."""
        for state in range(_STATES):
            rows = lsf_runs(state, _FULL_RUNS, 1)
            delta = self._delta(LSF)
            delta.arrow(rows, list(SCHEMAS[LSF].names))
            prefix = {"state": state_name(state), "run_id": str(FIRST_RUN + _FULL_RUNS)}
            self._commit(LSF, state, prefix, delta, f"lsf-{state}")
            self.truth[LSF] = pa.concat_tables([self.truth[LSF], rows])

    def offices_again(self) -> None:
        """each state's first office loaded again, every column of every row (a results load)."""
        for state in range(_STATES):
            rows = results_offices(state, range(1), 1_000_000)
            delta = self._delta(RESULTS)
            delta.arrow(rows, list(SCHEMAS[RESULTS].names))
            self._commit(RESULTS, state, {"state": state_name(state), "office": "O00"}, delta, f"res-{state}")
            self._replaced(RESULTS, {"state": state_name(state), "office": "O00"}, rows)

    def run_reloaded_smaller(self) -> None:
        """the first state's first run loaded again with half its rows: its load clears the run, so the rows it no
        longer holds leave."""
        rows = lsf_runs(0, 0, 1)
        rows = rows.filter(
            pc.less(pc.cast(pc.utf8_slice_codeunits(rows.column("geo_id"), 1), pa.int64()), RUN_ROWS // 2)
        )
        run = FIRST_RUN
        delta = self._delta(LSF)
        delta.clears([{"state": state_name(0), "run_id": run}])
        delta.arrow(rows, list(SCHEMAS[LSF].names))
        self._commit(LSF, 0, {"state": state_name(0), "run_id": str(run)}, delta, "lsf-reload")
        self._replaced(LSF, {"state": state_name(0), "run_id": run}, rows)

    def votes_edited(self) -> None:
        """the second state's second office's votes alone written (an edit: every other column keeps its held value)."""
        full = results_offices(1, range(1, 2), 0)
        votes = pc.add(full.column("votes"), 2_000_000)
        delta = self._delta(RESULTS)
        delta.arrow(full.select(list(RESULTS_KEY)).append_column("votes", votes), [*RESULTS_KEY, "votes"])
        self._commit(RESULTS, 1, {"state": state_name(1), "office": "O01"}, delta, "res-votes")
        self._replaced(RESULTS, {"state": state_name(1), "office": "O01"}, full.set_column(5, "votes", votes))

    def some_deleted(self) -> None:
        """ten of the third state's third office's keys deleted."""
        delta = self._delta(RESULTS)
        delta.deletes([(state_name(2), "O02", geo) for geo in range(10)])
        self._commit(RESULTS, 2, {"state": state_name(2), "office": "O02"}, delta, "res-deleted")
        held = self.truth[RESULTS]
        gone = pc.and_(
            pc.and_(pc.equal(held.column("state"), state_name(2)), pc.equal(held.column("office"), "O02")),
            pc.less(held.column("geo_id"), 10),
        )
        self.truth[RESULTS] = held.filter(pc.invert(gone))


def _night_of(volume: Path, *steps: Callable[[_Night], None]) -> _Night:
    """the night's full, then its steps committed in order. Blocking, so a test builds it on a thread: each step builds
    its rows, writes and hashes its files and replaces the truth's rows, CPU that on the event loop held one turn past
    the loop stall guard's limit on a busy runner (0.703 s, ``_Night._replaced``, brooks-5950x 2026-12-03)."""
    night = _Night(volume)
    for step in steps:
        step(night)
    return night


def _against_truth(held: dict[str, Any], night: _Night) -> dict[str, tuple[int, int, bool]]:
    """per table: the rows the copy holds, the rows L3 holds, and whether they are the same rows. Blocking (the truth
    sorted and compared), so a test checks on a thread (``_night_of``'s why)."""
    checked: dict[str, tuple[int, int, bool]] = {}
    for table in (LSF, RESULTS):
        truth = _sorted(night.truth[table], table)
        checked[table] = (held[table].num_rows, truth.num_rows, held[table].equals(truth))
    return checked


async def _caught_up(night: _Night) -> tuple[dict[str, Any], list[str], int]:
    """a copy started from the night's full and caught up with its files: each table's rows, the worker jobs its
    catch-up ran, and L3's statements."""
    # made on a thread (their DuckDB and the store's first version): synchronous setup stays off the loop
    l3 = await asyncio.to_thread(UnreadL3)
    shared = await asyncio.to_thread(SharedCopy, list(TABLES), rules=dict(RULES))
    registry = CollectionRegistry()
    for table in TABLES:
        registry.follow_generation(table.name)
    follower = CopyFollower(
        registry,
        list(TABLES),
        shared.copy,
        l3,
        settled=night.lock.settled,
        generation=night.log.current,
        changes=night.log,
        page_size=50_000,
        stamp_table="scope_epochs",
        fulls=VolumeFulls(night.volume, list(TABLES), poll_seconds=0.05),
        drift_workers=COPY_WORKERS,
        queries=shared.queries,
    )
    try:
        follower.register()
        await shared.started()
        await follower.start()
        before = len(COPY_WORKERS.jobs)
        for _ in range(200):
            caught = await follower.catch_up()
            status = follower.status()
            if (
                caught
                and not isinstance(status.stamp, PartialStamp)
                and getattr(status.stamp, "epochs", None) == night.lock.epochs
                and not status.pending
                and not status.waiting_for_full
                and not status.waiting_for_file
            ):
                break
        else:
            raise AssertionError(f"not current: {follower.status()}")
        jobs = COPY_WORKERS.jobs[before:]

        def held() -> dict[str, Any]:
            current = shared.store.current
            assert current is not None
            with read_version(shared.store.root, current.name) as mapped:
                return {name: _sorted(mapped.tables[name], name) for name in (LSF, RESULTS)}

        return await asyncio.to_thread(held), jobs, l3.statements
    finally:
        follower.stop()
        await shared.close()


async def test_whole_files_are_applied_as_they_are_with_no_held_read_and_no_merge(_volume: Path) -> None:
    """Flips if a catch-up of delta files whose rows are whole (new runs, offices loaded again with every column)
    reads the copy's held rows and merges them by key (``merged_job``) instead of applying each file as it is, or if
    the copy then holds other rows than L3 does."""
    night = await asyncio.to_thread(_night_of, _volume, _Night.new_runs, _Night.offices_again)
    held, jobs, statements = await _caught_up(night)
    assert statements == 0
    assert "as_is_job" in jobs, jobs
    assert "merged_job" not in jobs, f"a whole file was merged by key: {jobs}"
    for table, (rows, truth, same) in (await asyncio.to_thread(_against_truth, held, night)).items():
        assert same, f"{table}: the copy holds other rows than L3 ({rows} rows, L3 {truth})"


async def test_edits_still_merge_and_a_cleared_prefix_still_deletes_beside_whole_files(_volume: Path) -> None:
    """Flips if, beside whole files applied as they are, a file that writes some columns, a file of deletes, or a
    load that clears a run and holds fewer of its rows leaves the copy other than L3: a column not written lost, a
    deleted key kept, a cleared key kept."""
    night = await asyncio.to_thread(
        _night_of,
        _volume,
        _Night.new_runs,
        _Night.offices_again,
        _Night.run_reloaded_smaller,
        _Night.votes_edited,
        _Night.some_deleted,
    )
    held, jobs, statements = await _caught_up(night)
    assert statements == 0
    assert "as_is_job" in jobs and "merged_job" in jobs, jobs
    for table, (rows, truth, same) in (await asyncio.to_thread(_against_truth, held, night)).items():
        assert rows == truth, f"{table}: {rows} rows, L3 {truth}"
        assert same, f"{table}: the copy holds other rows than L3"


class _SweptOnceStaged:
    """the volume losing each delta file just after the catch-up staged it by name, before the apply reads it (a fold
    and the cleanup after it, between the stage and the apply); the writer, asked, writes it back."""

    def __init__(self, copy: Any) -> None:
        self.stage = copy.stage_delta_file
        self.swept: dict[Path, bytes] = {}
        self.asked: list[str] = []

    def stage_delta_file(self, stage: str, table: str, path: Path, **kwargs: Any) -> int:
        rows = int(self.stage(stage, table, path, **kwargs))
        if path not in self.swept:
            self.swept[path] = path.read_bytes()
            path.unlink()
        return rows

    async def recreate(self, table: str, file: str, epoch: str) -> str:
        self.asked.append(file)
        for path, raw in self.swept.items():
            if path.name == Path(file).name and not path.exists():
                await asyncio.to_thread(path.write_bytes, raw)
                return "recreated"
        return "present"


async def test_a_file_staged_by_name_that_leaves_the_volume_before_the_apply_is_read_again_and_every_row_lands(
    _volume: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a delta file staged by name (applied as it is) that leaves the volume before the apply reads it fails
    every pass after (its stage kept and the apply tried again on a file that is gone) instead of the stages being
    forgotten and the change read again, waited for until the writer writes the file back; or if a reader meanwhile
    sees a state's new run partly applied, or the copy ends holding other rows than L3."""
    # the wait for the lost file looks again at once, not every few seconds
    monkeypatch.setattr(copy_follower, "FILE_POLL_SECONDS", 0.01)

    def night_of() -> tuple[_Night, Any, Any]:
        """the night with each state's new run, and LSF's rows before and after it (``_night_of``'s why)."""
        night = _Night(_volume)
        before = _sorted(night.truth[LSF], LSF)
        night.new_runs()
        return night, before, _sorted(night.truth[LSF], LSF)

    night, before, after = await asyncio.to_thread(night_of)
    l3 = await asyncio.to_thread(UnreadL3)
    shared = await asyncio.to_thread(SharedCopy, list(TABLES), rules=dict(RULES))
    swept = _SweptOnceStaged(shared.copy)
    monkeypatch.setattr(shared.copy, "stage_delta_file", swept.stage_delta_file)
    registry = CollectionRegistry()
    for table in TABLES:
        registry.follow_generation(table.name)
    follower = CopyFollower(
        registry,
        list(TABLES),
        shared.copy,
        l3,
        settled=night.lock.settled,
        generation=night.log.current,
        changes=night.log,
        page_size=50_000,
        stamp_table="scope_epochs",
        fulls=VolumeFulls(night.volume, list(TABLES), poll_seconds=0.05),
        drift_workers=COPY_WORKERS,
        queries=shared.queries,
        recreate=swept.recreate,
    )

    def held() -> Any:
        current = shared.store.current
        assert current is not None
        with read_version(shared.store.root, current.name) as mapped:
            return _sorted(mapped.tables[LSF], LSF)

    def by_state(rows: Any) -> dict[str, Any]:
        return {
            state_name(state): rows.filter(pc.equal(rows.column("state"), state_name(state))).combine_chunks()
            for state in range(_STATES)
        }

    lost: list[str] = []
    seen: list[Any] = []
    try:
        follower.register()
        await shared.started()
        await follower.start()
        for _ in range(200):
            try:
                caught = await follower.catch_up()
            except Exception as exc:  # noqa: BLE001 -- the pass the lost file failed: said, then the next pass
                lost.append(f"{type(exc).__name__}: {exc}")
                seen.append(await asyncio.to_thread(held))
                continue
            seen.append(await asyncio.to_thread(held))
            status = follower.status()
            if (
                caught
                and not isinstance(status.stamp, PartialStamp)
                and getattr(status.stamp, "epochs", None) == night.lock.epochs
                and not status.pending
                and not status.waiting_for_full
                and not status.waiting_for_file
            ):
                break
            await asyncio.sleep(0.01)
        else:
            raise AssertionError(f"not current after the file left the volume: {follower.status()}; passes {lost}")
    finally:
        follower.stop()
        await shared.close()
    assert swept.swept, "no delta file was staged by name"
    assert lost and all("staged by name left the volume" in line for line in lost), lost
    assert swept.asked, "the writer was never asked for the lost file"
    assert l3.statements == 0

    def partly_applied() -> list[tuple[int, str]]:
        """each version seen (by its pass) and state whose LSF rows are neither the old run's nor the new one's."""
        old, new = by_state(before), by_state(after)
        return [
            (at, state)
            for at, version in enumerate(seen)
            for state, rows in by_state(version).items()
            if not (rows.equals(old[state]) or rows.equals(new[state]))
        ]

    # checked on a thread: the versions split by state and compared, CPU kept off the loop (_night_of's why)
    torn = await asyncio.to_thread(partly_applied)
    assert not torn, f"a new run served partly applied (pass, state): {torn}"
    assert await asyncio.to_thread(seen[-1].equals, after), "the copy holds other rows than L3"
