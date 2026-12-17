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
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path
from typing import Any

import pytest

pa = pytest.importorskip("pyarrow")
pc = pytest.importorskip("pyarrow.compute")
pytest.importorskip("duckdb")

import numpy as np  # noqa: E402

import threetears.core.collections.copy_follower as copy_follower  # noqa: E402
import threetears.core.collections.copy_key_work as copy_key_work  # noqa: E402
from packages.core.tests.copy_workers_support import COPY_WORKERS, as_the_pool  # noqa: E402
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
from threetears.core.collections.delta_files import (  # noqa: E402
    TableDelta,
    read_delta_table_checked,
    write_delta_file,
)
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


def test_a_copy_holding_the_row_epoch_merges_every_whole_file_rather_than_apply_it_as_it_is(_volume: Path) -> None:
    """Flips if a copy holding the row epoch applies a whole file as it is: that replaces each key's row whatever the
    copy held, so a late record's older row (a lower row epoch) would land over the newer one unread. Such a copy
    keeps the newer row by its epoch (the owner's ruling of 2026-12-04), which only the merge compares; a copy holding
    no epoch still applies the same file as it is (2026-12-05)."""
    types = {"state": pa.string(), "geo_id": pa.int64(), "votes": pa.int64(), "epoch": pa.int64()}
    delta = TableDelta(name="results", types=types, key=("state", "geo_id"))
    delta.rows([{"state": "VA", "geo_id": 1, "votes": 11, "epoch": 12}], list(types))
    name = write_delta_file(_volume, delta, "w1")
    keys = pa.table({"state": ["VA"], "geo_id": ["1"]})
    plan = copy_key_work.epoch_plan_of(pa.table({"__epoch": ["inc:2"], "__at": pa.array([0], pa.int64())}), 1)

    def as_is(columns: tuple[str, ...]) -> tuple[list[bool], int]:
        flags, files = copy_key_work.as_is_of(
            "results", ("state", "geo_id"), (), columns, keys, plan, [("inc:2", name)], str(_volume)
        )
        return flags.tolist(), len(files)

    assert as_is(("state", "geo_id", "votes")) == ([True], 1), "the file is whole: a copy holding no epoch takes it"
    assert as_is(tuple(types)) == ([False], 0), "a copy holding the row epoch applied a file as it is"


# the pass-level range rule (fast-path order 2, ruled 2026-12-05): with the row epoch held and the rule switched on
# (``keep_newer``), a whole file is applied as it is only when every earlier epoch of the pass naming one of its keys
# stamped nothing above the file's lowest stamp; any other goes to the merge, which compares row epochs
_ROW_TYPES = {"state": pa.string(), "geo_id": pa.int64(), "votes": pa.int64(), "epoch": pa.int64()}
_ROW_KEY = ("state", "geo_id")


def _rows_file(volume: Path, label: str, rows: Sequence[tuple[str, int, int, int | None]]) -> str:
    """a whole-rows delta file of ``results`` (every column written, key order): each row (state, geo, votes, epoch)."""
    delta = TableDelta(name="results", types=_ROW_TYPES, key=_ROW_KEY)
    delta.rows(
        [{"state": s, "geo_id": g, "votes": v, "epoch": e} for s, g, v, e in sorted(rows)],
        list(_ROW_TYPES),
    )
    return write_delta_file(volume, delta, label)


def _pass(heard: list[tuple[str, int]], count: int) -> Any:
    """the epoch plan of a pass of ``count`` keys: each (epoch, key position) heard."""
    pairs = pa.table({"__epoch": [epoch for epoch, _ in heard], "__at": pa.array([at for _, at in heard], pa.int64())})
    return copy_key_work.epoch_plan_of(pairs, count)


_TWO_KEYS = pa.table({"state": ["VA", "VA"], "geo_id": ["1", "2"]})
#: key 1 heard at the earlier epoch and the later; key 2 at the later alone
_HEARD = [("inc:2", 0), ("inc:3", 0), ("inc:3", 1)]


