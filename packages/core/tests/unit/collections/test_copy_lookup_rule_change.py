"""A copy lookup reads a table by the rule its version was cut by, never the backend's rule of the moment
(``copy_queries.CopyQueries.lookup``, ``shared_copy.recorded_rule``).

**The window** (2026-12-03). The copy's backend changes a table's rule (``SharedCopyBackend.use_rules``; its own
re-tiering, ``_tiered_before`` and ``_regrown``) before the table is re-cut: its parts keep the old shape until the next
change to it rewrites them. A lookup by the backend's rule then found parts of another shape and was refused
(``keyed_parts.MisshapenTableError``), and the follower reads a change's keys from the copy before it applies them, so
the very change that would re-cut the table was refused with it. Each version now records, per table, the rule its
parts were cut by, in the table's columns file, and a lookup reads by that.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path

import numpy as np
import pyarrow as pa
import pytest

from threetears.core.cache.duckdb import STAGE_PREFIX, StagedChange
from threetears.core.collections.copy_follower import FollowedTable
from threetears.core.collections.copy_parts import PartRule, tier_of
from threetears.core.collections.copy_queries import CopyQueries
from threetears.core.collections.copy_reads import QueriedReads
from threetears.core.collections.copy_stages import SharedCopyStages
from threetears.core.collections.keyed_parts import KeyedCounts
from threetears.core.collections.schema_backed import BIGINT_TYPE, STRING_TYPE, Column
from threetears.core.collections.shared_copy import ROWS, ChangePage, SharedCopyBackend, recorded_rule, ruled_schema
from threetears.core.shared_arrow import Parts, SharedArrowStore, version_files

from packages.core.tests.unit.collections import copy_hooks

_KEY = ("state", "run_id", "candidate_id")
_SCHEMA = pa.schema(
    [
        pa.field("state", pa.string()),
        pa.field("run_id", pa.int64()),
        pa.field("candidate_id", pa.int64()),
        pa.field("votes", pa.int64()),
    ]
)
#: rule A: a part a state
_BY_STATE = PartRule("runs", _KEY, scope_column="state")
#: rule B: a state's runs in tiers
_BY_RUN = PartRule("runs", _KEY, scope_column="state", run_column="run_id")


def _rows(state: str, run: int, votes: int, count: int = 10) -> pa.Table:
    return pa.table(
        {
            "state": pa.array([state] * count, pa.string()),
            "run_id": pa.array(np.full(count, run), pa.int64()),
            "candidate_id": pa.array(np.arange(count), pa.int64()),
            "votes": pa.array(np.full(count, votes), pa.int64()),
        },
        schema=_SCHEMA,
    )


def _asked(*keys: tuple[str, int, int]) -> pa.Table:
    return pa.Table.from_pylist(
        [dict(zip(_KEY, key, strict=True)) for key in keys], schema=pa.schema([_SCHEMA.field(c) for c in _KEY])
    )


def _parts(store: SharedArrowStore) -> list[str]:
    """the current version's parts of ``runs``."""
    current = store.current
    assert current is not None
    prefix = "runs@"
    return sorted(
        name[len(prefix) : -len(".arrow")]
        for name in version_files(store.root, current.name)
        if name.startswith(prefix) and name != "runs@.arrow"
    )


@pytest.fixture
async def copy(tmp_path: Path) -> AsyncIterator[tuple[SharedCopyBackend, CopyQueries, SharedArrowStore]]:
    store = SharedArrowStore(tmp_path / "shm", max_bytes=1 << 28)
    backend = SharedCopyBackend(
        store, {"runs": _SCHEMA}, {"runs": _BY_STATE}, merges=copy_hooks.MergesNone(), preload=(copy_hooks.__name__,)
    )
    queries = CopyQueries(store, workers=1)
    try:
        yield backend, queries, store
    finally:
        await queries.close()
        await backend.close()


async def _votes(queries: CopyQueries, *keys: tuple[str, int, int]) -> list[tuple[int, int]]:
    answer = await queries.lookup("runs", _asked(*keys), _KEY)
    try:
        return sorted(zip(answer.table["run_id"].to_pylist(), answer.table["votes"].to_pylist(), strict=True))
    finally:
        await answer.aclose()


