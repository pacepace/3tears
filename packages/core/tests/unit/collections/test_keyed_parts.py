"""A true keyed read over a copy's parts in key order (``arrow_keys.rows_at_keys``, ``keyed_parts.keyed_rows``,
``shared_copy.keyed_version_rows`` and ``keyed_rows_job``), and every writer of a copy's parts saying truthfully
whether its rows are in key order (``arrow_keys.KEY_ORDER_MARK``).

Why (the reports browser's delta, 2026-12-02): a data change moves a handful of keys, and their rows must be read
from a night-size copy at the keys' cost. ``CopyQueries.lookup`` hashes every row of the table (5 keys at 1M rows
read 1M), the apply by key every row of the key's part (~19,600 of one state's). The contracts pinned here are
counted, never timed: the parts mapped are the asked keys' alone, the key values compared are bounded by the keys'
``log2`` of the part's rows, the rows taken are the rows found, an unasked column is never read, and a part that does
not say it is in key order is refused, never sorted.
"""

from __future__ import annotations

import asyncio
import fcntl
import json
import math
import os
from collections.abc import Sequence
from pathlib import Path

import numpy as np
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.ipc as ipc
import pytest
from sqlalchemy import BigInteger, Column as SaColumn, MetaData, String, Table

from packages.core.tests.unit.collections import copy_hooks
from threetears.core.arrow_keys import KEY_ORDER_MARK, NullKeyError, PartNotInKeyOrderError, rows_at_keys, rows_found
from threetears.core.collections.copy_lane import ApplyLane
from threetears.core.collections.copy_parts import (
    Locator,
    PartRule,
    pack_name,
    tier_part,
    tier_scope,
)
from threetears.core.collections.copy_reload import ReloadLane
from threetears.core.collections.delta_files import ORDERED_METADATA
from threetears.core.collections.keyed_parts import MisshapenTableError, keyed_rows
from threetears.core.cache.duckdb import STAGE_PREFIX, DuckDBBackend, StagedChange
from threetears.core.collections.copy_follower import FollowedTable
from threetears.core.collections.schema_backed import BIGINT_TYPE, STRING_TYPE, Column
from threetears.core.collections.shared_copy import (
    KEYED_READ_TABLES,
    ROWS,
    ByCount,
    ChangePage,
    MergePolicy,
    ReloadScope,
    SharedCopyBackend,
    held_parts,
    keyed_rows_job,
    keyed_version_rows,
)
from threetears.core.collections.volume_fulls import (
    FullTable,
    VolumeFulls,
    publish_full_manifest,
    write_full_part,
)
from threetears.core.shared_arrow import Parts, SharedArrowPool, SharedArrowStore
from threetears.core.testing.l1_tables import L1_EVICTION_INFO, TEST_L1_TABLE
from threetears.core.testing.published_copy import PublishedCopy, SharedCopy

_KEY = ("state", "county", "precinct")
SCHEMA = pa.schema(
    [
        pa.field("state", pa.string()),
        pa.field("county", pa.string()),
        pa.field("precinct", pa.int64()),
        pa.field("votes", pa.int64()),
        pa.field("note", pa.string()),
    ]
)
BY_STATE = PartRule("votes", _KEY, scope_column="state")
_STATES = tuple(f"S{n:02d}" for n in range(51))
#: the night's size: 1,000,000 rows over 51 state parts
_ROWS = 1_000_000


def _marked(rows: pa.Table, key: Sequence[str] = _KEY) -> pa.Table:
    """rows in key order, saying so as a copy's writer does."""
    ordered = rows.sort_by([(column, "ascending") for column in key]).combine_chunks()
    return ordered.replace_schema_metadata({KEY_ORDER_MARK: json.dumps(list(key)).encode()})


def _written(path: Path, rows: pa.Table) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with pa.OSFile(str(path), "wb") as sink, ipc.new_file(sink, rows.schema) as writer:
        writer.write_table(rows)
    return path


