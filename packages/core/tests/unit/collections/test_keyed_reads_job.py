"""Keyed reads of many tables in one worker job (``shared_copy.keyed_reads_job``): several rules at once, keys handed
once or lent where they are, and a step after the read in the same worker.

Why (a consumer stage reading a pod's copy by key, 2026-12-02): one job a table paid a pool round trip, a hand-off
and a result slot a table; keys already in shared memory (an earlier job's result) were copied again by the serving
process to be handed; and a per-row step on the found rows took a second job and a second hand-off of every found
row. Every contract here is counted (jobs, hand-offs, bytes handed, result slots, rows in and out), never timed.
"""

from __future__ import annotations

import asyncio
import math
import pickle
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

import numpy as np
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.ipc as pa_ipc
import pytest

from packages.core.tests.unit.collections import keyed_steps
from threetears.core.arrow_keys import KeyPrefixError
from threetears.core.collections.copy_parts import PartRule, part_name
from threetears.core.collections.keyed_parts import MisshapenTableError
from threetears.core.collections.shared_copy import (
    KEYED_PREFIX_TABLES,
    KEYED_READ_TABLES,
    ROWS,
    CappedTableError,
    ChangePage,
    KeyedRead,
    KeyedReads,
    KeyedStep,
    KeyedStepError,
    SharedCopyBackend,
    capped_version_rows,
    keyed_prefix_rows_job,
    keyed_reads_job,
    keyed_rows_job,
    keyed_version_prefix_rows,
    keyed_version_rows,
    keyed_version_scope_values,
    held_parts,
)
from threetears.core.shared_arrow import JobResult, SegmentGoneError, SharedArrowPool, SharedArrowStore
from threetears.interfaces.errors import sendable_error

_KEY = ("state", "county", "precinct")
SCHEMA = pa.schema(
    [
        pa.field("state", pa.string()),
        pa.field("county", pa.string()),
        pa.field("precinct", pa.int64()),
        pa.field("votes", pa.int64()),
    ]
)
#: a table cut a part a state
BY_STATE = PartRule("votes", _KEY, scope_column="state")
#: a table held as one part
WHOLE = PartRule("turnout", _KEY)
_STATES = tuple(f"S{n:02d}" for n in range(8))
#: the store's bound: the copy's two tables and a few results
_STORE_BYTES = 1 << 30
_RESULT_BYTES = 1 << 20


