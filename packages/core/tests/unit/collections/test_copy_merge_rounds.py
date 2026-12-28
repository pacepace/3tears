"""The copy's merges publish a round at a time (:meth:`SharedCopyBackend.merge_round`, the apply lane's merge turn):
every merge due, across tables and scopes, written in the apply worker as one job and published as one version,
rewriting only the merged parts; bounded, so a change queued behind a round waits for one bounded round; and a round
that fails or is cancelled leaves the copy's base version current and nothing of it reserved.

Why (prod, 2026-12-19, reports' pod log): a version a merge made 355 shared versions in 24 minutes, 9 a second at
peaks, and the store held 6.84 of its 8 GiB while the superseded versions waited to be let go."""

from __future__ import annotations

import asyncio
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any

import numpy as np
import pyarrow as pa
import pytest

from packages.core.tests.unit.collections import copy_hooks
from threetears.core.collections.copy_lane import ApplyLane
from threetears.core.collections.copy_parts import PartRule, tier_of, tier_part
from threetears.core.collections.shared_copy import (
    Applied,
    LetGone,
    ROWS,
    ChangePage,
    MergePolicy,
    Merged,
    RunTimes,
    SharedCopyBackend,
    file_name,
    held_parts,
)
from threetears.core.shared_arrow import MappedSegment, SharedArrowStore, VersionFile, version_files

#: the backend's default bounds, as its constructor states them (``SharedCopyBackend(merge_round_bytes=,
#: merge_round_most=)``): 64 MiB of held parts and 16 merges a round
_ROUND_BYTES = 64 << 20
_ROUND_MOST = 16

TABLES = ("runs_a", "runs_b", "runs_c")
STATES = ("AK", "CA", "GA", "NC", "NY", "VA")
SCHEMA = pa.schema(
    [
        pa.field("state", pa.string()),
        pa.field("run_id", pa.int64()),
        pa.field("candidate_id", pa.int64()),
        pa.field("votes", pa.int64()),
    ]
)
#: the merge each (table, state) has due once its eleventh run lands: runs 1-10 into one level-1 tier (``ByCount``)
MERGES_DUE = len(TABLES) * len(STATES)


def _rule(table: str) -> PartRule:
    return PartRule(table, ("state", "run_id", "candidate_id"), scope_column="state", run_column="run_id")


def _run(run: int, width: int) -> list[ChangePage]:
    """one run's rows in every table: ``width`` candidates a state."""
    rows = pa.table(
        {
            "state": pa.array(np.repeat(np.array(STATES), width), pa.string()),
            "run_id": pa.array(np.full(len(STATES) * width, run), pa.int64()),
            "candidate_id": pa.array(np.tile(np.arange(width), len(STATES)), pa.int64()),
            "votes": pa.array(np.full(len(STATES) * width, run), pa.int64()),
        },
        schema=SCHEMA,
    )
    return [ChangePage(ROWS, table, rows) for table in TABLES]


def _backend(
    store: SharedArrowStore,
    merges: MergePolicy | None = None,
    *,
    merge_round_bytes: int = _ROUND_BYTES,
    merge_round_most: int = _ROUND_MOST,
) -> SharedCopyBackend:
    # tier merges themselves, the small scopes unpacked (packing: test_copy_bounded_files)
    return SharedCopyBackend(
        store,
        dict.fromkeys(TABLES, SCHEMA),
        {table: _rule(table) for table in TABLES},
        merges=merges,
        preload=(copy_hooks.__name__,),
        pack_below=0,
        merge_round_bytes=merge_round_bytes,
        merge_round_most=merge_round_most,
    )


def _number(version: str) -> int:
    return int(version.removeprefix("c-"))


def _written(root: Path, version: str) -> dict[str, VersionFile]:
    """the row files ``version``'s own publish wrote: those in its publish's parts directory, the newest (each
    publish writes into a directory of its own, named by a time-ordered uuid7); every other file a version names is an
    earlier publish's own, kept as it was."""
    files = version_files(root, version)
    newest = max(held.path.parent.name for held in files.values())
    return {
        name: held for name, held in files.items() if held.path.parent.name == newest and not name.endswith("@.arrow")
    }


