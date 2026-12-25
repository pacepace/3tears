"""A keyed lookup of the copy reads its keys' parts, never the table (``CopyQueries.lookup``; design
``design-copy-writes-only-what-changed.md``, order C9, test T5's lookup half).

The copy holds a scoped table a part per state, and a per-run table a state's runs in parts that carry their run lists
in their footers. A lookup of a few keys probes the parts their states name (by the state column, or for a table keyed
without it through the version's locator index), and of a per-run table only the parts whose run lists hold the keys'
runs. Counted at the front door: the answer says which parts it probed and how many rows (``QueryAnswer.probed_parts``,
``probed_rows``), and a caller of ``QueriedReads.rows_of_keys`` sees the lookups its pool made (a ``CopyQueries``
whose ``lookup`` records each answer). Before C9 every lookup probed every row of the table.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Sequence
from pathlib import Path
from typing import Any

import numpy as np
import pyarrow as pa
import pytest
from prometheus_client import REGISTRY

from threetears.core.arrow_keys import KEY_ORDER_MARK, rows_found
from threetears.core.collections.copy_follower import FollowedTable
from threetears.core.collections.copy_parts import Locator, PartRule, run_list, tier_part, with_run_list
from threetears.core.collections.copy_queries import CopyQueries, QueryAnswer
from threetears.core.collections.copy_reads import QueriedReads
from threetears.core.collections.schema_backed import BIGINT_TYPE, STRING_TYPE, Column
from threetears.core.collections.shared_copy import INDEX_PREFIXES, ruled_schema
from threetears.core.shared_arrow import Parts, SharedArrowStore, read_version

#: 20 states of 10 per-run parts each, 5 runs a part, 40 candidates a run: 2,000 rows a state, 40,000 in all
_STATES = tuple(f"S{n:02d}" for n in range(20))
_PARTS_A_STATE = 10
_RUNS_A_PART = 5
_ROWS_A_RUN = 40
_FIRST_RUN = 1000

_LOCATED = INDEX_PREFIXES[0]

_RESULTS_KEY = ("state", "run_id", "candidate_id")
#: keyed by race, without the state: a race names one state (its locator)
_RACES_KEY = ("office_key", "run_id", "candidate_id")
_OFFICES_A_STATE = 4

_RESULTS = pa.schema(
    [
        pa.field("state", pa.string()),
        pa.field("run_id", pa.int64()),
        pa.field("candidate_id", pa.int64()),
        pa.field("at", pa.int64()),
        pa.field("votes", pa.int64()),
    ]
)
_RACES = pa.schema([pa.field("office_key", pa.string()), *_RESULTS])

#: the rules the copy's writer records with each table's columns (``shared_copy.ruled_schema``), which a lookup reads
#: the version's parts by: results a state's runs in per-run parts, races keyed without the state, found through its
#: locator; results held a part a state (under the tier floor) cut by state alone
_RESULTS_RULE = PartRule("results", _RESULTS_KEY, scope_column="state", run_column="run_id")
_RACES_RULE = PartRule("races", _RACES_KEY, scope_column="state", locator="office_key", run_column="run_id")
_RESULTS_BY_STATE = PartRule("results", _RESULTS_KEY, scope_column="state")
_RULES = {"results": _RESULTS_RULE, "races": _RACES_RULE}


def _key_ordered(rows: pa.Table, key: Sequence[str]) -> pa.Table:
    """a part's rows as the copy's writer writes them: in key order, each key once, and saying so
    (``arrow_keys.KEY_ORDER_MARK``, ``shared_copy._order_marked``), its other metadata (a run list) kept."""
    ordered = rows.sort_by([(column, "ascending") for column in key])
    metadata = {**(rows.schema.metadata or {}), KEY_ORDER_MARK: json.dumps(list(key)).encode()}
    return ordered.replace_schema_metadata(metadata)


def _runs_of(part: int) -> range:
    first = _FIRST_RUN + part * _RUNS_A_PART
    return range(first, first + _RUNS_A_PART)


def _part_rows(state: str, part: int, *, races: bool) -> pa.Table:
    runs = np.repeat(np.array(_runs_of(part), np.int64), _ROWS_A_RUN)
    candidates = np.tile(np.arange(_ROWS_A_RUN, dtype=np.int64), _RUNS_A_PART)
    columns: dict[str, Any] = {
        "state": pa.array([state] * len(runs), pa.string()),
        "run_id": pa.array(runs),
        "candidate_id": pa.array(candidates),
        "at": pa.array(runs * 60),
        "votes": pa.array(candidates * 7),
    }
    if races:
        offices = [f"{state}-{n % _OFFICES_A_STATE}" for n in range(len(runs))]
        columns = {"office_key": pa.array(offices, pa.string()), **columns}
    # in key order and saying so, as the copy's writer writes every part
    return _key_ordered(pa.table(columns, schema=_RACES if races else _RESULTS), _RACES_KEY if races else _RESULTS_KEY)


def _per_run_name(state: str, part: int) -> str:
    runs = _runs_of(part)
    return tier_part(state, 0, runs[0], runs[-1], origin="c", seq=1, ordinal=part)


def _per_run_parts(*, races: bool = False, listed: bool = True, states: Sequence[str] = _STATES) -> dict[str, Any]:
    """each state's per-run parts, each carrying its run list (``listed``) as the copy writes it."""
    parts: dict[str, Any] = {}
    for state in states:
        for part in range(_PARTS_A_STATE):
            rows = _part_rows(state, part, races=races)
            parts[_per_run_name(state, part)] = with_run_list(rows, run_list(rows, "run_id", None)) if listed else rows
    return parts