def _routed(
    volume: Path,
    named: list[tuple[str, str]],
    ranges: tuple[tuple[str, int | None, int | None], ...],
    *,
    keys: Any = _TWO_KEYS,
    heard: list[tuple[str, int]] = _HEARD,
    keep_newer: bool = True,
    columns: tuple[str, ...] = tuple(_ROW_TYPES),
) -> tuple[list[bool], list[str], Any]:
    """the pass through the copy's as-is job (``copy_key_work.as_is_job``, the worker's, as the follower hands it), its
    answer read back as the follower reads it (``as_is_answer``): per key the flag, the files applied as they are, and
    the routes."""
    pairs = pa.table({"__epoch": [epoch for epoch, _ in heard], "__at": pa.array([at for _, at in heard], pa.int64())})
    flags, found, routes, _ = copy_key_work.as_is_answer(
        as_the_pool(
            copy_key_work.as_is_job,
            "results",
            _ROW_KEY,
            frozenset(),
            columns,
            copy_key_work.ipc_bytes(keys),
            as_the_pool(copy_key_work.epoch_plan_job, copy_key_work.ipc_bytes(pairs), keys.num_rows),
            tuple(named),
            str(volume),
            ranges,
            keep_newer,
        )
    )
    return flags.tolist(), [name for name, _, _ in found], routes


def _merged(volume: Path, named: list[tuple[str, str]], flags: list[bool]) -> dict[tuple[str, int], tuple[int, int]]:
    """the pass merged as the copy's worker merges it, the keys applied as they are left out: each key's (votes,
    epoch). The copy held no row of either key."""
    held = pa.schema(list(_ROW_TYPES.items())).empty_table()
    pairs = pa.table(
        {"__epoch": [epoch for epoch, _ in _HEARD], "__at": pa.array([at for _, at in _HEARD], pa.int64())}
    )
    wait, rows, _, _, _, _, _, _, _ = copy_key_work.merged_answer(
        as_the_pool(
            copy_key_work.merged_job,
            "results",
            _ROW_KEY,
            frozenset(),
            copy_key_work.ipc_bytes(_TWO_KEYS),
            copy_key_work.ipc_bytes(held),
            as_the_pool(copy_key_work.epoch_plan_job, copy_key_work.ipc_bytes(pairs), 2),
            tuple(named),
            (),
            str(volume),
            np.asarray(flags, dtype=bool).tobytes(),
        )
    )
    assert wait is None, wait
    return {(s, g): (v, e) for s, g, v, e in zip(*(rows.column(c).to_pylist() for c in _ROW_TYPES), strict=True)}


@pytest.mark.parametrize("earlier", [10, 20], ids=["below", "equal"])
def test_a_whole_file_above_every_earlier_epoch_of_its_keys_in_the_pass_is_applied_as_it_is(
    _volume: Path, earlier: int
) -> None:
    """Flips if, with the row epoch held and the range rule on, a whole file whose lowest stamp is at or above the
    highest stamp of every earlier epoch of the pass naming one of its keys is not applied as it is (counted neither
    out of order nor unstamped), or if its range was worked out from its rows though its record said it."""
    early = _rows_file(_volume, "early", [("VA", 1, 1, earlier)])
    late = _rows_file(_volume, "late", [("VA", 1, 2, 20), ("VA", 2, 3, 21)])
    named = [("inc:2", early), ("inc:3", late)]
    flags, found, routes = _routed(_volume, named, (("inc:2", earlier, earlier), ("inc:3", 20, 21)))
    assert (flags, found) == ([True, True], [late])
    assert (routes.out_of_order, routes.worked_out, routes.unstamped) == (0, 0, 0), routes