def _rows_in(files: Iterable[VersionFile]) -> int:
    """the rows of ``files``, each read whole: the async tests call it on a thread, never on the loop."""
    rows = 0
    for held in files:
        with pa.memory_map(str(held.path), "r") as source:
            rows += pa.ipc.open_file(source).read_all().num_rows
    return rows


def _reserved(store: SharedArrowStore) -> tuple[int, int, int, int]:
    status = store.status()
    return status["slots_open"], status["pieces_open"], status["handoffs_open"], status["reserved_bytes"]


@pytest.fixture
def store(tmp_path: Path) -> SharedArrowStore:
    return SharedArrowStore(tmp_path / "shm", max_bytes=1 << 30)


async def _held_runs(backend: SharedCopyBackend, width: int, runs: Sequence[int]) -> str:
    """the runs applied straight to the backend (no lane, so no merge between them); the last version."""
    version = ""
    for run in runs:
        version = (await backend.apply(_run(run, width))).version
    return version


class TestOneVersionARound:
    @pytest.mark.parametrize("width", [20, 400])
    async def test_a_change_making_merges_due_in_every_table_and_state_publishes_one_version_of_them(
        self, store: SharedArrowStore, width: int
    ) -> None:
        # room for every merge due (the count bound: TestReviewed)
        backend = _backend(store, merge_round_most=MERGES_DUE)
        lane = ApplyLane(backend)
        try:
            await _held_runs(backend, width, range(1, 11))
            published = store.status()["published"]
            # the eleventh run: every (table, state) now holds runs 1-10 at level 0 beside its newest, a merge due each
            applied = await lane.apply(_run(11, width))
            await lane.drained()
            current = store.current
            assert current is not None
            # the change, then one version for the round: never one a merge (18 here before rounds)
            assert store.status()["published"] - published == 2
            assert _number(current.name) == _number(applied.version) + 1
            status = lane.status()
            assert (status.merges, status.merge_rounds) == (MERGES_DUE, 1)
            # the round wrote the merged parts alone, each once: every other part is the change's version's own file
            written = await asyncio.to_thread(_written, store.root, current.name)
            assert set(written) == {
                file_name(table, tier_part(state, 1, 1, 10)) for table in TABLES for state in STATES
            }
            merged_rows = await asyncio.to_thread(_rows_in, written.values())
            # rows read and written: the ten merged runs of each (table, state), the change's run 11 left as it was
            assert merged_rows == MERGES_DUE * 10 * width
        finally:
            await lane.close()
            await backend.close()

    @pytest.mark.parametrize("width", [20, 400])
    async def test_the_rounds_bytes_are_its_merged_parts_bytes(self, store: SharedArrowStore, width: int) -> None:
        # room for every merge due (the count bound: TestReviewed)
        backend = _backend(store, merge_round_most=MERGES_DUE)
        try:
            await _held_runs(backend, width, range(1, 12))
            merged = await backend.merge_round()
            assert merged is not None
            assert len(merged.merges) == len(TABLES)  # one a table, its states' merges in it
            assert merged.merged == MERGES_DUE
            assert sum(len(one.written) for one in merged.merges) == MERGES_DUE
            assert {one.version for one in merged.merges} == {merged.version}
            written = await asyncio.to_thread(_written, store.root, merged.version)
            assert set(written) == {
                file_name(table, tier_part(state, 1, 1, 10)) for table in TABLES for state in STATES
            }
            assert merged.written_bytes == sum(held.nbytes for held in written.values())
            assert await backend.merge_round() is None
        finally:
            await backend.close()