def _located(states: Sequence[str] = _STATES) -> Parts:
    """the races' locator, a part a state, as the copy publishes it beside the table (``__located__``)."""
    schema = Locator().located.schema
    value = schema.names[0]
    return Parts(
        schema,
        {
            # in value order and saying so, as the copy's writer writes a locator part (``shared_copy._LOCATED_KEY``)
            state: _key_ordered(
                pa.table(
                    {
                        value: pa.array([f"{state}-{n}" for n in range(_OFFICES_A_STATE)], pa.string()),
                        "part": pa.array([state] * _OFFICES_A_STATE, pa.string()),
                    },
                    schema=schema,
                ),
                (value,),
            )
            for state in states
        },
    )


@pytest.fixture
def store(tmp_path: Path) -> SharedArrowStore:
    return SharedArrowStore(tmp_path / "shm", max_bytes=1 << 30)


@pytest.fixture
async def queries(store: SharedArrowStore) -> AsyncIterator[CopyQueries]:
    # one worker, so a second lookup of a version finds the mapping the first made
    pool = CopyQueries(store, workers=1)
    yield pool
    await pool.close()


async def _publish(
    store: SharedArrowStore, tables: dict[str, Any], version: str = "c-0", rules: dict[str, PartRule] | None = None
) -> None:
    """``tables`` published as the copy's writer publishes them: each table's rule recorded with its columns
    (``shared_copy.ruled_schema``), its parts as given."""
    ruled = _RULES if rules is None else rules
    held = {
        name: Parts(ruled_schema(table.schema, ruled[name]), table.parts) if name in ruled else table
        for name, table in tables.items()
    }
    await asyncio.to_thread(store.publish, version, held)


def _whole_read(store: SharedArrowStore, table: str, keys: pa.Table, key: Sequence[str]) -> pa.Table:
    """what the lookup answered before C9: the version's whole table probed by the keys, in its order."""
    with read_version(store.root, "c-0") as mapped:
        return rows_found(mapped.tables[table], keys, key).combine_chunks()


async def _answer(answer: QueryAnswer) -> pa.Table:
    table = answer.table.combine_chunks()
    await answer.aclose()
    return table


def _results_keys(rows: Sequence[tuple[str, int, int]]) -> pa.Table:
    states, runs, candidates = zip(*rows, strict=True)
    return pa.table(
        {
            "state": pa.array(states, pa.string()),
            "run_id": pa.array(runs, pa.int64()),
            "candidate_id": pa.array(candidates, pa.int64()),
        }
    )


def _sample(name: str, store: str) -> float:
    return REGISTRY.get_sample_value(name, {"tier": "shared", "name": store}) or 0.0