@pytest.mark.parametrize(
    ("earlier", "later"),
    [((50, 50), [("VA", 1, 4, 40), ("VA", 2, 5, 41)]), ((30, 45), [("VA", 1, 4, 50), ("VA", 2, 5, 41)])],
    ids=["below", "overlapping"],
)
def test_a_whole_file_below_or_overlapping_an_earlier_epoch_of_its_keys_goes_to_the_merge_and_the_newer_row_stays(
    _volume: Path, earlier: tuple[int, int], later: list[tuple[str, int, int, int]]
) -> None:
    """Flips if a whole file whose lowest stamp is below the highest stamp of an earlier epoch of the pass naming one
    of its keys is applied as it is (its keys' earlier rows are then never applied, so an older row would land over
    the newer one the earlier commit wrote), or is not counted out of order; or if the merge it goes to does not end
    each key at its newest row."""
    early = _rows_file(_volume, "early", [("VA", 1, 1, earlier[1])])
    late = _rows_file(_volume, "late", later)
    named = [("inc:2", early), ("inc:3", late)]
    stamps = [epoch for *_, epoch in later]
    flags, found, routes = _routed(_volume, named, (("inc:2", *earlier), ("inc:3", min(stamps), max(stamps))))
    assert (flags, found) == ([False, False], []), "a file below an earlier commit's row was applied as it is"
    assert (routes.out_of_order, routes.unstamped) == (1, 0), routes
    newest = max([(earlier[1], 1), (later[0][3], later[0][2])])
    assert _merged(_volume, named, flags) == {("VA", 1): (newest[1], newest[0]), ("VA", 2): (5, 41)}


@pytest.mark.parametrize(
    ("said", "earlier", "applied"),
    [
        ((None, None), 10, True),
        ((None, None), 50, False),
        ((15, None), 10, True),
        ((15, None), 50, False),
    ],
    ids=["no-range-above", "no-range-below", "s_min-only-above", "s_min-only-below"],
)
def test_a_file_whose_record_says_no_range_has_it_worked_out_from_its_epoch_column(
    _volume: Path, said: tuple[int | None, int | None], earlier: int, applied: bool
) -> None:
    """Flips if a file whose record does not say its range of row stamps (a writer from before ``s_max``: none, or
    ``s_min`` alone) but whose rows carry their stamps does not have the range worked out as the lowest and highest
    of its ``epoch`` column (counted ``worked_out``), or if the route then differs from a file whose record said that
    range: as it is above every earlier epoch of its keys, the merge below one."""
    early = _rows_file(_volume, "early", [("VA", 1, 1, earlier)])
    late = _rows_file(_volume, "late", [("VA", 1, 2, 21), ("VA", 2, 3, 20)])
    named = [("inc:2", early), ("inc:3", late)]
    delta, _ = read_delta_table_checked(_volume / late, table="results")
    column = delta.rows.column("epoch")
    low, high = pc.min(column).as_py(), pc.max(column).as_py()
    assert (low, high) == (20, 21)
    # the range worked out is exactly (lowest, highest), seen through the route at each bound: after an earlier epoch
    # stamped at its lowest the file goes as it is, after one a step above to the merge; as the earlier epoch itself, a
    # later file starting at its highest goes as it is, one starting a step below to the merge
    for top, taken in ((low, True), (low + 1, False)):
        probe = _rows_file(_volume, f"probe-{top}", [("VA", 1, 1, top)])
        assert (_routed(_volume, [("inc:2", probe), ("inc:3", late)], (("inc:2", top, top),))[1] == [late]) is taken
    for start, taken in ((high, True), (high - 1, False)):
        after = _rows_file(_volume, f"after-{start}", [("VA", 1, 9, start), ("VA", 2, 9, start + 1)])
        routed = _routed(_volume, [("inc:2", late), ("inc:3", after)], (("inc:3", start, start + 1),))
        assert (routed[1] == [after]) is taken, (start, routed)
    flags, found, routes = _routed(_volume, named, (("inc:2", *said), ("inc:3", *said)))
    assert (flags, found) == (([True, True], [late]) if applied else ([False, False], []))
    assert (routes.worked_out, routes.out_of_order, routes.unstamped) == (2, 0 if applied else 1, 0), routes