def _state_rows(state: str, count: int, start: int = 0) -> pa.Table:
    at = np.arange(start, start + count, dtype=np.int64)
    return pa.table(
        {
            "state": pa.array(np.full(count, state), pa.string()),
            "county": pc.utf8_lpad(pc.cast(pa.array(at // 100), pa.string()), 5, "0"),
            "precinct": pa.array(at % 100, pa.int64()),
            "votes": pa.array(at, pa.int64()),
            "note": pc.cast(pa.array(at), pa.string()),
        },
        schema=SCHEMA,
    )


def _key(state: str, at: int) -> dict[str, object]:
    return {"state": state, "county": f"{at // 100:05d}", "precinct": at % 100}


def _keys(*named: dict[str, object]) -> pa.Table:
    return pa.Table.from_pylist(list(named), schema=pa.schema([SCHEMA.field(column) for column in _KEY]))


def _bound(asked: dict[str, int], rows: dict[str, int], columns: int) -> int:
    """the exact bound ``rows_at_keys`` holds to: a part's asked keys, each at most ``ceil(log2(rows + 1))`` probes
    and one more to see it is the row's, each probe comparing every key column."""
    return sum(count * (math.ceil(math.log2(rows[part] + 1)) + 1) * columns for part, count in asked.items())


#: a locator part's order: its value (``shared_copy`` writes and marks it so)
_LOCATED_KEY = ("value",)
TALLY_SCHEMA = pa.schema(
    [pa.field("state", pa.string()), pa.field("geo_id", pa.int64()), pa.field("votes", pa.int64())]
)
#: a table keyed without its scope column, found through its locator (a unique geo_id: a locator value a row)
BY_GEO = PartRule("tallies", ("geo_id",), scope_column="state", locator="geo_id")


def _tally_rows(start: int, count: int, state: str | None = None) -> pa.Table:
    """``count`` geo_ids from ``start``, each its own row; the state ``state``, else each geo_id's of the night's."""
    geo = np.arange(start, start + count, dtype=np.int64)
    per_state = -(-_ROWS // len(_STATES))
    states = np.full(count, state) if state is not None else np.array(_STATES)[geo // per_state]
    return pa.table(
        {"state": pa.array(states, pa.string()), "geo_id": pa.array(geo, pa.int64()), "votes": pa.array(geo)},
        schema=TALLY_SCHEMA,
    )


@pytest.fixture(scope="module")
def night(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    """the night's copy as part files: 51 state parts in key order, 1,000,000 rows, each part saying so."""
    root = tmp_path_factory.mktemp("night")
    per_state = _ROWS // len(_STATES)
    parts: dict[str, Path] = {}
    for at, state in enumerate(_STATES):
        count = per_state + (1 if at < _ROWS % len(_STATES) else 0)
        parts[state] = _written(root / f"{state}.arrow", _marked(_state_rows(state, count)))
    return parts


class TestAKeyedReadCostsItsKeys:
    def test_five_keys_map_their_parts_alone_compare_log_rows_and_take_five(self, night: dict[str, Path]) -> None:
        """Flips if the read maps a part no asked key is in, hashes or scans a part (1M or ~19,600 rows compared), or
        takes more rows than it finds: 5 keys over three states of a 1,000,000-row, 51-part copy."""
        assert sum(ipc.open_file(pa.memory_map(str(path))).read_all().num_rows for path in night.values()) == _ROWS
        keys = _keys(_key("S03", 7), _key("S03", 15_000), _key("S20", 0), _key("S50", 19_000), _key("S20", 12_345))
        read = keyed_rows(night, BY_STATE, keys, SCHEMA)
        part_rows = {state: ipc.open_file(pa.memory_map(str(night[state]))).read_all().num_rows for state in night}
        asked = {"S03": 2, "S20": 2, "S50": 1}
        assert read.counts.parts_mapped == len(asked) == 3
        exact = _bound(asked, part_rows, len(_KEY))
        assert read.counts.compared <= exact
        # the brief's bound: 5 keys x 2 x ceil(log2(part rows)) x key columns
        assert exact <= 5 * 2 * math.ceil(math.log2(max(part_rows.values()))) * len(_KEY)
        assert read.counts.taken == read.rows.num_rows == 5
        assert read.absent.num_rows == 0
        assert sorted(read.rows["votes"].to_pylist()) == [0, 7, 12_345, 15_000, 19_000]

    def test_absent_keys_are_reported_and_a_key_no_part_holds_maps_nothing(self, night: dict[str, Path]) -> None:
        """Flips if a key a part does not hold is answered, an absent key goes unreported, or a key whose state the
        copy holds no part of maps a part."""
        keys = _keys(
            _key("S01", 5), _key("S01", 99_999), _key("ZZ", 5), {"state": "S02", "county": None, "precinct": 1}
        )
        read = keyed_rows(night, BY_STATE, keys, SCHEMA)
        assert read.counts.parts_mapped == 1
        assert read.rows["votes"].to_pylist() == [5]
        assert read.absent.to_pylist() == [
            _key("S01", 99_999),
            _key("ZZ", 5),
            {"state": "S02", "county": None, "precinct": 1},
        ]

    def test_a_parts_first_and_last_rows_and_keys_past_either_end(self, night: dict[str, Path]) -> None:
        last = ipc.open_file(pa.memory_map(str(night["S07"]))).read_all().num_rows - 1
        keys = _keys(_key("S07", 0), _key("S07", last), _key("S07", last + 1))
        read = keyed_rows(night, BY_STATE, keys, SCHEMA)
        assert read.rows["votes"].to_pylist() == [0, last]
        assert read.absent.to_pylist() == [_key("S07", last + 1)]
        # a key before the part's first row
        before = _keys({"state": "S07", "county": "", "precinct": 0})
        assert keyed_rows(night, BY_STATE, before, SCHEMA).absent.num_rows == 1

    def test_a_key_asked_twice_finds_its_row_once(self, night: dict[str, Path]) -> None:
        read = keyed_rows(night, BY_STATE, _keys(_key("S09", 42), _key("S09", 42), _key("S09", 43)), SCHEMA)
        assert read.rows["votes"].to_pylist() == [42, 43]
        assert read.counts.taken == 2 and read.absent.num_rows == 0

    def test_the_answer_equals_the_hash_lookup(self, night: dict[str, Path]) -> None:
        """the same rows ``arrow_keys.rows_found`` finds over the part, the hash lookup it replaces."""
        rng = np.random.default_rng(7)
        picked = sorted({int(at) for at in rng.integers(0, 25_000, 40)})
        keys = _keys(*(_key("S11", at) for at in picked))
        part = ipc.open_file(pa.memory_map(str(night["S11"]))).read_all()
        assert keyed_rows(night, BY_STATE, keys, SCHEMA).rows.equals(rows_found(part, keys, _KEY).select(SCHEMA.names))


@pytest.fixture(scope="module")
def geo_night(tmp_path_factory: pytest.TempPathFactory) -> tuple[dict[str, Path], list[pa.Table]]:
    """the night's size keyed without its scope column: 1,000,000 rows, a unique geo_id each, 51 state parts, and the
    locator's 51 parts (a state's geo_ids each, in value order and saying so, as the copy writes them)."""
    root = tmp_path_factory.mktemp("geo-night")
    rows = _tally_rows(0, _ROWS)
    parts: dict[str, Path] = {}
    located: list[pa.Table] = []
    for state in _STATES:
        held = rows.filter(pc.equal(rows["state"], state))
        parts[state] = _written(root / f"{state}.arrow", _marked(held, BY_GEO.key))
        located.append(_marked(Locator().extended(BY_GEO, held).located, _LOCATED_KEY))
    return parts, located


class TestALocatorIsSearchedNotHashed:
    def test_five_keys_through_the_locator_compare_log_values_a_locator_part(
        self, geo_night: tuple[dict[str, Path], list[pa.Table]]
    ) -> None:
        """Before (2026-12-02): the keyed read found a key's part by hashing the whole locator (``parts_of_keys``'
        ``index_in`` over every value): 5 keys at 1,000,000 rows read 1,000,000 locator values. Now each locator
        part is searched by value: at most ``asked * sum(ceil(log2(rows + 1)) + 1)`` over the 51 parts (4,080)."""
        parts, located = geo_night
        asked = pa.table({"geo_id": pa.array([0, 19_607, 500_000, 999_999, 1_000_000], pa.int64())})
        read = keyed_rows(parts, BY_GEO, asked, TALLY_SCHEMA, located=located)
        assert sorted(read.rows["geo_id"].to_pylist()) == [0, 19_607, 500_000, 999_999]
        assert read.absent.to_pylist() == [{"geo_id": 1_000_000}]
        bound = asked.num_rows * sum(math.ceil(math.log2(part.num_rows + 1)) + 1 for part in located)
        assert sum(part.num_rows for part in located) == _ROWS
        assert 0 < read.counts.located <= bound == 4_080
        assert read.counts.parts_mapped == 3
        assert read.counts.compared <= _bound({"k": 4}, {"k": max(t.num_rows for t in located)}, 1)


class TestOnlyTheAskedColumnsAreRead:
    def test_a_poisoned_column_not_asked_for_is_never_read(self, tmp_path: Path) -> None:
        """Flips if the read takes a column it was not asked for: ``note``'s offsets run backwards every other value,
        so a take of it reads outside its values; projected away, the read answers the asked columns alone."""
        rows = _marked(_state_rows("VA", 1_000))
        note = rows.column("note").chunk(0)
        # every other value of negative length: the file's data is whole (its last offset its data's end), each
        # value's bounds are not
        size = int(note.buffers()[2].size)
        offsets = np.where(np.arange(len(note) + 1) % 2 == 0, 0, size).astype(np.int32)
        offsets[-1] = size
        poisoned = pa.Array.from_buffers(
            pa.string(), len(note), [None, pa.py_buffer(offsets.tobytes()), note.buffers()[2]]
        )
        with pytest.raises(pa.ArrowInvalid):
            poisoned.validate(full=True)
        held = rows.set_column(rows.schema.get_field_index("note"), "note", poisoned)
        path = _written(tmp_path / "VA.arrow", held.replace_schema_metadata(rows.schema.metadata))
        read = keyed_rows({"VA": path}, BY_STATE, _keys(_key("VA", 3), _key("VA", 999)), SCHEMA, columns=["votes"])
        assert read.rows.column_names == ["votes"]
        assert read.rows["votes"].to_pylist() == [3, 999]


class TestTheOrderIsTheWritersWord:
    def test_a_part_that_does_not_say_it_is_in_key_order_is_refused(self, tmp_path: Path) -> None:
        rows = _marked(_state_rows("VA", 100))
        unmarked = _written(tmp_path / "plain.arrow", rows.replace_schema_metadata(None))
        with pytest.raises(PartNotInKeyOrderError):
            keyed_rows({"VA": unmarked}, BY_STATE, _keys(_key("VA", 3)), SCHEMA)
        # a mark for another key says nothing of this one's order
        other = _written(tmp_path / "other.arrow", rows.replace_schema_metadata({KEY_ORDER_MARK: b'["state"]'}))
        with pytest.raises(PartNotInKeyOrderError):
            keyed_rows({"VA": other}, BY_STATE, _keys(_key("VA", 3)), SCHEMA)

    def test_the_mark_is_the_volumes_mark(self) -> None:
        """the one mark for a full's part, a delta file and a copy's part (held twice: ``arrow_keys`` sits below the
        collections package)."""
        assert KEY_ORDER_MARK == ORDERED_METADATA


class TestKeyTypesAndShapes:
    @pytest.mark.parametrize(
        "values",
        [
            pa.array(np.arange(0, 2_000, 2), pa.int64()),
            pa.array(np.arange(0, 2_000, 2) * 1_000_000, pa.timestamp("us", tz="UTC")),
            pc.utf8_lpad(pc.cast(pa.array(np.arange(0, 2_000, 2)), pa.string()), 6, "0"),
            pc.dictionary_encode(pc.utf8_lpad(pc.cast(pa.array(np.arange(0, 2_000, 2)), pa.string()), 6, "0")),
        ],
        ids=["int", "timestamp", "text", "dictionary"],
    )
    def test_each_key_column_type_is_searched(self, values: pa.Array) -> None:
        held = pa.table({"k": values, "v": pa.array(np.arange(len(values)))})
        held = held.replace_schema_metadata({KEY_ORDER_MARK: b'["k"]'})
        plain = values.dictionary_decode() if pa.types.is_dictionary(values.type) else values
        asked = pa.table({"k": pa.concat_arrays([plain.slice(0, 1), plain.slice(999, 1), plain.slice(400, 1)])})
        found = rows_at_keys(held, asked, ["k"])
        assert found.at.tolist() == [0, 999, 400]
        assert found.compared <= 3 * (math.ceil(math.log2(len(values) + 1)) + 1)

    def test_a_part_of_several_chunks_is_searched_across_them(self) -> None:
        """a merged part is a chunk a part merged: the search reads across chunks, never concatenating them."""
        rows = _marked(_state_rows("VA", 3_000))
        chunked = pa.Table.from_batches(rows.to_batches(max_chunksize=700)).replace_schema_metadata(
            rows.schema.metadata
        )
        assert chunked.column("county").num_chunks == 5
        found = rows_at_keys(chunked, _keys(_key("VA", 2_999), _key("VA", 0), _key("VA", 1_400)), _KEY)
        assert found.at.tolist() == [2_999, 0, 1_400]

    def test_a_tiered_table_reads_the_tier_holding_each_keys_run(self, tmp_path: Path) -> None:
        """Flips if a per-run table's key maps every tier of its state, not the one whose runs hold its run."""
        key = ("state", "run_id", "candidate_id")
        schema = pa.schema(
            [pa.field("state", pa.string()), pa.field("run_id", pa.int64()), pa.field("candidate_id", pa.int64())]
        )
        rule = PartRule("runs", key, scope_column="state", run_column="run_id")
        parts: dict[str, Path] = {}
        for first, last in ((1, 10), (11, 20), (21, 21)):
            runs = np.repeat(np.arange(first, last + 1), 50)
            rows = pa.table(
                {
                    "state": pa.array(np.full(len(runs), "VA"), pa.string()),
                    "run_id": pa.array(runs, pa.int64()),
                    "candidate_id": pa.array(np.tile(np.arange(50), last - first + 1), pa.int64()),
                },
                schema=schema,
            )
            name = tier_part("VA", 0 if first == last else 1, first, last)
            parts[name] = _written(tmp_path / f"{name}.arrow", _marked(rows, key))
        asked = pa.Table.from_pylist(
            [
                {"state": "VA", "run_id": 15, "candidate_id": 3},
                {"state": "VA", "run_id": 21, "candidate_id": 49},
                {"state": "VA", "run_id": 99, "candidate_id": 1},
            ],
            schema=schema,
        )
        read = keyed_rows(parts, rule, asked, schema)
        assert read.counts.parts_mapped == 2
        assert read.rows.to_pylist() == [
            {"state": "VA", "run_id": 15, "candidate_id": 3},
            {"state": "VA", "run_id": 21, "candidate_id": 49},
        ]
        assert read.absent.to_pylist() == [{"state": "VA", "run_id": 99, "candidate_id": 1}]

    def test_a_table_keyed_without_its_scope_reads_through_its_locator(self, tmp_path: Path) -> None:
        key = ("office_key", "candidate_id")
        schema = pa.schema(
            [pa.field("state", pa.string()), pa.field("office_key", pa.string()), pa.field("candidate_id", pa.int64())]
        )
        rule = PartRule("results", key, scope_column="state", locator="office_key")
        parts: dict[str, Path] = {}
        located: list[pa.Table] = []
        for state, offices in (("VA", ["a", "b"]), ("NC", ["c"])):
            rows = pa.table(
                {
                    "state": pa.array([state] * 20 * len(offices), pa.string()),
                    "office_key": pa.array([office for office in offices for _ in range(20)], pa.string()),
                    "candidate_id": pa.array(list(range(20)) * len(offices), pa.int64()),
                },
                schema=schema,
            )
            parts[state] = _written(tmp_path / f"{state}.arrow", _marked(rows, key))
            located.append(_marked(Locator().extended(rule, rows).located, _LOCATED_KEY))
        asked = pa.table({"office_key": ["c", "a", "z"], "candidate_id": pa.array([4, 19, 0], pa.int64())})
        read = keyed_rows(parts, rule, asked, schema, located=located)
        assert read.counts.parts_mapped == 2
        assert 0 < read.counts.located <= 3 * sum(math.ceil(math.log2(part.num_rows + 1)) + 1 for part in located)
        assert sorted(read.rows["office_key"].to_pylist()) == ["a", "c"]
        assert read.absent.to_pylist() == [{"office_key": "z", "candidate_id": 0}]

    def test_a_locator_part_not_in_value_order_is_refused(self, tmp_path: Path) -> None:
        rule = PartRule("tallies", ("geo_id",), scope_column="state", locator="geo_id")
        located = [Locator().extended(rule, _tally_rows(0, 40)).located]
        with pytest.raises(PartNotInKeyOrderError):
            keyed_rows({}, rule, pa.table({"geo_id": pa.array([3], pa.int64())}), TALLY_SCHEMA, located=located)

    def test_a_packed_scope_reads_its_pack(self, tmp_path: Path) -> None:
        pack = pack_name("AK")
        rows = pa.concat_tables([_state_rows("AK", 30), _state_rows("DE", 30)])
        parts = {pack: _written(tmp_path / "pack.arrow", _marked(rows))}
        packs = pa.table({"value": ["AK", "DE"], "part": [pack, pack]})
        read = keyed_rows(parts, BY_STATE, _keys(_key("DE", 29), _key("AK", 0)), SCHEMA, packs=packs)
        assert read.counts.parts_mapped == 1
        assert sorted(read.rows["state"].to_pylist()) == ["AK", "DE"]


# -- every writer of a copy's parts says truthfully whether its rows are in key order ---------------------------------

_RUN_KEY = ("state", "run_id", "candidate_id")
RUN_SCHEMA = pa.schema(
    [
        pa.field("state", pa.string()),
        pa.field("run_id", pa.int64()),
        pa.field("candidate_id", pa.int64()),
        pa.field("votes", pa.int64()),
    ]
)
BY_RUN = PartRule("runs", _RUN_KEY, scope_column="state", run_column="run_id")


def _run_rows(state: str, run: int, count: int) -> pa.Table:
    return pa.table(
        {
            "state": pa.array([state] * count, pa.string()),
            "run_id": pa.array(np.full(count, run), pa.int64()),
            "candidate_id": pa.array(np.arange(count)[::-1].copy(), pa.int64()),
            "votes": pa.array(np.full(count, run), pa.int64()),
        },
        schema=RUN_SCHEMA,
    )


def _marks(store: SharedArrowStore, table: str) -> dict[str, bool]:
    """each part of the current version's table and whether its file says it is in key order."""
    current = store.current
    assert current is not None
    found: dict[str, bool] = {}
    for part, path in held_parts(store.root, current.name, table).items():
        said = (ipc.open_file(pa.memory_map(str(path))).schema.metadata or {}).get(KEY_ORDER_MARK)
        found[part] = said is not None
    return found


async def _ordered(store: SharedArrowStore, table: str, key: Sequence[str]) -> dict[str, bool]:
    """each part's rows, judged in key order by reading them (what the mark must match). Read and sorted on a thread:
    at 90,000 rows a part the judging held the loop past its stall limit on a loaded runner."""
    return await asyncio.to_thread(_ordered_now, store, table, key)


def _ordered_now(store: SharedArrowStore, table: str, key: Sequence[str]) -> dict[str, bool]:
    """:func:`_ordered`'s reading and judging, off the loop."""
    current = store.current
    assert current is not None
    judged: dict[str, bool] = {}
    for part, path in held_parts(store.root, current.name, table).items():
        rows = ipc.open_file(pa.memory_map(str(path))).read_all()
        judged[part] = rows.equals(rows.sort_by([(column, "ascending") for column in key])) and (
            rows.num_rows == len(set(zip(*(rows[column].to_pylist() for column in key), strict=True)))
        )
    return judged


@pytest.fixture
def store(tmp_path: Path) -> SharedArrowStore:
    return SharedArrowStore(tmp_path / "shm", max_bytes=4 << 30)


def _votes_backend(store: SharedArrowStore, pack_below: int = 0) -> SharedCopyBackend:
    return SharedCopyBackend(store, {"votes": SCHEMA}, {"votes": BY_STATE}, pack_below=pack_below)


def _runs_backend(
    store: SharedArrowStore, rule: PartRule = BY_RUN, merges: MergePolicy | None = None
) -> SharedCopyBackend:
    return SharedCopyBackend(
        store,
        {"runs": RUN_SCHEMA},
        {"runs": rule},
        merges=copy_hooks.MergesNone() if merges is None else merges,
        preload=(copy_hooks.__name__,),
    )


def _merge_bound(sizes: Sequence[int], columns: int) -> int:
    """``arrow_keys.merged_order``'s bound over runs of ``sizes`` rows: the two shortest merged first, the shorter
    of each pair's rows searched in the longer, ``ceil(log2(longer + 1))`` probes and one more each, every key column,
    and four end compares a pair."""
    runs = sorted(sizes)
    bound = 0
    while len(runs) > 1:
        shorter, longer = runs[0], runs[1]
        bound += (shorter * (math.ceil(math.log2(longer + 1)) + 1) + 4) * columns
        runs = sorted([shorter + longer, *runs[2:]])
    return bound


def _shuffled(rows: pa.Table) -> pa.Table:
    return rows.take(pa.array(np.random.default_rng(3).permutation(rows.num_rows)))


class TestEveryWriterMarksOrder:
    async def test_a_changes_apply_marks_the_parts_it_writes(self, store: SharedArrowStore) -> None:
        """``_Result.write``: the apply of a change (a part's held rows and the change's, put in key order)."""
        backend = _votes_backend(store)
        try:
            await backend.apply([ChangePage(ROWS, "votes", _shuffled(_state_rows("VA", 500)))])
            await backend.apply([ChangePage(ROWS, "votes", _shuffled(_state_rows("VA", 50, start=1_000)))])
            assert (
                await asyncio.to_thread(_marks, store, "votes") == {"VA": True} == await _ordered(store, "votes", _KEY)
            )
        finally:
            await backend.close()

    async def test_a_whole_change_marks_every_part(self, store: SharedArrowStore) -> None:
        backend = _votes_backend(store)
        try:
            rows = _shuffled(pa.concat_tables([_state_rows(state, 200) for state in ("VA", "NC", "GA")]))
            await backend.apply([ChangePage(ROWS, "votes", rows)], whole={"votes"})
            assert await asyncio.to_thread(_marks, store, "votes") == dict.fromkeys(("GA", "NC", "VA"), True)
        finally:
            await backend.close()

    async def test_a_full_loaded_as_it_is_marks_its_parts(self, tmp_path: Path) -> None:
        """``_loaded_as_is``: a start from the volume's full, its parts mapped and sliced into the copy's parts, each
        judged as it is written (never the volume's word carried over)."""
        followed = FollowedTable(
            name="tallies",
            key=("state", "geo_id"),
            columns=(
                Column(name="state", column_type=STRING_TYPE),
                Column(name="geo_id", column_type=BIGINT_TYPE),
                Column(name="votes", column_type=BIGINT_TYPE),
            ),
            scope=("state", "state:"),
            delta_files=True,
        )
        root = tmp_path / "volume"
        parts = []
        for state in ("NC", "VA"):
            geo = np.random.default_rng(5).permutation(300)
            rows = pa.table(
                {"state": [state] * 300, "geo_id": pa.array(geo, pa.int64()), "votes": pa.array(geo, pa.int64())}
            )
            parts.append(write_full_part(root, "tallies", f"state:{state}", rows, "inc:9", key=("state", "geo_id")))
        manifest = publish_full_manifest(
            root, term=1, tables={"tallies": FullTable(version="inc:9", parts=tuple(parts))}
        )
        shared = await SharedCopy([followed]).started()
        try:

            async def apply_each(change: StagedChange) -> None:
                await shared.copy.apply_staged([change])

            await VolumeFulls(root, [followed]).stage(shared.copy, manifest=manifest, apply_each=apply_each)
            marks = await asyncio.to_thread(_marks, shared.store, "tallies")
            assert marks == {"NC": True, "VA": True} == await _ordered(shared.store, "tallies", ("state", "geo_id"))
        finally:
            await shared.close()

    async def test_a_reload_marks_the_parts_it_stages(self, store: SharedArrowStore) -> None:
        """the reload's staging (``apply_job`` over no version) and its publish."""
        backend = _votes_backend(store)
        lane = ApplyLane(backend)
        reloads = ReloadLane(backend, lane, preload=(copy_hooks.__name__,))
        try:
            await lane.apply(
                [ChangePage(ROWS, "votes", _state_rows("VA", 100)), ChangePage(ROWS, "votes", _state_rows("NC", 100))]
            )
            reload = await reloads.reload(
                [ChangePage(ROWS, "votes", _shuffled(_state_rows("VA", 80, start=7)))],
                scopes={"votes": ReloadScope("state", frozenset({"VA"}))},
            )
            await reload.done
            assert await asyncio.to_thread(_marks, store, "votes") == {"NC": True, "VA": True}
        finally:
            await reloads.close()
            await lane.close()
            await backend.close()

    async def test_a_locators_parts_are_written_in_value_order_and_marked(self, store: SharedArrowStore) -> None:
        """``_write_locator``: a table keyed without its scope column keeps its locator a part a scope, each in value
        order and saying so, after a first change and after one that adds and moves values; a keyed read by geo_id
        alone then finds each key's part by searching the locator."""
        backend = SharedCopyBackend(store, {"tallies": TALLY_SCHEMA}, {"tallies": BY_GEO})
        located_table = "__located__tallies"
        try:
            await backend.apply(
                [
                    ChangePage(
                        ROWS,
                        "tallies",
                        _shuffled(pa.concat_tables([_tally_rows(0, 300, "VA"), _tally_rows(300, 200, "NC")])),
                    )
                ]
            )
            await backend.apply([ChangePage(ROWS, "tallies", _shuffled(_tally_rows(450, 100, "VA")))])
            assert await asyncio.to_thread(_marks, store, located_table) == {"NC": True, "VA": True}
            assert await _ordered(store, located_table, _LOCATED_KEY) == {"NC": True, "VA": True}
            assert await asyncio.to_thread(_marks, store, "tallies") == {"NC": True, "VA": True}
            current = store.current
            assert current is not None
            asked = pa.table({"geo_id": pa.array([7, 320, 460, 9_999], pa.int64())})
            read = await asyncio.to_thread(keyed_version_rows, store.root, current.name, BY_GEO, asked)
            assert sorted(zip(read.rows["geo_id"].to_pylist(), read.rows["state"].to_pylist(), strict=True)) == [
                (7, "VA"),
                (320, "NC"),
                (460, "VA"),
            ]
            assert read.absent.to_pylist() == [{"geo_id": 9_999}]
            assert read.counts.parts_mapped == 2 and read.counts.located > 0
        finally:
            await backend.close()

    async def test_a_let_go_marks_the_part_it_rewrites(self, store: SharedArrowStore) -> None:
        """``_let_go_job``: a hook's let-go rewrites the part holding the rows let go, its other rows kept in their
        order, in a publish of its own after the change's; the rewritten part says it is in key order and is."""
        gone = (("VA", "00001", 3), ("VA", "00002", 4))
        backend = SharedCopyBackend(
            store,
            {"votes": SCHEMA},
            {"votes": BY_STATE},
            hooks=copy_hooks.LetsGo("votes", _KEY, gone),
            preload=(copy_hooks.__name__,),
        )
        try:
            rows = pa.concat_tables([_state_rows("VA", 500), _state_rows("NC", 50)])
            applied = await backend.apply([ChangePage(ROWS, "votes", _shuffled(rows))])
            assert applied.let_go is not None and applied.let_go.version is not None
            assert applied.let_go.parts == {"votes": {"VA": True}}
            assert applied.let_go.rows == {"votes": 2}
            current = store.current
            assert current is not None and current.name == applied.let_go.version
            assert (
                await asyncio.to_thread(_marks, store, "votes")
                == {"NC": True, "VA": True}
                == await _ordered(store, "votes", _KEY)
            )
            read = await asyncio.to_thread(
                keyed_version_rows,
                store.root,
                current.name,
                BY_STATE,
                _keys(_key("VA", 103), _key("VA", 104), _key("VA", 204)),
            )
            assert read.rows["votes"].to_pylist() == [104]
            assert read.absent.num_rows == 2
        finally:
            await backend.close()

    async def test_a_tier_merge_marks_its_part_when_its_tiers_ascend(self, store: SharedArrowStore) -> None:
        """``_merge_job`` (a policy's merge) and its boundary judgement: tiers by run, the key's run before its
        candidate, merged in run order, are in key order."""
        backend = _runs_backend(store, merges=ByCount())
        try:
            for run in range(1, 13):
                await backend.apply([ChangePage(ROWS, "runs", _run_rows("VA", run, 40))])
            merged = await backend.merge()
            assert merged is not None
            marks = await asyncio.to_thread(_marks, store, "runs")
            assert marks[merged.into] is True
            assert marks == await _ordered(store, "runs", _RUN_KEY)
        finally:
            await backend.close()

    async def test_a_tier_merge_whose_tiers_do_not_ascend_is_merged_in_key_order(self, store: SharedArrowStore) -> None:
        """the same merge of a table keyed with its run after its candidate: each tier in key order, their keys
        interleaved. Written one after another (before 2026-12-02) the merged part was not in key order and said
        nothing, and the keyed read refused it; merged by key (``arrow_keys.merged_order``) it is in key order and
        says so, its keys read by binary search, and the merge compared the tiers' keys, never sorted them."""
        key = ("state", "candidate_id", "run_id")
        rule = PartRule("runs", key, scope_column="state", run_column="run_id")
        backend = _runs_backend(store, rule, merges=ByCount())
        try:
            for run in range(1, 13):
                await backend.apply([ChangePage(ROWS, "runs", _run_rows("VA", run, 40))])
            merged = await backend.merge()
            assert merged is not None
            marks = await asyncio.to_thread(_marks, store, "runs")
            assert marks[merged.into] is True
            assert marks == await _ordered(store, "runs", key)
            bound = _merge_bound([40] * len(merged.parts), len(key))
            assert 0 < merged.compared <= bound, (merged.compared, bound)
            assert merged.reordered == 0
            current = store.current
            assert current is not None
            asked = pa.table(
                {
                    "state": ["VA", "VA"],
                    "candidate_id": pa.array([3, 39], pa.int64()),
                    "run_id": pa.array([2, 5], pa.int64()),
                }
            )
            read = await asyncio.to_thread(keyed_version_rows, store.root, current.name, rule, asked)
            assert sorted(read.rows["votes"].to_pylist()) == [2, 5]
        finally:
            await backend.close()

    async def test_a_tier_merge_repairs_a_tier_that_does_not_say_it_is_in_order_alone(
        self, store: SharedArrowStore
    ) -> None:
        """a version holding a tier written without the mark (before every writer ordered its parts): the merge puts
        that tier in key order alone (its rows, no other part's), then merges it with the rest by key."""
        key = ("state", "candidate_id", "run_id")
        rule = PartRule("runs", key, scope_column="state", run_column="run_id")
        backend = _runs_backend(store, rule, merges=ByCount())
        try:
            for run in range(1, 13):
                await backend.apply([ChangePage(ROWS, "runs", _run_rows("VA", run, 40))])
            current = store.current
            assert current is not None
            first = min(await asyncio.to_thread(held_parts, store.root, current.name, "runs"))
            unmarked = _shuffled(_run_rows("VA", 1, 40))
            store.publish("old-1", {"runs": Parts(schema=RUN_SCHEMA, parts={first: unmarked})}, base=current.name)
            assert (await asyncio.to_thread(_marks, store, "runs"))[first] is False
            merged = await backend.merge()
            assert merged is not None and first in merged.parts
            assert (merged.reordered, merged.reordered_rows) == (1, 40)
            marks = await asyncio.to_thread(_marks, store, "runs")
            assert marks[merged.into] is True
            assert marks == await _ordered(store, "runs", key)
        finally:
            await backend.close()

    async def test_the_tier_bounds_merge_marks_its_parts(self, store: SharedArrowStore) -> None:
        """``_bound_job``: a state's tiers past the bound merged on the copy's clock (its policy merging none)."""
        backend = _runs_backend(store)
        try:
            for run in range(1, 30):
                await backend.apply([ChangePage(ROWS, "runs", _run_rows("VA", run, 10))])
            merged = await backend.merge()
            assert merged is not None
            marks = await asyncio.to_thread(_marks, store, "runs")
            assert all(marks.values()) and marks == await _ordered(store, "runs", _RUN_KEY)
        finally:
            await backend.close()

    @pytest.mark.parametrize(
        ("states", "runs", "rows", "parts_a_state"),
        [
            # small: the whole cut leaves one part a state
            (("VA", "NC"), 3, 30, 1),
            # past PIECE_ROWS (200,000) in a state: the whole cut leaves two parts of VA (two runs, then one)
            (("VA",), 3, 90_000, 2),
        ],
    )
    async def test_a_recut_marks_its_parts(
        self, store: SharedArrowStore, states: tuple[str, ...], runs: int, rows: int, parts_a_state: int
    ) -> None:
        """``_recut``: a table held a part a state, its rule tiered after, cut afresh in per-run parts by a merge.
        Every part it writes says it is in key order, and the mark matches the rows (read and judged).

        **Why the part count changed** (2026-12-14): the re-cut once gave each state's newest run a part of its own
        beside its older runs, so this re-cut of two small states left more than two parts. The re-cut now cuts a state
        as the shared planner does (``run_pieces.whole_cut``, the owner's ruling of 2026-12-07): runs filled into parts
        up to the planner's caps, so a small state is one part. The count is now the planner's own, one part a state at
        the small size, and the second case is sized past ``run_pieces.PIECE_ROWS`` so one state's re-cut writes two
        parts, each proven marked: the marking is still proven across several parts of one scope."""
        backend = _runs_backend(store, PartRule("runs", _RUN_KEY, scope_column="state"))
        try:

            def shuffled() -> pa.Table:
                held = [_run_rows(state, run, rows) for state in states for run in range(1, runs + 1)]
                return _shuffled(pa.concat_tables(held))

            # made on a thread: the second case's 270,000 rows are the test's setup, never a turn of its loop
            await backend.apply([ChangePage(ROWS, "runs", await asyncio.to_thread(shuffled))])
            assert set(await asyncio.to_thread(_marks, store, "runs")) == set(states)
            backend.use_rules({"runs": BY_RUN})
            merged = await backend.merge()
            assert merged is not None
            marks = await asyncio.to_thread(_marks, store, "runs")
            by_state = {state: sorted(part for part in marks if tier_scope(part) == state) for state in states}
            assert all(len(parts) == parts_a_state for parts in by_state.values()), by_state
            assert set(marks) == {part for parts in by_state.values() for part in parts}, sorted(marks)
            assert all(marks.values()), marks
            assert marks == await _ordered(store, "runs", _RUN_KEY)
        finally:
            await backend.close()

    async def test_a_packing_marks_its_packs(self, store: SharedArrowStore) -> None:
        """``_pack_job`` and the apply's own packs: small scopes packed together, put in key order as one."""
        backend = _votes_backend(store, pack_below=1 << 20)
        try:
            for state in ("WY", "AK", "DE", "VT"):
                await backend.apply([ChangePage(ROWS, "votes", _shuffled(_state_rows(state, 20)))])
            while await backend.merge() is not None:
                pass
            marks = await asyncio.to_thread(_marks, store, "votes")
            assert any(part.startswith("k.") for part in marks)
            assert all(marks.values()) and marks == await _ordered(store, "votes", _KEY)
        finally:
            await backend.close()


def _run_row(state: str, run: int, candidate: int, votes: int | None) -> pa.Table:
    """one row of the runs table; ``votes`` None for a null candidate (a null in the key)."""
    return pa.table(
        {
            "state": pa.array([state], pa.string()),
            "run_id": pa.array([run], pa.int64()),
            "candidate_id": pa.array([None if votes is None else candidate], pa.int64()),
            "votes": pa.array([0 if votes is None else votes], pa.int64()),
        },
        schema=RUN_SCHEMA,
    )


def _run_votes(store: SharedArrowStore, rule: PartRule, state: str, run: int, candidate: int) -> list[int]:
    """the votes a keyed read of one key answers over the current version."""
    current = store.current
    assert current is not None
    asked = pa.table(
        {
            "state": pa.array([state], pa.string()),
            "run_id": pa.array([run], pa.int64()),
            "candidate_id": pa.array([candidate], pa.int64()),
        }
    )
    read = keyed_version_rows(store.root, current.name, rule, asked)
    votes: list[int] = read.rows["votes"].to_pylist()
    return votes


class TestAMergeNeverPublishesAPartUnmarked:
    """study of unknown keys (2026-12-02), cause 8: a merge group naming a key twice, or holding a null in a key, was
    written as it was, saying nothing of order (``_merged_in_order``'s fallback, a packing's and a re-cut's
    ``_order_marked``), and every keyed read of the table was refused until a change rewrote the part. Now each key's
    newest row is kept, by the rule a change's upsert settles by (``arrow_keys.last_rows`` over the rows oldest first:
    the group's tiers in run order, a part's rows in its own order), and a null is refused naming the table, the
    column and the part."""

    async def test_two_tiers_naming_one_key_merge_to_its_newest_row_marked(self, store: SharedArrowStore) -> None:
        """Flips if a tier merge whose group holds a key in two tiers writes the key twice, unmarked."""
        backend = _runs_backend(store, merges=ByCount())
        try:
            for run in range(1, 13):
                await backend.apply([ChangePage(ROWS, "runs", _run_rows("VA", run, 40))])
            current = store.current
            assert current is not None
            first, second = sorted(await asyncio.to_thread(held_parts, store.root, current.name, "runs"))[:2]
            # the run-2 tier also holds run 1's candidate 5, a newer row of it: each tier in key order, each key once
            crafted = _marked(pa.concat_tables([_run_rows("VA", 2, 40), _run_row("VA", 1, 5, 777)]), _RUN_KEY)
            store.publish("old-1", {"runs": Parts(schema=crafted.schema, parts={second: crafted})}, base=current.name)
            assert (await asyncio.to_thread(_marks, store, "runs"))[second] is True
            merged = await backend.merge()
            assert merged is not None and {first, second} <= set(merged.parts)
            marks = await asyncio.to_thread(_marks, store, "runs")
            assert marks[merged.into] is True
            assert marks == await _ordered(store, "runs", _RUN_KEY)
            assert merged.superseded == 1
            assert await asyncio.to_thread(_run_votes, store, BY_RUN, "VA", 1, 5) == [777]
        finally:
            await backend.close()

    async def test_a_tier_naming_a_key_twice_merges_to_its_newest_row_marked(self, store: SharedArrowStore) -> None:
        """Flips if a tier merge over a tier naming one key twice (no writer of today writes one) writes it unmarked:
        the tier's later row of the key wins."""
        backend = _runs_backend(store, merges=ByCount())
        try:
            for run in range(1, 13):
                await backend.apply([ChangePage(ROWS, "runs", _run_rows("VA", run, 40))])
            current = store.current
            assert current is not None
            first = min(await asyncio.to_thread(held_parts, store.root, current.name, "runs"))
            twice = pa.concat_tables([_shuffled(_run_rows("VA", 1, 40)), _run_row("VA", 1, 5, 888)]).combine_chunks()
            store.publish("old-1", {"runs": Parts(schema=RUN_SCHEMA, parts={first: twice})}, base=current.name)
            merged = await backend.merge()
            assert merged is not None and first in merged.parts
            marks = await asyncio.to_thread(_marks, store, "runs")
            assert marks[merged.into] is True
            assert marks == await _ordered(store, "runs", _RUN_KEY)
            assert (merged.reordered, merged.superseded) == (1, 1)
            assert await asyncio.to_thread(_run_votes, store, BY_RUN, "VA", 1, 5) == [888]
        finally:
            await backend.close()

    async def test_a_null_key_in_a_merge_group_is_refused_naming_table_column_and_part(
        self, store: SharedArrowStore
    ) -> None:
        """Flips if a tier merge over a tier holding a null in a key column publishes: nothing is published, and the
        refusal crosses the worker as itself, naming the table, the column and the part."""
        backend = _runs_backend(store, merges=ByCount())
        try:
            for run in range(1, 13):
                await backend.apply([ChangePage(ROWS, "runs", _run_rows("VA", run, 40))])
            current = store.current
            assert current is not None
            first = min(await asyncio.to_thread(held_parts, store.root, current.name, "runs"))
            nulled = pa.concat_tables([_run_rows("VA", 1, 40), _run_row("VA", 1, 0, None)]).combine_chunks()
            store.publish("old-1", {"runs": Parts(schema=RUN_SCHEMA, parts={first: nulled})}, base=current.name)
            with pytest.raises(NullKeyError) as refused:
                await backend.merge()
            assert (refused.value.table, refused.value.column, refused.value.part) == ("runs", "candidate_id", first)
            after = store.current
            assert after is not None and after.name == "old-1"
        finally:
            await backend.close()

    async def test_a_packing_over_a_part_naming_a_key_twice_packs_its_newest_row_marked(
        self, store: SharedArrowStore
    ) -> None:
        """Flips if a packing (``_pack_job``) over a small part naming a key twice writes the pack unmarked."""
        backend = _votes_backend(store, pack_below=1 << 20)
        try:
            for state in ("WY", "AK", "DE", "VT"):
                await backend.apply([ChangePage(ROWS, "votes", _shuffled(_state_rows(state, 20)))])
            current = store.current
            assert current is not None
            assert "WY" in await asyncio.to_thread(held_parts, store.root, current.name, "votes")
            newer = _state_rows("WY", 1, start=3).set_column(3, "votes", pa.array([999], pa.int64()))
            twice = pa.concat_tables([_shuffled(_state_rows("WY", 20)), newer]).combine_chunks()
            store.publish("old-1", {"votes": Parts(schema=SCHEMA, parts={"WY": twice})}, base=current.name)
            while await backend.merge() is not None:
                pass
            marks = await asyncio.to_thread(_marks, store, "votes")
            assert any(part.startswith("k.") for part in marks)
            assert all(marks.values()) and marks == await _ordered(store, "votes", _KEY)
            after = store.current
            assert after is not None
            read = await asyncio.to_thread(keyed_version_rows, store.root, after.name, BY_STATE, _keys(_key("WY", 3)))
            assert read.rows["votes"].to_pylist() == [999]
        finally:
            await backend.close()


class TestTheReadOverAVersion:
    async def test_a_versions_keyed_read_in_a_worker_answers_as_shared_arrow(self, store: SharedArrowStore) -> None:
        """``keyed_rows_job`` in a pool's worker over a published version: the keys handed, the rows and the absent
        keys in the result, mapped here; the parts mapped the asked keys' alone."""
        backend = _votes_backend(store)
        pool = SharedArrowPool(store, workers=1, private_bytes=1 << 30, name="keyed-read-test")
        try:
            await backend.apply(
                [ChangePage(ROWS, "votes", pa.concat_tables([_state_rows(state, 400) for state in _STATES[:8]]))],
                whole={"votes"},
            )
            current = store.current
            assert current is not None
            keys = _keys(_key("S02", 17), _key("S05", 399), _key("S05", 400))
            direct = await asyncio.to_thread(
                keyed_version_rows, store.root, current.name, BY_STATE, keys, columns=["state", "votes"]
            )
            with store.lease(current.name):
                done = await pool.run(
                    keyed_rows_job,
                    str(store.root),
                    current.name,
                    BY_STATE,
                    ("state", "votes"),
                    read=False,
                    tables={KEYED_READ_TABLES[0]: keys},
                    result_bytes=1 << 20,
                )
            assert done.segment is not None
            try:
                rows = done.segment.tables[KEYED_READ_TABLES[1]]
                absent = done.segment.tables[KEYED_READ_TABLES[2]]
                assert rows.equals(direct.rows)
                assert rows.to_pylist() == [{"state": "S02", "votes": 17}, {"state": "S05", "votes": 399}]
                assert absent.to_pylist() == [_key("S05", 400)]
                assert done.value == direct.counts
                assert done.value.parts_mapped == 2 and done.value.taken == 2
            finally:
                done.segment.close()
        finally:
            await pool.close()
            await backend.close()


# -- a pod's copy after a restart or a roll: every part its writers', marked ------------------------------------------


class TestAStartedPodHoldsOnlyMarkedParts:
    async def test_a_restarted_store_names_nothing_current_and_the_copy_starts_on_marked_parts(
        self, tmp_path: Path
    ) -> None:
        """A container restarted on the pod's memory volume finds the versions an earlier process left (one with an
        unmarked part, written before the mark, still mapped by a live worker of that process): the new store names
        none of them current, so the copy's first publish has no base and holds only the parts its own writers wrote
        from the start's rows (a checkpoint's, the volume's full or L3's), each marked; the earlier part is never in
        a version the keyed read is given."""
        root = tmp_path / "shm"
        first = SharedArrowStore(root, max_bytes=1 << 30)
        first.publish("c-7", {"votes": Parts(schema=SCHEMA, parts={"VA": _shuffled(_state_rows("VA", 300))})})
        held = os.open(root / "versions" / "c-7" / ".lock", os.O_RDONLY)
        fcntl.flock(held, fcntl.LOCK_SH)
        try:
            assert await asyncio.to_thread(_marks, first, "votes") == {"VA": False}
            second = SharedArrowStore(root, max_bytes=1 << 30)
            assert second.current is None
            assert "c-7" in second.versions(), "the earlier process's version is kept while it is mapped"
            backend = _votes_backend(second)
            try:
                rows = _shuffled(pa.concat_tables([_state_rows("VA", 300), _state_rows("NC", 40)]))
                await backend.apply([ChangePage(ROWS, "votes", rows)], whole={"votes"})
                current = second.current
                assert current is not None and current.name != "c-7"
                assert (
                    await asyncio.to_thread(_marks, second, "votes")
                    == {"NC": True, "VA": True}
                    == await _ordered(second, "votes", _KEY)
                )
                read = await asyncio.to_thread(
                    keyed_version_rows, second.root, current.name, BY_STATE, _keys(_key("VA", 250), _key("NC", 39))
                )
                assert sorted(read.rows["votes"].to_pylist()) == [39, 250]
            finally:
                await backend.close()
        finally:
            os.close(held)

    async def test_a_published_copy_given_rules_publishes_marked_parts_a_keyed_read_takes(self) -> None:
        """``testing.published_copy.PublishedCopy`` with ``rules``: each ruled table published cut into its parts,
        each in key order and saying so, so a consumer's test reads it by key on the real path; without a rule a
        table is published whole, as before."""
        metadata = MetaData()
        Table(
            "votes",
            metadata,
            SaColumn("state", String(8), primary_key=True),
            SaColumn("county", String(8), primary_key=True),
            SaColumn("precinct", BigInteger, primary_key=True),
            SaColumn("votes", BigInteger),
            SaColumn("note", String(16)),
            info={L1_EVICTION_INFO: TEST_L1_TABLE},
        )
        backend = DuckDBBackend()
        backend.initialize(metadata)
        published = PublishedCopy(backend, ["votes"], rules={"votes": BY_STATE})
        try:
            rows = _shuffled(pa.concat_tables([_state_rows("VA", 300), _state_rows("NC", 40)]))
            published.stage_rows(f"{STAGE_PREFIX}votes", "votes", rows, _KEY)
            await published.apply_staged([StagedChange("votes", _KEY, rows=f"{STAGE_PREFIX}votes")])
            current = published.store.current
            assert current is not None
            assert await asyncio.to_thread(_marks, published.store, "votes") == {"NC": True, "VA": True}
            assert await _ordered(published.store, "votes", _KEY) == {"NC": True, "VA": True}
            read = await asyncio.to_thread(
                keyed_version_rows, published.store.root, current.name, BY_STATE, _keys(_key("VA", 17), _key("NC", 40))
            )
            assert read.rows["votes"].to_pylist() == [17]
            assert read.absent.to_pylist() == [_key("NC", 40)]
            assert read.counts.parts_mapped == 2
        finally:
            await published.close()
            backend.reset()

    def test_a_published_copy_refuses_a_table_keyed_without_its_scope(self) -> None:
        located = PartRule("votes", ("county", "precinct"), scope_column="state", locator="county")
        with pytest.raises(ValueError, match="keyed without its scope column"):
            PublishedCopy(DuckDBBackend(), rules={"votes": located})


# -- a table not in its rule's shape is refused, never answered absent ------------------------------------------------
#
# Why (reported 2026-12-02): the reports browser's delta turns an absent key into a DELETE of the browser's row. A
# table left in another shape than its rule names (a rule change: still one whole part, tiered or not by run, cut by
# another column) named the asked key's part from the rule, found no such part, and answered the key absent: good rows
# deleted. Absent must mean the right part was searched and the key is not in it.


def _whole(path: Path, *states: str) -> dict[str, Path]:
    """the table held as one whole part (``copy_parts.WHOLE_PART``), as a table under no scope is."""
    return {"all": _written(path, _marked(pa.concat_tables([_state_rows(state, 50) for state in states])))}


def _tiers_of(root: Path, state: str) -> dict[str, Path]:
    """a state's rows of the per-run table in two tiers by run."""
    parts: dict[str, Path] = {}
    for first, last in ((1, 2), (3, 3)):
        rows = pa.concat_tables([_run_rows(state, run, 10) for run in range(first, last + 1)])
        name = tier_part(state, 0 if first == last else 1, first, last)
        parts[name] = _written(root / f"{name}.arrow", _marked(rows, _RUN_KEY))
    return parts


_RUN_ASKED = pa.Table.from_pylist(
    [{"state": "VA", "run_id": 3, "candidate_id": 4}], schema=pa.schema([RUN_SCHEMA.field(c) for c in _RUN_KEY])
)


class TestAWrongShapeIsRefusedNeverAbsent:
    def test_a_table_still_one_whole_part_under_a_rule_that_cuts_it(self, tmp_path: Path) -> None:
        """Before: the key's part ``VA`` is not held, so the key held in ``all`` was answered absent."""
        parts = _whole(tmp_path / "all.arrow", "VA", "NC")
        with pytest.raises(MisshapenTableError, match="one whole part") as refused:
            keyed_rows(parts, BY_STATE, _keys(_key("VA", 7)), SCHEMA)
        assert refused.value.table == "votes" and refused.value.rule == BY_STATE
        assert "all" in refused.value.found

    def test_a_table_cut_by_scope_under_a_rule_that_holds_it_whole(self, tmp_path: Path) -> None:
        whole_rule = PartRule("votes", _KEY)
        parts = {
            state: _written(tmp_path / f"{state}.arrow", _marked(_state_rows(state, 50))) for state in ("VA", "NC")
        }
        with pytest.raises(MisshapenTableError, match="whole") as refused:
            keyed_rows(parts, whole_rule, _keys(_key("VA", 7)), SCHEMA)
        assert refused.value.rule == whole_rule

    def test_a_per_run_table_not_cut_by_run(self, tmp_path: Path) -> None:
        """the rule tiers it (it crossed the floor), the copy still holds a part a state."""
        rows = pa.concat_tables([_run_rows("VA", run, 10) for run in (1, 2, 3)])
        parts = {"VA": _written(tmp_path / "VA.arrow", _marked(rows, _RUN_KEY))}
        with pytest.raises(MisshapenTableError, match="not cut by run"):
            keyed_rows(parts, BY_RUN, _RUN_ASKED, RUN_SCHEMA)

    def test_a_tiered_table_under_a_rule_that_does_not_cut_by_run(self, tmp_path: Path) -> None:
        """Before: ``VA`` is not held (its tiers are) and the rule names no run, so the key was answered absent."""
        by_state = PartRule("runs", _RUN_KEY, scope_column="state")
        with pytest.raises(MisshapenTableError, match="cut by run"):
            keyed_rows(_tiers_of(tmp_path, "VA"), by_state, _RUN_ASKED, RUN_SCHEMA)

    def test_a_table_of_tiers_and_scope_parts_at_once(self, tmp_path: Path) -> None:
        parts = dict(_tiers_of(tmp_path, "VA"))
        parts["NC"] = _written(tmp_path / "NC.arrow", _marked(_run_rows("NC", 1, 10), _RUN_KEY))
        with pytest.raises(MisshapenTableError):
            keyed_rows(parts, BY_RUN, _RUN_ASKED, RUN_SCHEMA)

    def test_a_table_cut_by_another_column_than_the_rules(self, tmp_path: Path) -> None:
        """Before: cut by county, the key's state names no held part and was answered absent, nothing mapped. Now
        one held part's first row is read and its state names another part: refused."""
        rows = pa.concat_tables([_state_rows("VA", 300), _state_rows("NC", 300)])
        parts: dict[str, Path] = {}
        for county in pc.unique(rows["county"]).to_pylist():
            held = rows.filter(pc.equal(rows["county"], county))
            parts[str(county)] = _written(tmp_path / f"{county}.arrow", _marked(held))
        with pytest.raises(MisshapenTableError, match="first row") as refused:
            keyed_rows(parts, BY_STATE, _keys(_key("VA", 7)), SCHEMA)
        assert refused.value.table == "votes"

    def test_a_part_holding_another_scopes_rows(self, tmp_path: Path) -> None:
        parts = {"VA": _written(tmp_path / "VA.arrow", _marked(_state_rows("NC", 50)))}
        with pytest.raises(MisshapenTableError, match="NC"):
            keyed_rows(parts, BY_STATE, _keys(_key("VA", 7)), SCHEMA)

    def test_a_tier_holding_runs_outside_its_name(self, tmp_path: Path) -> None:
        name = tier_part("VA", 0, 3, 3)
        parts = {name: _written(tmp_path / "tier.arrow", _marked(_run_rows("VA", 9, 10), _RUN_KEY))}
        with pytest.raises(MisshapenTableError, match="run"):
            keyed_rows(parts, BY_RUN, _RUN_ASKED, RUN_SCHEMA)

    def test_a_table_whose_columns_lack_the_rules_scope(self, tmp_path: Path) -> None:
        """the rule cuts by a column the table's columns file does not hold."""
        rule = PartRule("votes", (*_KEY, "district"), scope_column="district")
        parts = {"VA": _written(tmp_path / "VA.arrow", _marked(_state_rows("VA", 50)))}
        asked = pa.table(
            {"state": ["VA"], "county": ["00000"], "precinct": pa.array([7], pa.int64()), "district": ["VA"]}
        )
        with pytest.raises(MisshapenTableError, match="district"):
            keyed_rows(parts, rule, asked, SCHEMA)

    def test_a_located_table_with_no_locator(self, tmp_path: Path) -> None:
        """Before: no locator part, so every key named no part and was answered absent."""
        rows = _tally_rows(0, 40, "VA")
        parts = {"VA": _written(tmp_path / "VA.arrow", _marked(rows, BY_GEO.key))}
        with pytest.raises(MisshapenTableError, match="locator"):
            keyed_rows(parts, BY_GEO, pa.table({"geo_id": pa.array([3], pa.int64())}), TALLY_SCHEMA, located=[])

    def test_a_locator_naming_a_part_the_table_does_not_hold(self, tmp_path: Path) -> None:
        """Before: the locator placed geo 3 in ``VA``, the table holds ``NC`` alone: answered absent."""
        parts = {"NC": _written(tmp_path / "NC.arrow", _marked(_tally_rows(100, 40, "NC"), BY_GEO.key))}
        located = [_marked(Locator().extended(BY_GEO, _tally_rows(0, 40, "VA")).located, _LOCATED_KEY)]
        with pytest.raises(MisshapenTableError, match="VA"):
            keyed_rows(parts, BY_GEO, pa.table({"geo_id": pa.array([3], pa.int64())}), TALLY_SCHEMA, located=located)

    def test_a_right_shape_answers_absent_after_checking_one_first_row(self, tmp_path: Path) -> None:
        """the contract that stays: in the rule's shape, a key whose scope no part holds is absent, the shape proven
        by one held part's first row (one part mapped for it, counted), and a key in its part is found."""
        parts = {
            state: _written(tmp_path / f"{state}.arrow", _marked(_state_rows(state, 50))) for state in ("VA", "NC")
        }
        read = keyed_rows(parts, BY_STATE, _keys(_key("ZZ", 7)), SCHEMA)
        assert read.absent.to_pylist() == [_key("ZZ", 7)]
        assert read.counts.parts_mapped == 0 and read.counts.sampled == 1
        read = keyed_rows(parts, BY_STATE, _keys(_key("ZZ", 7), _key("VA", 7)), SCHEMA)
        assert read.rows["votes"].to_pylist() == [7]
        assert read.counts.parts_mapped == 1 and read.counts.sampled == 0


class TestAVersionInAnotherShapeIsRefused:
    async def test_a_copy_cut_by_state_read_by_a_tiering_rule(self, store: SharedArrowStore) -> None:
        """a rule change ahead of the copy: the reader's rule tiers the table, the copy holds a part a state."""
        backend = _runs_backend(store, PartRule("runs", _RUN_KEY, scope_column="state"))
        try:
            await backend.apply([ChangePage(ROWS, "runs", _run_rows("VA", 3, 10))])
            current = store.current
            assert current is not None
            with pytest.raises(MisshapenTableError, match="not cut by run"):
                await asyncio.to_thread(keyed_version_rows, store.root, current.name, BY_RUN, _RUN_ASKED)
        finally:
            await backend.close()

    async def test_a_copy_recut_in_tiers_read_by_the_old_rule(self, store: SharedArrowStore) -> None:
        """Before: the old rule named ``VA``, the copy holds its tiers, and a held key was answered absent."""
        old = PartRule("runs", _RUN_KEY, scope_column="state")
        backend = _runs_backend(store, old)
        try:
            await backend.apply([ChangePage(ROWS, "runs", _run_rows("VA", run, 10)) for run in (1, 2, 3)])
            backend.use_rules({"runs": BY_RUN})
            assert await backend.merge() is not None
            current = store.current
            assert current is not None
            assert (
                await asyncio.to_thread(keyed_version_rows, store.root, current.name, BY_RUN, _RUN_ASKED)
            ).rows.num_rows == 1
            with pytest.raises(MisshapenTableError, match="cut by run"):
                await asyncio.to_thread(keyed_version_rows, store.root, current.name, old, _RUN_ASKED)
        finally:
            await backend.close()
