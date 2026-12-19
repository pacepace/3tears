"""The copy's merges publish a round at a time (:meth:`SharedCopyBackend.merge_round`, the apply lane's merge turn):
every merge due, across tables and scopes, written in the apply worker as one job and published as one version,
rewriting only the merged parts; bounded, so a change queued behind a round waits for one bounded round; and a round
that fails or is cancelled leaves the copy's base version current and nothing of it reserved.

Why (prod, 2026-12-19, reports' pod log): a version a merge made 355 shared versions in 24 minutes, 9 a second at
peaks, and the store held 6.84 of its 8 GiB while the superseded versions waited to be let go."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from pathlib import Path

import numpy as np
import pyarrow as pa
import pytest

from packages.core.tests.unit.collections import copy_hooks
from threetears.core.collections.copy_lane import ApplyLane
from threetears.core.collections.copy_parts import PartRule, tier_of, tier_part
from threetears.core.collections.shared_copy import (
    MERGE_ROUND_BYTES,
    ROWS,
    ChangePage,
    MergePolicy,
    MergeRound,
    SharedCopyBackend,
    file_name,
    held_parts,
)
from threetears.core.shared_arrow import SharedArrowStore, VersionFile, version_files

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


def _backend(store: SharedArrowStore, merges: MergePolicy | None = None, **kwargs: int) -> SharedCopyBackend:
    # tier merges themselves, the small scopes unpacked (packing: test_copy_bounded_files)
    return SharedCopyBackend(
        store,
        dict.fromkeys(TABLES, SCHEMA),
        {table: _rule(table) for table in TABLES},
        merges=merges,
        preload=(copy_hooks.__name__,),
        pack_below=0,
        **kwargs,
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
        backend = _backend(store)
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
            written = _written(store.root, current.name)
            assert set(written) == {
                file_name(table, tier_part(state, 1, 1, 10)) for table in TABLES for state in STATES
            }
            merged_rows = 0
            for held in written.values():
                with pa.memory_map(str(held.path), "r") as source:
                    merged_rows += pa.ipc.open_file(source).read_all().num_rows
            # rows read and written: the ten merged runs of each (table, state), the change's run 11 left as it was
            assert merged_rows == MERGES_DUE * 10 * width
        finally:
            await lane.close()
            await backend.close()

    @pytest.mark.parametrize("width", [20, 400])
    async def test_the_rounds_bytes_are_its_merged_parts_bytes(self, store: SharedArrowStore, width: int) -> None:
        backend = _backend(store)
        try:
            await _held_runs(backend, width, range(1, 12))
            merged = await backend.merge_round()
            assert merged is not None
            assert len(merged.merges) == len(TABLES)  # one a table, its states' merges in it
            assert merged.merged == MERGES_DUE
            assert sum(len(one.written) for one in merged.merges) == MERGES_DUE
            assert {one.version for one in merged.merges} == {merged.version}
            written = _written(store.root, merged.version)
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
        rounds: list[MergeRound] = []
        merge_round = backend.merge_round

        async def kept_round() -> MergeRound | None:
            merged = await merge_round()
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
            files = version_files(probe_store.root, version)
            groups = {
                sum(
                    files[file_name(table, part)].nbytes
                    for part in held_parts(probe_store.root, version, table)
                    if (tier := tier_of(part)) is not None and tier[0] == state and tier[3] <= 10
                )
                for table in TABLES
                for state in STATES
            }
        finally:
            await probe.close()
        # alike to a few hundred bytes (their run lists' footers): four of the least pass three of the most
        assert 0 < max(groups) < MERGE_ROUND_BYTES and 4 * min(groups) > 3 * max(groups)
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