class TestBounded:
    async def test_a_change_queued_during_a_round_applies_after_that_one_bounded_round(
        self, store: SharedArrowStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # a round of one merge (its first is taken whatever it reads): the change queued waits for that one, not 18
        backend = _backend(store, merge_round_bytes=0)
        rounds: list[Any] = []
        merge_round = backend.merge_round

        async def kept_round(scopes: frozenset[tuple[str, str]] | None = None) -> Any | None:
            merged = await merge_round(scopes)
            if merged is not None:
                rounds.append(merged)
            return merged

        monkeypatch.setattr(backend, "merge_round", kept_round)
        lane = ApplyLane(backend)
        try:
            await _held_runs(backend, 20, range(1, 11))
            first = await lane.submit(_run(11, 20))
            queued = await lane.submit(_run(12, 20))
            made_due, behind = await first, await queued
            await lane.drained()
            # one version between them: the round the eleventh run made due, one merge in it
            assert _number(behind.version) == _number(made_due.version) + 2
            assert _number(rounds[0].version) == _number(made_due.version) + 1
            assert rounds[0].merged == 1
            assert [len(one.written) for one in rounds[0].merges] == [1]
            # the rest merged after the queued change, a round each
            status = lane.status()
            assert status.merges == MERGES_DUE
            assert status.merge_rounds == MERGES_DUE
        finally:
            await lane.close()
            await backend.close()

    async def test_a_round_takes_merges_while_their_parts_stay_within_its_bytes(
        self, store: SharedArrowStore, tmp_path: Path
    ) -> None:
        # the held parts' bytes of each (table, state)'s due group: runs 1-10, every group alike in its bytes
        probe_store = SharedArrowStore(tmp_path / "probe", max_bytes=1 << 30)
        probe = _backend(probe_store)
        try:
            version = await _held_runs(probe, 20, range(1, 12))
            files = await asyncio.to_thread(version_files, probe_store.root, version)
            groups = {
                sum(
                    files[file_name(table, part)].nbytes
                    for part in await asyncio.to_thread(held_parts, probe_store.root, version, table)
                    if (tier := tier_of(part)) is not None and tier[0] == state and tier[3] <= 10
                )
                for table in TABLES
                for state in STATES
            }
        finally:
            await probe.close()
        # alike to a few hundred bytes (their run lists' footers): four of the least pass three of the most
        assert 0 < max(groups) < _ROUND_BYTES and 4 * min(groups) > 3 * max(groups)
        group = max(groups)
        # room for three groups' parts: the first merge and two more, the fourth past the bound
        backend = _backend(store, merge_round_bytes=3 * group)
        try:
            await _held_runs(backend, 20, range(1, 12))
            merged = await backend.merge_round()
            assert merged is not None
            assert sum(len(one.written) for one in merged.merges) == 3
        finally:
            await backend.close()


class TestFailedOrCancelled:
    async def test_a_failed_round_leaves_the_base_current_and_nothing_reserved(
        self, store: SharedArrowStore, tmp_path: Path
    ) -> None:
        gate = tmp_path / "fail"
        backend = _backend(store, copy_hooks.MergesWhile(str(gate), fail=True))
        try:
            base = await _held_runs(backend, 20, range(1, 12))
            held, published = _reserved(store), store.status()["published"]
            gate.touch()
            with pytest.raises(RuntimeError, match="a merge failing"):
                await backend.merge_round()
            current = store.current
            assert current is not None and current.name == base
            assert (_reserved(store), store.status()["published"]) == (held, published)
            gate.unlink()
            merged = await backend.merge_round()
            assert merged is not None and _number(merged.version) == _number(base) + 1
        finally:
            await backend.close()

    async def test_a_cancelled_round_leaves_the_base_current_and_nothing_reserved(
        self, store: SharedArrowStore, tmp_path: Path
    ) -> None:
        gate = tmp_path / "hold"
        backend = _backend(store, copy_hooks.MergesWhile(str(gate)))
        try:
            base = await _held_runs(backend, 20, range(1, 12))
            held, published = _reserved(store), store.status()["published"]
            gate.touch()
            running = asyncio.create_task(backend.merge_round())
            for _ in range(500):  # 5 s at most for the round to reserve its result in the worker
                if _reserved(store) != held:
                    break
                await asyncio.sleep(0.01)
            assert _reserved(store) != held
            running.cancel()
            with pytest.raises(asyncio.CancelledError):
                await running
            gate.unlink()
            for _ in range(1_000):  # 10 s at most for the held job's result to be let go
                if _reserved(store) == held:
                    break
                await asyncio.sleep(0.01)
            current = store.current
            assert current is not None and current.name == base
            assert (_reserved(store), store.status()["published"]) == (held, published)
            merged = await backend.merge_round()
            assert merged is not None and len(merged.merges) == len(TABLES)
        finally:
            gate.unlink(missing_ok=True)
            await backend.close()


# -- the runs' times a round reads: the scopes a change touched alone (the owner's ruling, 2026-12-19) -------------

HELD = "held_runs"
HELD_SCHEMA = pa.schema(
    [
        pa.field("state", pa.string()),
        pa.field("run_id", pa.int64()),
        pa.field("data_time", pa.timestamp("us", tz="UTC")),
        pa.field("model", pa.string()),
    ]
)
HELD_RULE = PartRule(HELD, ("state", "run_id"), scope_column="state")
RUN_TIMES = RunTimes(
    table=HELD, scope_column="state", run_column="run_id", time_column="data_time", model_column="model"
)


def _states(count: int) -> tuple[str, ...]:
    return tuple(f"S{at:02d}" for at in range(count))


def _timed_run(run: int, states: Sequence[str], width: int = 20) -> list[ChangePage]:
    """one run's rows in every per-run table, and its held run (time and model) in each state."""
    count = len(states)
    rows = pa.table(
        {
            "state": pa.array(np.repeat(np.array(states), width), pa.string()),
            "run_id": pa.array(np.full(count * width, run), pa.int64()),
            "candidate_id": pa.array(np.tile(np.arange(width), count), pa.int64()),
            "votes": pa.array(np.full(count * width, run), pa.int64()),
        },
        schema=SCHEMA,
    )
    held = pa.table(
        {
            "state": pa.array(list(states), pa.string()),
            "run_id": pa.array([run] * count, pa.int64()),
            "data_time": pa.array([run * 60_000_000] * count, pa.timestamp("us", tz="UTC")),
            "model": pa.array(["m"] * count, pa.string()),
        },
        schema=HELD_SCHEMA,
    )
    return [*(ChangePage(ROWS, table, rows) for table in TABLES), ChangePage(ROWS, HELD, held)]


def _timed_backend(
    store: SharedArrowStore, merges: MergePolicy, *, merge_round_bytes: int = _ROUND_BYTES
) -> SharedCopyBackend:
    return SharedCopyBackend(
        store,
        {**dict.fromkeys(TABLES, SCHEMA), HELD: HELD_SCHEMA},
        {**{table: _rule(table) for table in TABLES}, HELD: HELD_RULE},
        merges=merges,
        run_times=RUN_TIMES,
        preload=(copy_hooks.__name__,),
        pack_below=0,
        merge_round_bytes=merge_round_bytes,
    )


def _asked(path: Path) -> list[tuple[str, int]]:
    """the scopes the recording policy was asked about since the file was cleared: each one's table and runs' rows."""
    if not path.exists():
        return []
    lines = path.read_text(encoding="utf-8").split()
    return [(lines[at], int(lines[at + 1])) for at in range(0, len(lines), 2)]


def _kept(monkeypatch: pytest.MonkeyPatch, backend: SharedCopyBackend) -> list[Any]:
    """every round the backend publishes, kept as the lane runs them."""
    rounds: list[Any] = []
    merge_round = backend.merge_round

    async def kept_round(scopes: frozenset[tuple[str, str]] | None = None) -> Any | None:
        # a cold start's round asked as merge_round() asks it
        merged = await (merge_round() if scopes is None else merge_round(scopes))
        if merged is not None:
            rounds.append(merged)
        return merged

    monkeypatch.setattr(backend, "merge_round", kept_round)
    return rounds


class TestRunTimesByScope:
    @pytest.mark.parametrize("states", [6, 50])
    async def test_a_round_reads_the_runs_of_the_states_a_change_touched_alone(
        self, store: SharedArrowStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, states: int
    ) -> None:
        asked = tmp_path / "asked"
        backend = _timed_backend(store, copy_hooks.RecordsRuns(str(asked)))
        rounds = _kept(monkeypatch, backend)
        lane = ApplyLane(backend)
        try:
            names = _states(states)
            # runs 1-10 in every state through the lane: its first round looks at every scope (a cold start)
            for run in range(1, 11):
                await lane.apply(_timed_run(run, names))
            await lane.drained()
            asked.unlink(missing_ok=True)
            rounds.clear()
            # run 11 in one state: its merges come due, every other state's runs and parts as they were
            await lane.apply(_timed_run(11, names[:1]))
            await lane.drained()
            # the policy was asked about that state alone, a table each, and handed its 11 runs
            # (the round after it looks at the state again, its parts rewritten, and finds nothing due)
            first = (await asyncio.to_thread(_asked, asked))[: len(TABLES)]
            assert sorted(first) == [(table, 11) for table in TABLES]
            assert {table for table, _ in await asyncio.to_thread(_asked, asked)} == set(TABLES)
            assert len(await asyncio.to_thread(_asked, asked)) == 2 * len(TABLES)
            # the runs' times read: that state's held-runs part, 11 rows, whatever the states held (6 or 50)
            assert rounds[0].run_rows == 11
            assert rounds[0].merged == len(TABLES)
        finally:
            await lane.close()
            await backend.close()

    async def test_a_cold_start_looks_at_every_scope_once(
        self, store: SharedArrowStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        asked = tmp_path / "asked"
        names = _states(6)
        made = _timed_backend(store, copy_hooks.RecordsRuns(str(asked)))
        try:
            for run in range(1, 6):
                await made.apply(_timed_run(run, names))
        finally:
            await made.close()
        # a fresh backend and lane over the store held: the first round looks at every state of every table
        backend = _timed_backend(store, copy_hooks.RecordsRuns(str(asked)))
        rounds = _kept(monkeypatch, backend)
        lane = ApplyLane(backend)
        try:
            asked.unlink(missing_ok=True)
            await lane.apply(_timed_run(6, names[:1]))
            await lane.drained()
            assert len(await asyncio.to_thread(_asked, asked)) == len(TABLES) * len(names)
            asked.unlink()
            # the next change looks at its own state alone
            await lane.apply(_timed_run(7, names[:1]))
            await lane.drained()
            assert sorted(await asyncio.to_thread(_asked, asked)) == [(table, 7) for table in TABLES]
            assert rounds == []  # nothing came due: no round published
        finally:
            await lane.close()
            await backend.close()

    async def test_scopes_left_due_by_the_bound_are_looked_at_next_round_with_no_new_change(
        self, store: SharedArrowStore, tmp_path: Path
    ) -> None:
        asked = tmp_path / "asked"
        names = _states(6)
        backend = _timed_backend(store, copy_hooks.RecordsRuns(str(asked)), merge_round_bytes=0)
        try:
            for run in range(1, 12):
                await backend.apply(_timed_run(run, names))
            first = await backend.merge_round(None)
            assert first is not None and first.merged == 1
            merged = {(one.table, tier_scope_of(one)) for one in first.merges}
            # every other (table, state) is still due: handed to the next round, which a change never named
            due = {(table, state) for table in TABLES for state in names}
            assert due - merged <= first.left
            seen = set(merged)
            left = first.left
            while (done := await backend.merge_round(left)) is not None:
                seen |= {(one.table, tier_scope_of(one)) for one in done.merges}
                left = done.left
            assert seen == due
        finally:
            await backend.close()

    async def test_a_failed_rounds_scopes_carry_to_the_next_round(
        self, store: SharedArrowStore, tmp_path: Path
    ) -> None:
        gate = tmp_path / "fail"
        backend = _timed_backend(store, copy_hooks.MergesWhile(str(gate), fail=True))
        lane = ApplyLane(backend)
        try:
            for run in range(1, 11):
                await lane.apply(_timed_run(run, ("VA",)))
            await lane.apply(_timed_run(1, ("NC",)))
            await lane.drained()
            gate.touch()
            # VA's merge comes due; its round fails, the copy as it was
            await lane.apply(_timed_run(11, ("VA",)))
            await lane.drained()
            error = lane.status().last_error
            assert error is not None and "a merge failing" in error
            gate.unlink()
            # a change to NC alone: its round still looks at VA, handed before and never looked at
            await lane.apply(_timed_run(2, ("NC",)))
            await lane.drained()
            current = store.current
            assert current is not None
            for table in TABLES:
                assert tier_part("VA", 1, 1, 10) in await asyncio.to_thread(held_parts, store.root, current.name, table)
        finally:
            gate.unlink(missing_ok=True)
            await lane.close()
            await backend.close()


def tier_scope_of(merged: Merged) -> str:
    """the state a round's merge of one table merged (one group in it)."""
    found = tier_of(merged.written[0])
    assert found is not None
    return found[0]


# -- the boundary review of #1605 (2026-12-19) ----------------------------------------------------------------------


class TestReviewed:
    async def test_a_round_whose_close_fails_after_its_publish_never_gives_its_name_to_the_next_change(
        self, store: SharedArrowStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # the round's result let go raising once its publish landed: the next change took the round's name, its
        # publish found that version made and kept it as it was, and the change's rows were lost saying nothing
        backend = _backend(store)
        try:
            await _held_runs(backend, 20, range(1, 12))
            close = MappedSegment.close
            raised: list[bool] = []

            def fails_once(self: MappedSegment, **kwargs: object) -> None:
                close(self)
                if not raised:
                    raised.append(True)
                    raise OSError("the round's result let go failing")

            monkeypatch.setattr(MappedSegment, "close", fails_once)
            with pytest.raises(OSError, match="let go failing"):
                await backend.merge_round()
            monkeypatch.setattr(MappedSegment, "close", close)
            current = store.current
            assert current is not None
            merged = current.name
            applied = await backend.apply(_run(12, 20))
            assert applied.version != merged
            current = store.current
            assert current is not None and current.name == applied.version
            for table in TABLES:
                assert any(
                    part.startswith("AK-r000000000012")
                    for part in await asyncio.to_thread(held_parts, store.root, current.name, table)
                )
        finally:
            await backend.close()

    async def test_a_hooks_let_go_moves_the_scopes_its_parts_are_of(self, store: SharedArrowStore) -> None:
        backend = _timed_backend(store, copy_hooks.RecordsRuns(str(store.root / "unused")))
        try:
            part = tier_part("VA", 0, 3, 3)
            applied = Applied(
                version="c-1",
                parts={},
                rows=0,
                written_bytes=0,
                worker=0,
                let_go=LetGone(version="c-2", parts={"runs_a": {part: False}, HELD: {"NC": True}}, rows={}),
            )
            assert backend.merge_scopes(applied) == {("runs_a", "VA"), (HELD, "NC")}
        finally:
            await backend.close()

    async def test_a_round_takes_at_most_its_count_of_merges_and_a_queued_change_waits_for_one(
        self, store: SharedArrowStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 18 tiny merges due, no byte bound reached: four a round
        backend = _backend(store, merge_round_most=4)
        rounds = _kept(monkeypatch, backend)
        lane = ApplyLane(backend)
        try:
            await _held_runs(backend, 20, range(1, 11))
            first = await lane.submit(_run(11, 20))
            queued = await lane.submit(_run(12, 20))
            made_due, behind = await first, await queued
            await lane.drained()
            assert _number(behind.version) == _number(made_due.version) + 2
            assert rounds[0].merged == 4
            assert all(one.merged <= 4 for one in rounds)
            assert sum(one.merged for one in rounds) == MERGES_DUE
        finally:
            await lane.close()
            await backend.close()