class TestLookupByPart:
    async def test_a_lookup_of_one_states_runs_reads_only_the_parts_holding_them(
        self, store: SharedArrowStore, queries: CopyQueries
    ) -> None:
        """Flips if a lookup probes more than the parts holding its keys' runs: 5 keys of one state in 2 runs, of
        a table of 20 states x 10 parts, read the 2 parts holding those runs (400 rows), never the 40,000."""
        await _publish(store, {"results": Parts(_RESULTS, _per_run_parts())})
        third, seventh = _runs_of(3)[1], _runs_of(7)[2]
        keys = _results_keys([("S07", third, 1), ("S07", third, 2), ("S07", seventh, 3), ("S07", seventh, 4)])
        keys = pa.concat_tables([keys, _results_keys([("S07", seventh, 999)])])  # a key no row holds
        answer = await queries.lookup("results", keys, _RESULTS_KEY, scope="state", run="run_id", locator=None)
        assert answer.probed_parts == (_per_run_name("S07", 3), _per_run_name("S07", 7))
        assert answer.probed_rows == 2 * _RUNS_A_PART * _ROWS_A_RUN
        found = await _answer(answer)
        assert found.num_rows == 4
        assert found.equals(await asyncio.to_thread(_whole_read, store, "results", keys, _RESULTS_KEY))

    async def test_a_second_lookup_of_the_version_decodes_no_run_list_again(
        self, store: SharedArrowStore, queries: CopyQueries
    ) -> None:
        """Flips if a lookup maps its version again (and so decodes its parts' run lists again): the run lists are
        decoded once, with the mapping the worker keeps, and a second lookup of the same version finds it kept."""
        await _publish(store, {"results": Parts(_RESULTS, _per_run_parts())})
        keys = _results_keys([("S02", _runs_of(5)[0], 1)])
        await _answer(await queries.lookup("results", keys, _RESULTS_KEY, scope="state", run="run_id", locator=None))
        misses = _sample("threetears_cache_misses_total", store.name)
        hits = _sample("threetears_cache_hits_total", store.name)
        again = await queries.lookup("results", keys, _RESULTS_KEY, scope="state", run="run_id", locator=None)
        assert again.probed_parts == (_per_run_name("S02", 5),)
        await _answer(again)
        assert _sample("threetears_cache_misses_total", store.name) == misses, "the version was mapped again"
        assert _sample("threetears_cache_hits_total", store.name) == hits + 1

    async def test_parts_without_run_lists_are_read_by_their_names_runs_alone(
        self, store: SharedArrowStore, queries: CopyQueries
    ) -> None:
        """Flips if a part with no run list (the copy writes none yet) widens the read past its state's parts whose
        name's run range holds a key's run (``keyed_parts._held_by_part``)."""
        await _publish(store, {"results": Parts(_RESULTS, _per_run_parts(listed=False))})
        keys = _results_keys([("S11", _runs_of(4)[0], 1), ("S11", _runs_of(9)[0], 2)])
        answer = await queries.lookup("results", keys, _RESULTS_KEY, scope="state", run="run_id", locator=None)
        assert answer.probed_parts == (_per_run_name("S11", 4), _per_run_name("S11", 9))
        assert (await _answer(answer)).equals(
            await asyncio.to_thread(_whole_read, store, "results", keys, _RESULTS_KEY)
        )

    async def test_a_table_a_part_a_state_reads_the_keys_states_parts(
        self, store: SharedArrowStore, queries: CopyQueries
    ) -> None:
        """Flips if a lookup of a table held a part a state (under the tier floor: no runs) reads another state's
        part, or a scope sharing a state's prefix (``VA``, ``VAX``)."""
        states = ("VA", "VAX", *_STATES[:5])
        parts = {state: _part_rows(state, 0, races=False) for state in states}
        await _publish(store, {"results": Parts(_RESULTS, parts)}, rules={"results": _RESULTS_BY_STATE})
        keys = _results_keys([("VA", _runs_of(0)[0], 1), ("S03", _runs_of(0)[1], 2), ("S03", _runs_of(0)[2], 3)])
        answer = await queries.lookup("results", keys, _RESULTS_KEY, scope="state", run=None, locator=None)
        assert answer.probed_parts == ("S03", "VA")
        assert answer.probed_rows == 2 * _RUNS_A_PART * _ROWS_A_RUN
        assert (await _answer(answer)).equals(
            await asyncio.to_thread(_whole_read, store, "results", keys, _RESULTS_KEY)
        )

    async def test_race_keys_without_the_state_read_their_located_parts(
        self, store: SharedArrowStore, queries: CopyQueries
    ) -> None:
        """Flips if a table keyed without its state is probed whole: 5 race keys, no state among them, find their
        states through the version's locator index, and of those states' parts only those holding the keys' runs."""
        await _publish(
            store,
            {"races": Parts(_RACES, _per_run_parts(races=True)), f"{_LOCATED}races": _located()},
        )
        keys = pa.table(
            {
                "office_key": pa.array(["S03-0", "S03-1", "S03-2", "S16-1", "S16-3"], pa.string()),
                "run_id": pa.array([_runs_of(2)[0]] * 3 + [_runs_of(8)[4]] * 2, pa.int64()),
                "candidate_id": pa.array([0, 1, 2, 5, 7], pa.int64()),
            }
        )
        answer = await queries.lookup("races", keys, _RACES_KEY, scope="state", run="run_id", locator="office_key")
        assert answer.probed_parts == (_per_run_name("S03", 2), _per_run_name("S16", 8))
        assert answer.probed_rows == 2 * _RUNS_A_PART * _ROWS_A_RUN
        found = await _answer(answer)
        assert found.num_rows > 0
        assert found.equals(await asyncio.to_thread(_whole_read, store, "races", keys, _RACES_KEY))

    async def test_a_scoped_lookup_naming_no_scope_and_no_locator_is_refused(
        self, store: SharedArrowStore, queries: CopyQueries
    ) -> None:
        """Flips if a lookup that cannot tell its parts from its keys reads the whole table in their place."""
        await _publish(
            store,
            {"races": Parts(_RACES, _per_run_parts(races=True)), f"{_LOCATED}races": _located()},
        )
        keys = pa.table({"office_key": ["S03-0"], "run_id": pa.array([_FIRST_RUN], pa.int64()), "candidate_id": [0]})
        with pytest.raises(ValueError, match="races.*locators="):
            await queries.lookup("races", keys, _RACES_KEY, scope="state", run="run_id", locator=None)