async def test_a_lookup_reads_by_its_versions_rule_across_a_rule_change(
    copy: tuple[SharedCopyBackend, CopyQueries, SharedArrowStore],
) -> None:
    """Flips if a lookup reads by the backend's current rule: after ``use_rules`` tiers ``runs`` and before any change
    re-cuts it, a lookup is refused (``MisshapenTableError``: a part a state, read as tiers) where it must answer by the
    version's own rule; and the change that re-cuts it (its keys read from the copy first, as the follower reads them)
    must land and be read by the new rule."""
    backend, queries, store = copy
    await backend.apply([ChangePage(ROWS, "runs", rows) for rows in (_rows("VA", 1, 1), _rows("VA", 2, 2))])
    assert await asyncio.to_thread(_parts, store) == ["VA"]
    backend.use_rules({"runs": _BY_RUN})
    # the window: the backend tiers the table, the version still holds a part a state
    assert await _votes(queries, ("VA", 1, 3), ("VA", 2, 4), ("VA", 9, 0)) == [(1, 1), (2, 2)]
    # the change's keys read from the copy first, as the follower reads them, then the change lands and re-cuts
    assert await _votes(queries, ("VA", 2, 5)) == [(2, 2)]
    await backend.apply([ChangePage(ROWS, "runs", _rows("VA", 2, 20))])
    parts = await asyncio.to_thread(_parts, store)
    assert parts and all(tier_of(part) is not None for part in parts), parts
    assert await _votes(queries, ("VA", 1, 3), ("VA", 2, 4), ("VA", 9, 0)) == [(1, 1), (2, 20)]


#: a second table the start's change leaves untouched
_SEATS_KEY = ("seat_id",)
_SEATS = pa.schema([pa.field("seat_id", pa.int64()), pa.field("holder", pa.string())])
_SEATS_RULE = PartRule("seats", _SEATS_KEY)


async def test_a_store_started_on_a_copy_published_before_rules_records_every_tables_rule_first(tmp_path: Path) -> None:
    """Flips if a store started on a root that holds a version published before versions recorded their rules (an
    upgrade's restart) takes that version up, or if its first publish leaves a table's columns file without its rule:
    a lookup of the table, the follower's read before a change included, is then refused
    (``shared_copy._UnrecordedRuleError``) and the change that would record the rule never applies.

    Why it holds (2026-12-03): a store starts with no current version (``SharedArrowStore``, ``_current`` None until it
    publishes), so the backend's first publish has no base and writes every table's columns file with its rule
    (``SharedCopyBackend._publish_change``)."""
    root = tmp_path / "shm"
    old = SharedArrowStore(root, max_bytes=1 << 28)
    # as the code before the rules published: each table's columns with no rule
    old.publish("c-0", {"runs": Parts(_SCHEMA, {}), "seats": Parts(_SEATS, {})})
    # the old process is done before the restart's store starts: the sweep its publish left to its thread has run.
    # Left running, that sweep takes the root as its own and retires the new store's lookup hand-off before the worker
    # maps it ("shared Arrow 'h-...' is gone", CI on a loaded runner 2026-12-14)
    old.settle()
    with pytest.raises(LookupError):
        recorded_rule(await asyncio.to_thread(version_files, root, "c-0"), "seats")

    store = SharedArrowStore(root, max_bytes=1 << 28)
    assert store.current is None
    backend = SharedCopyBackend(
        store,
        {"runs": _SCHEMA, "seats": _SEATS},
        {"runs": _BY_STATE, "seats": _SEATS_RULE},
        merges=copy_hooks.MergesNone(),
        preload=(copy_hooks.__name__,),
    )
    queries = CopyQueries(store, workers=1)
    try:
        await backend.apply([ChangePage(ROWS, "runs", _rows("VA", 1, 1))])
        current = store.current
        assert current is not None
        files = await asyncio.to_thread(version_files, root, current.name)
        assert {table: recorded_rule(files, table) for table in ("runs", "seats")} == {
            "runs": _BY_STATE,
            "seats": _SEATS_RULE,
        }
        # the untouched table is read by its recorded rule, never refused
        asked = pa.table({"seat_id": pa.array([7], pa.int64())})
        answer = await queries.lookup("seats", asked, _SEATS_KEY)
        try:
            assert answer.table.num_rows == 0
        finally:
            await answer.aclose()
        assert await _votes(queries, ("VA", 1, 3)) == [(1, 1)]
    finally:
        await queries.close()
        await backend.close()


#: the second table as the follower declares it: its keys reach the copy's read as text, as a change record names them
_SEATS_FOLLOWED = FollowedTable(
    name="seats", key=_SEATS_KEY, columns=(Column("seat_id", BIGINT_TYPE), Column("holder", STRING_TYPE))
)


def _seats(*ids: int) -> pa.Table:
    return pa.table({"seat_id": pa.array(list(ids), pa.int64()), "holder": [f"h{at}" for at in ids]}, schema=_SEATS)


async def _ruled_empty_answer(tmp_path: Path, asked: pa.Table) -> tuple[pa.Schema, KeyedCounts | None]:
    """what a lookup of ``seats`` answers over a version recording its rule and holding no part: the answer an empty
    unruled table must equal."""
    store = SharedArrowStore(tmp_path / "ruled", max_bytes=1 << 28)
    store.publish("c-0", {"seats": Parts(ruled_schema(_SEATS, _SEATS_RULE), {})})
    queries = CopyQueries(store, workers=1)
    try:
        answer = await queries.lookup("seats", asked, _SEATS_KEY, casts={"seat_id": "BIGINT"})
        try:
            assert answer.table.num_rows == 0
            return answer.table.schema, answer.counts
        finally:
            await answer.aclose()
    finally:
        await queries.close()