def test_a_file_whose_rows_carry_no_stamps_takes_the_careful_route(_volume: Path) -> None:
    """Flips if, with the row epoch held and the range rule on, a whole file whose rows carry no stamp (its ``epoch``
    all null) and whose record says no range is applied as it is (counted ``unstamped``), or if a whole file after an
    earlier epoch of its keys that says no range and stamps nothing is: its rows' order against that commit's is
    unknown, so both go to the merge."""
    alone = _rows_file(_volume, "alone", [("VA", 1, 1, None), ("VA", 2, 2, None)])
    flags, found, routes = _routed(_volume, [("inc:3", alone)], (), heard=[("inc:3", 0), ("inc:3", 1)])
    assert (flags, found) == ([False, False], [])
    assert (routes.unstamped, routes.out_of_order, routes.worked_out) == (1, 0, 0), routes
    early = _rows_file(_volume, "early", [("VA", 1, 1, None)])
    late = _rows_file(_volume, "late", [("VA", 1, 2, 20), ("VA", 2, 3, 21)])
    flags, found, routes = _routed(_volume, [("inc:2", early), ("inc:3", late)], ())
    assert (flags, found) == ([False, False], [])
    assert (routes.out_of_order, routes.unstamped, routes.worked_out) == (1, 0, 1), routes


def test_the_range_rule_is_off_unless_asked_and_a_copy_holding_no_epoch_never_meets_it(_volume: Path) -> None:
    """Flips if the range rule applies a file as it is to a copy holding the row epoch when no caller switched it on
    (the guard of 2026-12-05 stands until the follower wiring, fast-path order 3), or if it changes the route of a copy
    holding no epoch, which keeps the file order."""
    early = _rows_file(_volume, "early", [("VA", 1, 1, 50)])
    late = _rows_file(_volume, "late", [("VA", 1, 2, 40), ("VA", 2, 3, 41)])
    named = [("inc:2", early), ("inc:3", late)]
    ranges = (("inc:2", 50, 50), ("inc:3", 40, 41))
    assert _routed(_volume, named, ranges, keep_newer=False)[:2] == ([False, False], [])
    flags, found = copy_key_work.as_is_of(
        "results", _ROW_KEY, (), ("state", "geo_id", "votes"), _TWO_KEYS, _pass(_HEARD, 2), named, str(_volume)
    )
    assert (flags.tolist(), [name for name, _, _ in found]) == ([True, True], [late])
    routed_flags, routed_found, routes = _routed(_volume, named, ranges, columns=("state", "geo_id", "votes"))
    assert (routed_flags, len(routed_found), tuple(routes)) == ([True, True], 1, (0, 0, 0, 0))


def test_the_range_rule_adds_no_read_and_works_a_range_out_once_a_file_over_its_rows(
    _volume: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if the range rule reads a file more than today's as-it-is check does (one read a file a pass, none
    added), or works a file's range out other than once, over its own rows' ``epoch`` column (a 5-row file: 5
    values): the copy's table, however large, is never read for it."""
    keys = pa.table({"state": ["VA"] * 5, "geo_id": [str(geo) for geo in range(5)]})
    heard = [("inc:3", at) for at in range(5)]
    late = _rows_file(_volume, "late", [("VA", geo, geo, 100 + geo) for geo in range(5)])
    reads: list[str] = []
    real_read = read_delta_table_checked

    def counted_read(path: Path, **kwargs: Any) -> Any:
        reads.append(path.name)
        return real_read(path, **kwargs)

    monkeypatch.setattr(copy_key_work, "read_delta_table_checked", counted_read)
    # a range is worked out as one vectorised min and max over a file's epoch column: each such pass over a column is
    # counted by its length, through the compute module the job calls it on
    worked: list[int] = []

    class _CountedCompute:
        def __getattr__(self, name: str) -> Any:
            return getattr(pc, name)

        @staticmethod
        def min_max(values: Any, *args: Any, **kwargs: Any) -> Any:
            worked.append(len(values))
            return pc.min_max(values, *args, **kwargs)

    monkeypatch.setattr(copy_key_work, "pc", _CountedCompute())
    today = copy_key_work.as_is_of(
        "results", _ROW_KEY, (), ("state", "geo_id", "votes"), keys, _pass(heard, 5), [("inc:3", late)], str(_volume)
    )
    assert len(today[1]) == 1 and len(reads) == 1
    reads.clear()
    flags, found, routes = _routed(_volume, [("inc:3", late)], (), keys=keys, heard=heard)
    assert flags == [True] * 5 and found == [late] and routes.worked_out == 1
    assert reads == [Path(late).name], "the range rule read a file more than once"
    assert worked == [5], worked


