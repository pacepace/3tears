"""The hooks a product's settle and retention plug into the shared copy
(:mod:`threetears.core.collections.shared_copy`): rows let go after a change, by key and inside a pack; the deleted rows as held and the applied version read in the
worker; a whole settle after a start that read L3 whole; a merge policy that sees each run's time and model; and a
table cut by its declared scope from its first change, at every size. Each fails on the copy before these hooks (reports R-1)."""

from __future__ import annotations

import asyncio
import os
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import numpy as np
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.ipc as ipc
import pytest
from prometheus_client import REGISTRY

from packages.core.tests.unit.collections import copy_hooks
from threetears.core.collections.copy_follower import FollowedTable
from threetears.core.collections.copy_parts import (
    WHOLE_PART,
    DeclaredTable,
    PartDeclaration,
    PartRule,
    is_pack,
    tier_of,
    tier_part,
)
from threetears.core.collections.schema_backed import BIGINT_TYPE, STRING_TYPE, Column
from threetears.core.collections.shared_copy import (
    KEYS,
    ROWS,
    ApplyHooks,
    ChangePage,
    MergePolicy,
    RunTimes,
    SharedCopyBackend,
    held_parts,
)
from threetears.core.shared_arrow import SharedArrowStore, read_version
from threetears.core.testing.calibrate import budget_problem

SCHEMA = pa.schema(
    [
        pa.field("state", pa.string()),
        pa.field("office_key", pa.string()),
        pa.field("candidate_id", pa.int64()),
        pa.field("votes", pa.int64()),
    ]
)
_KEY = ("state", "office_key", "candidate_id")
BY_STATE = PartRule("results", _KEY, scope_column="state")

RUN_SCHEMA = pa.schema(
    [
        pa.field("state", pa.string()),
        pa.field("run_id", pa.int64()),
        pa.field("candidate_id", pa.int64()),
        pa.field("votes", pa.int64()),
    ]
)
_RUN_KEY = ("state", "run_id", "candidate_id")
BY_RUN = PartRule("by_run", _RUN_KEY, scope_column="state", run_column="run_id")

HELD_RUNS_SCHEMA = pa.schema(
    [
        pa.field("state", pa.string()),
        pa.field("run_id", pa.int64()),
        pa.field("source", pa.string()),
        pa.field("data_time", pa.string()),
        pa.field("model_version", pa.string()),
    ]
)
HELD_RUNS = PartRule("held_runs", ("state", "run_id", "source"))

_STATES = ("AZ", "GA", "NC", "PA", "VA")


def _rows(state: str, count: int, *, votes: int = 1, start: int = 0) -> pa.Table:
    return pa.table(
        {
            "state": pa.array([state] * count, pa.string()),
            "office_key": pa.array(["G"] * count, pa.string()),
            "candidate_id": pa.array(np.arange(start, start + count), pa.int64()),
            "votes": pa.array(np.full(count, votes), pa.int64()),
        },
        schema=SCHEMA,
    )


def _run_rows(state: str, run: int, count: int) -> pa.Table:
    return pa.table(
        {
            "state": pa.array([state] * count, pa.string()),
            "run_id": pa.array([run] * count, pa.int64()),
            "candidate_id": pa.array(np.arange(count), pa.int64()),
            "votes": pa.array(np.full(count, run), pa.int64()),
        },
        schema=RUN_SCHEMA,
    )


def _held(store: SharedArrowStore, table: str, schema: pa.Schema, version: str | None = None) -> pa.Table:
    """a table's rows as a version (the current one by default) holds them, in key order."""
    if version is None:
        current = store.current
        assert current is not None
        version = current.name
    with read_version(store.root, version) as mapped:
        rows = mapped.tables.get(table, schema.empty_table())
        held = pa.table({name: rows[name].combine_chunks() for name in schema.names}, schema=schema)
    return held.sort_by([(column, "ascending") for column in schema.names]).combine_chunks()


def _inodes(store: SharedArrowStore, table: str) -> dict[str, int]:
    current = store.current
    assert current is not None
    return {part: os.stat(path).st_ino for part, path in held_parts(store.root, current.name, table).items()}


@pytest.fixture
def store(tmp_path: Path) -> SharedArrowStore:
    return SharedArrowStore(tmp_path / "shm", max_bytes=1 << 30)


async def _backend(
    store: SharedArrowStore,
    tables: Sequence[tuple[str, pa.Schema, PartRule]],
    *,
    hooks: ApplyHooks | None = None,
    merges: MergePolicy | None = None,
    pack_below: int = 0,
    run_times: RunTimes | None = None,
    declared: PartDeclaration | None = None,
) -> SharedCopyBackend:
    return SharedCopyBackend(
        store,
        {name: schema for name, schema, _ in tables},
        {name: rule for name, _, rule in tables},
        hooks=hooks,
        merges=merges,
        preload=(copy_hooks.__name__,),
        pack_below=pack_below,
        run_times=run_times,
        declared=declared,
    )