async def test_an_empty_table_its_first_version_records_no_rule_for_is_read_as_no_rows_until_its_first_change(
    tmp_path: Path,
) -> None:
    """Flips if a table a consumer published empty in the copy's first version, with no rule (the reports pod's
    ``store.publish("c-0", {table: Parts(schema, {})})`` before the backend is attached), is refused by the follower's
    read before its first change (``shared_copy._UnrecordedRuleError``): the pass fails and is retried for ever, and the
    change that would record the rule never applies (a wedge, 2026-12-03). With no part held there is nothing a rule
    could mis-read: the read answers no rows, as a ruled empty table answers (same columns, types, counts), and the
    change then lands through the follower's own stage and apply, which records the rule its parts are cut by."""
    root = tmp_path / "shm"
    store = SharedArrowStore(root, max_bytes=1 << 28)
    # the consumer's first version, every table empty and no rule, before the backend is attached
    store.publish("c-0", {"runs": Parts(_SCHEMA, {}), "seats": Parts(_SEATS, {})})
    stages = SharedCopyStages(
        SharedCopyBackend(
            store,
            {"runs": _SCHEMA, "seats": _SEATS},
            {"runs": _BY_STATE, "seats": _SEATS_RULE},
            merges=copy_hooks.MergesNone(),
            preload=(copy_hooks.__name__,),
        )
    )
    queries = CopyQueries(store, workers=1)
    reads = QueriedReads(queries)
    try:
        await stages.start()
        assert store.current is not None and store.current.name == "c-0", "the consumer's version is the copy's first"
        # both tables empty and unruled: a whole-key read and a read by a leading slice of the key answer nothing
        assert await _votes(queries, ("VA", 1, 3)) == []
        prefix = await queries.lookup("runs", pa.table({"state": pa.array(["VA"], pa.string())}), ("state",))
        try:
            assert prefix.table.num_rows == 0 and prefix.table.schema.equals(_SCHEMA)
        finally:
            await prefix.aclose()
        # a change to the other table first: its publish rides on the consumer's version, ``seats`` untouched
        await stages.backend.apply([ChangePage(ROWS, "runs", _rows("VA", 1, 1))])
        current = store.current
        assert current is not None and current.name != "c-0"
        files = await asyncio.to_thread(version_files, root, current.name)
        assert recorded_rule(files, "runs") == _BY_STATE
        with pytest.raises(LookupError):
            recorded_rule(files, "seats")
        assert not [name for name in files if name.startswith("seats@") and name != "seats@.arrow"], "no part held"

        asked = pa.table({"seat_id": pa.array(["7", "8"], pa.string())})
        # the follower's read before the change (``copy_follower._held_arrow``): no rows, never refused
        before = await reads.rows_of_keys(_SEATS_FOLLOWED, list(_SEATS_KEY), asked, ["seat_id", "holder"])
        assert before.num_rows == 0
        answer = await queries.lookup("seats", asked, _SEATS_KEY, casts={"seat_id": "BIGINT"})
        try:
            unruled = answer.table.schema, answer.counts
        finally:
            await answer.aclose()
        assert unruled[1] == KeyedCounts(parts_mapped=0, compared=0, taken=0)
        ruled = await _ruled_empty_answer(tmp_path, asked)
        assert unruled[0].equals(ruled[0], check_metadata=True) and unruled[1] == ruled[1]

        # the change, through the follower's stage and apply
        stage = f"{STAGE_PREFIX}seats_rows"
        assert stages.stage_rows(stage, "seats", _seats(7, 9), _SEATS_KEY) == 2
        assert await stages.apply_staged([StagedChange(table="seats", key=_SEATS_KEY, rows=stage)], mark=1) == 2
        current = store.current
        assert current is not None
        assert recorded_rule(await asyncio.to_thread(version_files, root, current.name), "seats") == _SEATS_RULE
        after = await reads.rows_of_keys(_SEATS_FOLLOWED, list(_SEATS_KEY), asked, ["seat_id", "holder"])
        assert after.to_pylist() == [{"seat_id": 7, "holder": "h7"}]
    finally:
        await queries.close()
        await stages.close()


async def test_a_table_holding_parts_its_version_records_no_rule_for_is_still_refused(tmp_path: Path) -> None:
    """Flips if a table that holds part files but records no rule its parts were cut by (published whole, not by a
    copy's writer) is read by a rule guessed for it, or answered absent: a rule could mis-read its parts, so the
    lookup is refused (``shared_copy._UnrecordedRuleError``, a ``LookupError``), never answered."""
    store = SharedArrowStore(tmp_path / "shm", max_bytes=1 << 28)
    store.publish("c-0", {"seats": Parts(_SEATS, {"all": _seats(7, 9)})})
    queries = CopyQueries(store, workers=1)
    try:
        with pytest.raises(LookupError, match="records no rule"):
            await queries.lookup("seats", pa.table({"seat_id": pa.array([7], pa.int64())}), _SEATS_KEY)
    finally:
        await queries.close()