class _Recording(CopyQueries):
    """a query pool that keeps each lookup's answer's probe (its parts and rows), as a caller reads them."""

    probes: list[tuple[tuple[str, ...], int]]

    async def lookup(self, *args: Any, **kwargs: Any) -> QueryAnswer:
        answer = await super().lookup(*args, **kwargs)
        self.probes.append((answer.probed_parts, answer.probed_rows))
        return answer


def _followed(name: str, key: Sequence[str], *, office: bool) -> FollowedTable:
    names = [*(["office_key"] if office else []), "state", "run_id", "candidate_id", "at", "votes"]
    columns = tuple(
        Column(name=c, column_type=STRING_TYPE if c in ("office_key", "state") else BIGINT_TYPE) for c in names
    )
    return FollowedTable(name=name, key=tuple(key), columns=columns, scope=("state", "state:"), runs=("run_id", "at"))


class TestQueriedReadsByPart:
    @pytest.fixture
    async def recording(self, store: SharedArrowStore) -> AsyncIterator[_Recording]:
        pool = _Recording(store, workers=1, locators={"races": "office_key"})
        pool.probes = []
        yield pool
        await pool.close()

    async def test_the_followers_keyed_read_probes_only_its_keys_parts(
        self, store: SharedArrowStore, recording: _Recording
    ) -> None:
        """Flips if the follower's keyed read (``QueriedReads.rows_of_keys``) does not pass its table's scope, run
        and locator down: its keys, given as text as a change names them, read only their parts."""
        await _publish(
            store,
            {
                "results": Parts(_RESULTS, _per_run_parts()),
                "races": Parts(_RACES, _per_run_parts(races=True)),
                f"{_LOCATED}races": _located(),
            },
        )
        reads = QueriedReads(recording)
        run = _runs_of(6)[3]
        asked = pa.table({"state": ["S09", "S09"], "run_id": [str(run)] * 2, "candidate_id": ["1", "2"]})
        rows = await reads.rows_of_keys(
            _followed("results", _RESULTS_KEY, office=False), _RESULTS_KEY, asked, ["state", "candidate_id"]
        )
        assert sorted(rows.column("candidate_id").to_pylist()) == [1, 2]
        race_run = _runs_of(1)[0]
        asked = pa.table({"office_key": ["S14-2"], "run_id": [str(race_run)], "candidate_id": ["2"]})
        rows = await reads.rows_of_keys(
            _followed("races", _RACES_KEY, office=True), _RACES_KEY, asked, ["state", "candidate_id"]
        )
        assert rows.column("state").to_pylist() == ["S14"]
        assert recording.probes == [
            ((_per_run_name("S09", 6),), _RUNS_A_PART * _ROWS_A_RUN),
            ((_per_run_name("S14", 1),), _RUNS_A_PART * _ROWS_A_RUN),
        ]

    async def test_a_table_keyed_without_its_scope_and_no_locator_is_refused(self, store: SharedArrowStore) -> None:
        """Flips if the follower's keyed read of a table keyed without its state reads it whole when its pool was
        given no locator for it."""
        await _publish(store, {"races": Parts(_RACES, _per_run_parts(races=True)), f"{_LOCATED}races": _located()})
        pool = CopyQueries(store, workers=1)
        try:
            asked = pa.table({"office_key": ["S14-2"], "run_id": [str(_FIRST_RUN)], "candidate_id": ["2"]})
            with pytest.raises(ValueError, match="races.*gives CopyQueries its locator column"):
                await QueriedReads(pool).rows_of_keys(
                    _followed("races", _RACES_KEY, office=True), _RACES_KEY, asked, ["state"]
                )
        finally:
            await pool.close()