async def test_the_follower_hands_the_as_is_check_each_records_range_and_leaves_the_rule_off(
    _volume: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if the copy's follower does not hand the as-it-is check each epoch's range of row stamps as its record
    says it (``s_min``, ``s_max``; none for a record that says none), or switches the range rule on: no production
    caller does until the follower wiring (fast-path order 3) and the speed measurement before it."""
    night = await asyncio.to_thread(_Night, _volume)
    night.new_runs()
    said = {}
    for (table, token), record in list(night.log.records.items()):
        stamp = 1_000 + int(token.split(":")[1])
        bracket = (stamp, stamp + 5) if token != "inc:2" else (stamp, None)
        night.log.records[(table, token)] = record.model_copy(update={"s_min": bracket[0], "s_max": bracket[1]})
        said[(table, token)] = bracket
    calls: list[tuple[Any, ...]] = []
    real_run = COPY_WORKERS.run

    async def seen(job: Any, *args: Any, inline: bool = False) -> Any:
        if job.__name__ == "as_is_job":
            calls.append(args)
        return await real_run(job, *args, inline=inline)

    monkeypatch.setattr(COPY_WORKERS, "run", seen)
    held, jobs, _ = await _caught_up(night)
    assert held[LSF].equals(_sorted(night.truth[LSF], LSF))
    assert calls, jobs
    for args in calls:
        table, named, ranges, keep_newer = args[0], args[6], args[8], args[9]
        assert keep_newer is False, "a production caller switched the range rule on"
        assert {epoch for epoch, _ in named} == {epoch for epoch, _, _ in ranges}
        assert all(said[(table, epoch)] == (low, high) for epoch, low, high in ranges), (ranges, said)


def test_a_whole_file_with_stamped_rows_and_unstamped_clears_orders_by_its_rows_and_holds_back_later_files(
    _volume: Path,
) -> None:
    """Flips if a whole file whose rows carry their stamps but whose clears carry none (a load file rebuilt from L3,
    its reach prefixes cleared unstamped) takes the careful route when it is the later file (only its rows' lowest
    stamp orders it; its own clears come before its rows in its own commit), or if, as the earlier file, a later whole
    file of its keys is applied as it is (a clear of unknown stamp could hide that file's rows, as L3's marker does)."""

    def cleared_file(label: str, rows: list[tuple[str, int, int, int]]) -> str:
        delta = TableDelta(name="results", types=_ROW_TYPES, key=_ROW_KEY)
        delta.clears([{"state": "VA"}])
        delta.rows([{"state": s, "geo_id": g, "votes": v, "epoch": e} for s, g, v, e in sorted(rows)], list(_ROW_TYPES))
        return write_delta_file(_volume, delta, label)

    early = _rows_file(_volume, "early", [("VA", 1, 1, 10)])
    late = cleared_file("late", [("VA", 1, 2, 20), ("VA", 2, 3, 21)])
    delta, _ = read_delta_table_checked(_volume / late, table="results")
    assert delta.prefixes is not None and delta.prefixes.num_rows and delta.prefix_epochs is None
    flags, found, routes = _routed(_volume, [("inc:2", early), ("inc:3", late)], ())
    assert (flags, found) == ([True, True], [late]), routes
    assert (routes.out_of_order, routes.unstamped) == (0, 0), routes
    first = cleared_file("first", [("VA", 1, 1, 10)])
    after = _rows_file(_volume, "after", [("VA", 1, 2, 20), ("VA", 2, 3, 21)])
    flags, found, routes = _routed(_volume, [("inc:2", first), ("inc:3", after)], ())
    assert (flags, found) == ([False, False], []), "a file after an unstamped clear of its keys was applied as it is"
    assert (routes.out_of_order, routes.unstamped) == (1, 0), routes