class TestLetGo:
    async def test_rows_of_the_changes_own_table_are_let_go_by_key_in_a_publish_after_it(
        self, store: SharedArrowStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Flips if a hook cannot delete rows of a table the change carried (``derive``'s pages to such a table were
        dropped), or if they go in the change's own publish: the change's version shows them, the one after it does
        not, and only the part holding them is rewritten."""
        gone = (("VA", "G", 3), ("VA", "G", 4))
        backend = await _backend(store, [("results", SCHEMA, BY_STATE)], hooks=copy_hooks.LetsGo("results", _KEY, gone))
        # each version as the store publishes it, read before the next one supersedes it (a superseded version is let
        # go once unheld): the change's own, then the let-go's
        seen: list[tuple[str, int]] = []
        publish = store.publish

        def reading(version: str, tables: Any, *, base: str | None = None) -> Any:
            published = publish(version, tables, base=base)
            seen.append((version, _held(store, "results", SCHEMA, version).num_rows))
            return published

        monkeypatch.setattr(store, "publish", reading)
        try:
            rows = pa.concat_tables([_rows(state, 10) for state in _STATES])
            applied = await backend.apply([ChangePage(ROWS, "results", rows)])
            assert applied.let_go is not None
            assert seen == [(applied.version, 50), (applied.let_go.version, 48)]
            assert applied.let_go is not None and applied.let_go.version is not None
            assert store.current is not None and store.current.name == applied.let_go.version
            assert applied.let_go.version != applied.version
            assert applied.let_go.parts == {"results": {"VA": True}}
            assert applied.let_go.rows == {"results": 2}
            after = await asyncio.to_thread(_held, store, "results", SCHEMA)
            va = after.filter(pc.equal(after["state"], "VA"))
            assert sorted(va["candidate_id"].to_pylist()) == [0, 1, 2, 5, 6, 7, 8, 9]
            assert after.num_rows == 48
        finally:
            await backend.close()

    async def test_a_whole_run_is_let_go_inside_a_pack_its_other_scopes_kept(self, store: SharedArrowStore) -> None:
        """Flips if a let-go drops a pack whole, or cannot reach a packed scope's rows: a run of one small state let go
        by its scope and run rewrites the pack holding it, every other state's and run's rows in it kept."""
        backend = await _backend(
            store,
            [("by_run", RUN_SCHEMA, BY_RUN)],
            hooks=copy_hooks.LetsGo("by_run", ("state", "run_id"), (("VA", 1),)),
            pack_below=1 << 20,
        )
        try:
            rows = pa.concat_tables([_run_rows(state, run, 20) for state in ("AZ", "GA", "VA") for run in (1, 2, 3)])
            applied = await backend.apply([ChangePage(ROWS, "by_run", rows)], whole={"by_run"})
            # the applied version is superseded by the let-go's publish inside apply, and goes as soon as the apply
            # worker moves onto that (nothing holds it): what it held is read from what the apply says it wrote
            parts = applied.parts["by_run"]
            assert len(parts) == 1 and all(is_pack(part) and written for part, written in parts.items()), parts
            assert applied.rows == 180
            assert applied.let_go is not None
            assert applied.let_go.parts == {"by_run": {next(iter(parts)): True}}
            assert applied.let_go.rows == {"by_run": 20}
            after = await asyncio.to_thread(_held, store, "by_run", RUN_SCHEMA)
            assert after.num_rows == 160
            left = after.filter(pc.equal(after["state"], "VA"))
            assert sorted(set(left["run_id"].to_pylist())) == [2, 3]
            assert sorted(set(after["state"].to_pylist())) == ["AZ", "GA", "VA"]
        finally:
            await backend.close()

    async def test_a_run_is_let_go_from_a_table_over_the_floor_still_one_part(self, store: SharedArrowStore) -> None:
        """Flips if a let-go by scope and run skips a split table's one part as no scope's: ``by_run`` crossed into
        split (its rule now cuts by state) but no change has re-cut it, so its rows are all in its one part; a run of
        one state let go by its scope and run is let go from that part, every other row kept (reports R-2: a replica
        rebuilt from L3 kept every run its whole settle let go, 2026-11-25)."""
        backend = await _backend(
            store,
            [("results", SCHEMA, BY_STATE), ("by_run", RUN_SCHEMA, PartRule("by_run", _RUN_KEY))],
            hooks=copy_hooks.LetsGoWith("by_run", ("state", "run_id"), (("VA", 1),), when="results"),
        )
        try:
            rows = pa.concat_tables([_run_rows(state, run, 20) for state in ("AZ", "GA", "VA") for run in (1, 2, 3)])
            await backend.apply([ChangePage(ROWS, "by_run", rows)])
            current = store.current
            assert current is not None
            assert set(await asyncio.to_thread(held_parts, store.root, current.name, "by_run")) == {WHOLE_PART}
            backend.use_rules({**backend.rules, "by_run": BY_RUN})
            applied = await backend.apply([ChangePage(ROWS, "results", _rows("GA", 3))])
            assert applied.let_go is not None
            assert applied.let_go.rows == {"by_run": 20}
            assert applied.let_go.parts == {"by_run": {WHOLE_PART: True}}
            after = await asyncio.to_thread(_held, store, "by_run", RUN_SCHEMA)
            assert after.num_rows == 160
            left = after.filter(pc.equal(after["state"], "VA"))
            assert sorted(set(left["run_id"].to_pylist())) == [2, 3]
        finally:
            await backend.close()


def _written_rows(store: SharedArrowStore, version: str, table: str, parts: Any) -> int:
    """the rows of the parts a change wrote (``Applied.parts``' True), read from its version."""
    files = held_parts(store.root, version, table)
    written = [part for part, wrote in (parts.get(table) or {}).items() if wrote]
    with read_version(store.root, version):  # held while its parts are read
        return sum(ipc.open_file(str(files[part])).read_all().num_rows for part in written)


#: the backfill: each state's newest run first, then 24 older runs newest first, two states a change
_BACKFILL = [30, *range(29, 5, -1)]


class TestLeaveOut:
    """the change's own rows its hooks would let go at once are never written (``LeaveOutHooks``): a backfill's older
    runs (reports, 2026-12-06: 8.54M rows written then let go in a whole load, the let-go version ~3 GiB, 105 s)."""

    async def test_a_backfill_holds_after_each_change_what_write_then_let_go_holds(
        self, store: SharedArrowStore, tmp_path: Path
    ) -> None:
        """Flips if leaving out changes what the copy holds: after every change of a newest-first backfill (a newer run
        and an older one in one change among them, and a held run written again), the copy holds exactly the rows the
        write and its let-go leave."""
        reference_store = SharedArrowStore(tmp_path / "reference", max_bytes=1 << 30)
        leaving = await _backend(store, [("by_run", RUN_SCHEMA, BY_RUN)], hooks=copy_hooks.LeavesOutOlderRuns())
        writing = await _backend(reference_store, [("by_run", RUN_SCHEMA, BY_RUN)], hooks=copy_hooks.KeepsNewestRun())
        try:
            changes = [pa.concat_tables([_run_rows(s, run, 20) for s in ("GA", "VA")]) for run in _BACKFILL]
            # a newer run and an older one in one change; the newest run written again; an older run again
            changes += [
                pa.concat_tables([_run_rows("VA", 31, 20), _run_rows("VA", 4, 20), _run_rows("GA", 3, 20)]),
                _run_rows("VA", 31, 20),
                _run_rows("GA", 29, 20),
            ]
            for at, rows in enumerate(changes):
                await leaving.apply([ChangePage(ROWS, "by_run", rows)])
                await writing.apply([ChangePage(ROWS, "by_run", rows)])
                kept = await asyncio.to_thread(_held, store, "by_run", RUN_SCHEMA)
                assert kept.equals(await asyncio.to_thread(_held, reference_store, "by_run", RUN_SCHEMA)), at
            assert sorted(set(zip(kept["state"].to_pylist(), kept["run_id"].to_pylist(), strict=True))) == [
                ("GA", 30),
                ("VA", 31),
            ]
        finally:
            await leaving.close()
            await writing.close()

    async def test_a_change_whose_rows_are_all_let_go_writes_none_and_publishes_no_let_go(
        self, store: SharedArrowStore
    ) -> None:
        """Flips on a copy that writes a backfill's older runs and lets them go after (no ``leave_out``): over 24
        backfill changes every row is let go as it lands, so none is written and no let-go version is published;
        the rows written are the rows kept."""
        backend = await _backend(store, [("by_run", RUN_SCHEMA, BY_RUN)], hooks=copy_hooks.LeavesOutOlderRuns())
        try:
            written = 0
            for run in _BACKFILL:
                rows = pa.concat_tables([_run_rows(s, run, 20) for s in ("GA", "VA")])
                applied = await backend.apply([ChangePage(ROWS, "by_run", rows)])
                if run == _BACKFILL[0]:
                    written += await asyncio.to_thread(_written_rows, store, applied.version, "by_run", applied.parts)
                    continue
                assert applied.let_go is None, run
                assert not any((applied.parts.get("by_run") or {}).values()), (run, applied.parts)
                assert applied.written_bytes == 0, run
            kept = await asyncio.to_thread(_held, store, "by_run", RUN_SCHEMA)
            assert written == kept.num_rows == 40
        finally:
            await backend.close()


class TestSettleInputs:
    async def test_the_settle_sees_deleted_rows_as_held_and_reads_the_applied_version(
        self, store: SharedArrowStore
    ) -> None:
        """Flips if the hooks see only the deleted keys, or cannot read a table the change did not carry: the deleted
        rows come with every column as the version held them, and the touched state's rows of ``lookup`` are read from
        the version with the change applied, in the apply worker."""
        lookup = PartRule("lookup", _KEY, scope_column="state")
        gone_rule = PartRule(copy_hooks.GONE, _KEY)
        seen_rule = PartRule(copy_hooks.SEEN, ("state",))
        backend = await _backend(
            store,
            [
                ("results", SCHEMA, BY_STATE),
                ("lookup", SCHEMA, lookup),
                (copy_hooks.GONE, SCHEMA, gone_rule),
                (copy_hooks.SEEN, copy_hooks.SEEN_SCHEMA, seen_rule),
            ],
            hooks=copy_hooks.SettleInputs(),
        )
        try:
            first = [
                ChangePage(ROWS, "results", pa.concat_tables([_rows(state, 5, votes=7) for state in _STATES])),
                ChangePage(ROWS, "lookup", pa.concat_tables([_rows(state, n + 1) for n, state in enumerate(_STATES)])),
            ]
            await backend.apply(first)
            deleted = _rows("GA", 2, votes=7).select(list(_KEY))
            applied = await backend.apply([ChangePage(KEYS, "results", deleted)])
            assert applied.worker != os.getpid()
            gone = await asyncio.to_thread(_held, store, copy_hooks.GONE, SCHEMA)
            assert gone.equals(_rows("GA", 2, votes=7).sort_by([(c, "ascending") for c in SCHEMA.names]))
            seen = await asyncio.to_thread(_held, store, copy_hooks.SEEN, copy_hooks.SEEN_SCHEMA)
            # GA, the state the change touched, holds 2 lookup rows (``n + 1``); the first change touched every state
            assert dict(zip(seen["state"].to_pylist(), seen["rows"].to_pylist(), strict=True))["GA"] == 2
        finally:
            await backend.close()

    async def test_a_table_over_the_floor_still_one_part_is_read_by_scope(self, store: SharedArrowStore) -> None:
        """Flips if ``AppliedTables.table(scopes=)`` skips a split table's one part as no scope's: ``lookup`` crossed
        into split (its rule now cuts by state) but no change has re-cut it, so its rows are all in its one part; read
        by the touched state, it gives that state's rows of it, never none (reports R-1: a derived table's old rows
        were left in place, 2026-11-25)."""
        gone_rule = PartRule(copy_hooks.GONE, _KEY)
        seen_rule = PartRule(copy_hooks.SEEN, ("state",))
        backend = await _backend(
            store,
            [
                ("results", SCHEMA, BY_STATE),
                ("lookup", SCHEMA, PartRule("lookup", _KEY)),
                (copy_hooks.GONE, SCHEMA, gone_rule),
                (copy_hooks.SEEN, copy_hooks.SEEN_SCHEMA, seen_rule),
            ],
            hooks=copy_hooks.SettleInputs(),
        )

        def lookup_parts() -> set[str]:
            current = store.current
            assert current is not None
            return set(held_parts(store.root, current.name, "lookup"))

        try:
            lookup = pa.concat_tables([_rows(state, n + 1) for n, state in enumerate(_STATES)])
            # held as one part, and touching no scope (a table held whole names none): nothing is seen yet
            await backend.apply([ChangePage(ROWS, "lookup", lookup)])
            assert await asyncio.to_thread(lookup_parts) == {WHOLE_PART}
            assert (await asyncio.to_thread(_held, store, copy_hooks.SEEN, copy_hooks.SEEN_SCHEMA)).num_rows == 0
            backend.use_rules({**backend.rules, "lookup": PartRule("lookup", _KEY, scope_column="state")})
            await backend.apply([ChangePage(ROWS, "results", _rows("GA", 3))])
            # the change carried no lookup row: it is still one part, read by GA
            assert await asyncio.to_thread(lookup_parts) == {WHOLE_PART}
            seen = await asyncio.to_thread(_held, store, copy_hooks.SEEN, copy_hooks.SEEN_SCHEMA)
            assert dict(zip(seen["state"].to_pylist(), seen["rows"].to_pylist(), strict=True)) == {"GA": 2}
        finally:
            await backend.close()


class TestWholeSettle:
    async def test_changes_before_a_whole_settle_derive_nothing_and_it_settles_every_scope_in_one_publish(
        self, store: SharedArrowStore
    ) -> None:
        """Flips with no whole settle: deferred, a change derives nothing; the whole settle derives every state's
        totals and lets go of the rows of no votes in one version; changes after it derive as they apply."""
        totals = PartRule(copy_hooks.TOTALS, ("state",))
        backend = await _backend(
            store,
            [("results", SCHEMA, BY_STATE), (copy_hooks.TOTALS, copy_hooks.TOTALS_SCHEMA, totals)],
            hooks=copy_hooks.WholeTotals(),
        )
        try:
            backend.defer_hooks_until_whole()
            assert backend.whole_settle_due
            rows = pa.concat_tables(
                [_rows(state, 4, votes=2) for state in _STATES] + [_rows("VA", 3, votes=0, start=10)]
            )
            await backend.apply([ChangePage(ROWS, "results", rows)], whole={"results"})
            assert (await asyncio.to_thread(_held, store, copy_hooks.TOTALS, copy_hooks.TOTALS_SCHEMA)).num_rows == 0
            before = store.current
            assert before is not None
            settled = await backend.settle_whole()
            assert settled is not None
            assert not backend.whole_settle_due
            assert settled.version == f"c-{int(before.name[2:]) + 1}"
            assert store.current is not None and store.current.name == settled.version
            held = await asyncio.to_thread(_held, store, copy_hooks.TOTALS, copy_hooks.TOTALS_SCHEMA)
            assert dict(zip(held["state"].to_pylist(), held["votes"].to_pylist(), strict=True)) == dict.fromkeys(
                _STATES, 8
            )
            results = await asyncio.to_thread(_held, store, "results", SCHEMA)
            assert results.num_rows == 20 and pc.min(results["votes"]).as_py() == 2
            assert settled.let_go is not None and settled.let_go.rows == {"results": 3}
            # derived as it applies from here
            await backend.apply([ChangePage(ROWS, "results", _rows("AZ", 1, votes=100, start=50))])
            held = await asyncio.to_thread(_held, store, copy_hooks.TOTALS, copy_hooks.TOTALS_SCHEMA)
            assert dict(zip(held["state"].to_pylist(), held["votes"].to_pylist(), strict=True))["AZ"] == 108
        finally:
            await backend.close()


async def test_a_whole_settle_of_100k_rows_keeps_its_budget(store: SharedArrowStore) -> None:
    """the speed test of the whole settle declared in shared_copy._settle_whole_job (derive_whole, a cold start's): a
    whole settle over 100,000 rows of 50 states (every scope read in the apply worker, its totals derived and
    published) within 2x of applying the same rows as one change with no hooks (the work its start already did: the
    rows read and published). Flips if the settle pays more than the rows' own apply over again."""
    states = [f"S{n:02d}" for n in range(50)]
    rows = pa.concat_tables([_rows(state, 2000, votes=2) for state in states])
    totals = PartRule(copy_hooks.TOTALS, ("state",))
    tables = [("results", SCHEMA, BY_STATE), (copy_hooks.TOTALS, copy_hooks.TOTALS_SCHEMA, totals)]
    took, baseline = [], []
    for _ in range(3):
        plain = await _backend(store, tables)
        try:
            began = time.perf_counter()
            await plain.apply([ChangePage(ROWS, "results", rows)], whole={"results"})
            baseline.append(time.perf_counter() - began)
        finally:
            await plain.close()
        backend = await _backend(store, tables, hooks=copy_hooks.WholeTotals())
        try:
            backend.defer_hooks_until_whole()
            await backend.apply([ChangePage(ROWS, "results", rows)], whole={"results"})
            began = time.perf_counter()
            assert await backend.settle_whole() is not None
            took.append(time.perf_counter() - began)
            assert (await asyncio.to_thread(_held, store, copy_hooks.TOTALS, copy_hooks.TOTALS_SCHEMA)).num_rows == len(
                states
            )
        finally:
            await backend.close()
    problem = budget_problem(f"a whole settle of {rows.num_rows} rows", min(took), min(baseline))
    assert problem is None, problem


def _let_go_rows(table: str) -> float:
    return REGISTRY.get_sample_value("shared_copy_let_go_rows_total", {"table": table}) or 0.0


class TestLetGoCounted:
    """the copy counts what its hooks let go, by table (``shared_copy_let_go_rows_total``, :attr:`SharedCopyBackend.
    let_go`), so a product reads it with no wrapper of its own (reports' ``CountedCopyBackend``, gone)."""

    async def test_each_change_adds_what_it_let_go_to_the_count_and_the_metric(self, store: SharedArrowStore) -> None:
        """Flips with no count: the backend's ``let_go`` stays empty and the metric does not move."""
        gone = (("VA", "G", 3), ("VA", "G", 4))
        backend = await _backend(store, [("results", SCHEMA, BY_STATE)], hooks=copy_hooks.LetsGo("results", _KEY, gone))
        try:
            assert backend.let_go == {}
            before = _let_go_rows("results")
            rows = pa.concat_tables([_rows(state, 10) for state in _STATES])
            await backend.apply([ChangePage(ROWS, "results", rows)])
            assert backend.let_go == {"results": 2}
            # the same rows again: written back, then let go again
            await backend.apply([ChangePage(ROWS, "results", _rows("VA", 10))])
            assert backend.let_go == {"results": 4}
            assert _let_go_rows("results") == before + 4
        finally:
            await backend.close()

    async def test_a_whole_settle_adds_what_it_let_go(self, store: SharedArrowStore) -> None:
        """Flips with the whole settle's let-go uncounted (reports counted it by wrapping ``settle_whole``)."""
        totals = PartRule(copy_hooks.TOTALS, ("state",))
        backend = await _backend(
            store,
            [("results", SCHEMA, BY_STATE), (copy_hooks.TOTALS, copy_hooks.TOTALS_SCHEMA, totals)],
            hooks=copy_hooks.WholeTotals(),
        )
        try:
            backend.defer_hooks_until_whole()
            rows = pa.concat_tables(
                [_rows(state, 4, votes=2) for state in _STATES] + [_rows("VA", 3, votes=0, start=10)]
            )
            await backend.apply([ChangePage(ROWS, "results", rows)], whole={"results"})
            assert backend.let_go == {}
            before = _let_go_rows("results")
            settled = await backend.settle_whole()
            assert settled is not None and settled.let_go is not None
            assert backend.let_go == {"results": 3}
            assert _let_go_rows("results") == before + 3
        finally:
            await backend.close()


class TestMergeSeesRunTimes:
    async def test_the_policy_merges_by_each_runs_time_and_model_from_the_held_runs(
        self, store: SharedArrowStore
    ) -> None:
        """Flips if a merge policy sees no runs' times: runs of one model an hour behind the newest merge, the newest
        run and a run of another model do not; a run named twice is seen once, at its newest time."""
        held_runs = pa.table(
            {
                "state": ["VA"] * 6,
                "run_id": [1, 2, 2, 3, 4, 5],
                "source": ["a", "a", "b", "a", "a", "a"],
                "data_time": [
                    "2026-11-03T20:00:00Z",
                    "2026-11-03T20:01:00Z",
                    "2026-11-03T20:02:00+00:00",
                    "2026-11-03T20:03:00Z",
                    "2026-11-03T20:04:00Z",
                    "2026-11-03T21:30:00Z",
                ],
                "model_version": ["m1", "m1", "m1", "m1", "m2", "m1"],
            },
            schema=HELD_RUNS_SCHEMA,
        )
        backend = await _backend(
            store,
            [("by_run", RUN_SCHEMA, BY_RUN), ("held_runs", HELD_RUNS_SCHEMA, HELD_RUNS)],
            merges=copy_hooks.OlderThan("m1", 3600.0),
            run_times=RunTimes("held_runs", "state", "run_id", "data_time", "model_version"),
        )
        try:
            await backend.apply([ChangePage(ROWS, "held_runs", held_runs)])
            for run in (1, 2, 3, 4, 5):
                await backend.apply([ChangePage(ROWS, "by_run", _run_rows("VA", run, 5))])
            merged = await backend.merge()
            assert merged is not None
            # each run VA never held lands in its change's arrival part (order C5; run 1 too since C6), marked with
            # the publish that made it: the held runs' change was publish 0, run r's publish r
            assert merged.parts == tuple(
                tier_part("VA", 0, run, run, origin="c", seq=run, ordinal=0) for run in (1, 2, 3)
            )
            assert merged.into == tier_part("VA", 1, 1, 3)
            assert await backend.merge() is None
        finally:
            await backend.close()


def _followed(name: str) -> FollowedTable:
    columns = (
        Column(name="state", column_type=STRING_TYPE),
        Column(name="office_key", column_type=STRING_TYPE),
        Column(name="candidate_id", column_type=BIGINT_TYPE),
        Column(name="votes", column_type=BIGINT_TYPE),
    )
    return FollowedTable(name=name, key=_KEY, columns=columns, scope=("state", "state:"))


class TestCutByItsScopeFromTheStart:
    """Pace, 2026-11-29: a scoped table is cut a part per scope value at every size, from its first change, never held
    whole under a size floor and re-cut whole as it grows."""

    async def test_a_small_scoped_table_is_cut_by_its_declared_scope_from_its_first_change(
        self, store: SharedArrowStore
    ) -> None:
        """Flips if a small table is held whole: declared with its scope and no hardcoded list, its first change of
        20 rows is cut a part a state, and the next change to one state rewrites that state's part alone."""
        declared = PartDeclaration(tables=(_followed("results"),))
        backend = await _backend(store, [("results", SCHEMA, declared.rules()["results"])])
        try:
            await backend.apply([ChangePage(ROWS, "results", _rows("VA", 20))])
            assert sorted(await asyncio.to_thread(_inodes, store, "results")) == ["VA"]
            await backend.apply(
                [ChangePage(ROWS, "results", pa.concat_tables([_rows(state, 200, start=100) for state in _STATES]))]
            )
            before = await asyncio.to_thread(_inodes, store, "results")
            await backend.apply([ChangePage(ROWS, "results", _rows("GA", 1, votes=9))])
            after = await asyncio.to_thread(_inodes, store, "results")
            assert sorted(after) == sorted(_STATES)
            assert {state for state in _STATES if after[state] != before[state]} == {"GA"}
            assert (await asyncio.to_thread(_held, store, "results", SCHEMA)).num_rows == 20 + 1000 + 1
        finally:
            await backend.close()

    async def test_a_per_run_table_is_tiered_by_the_change_that_takes_it_over_the_tier_floor(
        self, store: SharedArrowStore
    ) -> None:
        """Flips if a per-run table's shape is fixed as made, or the change after the crossing one re-cuts it whole:
        under the tier floor it is a part a state, all its runs in it; the change that takes it over the floor cuts
        it by state and run, and the next change to one state's run rewrites no other file (Pace, 2026-11-29)."""
        runs = DeclaredTable("by_run", _RUN_KEY, ("state", "state:"))
        declared = PartDeclaration(tables=(runs,), runs={"by_run": "run_id"}, floor=8_000)
        backend = await _backend(store, [("by_run", RUN_SCHEMA, declared.rules()["by_run"])], declared=declared)
        try:
            await backend.apply([ChangePage(ROWS, "by_run", _run_rows("VA", 1, 20))])
            assert sorted(await asyncio.to_thread(_inodes, store, "by_run")) == ["VA"]
            assert backend.rules["by_run"].run_column is None
            await backend.apply(
                [ChangePage(ROWS, "by_run", pa.concat_tables([_run_rows(s, r, 100) for s in _STATES for r in (2, 3)]))]
            )
            assert backend.rules["by_run"].run_column == "run_id"
            assert all(tier_of(part) is not None for part in await asyncio.to_thread(_inodes, store, "by_run"))
            before = await asyncio.to_thread(_inodes, store, "by_run")
            later = await backend.apply([ChangePage(ROWS, "by_run", _run_rows("GA", 4, 1))])
            assert later.rules_changed == frozenset()
            after = await asyncio.to_thread(_inodes, store, "by_run")
            assert all(after[part] == inode for part, inode in before.items() if part in after)
            assert (await asyncio.to_thread(_held, store, "by_run", RUN_SCHEMA)).num_rows == 20 + 1000 + 1
        finally:
            await backend.close()

    async def test_a_table_tiered_after_it_landed_is_cut_by_a_merge_not_by_the_next_change(
        self, store: SharedArrowStore
    ) -> None:
        """Flips if the first change after a table's rule tiered it (a reload landed it a part a state over the
        floor) rewrites it whole: a merge re-cuts it in tiers as a publish of its own, and the change after rewrites
        no other file (91,233 rows of reports' first LSF run after a start, 2026-11-28)."""
        backend = await _backend(store, [("by_run", RUN_SCHEMA, PartRule("by_run", _RUN_KEY, scope_column="state"))])
        try:
            rows = pa.concat_tables([_run_rows(s, r, 50) for s in _STATES for r in (1, 2, 3)])
            await backend.apply([ChangePage(ROWS, "by_run", rows)])
            assert sorted(await asyncio.to_thread(_inodes, store, "by_run")) == sorted(_STATES)
            backend.use_rules({"by_run": BY_RUN})
            merged = await backend.merge()
            assert merged is not None and merged.table == "by_run"
            assert all(tier_of(part) is not None for part in await asyncio.to_thread(_inodes, store, "by_run"))
            assert (await asyncio.to_thread(_held, store, "by_run", RUN_SCHEMA)).num_rows == rows.num_rows
            before = await asyncio.to_thread(_inodes, store, "by_run")
            await backend.apply([ChangePage(ROWS, "by_run", _run_rows("GA", 4, 1))])
            after = await asyncio.to_thread(_inodes, store, "by_run")
            assert all(after[part] == inode for part, inode in before.items() if part in after)
        finally:
            await backend.close()

    async def test_a_whole_change_over_the_tier_floor_lands_in_tiers_at_once(self, store: SharedArrowStore) -> None:
        """Flips if a start's whole read of a big per-run table lands a part a state, for the next change to cut it
        again whole in tiers (91,264 rows of reports' first LSF run after a start, 2026-11-28)."""
        runs = DeclaredTable("by_run", _RUN_KEY, ("state", "state:"))
        declared = PartDeclaration(tables=(runs,), runs={"by_run": "run_id"}, floor=8_000)
        backend = await _backend(store, [("by_run", RUN_SCHEMA, declared.rules()["by_run"])], declared=declared)
        try:
            rows = pa.concat_tables([_run_rows(s, r, 100) for s in _STATES for r in (1, 2)])
            await backend.apply([ChangePage(ROWS, "by_run", rows)], whole={"by_run"})
            assert backend.rules["by_run"].run_column == "run_id"
            assert all(tier_of(part) is not None for part in await asyncio.to_thread(_inodes, store, "by_run"))
            before = await asyncio.to_thread(_inodes, store, "by_run")
            changed = await backend.apply([ChangePage(ROWS, "by_run", _run_rows("GA", 3, 1))])
            assert changed.rules_changed == frozenset()
            after = await asyncio.to_thread(_inodes, store, "by_run")
            assert all(after[part] == inode for part, inode in before.items() if part in after)
        finally:
            await backend.close()

    @pytest.mark.parametrize("runs", [4, 12])
    async def test_a_whole_settle_publishes_a_derived_table_over_the_tier_floor_in_its_final_shape(
        self, store: SharedArrowStore, runs: int
    ) -> None:
        """Flips if a whole settle cuts a derived per-run table by the rule held before it and leaves the crossing to
        the regrow after its publish: then the next change to one run re-cuts every part of the table, its rows
        written growing with the table (reports' prod roll, 2026-12-20: ``lsf_figure_holders``, ``lsf_needle_rows``
        and ``lsf_projections_newest`` re-cut whole, 51 parts and 31,208 rows, after every start). Cut by the rule its
        own size names, the settle changes no rule after it, and the next one-row change rewrites the one part that
        row lands in (one state's of five), at 4 runs held a state and at 12."""
        shape = DeclaredTable(copy_hooks.RUNS, _RUN_KEY, ("state", "state:"))
        declared = PartDeclaration(tables=(_followed("results"), shape), runs={copy_hooks.RUNS: "run_id"}, floor=8_000)
        rules = declared.rules()
        assert rules[copy_hooks.RUNS].run_column is None  # nothing held: under the floor
        backend = await _backend(
            store,
            [("results", SCHEMA, rules["results"]), (copy_hooks.RUNS, copy_hooks.RUNS_SCHEMA, rules[copy_hooks.RUNS])],
            hooks=copy_hooks.WholeRuns(source="results", runs=runs),
            declared=declared,
        )
        try:
            backend.defer_hooks_until_whole()
            await backend.apply(
                [ChangePage(ROWS, "results", pa.concat_tables([_rows(state, 4) for state in _STATES]))],
                whole={"results"},
            )
            settled = await backend.settle_whole()
            assert settled is not None
            assert settled.rules_changed == frozenset()
            assert backend.rules[copy_hooks.RUNS].run_column == "run_id"
            assert all(tier_of(part) is not None for part in await asyncio.to_thread(_inodes, store, copy_hooks.RUNS))
            held = (await asyncio.to_thread(_held, store, copy_hooks.RUNS, copy_hooks.RUNS_SCHEMA)).num_rows
            assert held == len(_STATES) * runs * 20
            before = await asyncio.to_thread(_inodes, store, copy_hooks.RUNS)
            row = pa.table(
                {"state": ["GA"], "run_id": [1], "candidate_id": [0], "votes": [99]}, schema=copy_hooks.RUNS_SCHEMA
            )
            changed = await backend.apply([ChangePage(ROWS, copy_hooks.RUNS, row)])
            assert changed.rules_changed == frozenset()
            after = await asyncio.to_thread(_inodes, store, copy_hooks.RUNS)
            rewritten = sorted(part for part, inode in before.items() if after.get(part) != inode)
            assert len(rewritten) == 1 and tier_of(rewritten[0]) is not None
            # the one part the row lands in, GA's tier (the settle lands each state's runs as one tier part, as a whole
            # change does): a fifth of the table at both sizes, never the table's every part re-cut
            assert changed.parts == {copy_hooks.RUNS: {rewritten[0]: True}}
            assert (
                await asyncio.to_thread(_written_rows, store, changed.version, copy_hooks.RUNS, changed.parts)
                == runs * 20
            )
            assert (await asyncio.to_thread(_held, store, copy_hooks.RUNS, copy_hooks.RUNS_SCHEMA)).num_rows == held
        finally:
            await backend.close()

    async def test_a_derived_table_declared_by_its_shape_alone_is_cut_by_its_scope(
        self, store: SharedArrowStore
    ) -> None:
        # the totals L3 does not hold: a name, a key and a scope, no L3 columns
        totals = DeclaredTable(copy_hooks.TOTALS, ("state",), ("state", "state:"))
        rules = PartDeclaration(tables=(_followed("results"), totals)).rules()
        assert rules[copy_hooks.TOTALS].scope_column == "state"
        backend = await _backend(
            store,
            [
                ("results", SCHEMA, rules["results"]),
                (copy_hooks.TOTALS, copy_hooks.TOTALS_SCHEMA, rules[copy_hooks.TOTALS]),
            ],
            hooks=copy_hooks.WholeTotals(),
        )
        try:
            await backend.apply([ChangePage(ROWS, "results", _rows("VA", 5))])
            assert sorted(await asyncio.to_thread(_inodes, store, copy_hooks.TOTALS)) == ["VA"]
            await backend.apply([ChangePage(ROWS, "results", _rows("GA", 3))])
            assert sorted(await asyncio.to_thread(_inodes, store, copy_hooks.TOTALS)) == ["GA", "VA"]
        finally:
            await backend.close()