def _state_rows(state: str, count: int) -> pa.Table:
    at = np.arange(count, dtype=np.int64)
    return pa.table(
        {
            "state": pa.array(np.full(count, state), pa.string()),
            "county": pc.utf8_lpad(pc.cast(pa.array(at // 100), pa.string()), 5, "0"),
            "precinct": pa.array(at % 100, pa.int64()),
            "votes": pa.array(at, pa.int64()),
        },
        schema=SCHEMA,
    )


def _key(state: str, at: int) -> dict[str, object]:
    return {"state": state, "county": f"{at // 100:05d}", "precinct": at % 100}


def _keys(*named: dict[str, object]) -> pa.Table:
    return pa.Table.from_pylist(list(named), schema=pa.schema([SCHEMA.field(column) for column in _KEY]))


#: the votes asked: three held (one even), one past its state's rows (absent)
_VOTE_KEYS = _keys(_key("S02", 18), _key("S05", 399), _key("S05", 400), _key("S06", 3))
#: the turnout asked: two held, one absent
_TURNOUT_KEYS = _keys(_key("S01", 3), _key("S07", 49), _key("S07", 50))
#: the states whose every vote row is asked, one holding none
_STATE_PREFIXES = pa.table({"state": pa.array(["S03", "ZZ"], pa.string())})


@pytest.fixture
def store(tmp_path: Path) -> SharedArrowStore:
    return SharedArrowStore(tmp_path / "shm", max_bytes=_STORE_BYTES)


async def _published(store: SharedArrowStore) -> tuple[SharedCopyBackend, str]:
    """the copy: votes, 400 rows a state cut a part a state; turnout, 50 rows a state in one part."""
    backend = SharedCopyBackend(store, {"votes": SCHEMA, "turnout": SCHEMA}, {"votes": BY_STATE, "turnout": WHOLE})
    await backend.apply(
        [
            ChangePage(ROWS, "votes", pa.concat_tables([_state_rows(state, 400) for state in _STATES])),
            ChangePage(ROWS, "turnout", pa.concat_tables([_state_rows(state, 50) for state in _STATES])),
        ],
        whole={"votes", "turnout"},
    )
    current = store.current
    assert current is not None
    return backend, current.name


def _pool(store: SharedArrowStore) -> SharedArrowPool:
    return SharedArrowPool(
        store, workers=1, private_bytes=1 << 30, name="keyed-reads-test", preload=(keyed_steps.__name__,)
    )


def _tables(done: JobResult) -> dict[str, pa.Table]:
    assert done.segment is not None
    return dict(done.segment.tables)


def _close(*done: JobResult) -> None:
    for each in done:
        if each.segment is not None:
            each.segment.close()


class TestManyTablesInOneJob:
    async def test_n_tables_answer_as_n_single_jobs_in_one_round_trip(self, store: SharedArrowStore) -> None:
        """three reads (two tables by key, one by prefix) in one job answer as the three single jobs do, at one job,
        one hand-off and one result slot where the single jobs paid three of each.

        Before: no job read more than one table."""
        backend, version = await _published(store)
        pool = _pool(store)
        singles: list[JobResult] = []
        try:
            with store.lease(version):
                jobs, handoffs = pool.jobs, store.status()["handoffs_made"]
                for rule, keys in ((BY_STATE, _VOTE_KEYS), (WHOLE, _TURNOUT_KEYS)):
                    singles.append(
                        await pool.run(
                            keyed_rows_job,
                            str(store.root),
                            version,
                            rule,
                            read=False,
                            tables={KEYED_READ_TABLES[0]: keys},
                            result_bytes=_RESULT_BYTES,
                        )
                    )
                singles.append(
                    await pool.run(
                        keyed_prefix_rows_job,
                        str(store.root),
                        version,
                        BY_STATE,
                        read=False,
                        tables={KEYED_PREFIX_TABLES[0]: _STATE_PREFIXES},
                        result_bytes=_RESULT_BYTES,
                    )
                )
                single_cost = (
                    pool.jobs - jobs,
                    store.status()["handoffs_made"] - handoffs,
                    sum(each.segment is not None for each in singles),
                )
                jobs, handoffs = pool.jobs, store.status()["handoffs_made"]
                many = await pool.run(
                    keyed_reads_job,
                    str(store.root),
                    version,
                    (
                        KeyedRead("votes", BY_STATE, "vote_keys"),
                        KeyedRead("turnout", WHOLE, "turnout_keys"),
                        KeyedRead("states", BY_STATE, "states", prefix=True),
                    ),
                    read=False,
                    tables={"vote_keys": _VOTE_KEYS, "turnout_keys": _TURNOUT_KEYS, "states": _STATE_PREFIXES},
                    result_bytes=_RESULT_BYTES,
                )
                many_cost = (
                    pool.jobs - jobs,
                    store.status()["handoffs_made"] - handoffs,
                    int(many.segment is not None),
                )
            assert single_cost == (3, 3, 3)
            assert many_cost == (1, 1, 1)
            answer: KeyedReads = many.value
            got = _tables(many)
            votes, turnout, states = (_tables(each) for each in singles)
            assert [each.name for each in answer.answers] == ["votes", "turnout", "states"]
            assert all(each.refused is None for each in answer.answers)
            assert got["votes.rows"].equals(votes[KEYED_READ_TABLES[1]])
            assert got["votes.absent"].equals(votes[KEYED_READ_TABLES[2]])
            assert got["turnout.rows"].equals(turnout[KEYED_READ_TABLES[1]])
            assert got["turnout.absent"].equals(turnout[KEYED_READ_TABLES[2]])
            assert got["states.rows"].equals(states[KEYED_PREFIX_TABLES[1]])
            assert got["states.runs"].equals(states[KEYED_PREFIX_TABLES[2]])
            assert got["states.absent"].equals(states[KEYED_PREFIX_TABLES[3]])
            assert [answer.answer(name).counts for name in ("votes", "turnout", "states")] == [
                each.value for each in singles
            ]
            assert answer.answer("states").runs_table == "states.runs"
            assert answer.answer("votes").runs_table is None
            assert got["votes.rows"]["votes"].to_pylist() == [18, 399, 3]
            assert got["votes.absent"].to_pylist() == [_key("S05", 400)]
            assert got["states.rows"].num_rows == 400 and got["states.absent"].to_pylist() == [{"state": "ZZ"}]
        finally:
            _close(*singles)
            if "many" in locals():
                _close(many)
            await pool.close()
            await backend.close()

    async def test_a_refused_table_is_its_own_answer_and_the_others_are_read(self, store: SharedArrowStore) -> None:
        """a table read under a rule its parts are not cut by (``MisshapenTableError``) and a prefix that is not a
        leading slice of the key (``KeyPrefixError``) are each that read's answer, the error as itself (its own
        facts crossed), and the job's other read is answered and written.

        Before: one table's refusal was the job's, and nothing of the others came back."""
        backend, version = await _published(store)
        pool = _pool(store)
        whole_votes = PartRule("votes", _KEY)
        try:
            with store.lease(version):
                done = await pool.run(
                    keyed_reads_job,
                    str(store.root),
                    version,
                    (
                        KeyedRead("misshapen", whole_votes, "keys"),
                        KeyedRead("votes", BY_STATE, "keys"),
                        KeyedRead("unsliced", BY_STATE, "counties", prefix=True),
                    ),
                    read=False,
                    tables={"keys": _VOTE_KEYS, "counties": pa.table({"county": pa.array(["00001"], pa.string())})},
                    result_bytes=_RESULT_BYTES,
                )
            try:
                answer: KeyedReads = done.value
                misshapen, unsliced = answer.answer("misshapen"), answer.answer("unsliced")
                assert isinstance(misshapen.refused, MisshapenTableError)
                assert misshapen.refused.rule == whole_votes and misshapen.refused.table == "votes"
                assert misshapen.counts is None and misshapen.rows_table is None
                assert isinstance(unsliced.refused, KeyPrefixError) and unsliced.counts is None
                assert answer.answer("votes").refused is None
                assert sorted(_tables(done)) == ["votes.absent", "votes.rows"]
                assert _tables(done)["votes.rows"]["votes"].to_pylist() == [18, 399, 3]
            finally:
                _close(done)
        finally:
            await pool.close()
            await backend.close()


class TestLentKeys:
    async def test_lent_keys_answer_as_handed_ones_with_no_byte_handed(self, store: SharedArrowStore) -> None:
        """the turnout of each vote row an earlier job found, its keys lent from that job's result where they are:
        the same answer as handing them, at no hand-off and no byte handed, where handing copied them into one.

        Before: a job's keys were handed, written again by the serving process."""
        backend, version = await _published(store)
        pool = _pool(store)
        try:
            with store.lease(version):
                first = await pool.run(
                    keyed_reads_job,
                    str(store.root),
                    version,
                    (KeyedRead("votes", BY_STATE, "keys"),),
                    read=False,
                    tables={"keys": _VOTE_KEYS},
                    result_bytes=_RESULT_BYTES,
                )
                assert first.segment is not None
                turnout = (KeyedRead("turnout", WHOLE, "votes.rows", key_columns=_KEY),)
                made, made_bytes = store.status()["handoffs_made"], store.status()["handoff_bytes_made"]
                lent = await pool.run(
                    keyed_reads_job,
                    str(store.root),
                    version,
                    turnout,
                    (first.segment.lend({"votes.rows"}),),
                    read=False,
                    result_bytes=_RESULT_BYTES,
                )
                lent_cost = (
                    store.status()["handoffs_made"] - made,
                    store.status()["handoff_bytes_made"] - made_bytes,
                )
                made, made_bytes = store.status()["handoffs_made"], store.status()["handoff_bytes_made"]
                handed = await pool.run(
                    keyed_reads_job,
                    str(store.root),
                    version,
                    turnout,
                    read=False,
                    tables={"votes.rows": first.segment.tables["votes.rows"]},
                    result_bytes=_RESULT_BYTES,
                )
                handed_cost = (
                    store.status()["handoffs_made"] - made,
                    store.status()["handoff_bytes_made"] - made_bytes,
                )
            try:
                assert lent_cost == (0, 0)
                assert handed_cost[0] == 1 and handed_cost[1] > 0
                assert _tables(lent) == _tables(handed)
                assert lent.value == handed.value
                assert _tables(lent)["turnout.rows"].select(list(_KEY)).to_pylist() == [
                    _key("S02", 18),
                    _key("S06", 3),
                ]
                assert _tables(lent)["turnout.absent"].to_pylist() == [_key("S05", 399)]
            finally:
                _close(first, lent, handed)
        finally:
            await pool.close()
            await backend.close()

    async def test_a_lender_closed_before_the_job_is_a_typed_error(self, store: SharedArrowStore) -> None:
        """a lender that closed its result before the job mapped it broke the lifetime rule: the job raises
        ``SegmentGoneError`` (a ``LookupError``) as itself, and the pool runs the next job unreplaced."""
        backend, version = await _published(store)
        pool = _pool(store)
        try:
            with store.lease(version):
                first = await pool.run(
                    keyed_reads_job,
                    str(store.root),
                    version,
                    (KeyedRead("votes", BY_STATE, "keys"),),
                    read=False,
                    tables={"keys": _VOTE_KEYS},
                    result_bytes=_RESULT_BYTES,
                )
                assert first.segment is not None
                lent = first.segment.lend({"votes.rows"})
                first.segment.close()
                with pytest.raises(SegmentGoneError, match="lender closed it"):
                    await pool.run(
                        keyed_reads_job,
                        str(store.root),
                        version,
                        (KeyedRead("turnout", WHOLE, "votes.rows", key_columns=_KEY),),
                        (lent,),
                        read=False,
                        result_bytes=_RESULT_BYTES,
                    )
                after = await pool.run(
                    keyed_reads_job,
                    str(store.root),
                    version,
                    (KeyedRead("votes", BY_STATE, "keys"),),
                    read=False,
                    tables={"keys": _VOTE_KEYS},
                    result_bytes=_RESULT_BYTES,
                )
            try:
                assert pool.replaced == 0
                assert _tables(after)["votes.rows"].num_rows == 3
            finally:
                _close(after)
        finally:
            await pool.close()
            await backend.close()


def _after(tables: Mapping[str, pa.Table], key: Sequence[str]) -> Mapping[str, pa.Table]:
    """the step run after the job, here: what the worker's step must equal."""
    return keyed_steps.kept_and_deleted(tables, "votes", key)


class TestAStepAfterTheRead:
    async def test_the_steps_tables_equal_the_step_run_after_and_are_the_result(self, store: SharedArrowStore) -> None:
        """a per-row step (each key's row once, an odd-votes row a delete, an absent key a delete) run in the read's
        worker answers what running it after the read answers; its tables are the job's result alone (the found
        rows never written), counted rows in and out.

        Before: the step took a second job and a second hand-off of every found row."""
        backend, version = await _published(store)
        pool = _pool(store)
        try:
            with store.lease(version):
                read = await pool.run(
                    keyed_reads_job,
                    str(store.root),
                    version,
                    (KeyedRead("votes", BY_STATE, "keys"),),
                    read=False,
                    tables={"keys": _VOTE_KEYS},
                    result_bytes=_RESULT_BYTES,
                )
                jobs = pool.jobs
                stepped = await pool.run(
                    keyed_reads_job,
                    str(store.root),
                    version,
                    (KeyedRead("votes", BY_STATE, "keys"),),
                    (),
                    KeyedStep.of(keyed_steps.kept_and_deleted, "votes", _KEY),
                    read=False,
                    tables={"keys": _VOTE_KEYS},
                    result_bytes=_RESULT_BYTES,
                )
                assert pool.jobs - jobs == 1
            try:
                expected = _after(_tables(read), _KEY)
                got = _tables(stepped)
                assert sorted(got) == ["deletes", "upserts"]
                assert all(got[name].equals(expected[name].combine_chunks()) for name in expected)
                assert got["upserts"]["votes"].to_pylist() == [18]
                assert got["deletes"].to_pylist() == [_key("S05", 400), _key("S05", 399), _key("S06", 3)]
                answer: KeyedReads = stepped.value
                assert answer.step is not None
                assert answer.step.rows_in == 4 and answer.step.rows_out == 4
                assert answer.step.tables == ("deletes", "upserts")
                assert answer.answer("votes").rows_table is None
                assert answer.answer("votes").counts == read.value.answer("votes").counts
            finally:
                _close(read, stepped)
        finally:
            await pool.close()
            await backend.close()

    async def test_a_step_the_worker_cannot_import_is_a_typed_error(self, store: SharedArrowStore) -> None:
        """a step named in a module the worker cannot import is ``KeyedStepError`` as itself, raised before any read,
        and the pool runs the next job unreplaced; a step answering a Python list where Arrow is owed is refused."""
        backend, version = await _published(store)
        pool = _pool(store)
        reads = (KeyedRead("votes", BY_STATE, "keys"),)
        try:
            with store.lease(version):
                with pytest.raises(KeyedStepError, match="not importable in the worker"):
                    await pool.run(
                        keyed_reads_job,
                        str(store.root),
                        version,
                        reads,
                        (),
                        KeyedStep("packages.core.tests.unit.collections.no_such_steps", "kept"),
                        read=False,
                        tables={"keys": _VOTE_KEYS},
                        result_bytes=_RESULT_BYTES,
                    )
                with pytest.raises(KeyedStepError, match="not Arrow"):
                    await pool.run(
                        keyed_reads_job,
                        str(store.root),
                        version,
                        reads,
                        (),
                        KeyedStep.of(keyed_steps.not_arrow),
                        read=False,
                        tables={"keys": _VOTE_KEYS},
                        result_bytes=_RESULT_BYTES,
                    )
                after = await pool.run(
                    keyed_reads_job,
                    str(store.root),
                    version,
                    reads,
                    read=False,
                    tables={"keys": _VOTE_KEYS},
                    result_bytes=_RESULT_BYTES,
                )
            try:
                assert pool.replaced == 0
                assert _tables(after)["votes.rows"].num_rows == 3
            finally:
                _close(after)
        finally:
            await pool.close()
            await backend.close()


def _nested() -> object:
    def inner(tables: Mapping[str, pa.Table]) -> Mapping[str, pa.Table]:
        return tables

    return inner


class TestAStepIsNamedAndPlain:
    def test_a_function_a_worker_cannot_find_by_name_is_refused(self) -> None:
        with pytest.raises(KeyedStepError, match="found there"):
            KeyedStep.of(lambda tables: tables)
        with pytest.raises(KeyedStepError, match="found there"):
            KeyedStep.of(_nested())  # type: ignore[arg-type]

    def test_rows_as_arguments_are_refused(self) -> None:
        with pytest.raises(KeyedStepError, match="never rows"):
            KeyedStep.of(keyed_steps.kept_and_deleted, _VOTE_KEYS, _KEY)
        with pytest.raises(KeyedStepError, match="never rows"):
            KeyedStep.of(keyed_steps.kept_and_deleted, "votes", list(_KEY))
        with pytest.raises(KeyedStepError, match="pickle to"):
            KeyedStep.of(keyed_steps.kept_and_deleted, "x" * (128 << 10), _KEY)
        assert KeyedStep.of(keyed_steps.kept_and_deleted, "votes", _KEY, SCHEMA).args == ("votes", _KEY, SCHEMA)

    def test_a_reads_name_carries_its_answers_table_names(self) -> None:
        for bad in ("", "a.b", "a/b", "x" * 128):
            with pytest.raises(ValueError, match="plain store name"):
                KeyedRead(bad, BY_STATE, "keys")


# -- a locator read: which part holds a locator value ----------------------------------------------------------------

#: the night's size: 1,000,000 rows, a race's 40 rows in one of 51 states
_NIGHT = 1_000_000
_RACE_ROWS = 40
_RACE_STATES = tuple(f"P{n:02d}" for n in range(51))
RACES = pa.schema(
    [
        pa.field("race", pa.int64()),
        pa.field("state", pa.string()),
        pa.field("item", pa.int64()),
        pa.field("votes", pa.int64()),
    ]
)
#: keyed by race without its state: the race is the locator, one state a race
BY_RACE = PartRule("results", ("race", "item"), scope_column="state", locator="race")
#: five races asked: the first, the last and three between
_RACES_ASKED = (0, 7, 12_345, 20_000, _NIGHT // _RACE_ROWS - 1)


def _race_state(race: int) -> str:
    return _RACE_STATES[race % len(_RACE_STATES)]


@pytest.fixture(scope="module")
def night() -> pa.Table:
    """the night's rows, built in a sync fixture, never on a test's event loop: an item a row, a race its 40 items,
    each race's state its number's remainder by 51."""
    at = np.arange(_NIGHT, dtype=np.int64)
    race = at // _RACE_ROWS
    return pa.table(
        {
            "race": pa.array(race, pa.int64()),
            "state": pa.array(np.array(_RACE_STATES)[race % len(_RACE_STATES)], pa.string()),
            "item": pa.array(at, pa.int64()),
            "votes": pa.array(at % 7, pa.int64()),
        },
        schema=RACES,
    )


def _search_bound(paths: Iterable[Path]) -> int:
    """the values a key's search of every locator part in ``paths`` compares at most: ``log2`` of each part's values
    and one probe more. Every part read whole, so the async tests call it on a thread, never on the loop."""
    bound = 0
    for path in paths:
        with pa.memory_map(str(path)) as source:
            held = pa.ipc.open_file(source).read_all().num_rows
        bound += math.ceil(math.log2(held + 1)) + 1
    return bound


def _races(*races: int | None) -> pa.Table:
    return pa.table({"race": pa.array(list(races), pa.int64())})


class TestALocatorReadAnswersEachValuesPart:
    async def test_five_races_at_night_size_read_five_locator_entries_and_no_row(
        self, store: SharedArrowStore, night: pa.Table
    ) -> None:
        """Flips if "which part holds this race" reads a data part or row (the 1,000,000 rows), searches a locator
        part past its ``log2`` bound, or answers a race's part wrong: 5 races asked, 5 locator entries taken, each
        answered its part and state, 0 data parts mapped, 0 data rows taken, 0 key values compared. The copy is a
        shared-Arrow store: no L3 exists on this path to read.

        Before: no keyed read answered a locator value's part; a reader whose change held no key of a cleared race
        filed the clear in every cut (reports, study of unknown keys 2026-12-02, "Cause 1")."""
        backend = SharedCopyBackend(store, {"results": RACES}, {"results": BY_RACE})
        pool = _pool(store)
        try:
            await backend.apply([ChangePage(ROWS, "results", night)], whole={"results"})
            current = store.current
            assert current is not None
            located = await asyncio.to_thread(held_parts, store.root, current.name, "__located__results")
            assert len(located) == len(_RACE_STATES)
            bound = await asyncio.to_thread(_search_bound, located.values())
            with store.lease(current.name):
                done = await pool.run(
                    keyed_reads_job,
                    str(store.root),
                    current.name,
                    (KeyedRead("where", BY_RACE, "races", located=True),),
                    read=False,
                    tables={"races": _races(*_RACES_ASKED)},
                    result_bytes=_RESULT_BYTES,
                )
            try:
                tables = _tables(done)
                rows, absent = tables["where.rows"], tables["where.absent"]
                assert rows.schema == pa.schema(
                    [pa.field("race", pa.int64()), pa.field("part", pa.string()), pa.field("scope", pa.string())]
                )
                assert rows.to_pylist() == [
                    {"race": race, "part": _race_state(race), "scope": _race_state(race)} for race in _RACES_ASKED
                ]
                assert absent.num_rows == 0
                counts = done.value.answer("where").counts
                assert counts is not None
                assert counts.entries == len(_RACES_ASKED), "a locator entry a value asked"
                assert (counts.parts_mapped, counts.taken, counts.compared, counts.sampled) == (0, 0, 0, 0)
                assert 0 < counts.located <= len(_RACES_ASKED) * bound, (counts.located, len(_RACES_ASKED) * bound)
            finally:
                _close(done)
        finally:
            await pool.close()
            await backend.close()

    async def test_a_value_never_held_answers_absent_typed_beside_a_read_and_a_step_in_one_job(
        self, store: SharedArrowStore
    ) -> None:
        """Flips if a race the copy never held (or a null) is answered a part, or answered absent untyped, or the
        locator read cannot run beside another table's read and a step in one job: the step files each cleared race
        under the state the copy held it in, a never-held race under none, in the read's worker."""
        rows = pa.table(
            {
                "race": pa.array([1, 1, 2, 9], pa.int64()),
                "state": pa.array(["VA", "VA", "e x", "OH"], pa.string()),
                "item": pa.array([10, 11, 20, 90], pa.int64()),
                "votes": pa.array([1, 2, 3, 4], pa.int64()),
            },
            schema=RACES,
        )
        backend = SharedCopyBackend(store, {"results": RACES, "votes": SCHEMA}, {"results": BY_RACE, "votes": BY_STATE})
        pool = _pool(store)
        try:
            await backend.apply(
                [ChangePage(ROWS, "results", rows), ChangePage(ROWS, "votes", _state_rows("S02", 40))],
                whole={"results", "votes"},
            )
            current = store.current
            assert current is not None
            reads = (
                KeyedRead("where", BY_RACE, "races", located=True),
                KeyedRead("votes", BY_STATE, "keys"),
            )
            given = {"races": _races(9, 404, 2, None), "keys": _keys(_key("S02", 3))}
            with store.lease(current.name):
                plain = await pool.run(
                    keyed_reads_job,
                    str(store.root),
                    current.name,
                    reads,
                    read=False,
                    tables=given,
                    result_bytes=_RESULT_BYTES,
                )
                jobs = pool.jobs
                stepped = await pool.run(
                    keyed_reads_job,
                    str(store.root),
                    current.name,
                    reads,
                    (),
                    KeyedStep.of(keyed_steps.clears_by_scope, "where", "race"),
                    read=False,
                    tables=given,
                    result_bytes=_RESULT_BYTES,
                )
                assert pool.jobs - jobs == 1
            try:
                tables = _tables(plain)
                assert tables["where.rows"].to_pylist() == [
                    {"race": 9, "part": "OH", "scope": "OH"},
                    {"race": 2, "part": part_name("e x"), "scope": "e x"},
                ]
                assert tables["where.absent"].schema == pa.schema([pa.field("race", pa.int64())])
                assert tables["where.absent"].to_pylist() == [{"race": 404}, {"race": None}]
                assert tables["votes.rows"].num_rows == 1
                assert _tables(stepped)["filed"].to_pylist() == [
                    {"race": 9, "scope": "OH"},
                    {"race": 2, "scope": "e x"},
                    {"race": 404, "scope": None},
                    {"race": None, "scope": None},
                ]
            finally:
                _close(plain, stepped)
        finally:
            await pool.close()
            await backend.close()

    def test_a_locator_read_of_a_rule_without_a_locator_or_as_a_range_read_is_refused(self) -> None:
        """Flips if a locator read is accepted for a table that has no locator (no part could be named) or as a range
        read: refused where the read is made, before any job."""
        with pytest.raises(ValueError, match="locator"):
            KeyedRead("where", BY_STATE, "races", located=True)
        with pytest.raises(ValueError, match="locator"):
            KeyedRead("where", BY_RACE, "races", located=True, prefix=True)


# -- a scope's locator values: a state's races, read by key ---------------------------------------------------------
#
# ``keyed_version_scope_values`` (reports, the state summary as a keyed step, 2026-12-11): a prefix read by state of a
# table keyed by race first is refused (``KeyPrefixError``), so nothing named a state's races by key; the copy's
# locator part of a state is already that state's races, one row a race. Counted (parts mapped, rows taken against
# rows asked), never timed.

_SCOPE_STATES = tuple(f"S{n:02d}" for n in range(51))
#: 51 states, 5,100 races of 20 items: 102,000 rows, 100 races a state
_SCOPE_RACES = 5_100
_SCOPE_ITEMS = 20


def _scope_night() -> pa.Table:
    at = np.arange(_SCOPE_RACES * _SCOPE_ITEMS, dtype=np.int64)
    race = at // _SCOPE_ITEMS
    return pa.table(
        {
            "race": pa.array(race, pa.int64()),
            "state": pa.array(np.array(_SCOPE_STATES)[race % len(_SCOPE_STATES)], pa.string()),
            "item": pa.array(at, pa.int64()),
            "votes": pa.array(at % 7, pa.int64()),
        },
        schema=RACES,
    )


def _scope_races(state: str) -> list[int]:
    """a state's races in its locator part's order: the value's text's (a locator holds its values as text)."""
    index = _SCOPE_STATES.index(state)
    return sorted((race for race in range(_SCOPE_RACES) if race % len(_SCOPE_STATES) == index), key=str)


async def _scope_copy(store: SharedArrowStore, rows: pa.Table) -> tuple[SharedCopyBackend, str]:
    backend = SharedCopyBackend(store, {"results": RACES}, {"results": BY_RACE})
    await backend.apply([ChangePage(ROWS, "results", rows)], whole={"results"})
    current = store.current
    assert current is not None
    return backend, current.name


async def test_a_states_races_read_its_own_locator_part_alone_and_take_its_races_alone(
    store: SharedArrowStore,
) -> None:
    """Flips if a state's races are read from anything but its own locator part, or take a row more than its races
    (another state's race, a data row, a race twice), or answer a race wrong: one state of 51 asked, 1 part mapped,
    100 rows taken of the 5,100 races (102,000 rows) the copy holds, each its race in its text's order, typed as the table
    types it. Then each race's rows by prefix answer that state's rows alone: rows read = rows the state holds."""
    backend, version = await _scope_copy(store, _scope_night())
    try:
        with store.lease(version):
            read = keyed_version_scope_values(store.root, version, BY_RACE, pa.table({"state": ["S07"]}))
            rows = keyed_version_prefix_rows(store.root, version, BY_RACE, read.rows.select(["race"]))
        assert read.rows.schema == pa.schema([RACES.field("state"), RACES.field("race")])
        assert read.rows.column("race").to_pylist() == _scope_races("S07")
        assert pc.all(pc.equal(read.rows.column("state"), "S07")).as_py()
        assert read.absent.num_rows == 0
        assert (read.counts.parts_mapped, read.counts.taken, read.counts.entries) == (1, 100, 100)
        assert read.counts.compared == 0, "no data part searched"
        # rows read against rows asked: the state's 100 races' 20 items each, nothing of the other 50 states
        assert rows.rows.num_rows == 100 * _SCOPE_ITEMS
        assert pc.all(pc.equal(rows.rows.column("state"), "S07")).as_py()
        assert len(await asyncio.to_thread(held_parts, store.root, version, "__located__results")) == len(_SCOPE_STATES)
    finally:
        await backend.close()


async def test_states_never_held_or_null_answer_absent_and_a_state_asked_twice_once(store: SharedArrowStore) -> None:
    """Flips if a state the copy never held (or a null) is answered a race, or answered absent untyped, or a state
    asked twice is answered twice: two held states (one asked twice), one never held, one null."""
    rows = pa.table(
        {
            "race": pa.array([1, 1, 2, 9, 4], pa.int64()),
            "state": pa.array(["VA", "VA", "e x", "OH", "VA"], pa.string()),
            "item": pa.array([10, 11, 20, 90, 40], pa.int64()),
            "votes": pa.array([1, 2, 3, 4, 5], pa.int64()),
        },
        schema=RACES,
    )
    backend, version = await _scope_copy(store, rows)
    try:
        with store.lease(version):
            read = keyed_version_scope_values(
                store.root, version, BY_RACE, pa.table({"state": pa.array(["VA", "ZZ", None, "e x", "VA"])})
            )
        assert read.rows.to_pylist() == [
            {"state": "VA", "race": 1},
            {"state": "VA", "race": 4},
            {"state": "e x", "race": 2},
        ]
        assert read.absent.schema == pa.schema([RACES.field("state")])
        assert read.absent.to_pylist() == [{"state": "ZZ"}, {"state": None}]
        assert (read.counts.parts_mapped, read.counts.taken) == (2, 3)
    finally:
        await backend.close()


async def test_a_scope_read_runs_in_the_many_table_job_where_a_prefix_by_state_is_refused(
    store: SharedArrowStore,
) -> None:
    """Flips if the scope read cannot run as a read of the one keyed-reads job, or answers other than the direct read,
    or if a prefix read by state of the race-keyed table were no longer refused (the gap this read fills)."""
    backend, version = await _scope_copy(store, _scope_night())
    pool = SharedArrowPool(store, workers=1, private_bytes=1 << 30, name="scope-values-test")
    try:
        with store.lease(version):
            done = await pool.run(
                keyed_reads_job,
                str(store.root),
                version,
                (KeyedRead("races", BY_RACE, "states", scoped=True),),
                read=False,
                tables={"states": pa.table({"state": ["S03", "S50"]})},
                result_bytes=_RESULT_BYTES,
            )
            with pytest.raises(KeyPrefixError):
                keyed_version_prefix_rows(store.root, version, BY_RACE, pa.table({"state": ["S03"]}))
        try:
            assert done.segment is not None
            found = done.segment.tables["races.rows"]
            assert found.column("race").to_pylist() == _scope_races("S03") + _scope_races("S50")
            counts = done.value.answer("races").counts
            assert counts is not None
            assert (counts.parts_mapped, counts.taken) == (2, 200)
        finally:
            if done.segment is not None:
                done.segment.close()
    finally:
        await pool.close()
        await backend.close()


def test_a_scope_read_of_a_table_without_a_locator_or_as_a_range_or_locator_read_is_refused() -> None:
    """Flips if a scope read is accepted for a table with no locator (a prefix read by scope serves it) or combined with a range or locator read: refused where the read is made, before any job."""
    with pytest.raises(ValueError, match="scope read"):
        KeyedRead("races", BY_STATE, "states", scoped=True)
    with pytest.raises(ValueError, match="scope read"):
        KeyedRead("races", BY_RACE, "states", scoped=True, prefix=True)
    with pytest.raises(ValueError, match="scope read"):
        KeyedRead("races", BY_RACE, "states", scoped=True, located=True)


# -- a small whole table under its declared cap -----------------------------------------------------------------------
#
# ``capped_version_rows`` (reports, owner ruling 2026-12-12, "a job reads the two small whole tables itself, under a
# hard cap"): the newest model of each long table (6 rows on the night, cap 100) and the benchmarks' list (36 rows in
# the capture's copy) are every row of their table, which no keyed read answers. A table past its cap is refused before any
# part is mapped. Counted (parts mapped, rows taken), never timed. The copy is :func:`_published`'s: ``votes`` 3,200
# rows in 8 parts, ``turnout`` 400 rows in one.

_VOTE_ROWS = 400 * len(_STATES)
_TURNOUT_ROWS = 50 * len(_STATES)


class _CountedReader:
    """an Arrow IPC file reader that notes its file when its rows are taken whole (``read_all``); every other use (its
    schema, a batch's row count from its header) passes through uncounted."""

    def __init__(self, reader: Any, path: Path | None, mapped: list[Path]) -> None:
        self._reader = reader
        self._path = path
        self._mapped = mapped

    def read_all(self) -> pa.Table:
        assert self._path is not None, "rows taken from a file not memory-mapped"
        self._mapped.append(self._path)
        return self._reader.read_all()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._reader, name)


def _counted_maps(monkeypatch: pytest.MonkeyPatch) -> list[Path]:
    """every part file a read maps, in the order mapped: a file memory-mapped (``pa.memory_map``) whose rows are then
    taken whole from its IPC reader (``read_all``). A part's row count, read from its footer and batch headers, maps
    the file but takes no rows, so it is not counted (the cap's check before any part is mapped)."""
    mapped: list[Path] = []
    sources: dict[int, Path] = {}
    memory_map, open_file = pa.memory_map, pa_ipc.open_file

    def mapping(path: str, *args: Any, **kwargs: Any) -> Any:
        source = memory_map(path, *args, **kwargs)
        sources[id(source)] = Path(path)
        return source

    def opening(source: Any, *args: Any, **kwargs: Any) -> _CountedReader:
        return _CountedReader(open_file(source, *args, **kwargs), sources.get(id(source)), mapped)

    monkeypatch.setattr(pa, "memory_map", mapping)
    monkeypatch.setattr(pa_ipc, "open_file", opening)
    return mapped


async def test_a_table_within_its_cap_answers_every_row_of_its_recorded_columns(
    store: SharedArrowStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a capped read answers a row short or over, another table's row, columns other than the recorded
    ones, or maps a part more than once: a table of 8 parts at exactly its cap, and one of one part under it."""
    backend, version = await _published(store)
    mapped = _counted_maps(monkeypatch)
    try:
        with store.lease(version):
            votes = capped_version_rows(store.root, version, "votes", _VOTE_ROWS)
            turnout = capped_version_rows(store.root, version, "turnout", _TURNOUT_ROWS + 1)
        written = pa.concat_tables([_state_rows(state, 400) for state in _STATES])
        assert votes.rows.schema == SCHEMA
        assert votes.rows.sort_by([(name, "ascending") for name in _KEY]).equals(
            written.sort_by([(name, "ascending") for name in _KEY])
        )
        assert (votes.counts.parts_mapped, votes.counts.taken, votes.counts.compared) == (len(_STATES), _VOTE_ROWS, 0)
        assert votes.absent.num_rows == 0
        assert (turnout.counts.parts_mapped, turnout.counts.taken) == (1, _TURNOUT_ROWS)
        assert len(mapped) == len(set(mapped)) == len(_STATES) + 1, "each part mapped once, of the table asked alone"
    finally:
        await backend.close()


async def test_a_capped_read_answers_the_columns_asked_in_their_order(store: SharedArrowStore) -> None:
    """Flips if a capped read asked some columns answers others, in another order or of another type, or takes a
    column the table does not record."""
    backend, version = await _published(store)
    try:
        with store.lease(version):
            asked = capped_version_rows(store.root, version, "turnout", _TURNOUT_ROWS, columns=("votes", "state"))
            with pytest.raises(KeyError):
                capped_version_rows(store.root, version, "turnout", _TURNOUT_ROWS, columns=("absent",))
        assert asked.rows.schema == pa.schema([SCHEMA.field("votes"), SCHEMA.field("state")])
        assert asked.rows.num_rows == asked.counts.taken == _TURNOUT_ROWS
    finally:
        await backend.close()


async def test_a_table_one_row_past_its_cap_is_refused_before_any_part_is_mapped(
    store: SharedArrowStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a table past its cap is answered (whole or in part), or any of its parts is mapped before the
    refusal, or the refusal does not name the table, the cap and the rows found, or cannot cross a worker pool."""
    backend, version = await _published(store)
    mapped = _counted_maps(monkeypatch)
    try:
        with store.lease(version), pytest.raises(CappedTableError) as refused:
            capped_version_rows(store.root, version, "votes", _VOTE_ROWS - 1)
        assert (refused.value.table, refused.value.cap, refused.value.rows) == ("votes", _VOTE_ROWS - 1, _VOTE_ROWS)
        assert "votes" in str(refused.value)
        assert str(_VOTE_ROWS - 1) in str(refused.value)
        assert mapped == [], "no part mapped before the refusal"
        crossed = pickle.loads(pickle.dumps(sendable_error(refused.value)))  # noqa: S301 - the test's own error
        assert isinstance(crossed, CappedTableError)
        assert (crossed.table, crossed.cap, crossed.rows) == ("votes", _VOTE_ROWS - 1, _VOTE_ROWS)
    finally:
        await backend.close()


async def test_a_capped_read_of_a_table_the_version_lacks_raises_as_the_keyed_reads_do(
    store: SharedArrowStore,
) -> None:
    """Flips if a capped read of a table the version does not hold answers nothing in place of raising as the keyed
    reads raise, or a cap below one is taken."""
    backend, version = await _published(store)
    try:
        with store.lease(version):
            with pytest.raises(LookupError, match="holds no table 'absent' in parts"):
                capped_version_rows(store.root, version, "absent", 10)
            with pytest.raises(LookupError, match="holds no table 'absent' in parts"):
                await asyncio.to_thread(
                    keyed_version_rows, store.root, version, PartRule("absent", _KEY), _TURNOUT_KEYS
                )
            with pytest.raises(ValueError, match="positive row count"):
                capped_version_rows(store.root, version, "turnout", 0)
    finally:
        await backend.close()
