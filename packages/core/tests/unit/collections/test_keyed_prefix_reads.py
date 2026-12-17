"""Every row of a group, read by key: a keyed range read over a part in key order (``arrow_keys.rows_at_prefixes``,
``prefix_rows``), over a copy's parts (``keyed_parts.keyed_prefix_rows``) and over a version in a worker
(``shared_copy.keyed_version_prefix_rows``, ``keyed_prefix_rows_job``).

Why (2026-12-02): a stage computing over groups needs every row whose key starts with given values for the key's first
columns (a group the first column of a three-column key). Nothing answered it without reading a whole part or table,
so consumers filtered whole views. The contracts pinned here are counted, never timed: the rows taken are the groups'
rows, the key values compared are bounded by the prefixes' ``log2`` of the parts' rows, the parts searched are those
that can hold a group, and a part not in key order, a table not in its rule's shape, or a prefix that is no leading
slice of the key is refused, never answered as matching nothing.
"""

from __future__ import annotations

import json
import math
from collections.abc import Sequence
from pathlib import Path

import numpy as np
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.ipc as ipc
import pytest

from threetears.core.arrow_keys import (
    KEY_ORDER_MARK,
    PREFIX_WIDTH,
    KeyPrefixError,
    PartNotInKeyOrderError,
    prefix_rows,
    prefix_table_schema,
    rows_at_keys,
    rows_at_prefixes,
)
from threetears.core.collections.copy_parts import Locator, PartRule, pack_name, tier_part
from threetears.core.collections.keyed_parts import MisshapenTableError, keyed_prefix_rows, keyed_rows
from threetears.core.collections.shared_copy import (
    KEYED_PREFIX_TABLES,
    ROWS,
    ChangePage,
    SharedCopyBackend,
    keyed_prefix_rows_job,
    keyed_version_prefix_rows,
)
from threetears.core.shared_arrow import SharedArrowPool, SharedArrowStore

#: the night's size
_ROWS = 1_000_000
#: the rows of a group
_GROUP = 40
_SHARDS = tuple(f"P{n:02d}" for n in range(51))
SCHEMA = pa.schema(
    [
        pa.field("group", pa.int64()),
        pa.field("shard", pa.string()),
        pa.field("item", pa.int64()),
        pa.field("value", pa.int64()),
    ]
)
#: a group first, then its scope: a group's rows lie in many parts, so a prefix of the group alone names none
GROUP_FIRST = PartRule("items", ("group", "shard", "item"), scope_column="shard")
#: the scope first: a prefix of the scope and the group names one part
SCOPE_FIRST = PartRule("items", ("shard", "group", "item"), scope_column="shard")
#: keyed without its scope column, the group its locator: a group lies in one part, which the locator names
BY_LOCATOR = PartRule("items", ("group", "item"), scope_column="shard", locator="group")
#: five groups asked: the first, the last and three between
_ASKED = (0, 7, 12_345, 20_000, _ROWS // _GROUP - 1)


def _marked(rows: pa.Table, key: Sequence[str]) -> pa.Table:
    """rows in key order, saying so as a copy's writer does."""
    ordered = rows.sort_by([(column, "ascending") for column in key]).combine_chunks()
    return ordered.replace_schema_metadata({KEY_ORDER_MARK: json.dumps(list(key)).encode()})


def _written(path: Path, rows: pa.Table) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with pa.OSFile(str(path), "wb") as sink, ipc.new_file(sink, rows.schema) as writer:
        writer.write_table(rows)
    return path


def _read(path: Path) -> pa.Table:
    with pa.memory_map(str(path), "r") as source:
        return ipc.open_file(source).read_all()


def _rows(shard_of: np.ndarray) -> pa.Table:
    """the night's rows: an item a row, ``_GROUP`` items a group, each item's shard ``shard_of``'s."""
    at = np.arange(_ROWS, dtype=np.int64)
    return pa.table(
        {
            "group": pa.array(at // _GROUP, pa.int64()),
            "shard": pa.array(np.array(_SHARDS)[shard_of], pa.string()),
            "item": pa.array(at, pa.int64()),
            "value": pa.array(at * 3, pa.int64()),
        },
        schema=SCHEMA,
    )


def _cut(root: Path, rows: pa.Table, rule: PartRule) -> tuple[dict[str, Path], list[pa.Table]]:
    """the rows as a copy's parts under ``rule``, a part a shard, and its locator's parts when it has one."""
    parts: dict[str, Path] = {}
    located: list[pa.Table] = []
    for shard in _SHARDS:
        held = rows.filter(pc.equal(rows["shard"], shard))
        parts[shard] = _written(root / f"{shard}.arrow", _marked(held, rule.key))
        if rule.locator is not None:
            located.append(_marked(Locator().extended(rule, held).located, ("value",)))
    return parts, located


def _groups(*groups: int) -> pa.Table:
    return pa.table({"group": pa.array(list(groups), pa.int64())})


def _range_bound(width: int, rows: int) -> int:
    """the exact bound ``rows_at_prefixes`` holds to a prefix found in a part of ``rows`` rows: a lower-bound search
    (``ceil(log2(rows + 1))`` probes), one probe to see the prefix is the row's, an upper-bound search after it, each
    probe comparing the prefix's ``width`` columns."""
    return width * (2 * math.ceil(math.log2(rows + 1)) + 1)


def _absent_bound(width: int, rows: int) -> int:
    """the bound for a prefix the part does not hold: the lower-bound search and the one probe."""
    return width * (math.ceil(math.log2(rows + 1)) + 1)


# -- over one part ----------------------------------------------------------------------------------------------------

_PART_KEY = ("group", "item", "sub")


@pytest.fixture(scope="module")
def part() -> pa.Table:
    """one part of 1,000,000 rows in its three-column key's order: a group of 40 rows, 10 items of 4 subs each."""
    at = np.arange(_ROWS, dtype=np.int64)
    rows = pa.table(
        {
            "group": pa.array(at // _GROUP, pa.int64()),
            "item": pa.array((at % _GROUP) // 4, pa.int64()),
            "sub": pc.utf8_lpad(pc.cast(pa.array(at % 4), pa.string()), 2, "0"),
            "value": pa.array(at, pa.int64()),
        }
    )
    return _marked(rows, _PART_KEY)


class TestARangeReadOverAPartCostsItsGroups:
    def test_five_groups_take_their_rows_alone_and_compare_log_rows(self, part: pa.Table) -> None:
        """Flips if a group is found by reading the part (1,000,000 rows compared), takes a row outside its group, or
        misses one: 5 prefixes of the first key column, 40 rows each, over a 1,000,000-row part."""
        asked = _groups(*_ASKED)
        found = rows_at_prefixes(part, asked, _PART_KEY)
        assert found.compared <= len(_ASKED) * _range_bound(1, _ROWS) == 205
        assert found.taken == len(_ASKED) * _GROUP == 200
        rows = prefix_rows(part, found)
        assert rows.num_rows == 200
        expected = part.filter(pc.is_in(part["group"], pa.array(_ASKED, pa.int64()))).replace_schema_metadata(None)
        assert rows.equals(expected)
        assert found.runs.tolist() == [0, 1, 2, 3, 4]
        assert found.absent.size == 0
        assert (found.stop - found.start).tolist() == [_GROUP] * 5

    def test_a_prefix_of_two_columns_takes_its_items_rows(self, part: pa.Table) -> None:
        asked = pa.table({"item": pa.array([3, 9], pa.int64()), "group": pa.array([7, 24_999], pa.int64())})
        found = rows_at_prefixes(part, asked, _PART_KEY)
        assert found.compared <= 2 * _range_bound(2, _ROWS)
        rows = prefix_rows(part, found, ["value"])
        assert rows["value"].to_pylist() == [7 * 40 + 12 + sub for sub in range(4)] + [
            24_999 * 40 + 36 + sub for sub in range(4)
        ]

    def test_the_runs_are_zero_copy_slices_of_the_part(self, part: pa.Table) -> None:
        """Flips if a group's rows are copied out of the part: each run is a slice of the part's own buffers."""
        rows = prefix_rows(part, rows_at_prefixes(part, _groups(12_345), _PART_KEY), ["value"])
        held = part.column("value").chunk(0)
        taken = rows.column("value").chunk(0)
        assert taken.buffers()[1].address == held.buffers()[1].address
        assert taken.offset == 12_345 * _GROUP

    def test_prefixes_matching_nothing_are_absent_and_cost_one_search(self, part: pa.Table) -> None:
        asked = _groups(-1, 25_000, 10**9)
        found = rows_at_prefixes(part, asked, _PART_KEY)
        assert found.absent.tolist() == [0, 1, 2]
        assert found.taken == 0 and found.runs.size == 0
        assert found.compared <= 3 * _absent_bound(1, _ROWS)
        assert prefix_rows(part, found).num_rows == 0
        # between two held groups, at the second column
        between = pa.table({"group": pa.array([5], pa.int64()), "item": pa.array([10], pa.int64())})
        assert rows_at_prefixes(part, between, _PART_KEY).absent.tolist() == [0]

    def test_a_prefix_asked_twice_takes_its_group_once(self, part: pa.Table) -> None:
        found = rows_at_prefixes(part, _groups(9, 3, 9), _PART_KEY)
        assert found.absent.size == 0
        assert found.runs.tolist() == [1, 0]
        assert found.taken == 2 * _GROUP
        assert prefix_rows(part, found)["group"].to_pylist() == [3] * _GROUP + [9] * _GROUP

    def test_the_whole_key_agrees_with_the_exact_read(self, part: pa.Table) -> None:
        asked = pa.table(
            {
                "group": pa.array([0, 7, 24_999, 7, 25_000], pa.int64()),
                "item": pa.array([0, 3, 9, 3, 0], pa.int64()),
                "sub": pa.array(["00", "02", "03", "02", "00"]),
            }
        )
        found = rows_at_prefixes(part, asked, _PART_KEY)
        exact = rows_at_keys(part, asked, _PART_KEY)
        held = exact.at >= 0
        assert found.start[held].tolist() == exact.at[held].tolist()
        assert (found.stop[held] - found.start[held]).tolist() == [1] * int(held.sum())
        assert found.absent.tolist() == exact.absent.tolist() == [4]
        assert prefix_rows(part, found).equals(part.take(pa.array(exact.rows)).replace_schema_metadata(None))

    def test_a_prefix_with_a_null_matches_no_row_as_a_key_with_one_does(self, part: pa.Table) -> None:
        """the exact read's rule: a part's key holds no null, so a null matches nothing and is not searched."""
        asked = pa.table({"group": pa.array([None, 4], pa.int64()), "item": pa.array([1, None], pa.int64())})
        found = rows_at_prefixes(part, asked, _PART_KEY)
        assert found.absent.tolist() == [0, 1]
        assert found.compared == 0
        assert rows_at_keys(part, asked.append_column("sub", pa.array(["00", "00"])), _PART_KEY).absent.tolist() == [
            0,
            1,
        ]

    def test_a_group_across_the_parts_chunks_is_one_run(self) -> None:
        """a merged part is a chunk a part merged: a group lying over a chunk boundary is found and taken whole."""
        at = np.arange(3_000, dtype=np.int64)
        rows = _marked(pa.table({"group": pa.array(at // 300, pa.int64()), "item": pa.array(at)}), ("group", "item"))
        chunked = pa.Table.from_batches(rows.to_batches(max_chunksize=700)).replace_schema_metadata(
            rows.schema.metadata
        )
        found = rows_at_prefixes(chunked, _groups(2, 9), ("group", "item"))
        taken = prefix_rows(chunked, found)
        assert taken["item"].to_pylist() == list(range(600, 900)) + list(range(2_700, 3_000))

    @pytest.mark.parametrize(
        "values",
        [
            pa.array(np.repeat(np.arange(0, 200, 2), 5) * 1_000_000, pa.timestamp("us", tz="UTC")),
            pc.dictionary_encode(
                pc.utf8_lpad(pc.cast(pa.array(np.repeat(np.arange(0, 200, 2), 5)), pa.string()), 6, "0")
            ),
        ],
        ids=["timestamp", "dictionary"],
    )
    def test_each_key_column_type_is_searched(self, values: pa.Array) -> None:
        held = pa.table({"k": values, "n": pa.array(np.tile(np.arange(5), 100))})
        held = held.replace_schema_metadata({KEY_ORDER_MARK: b'["k", "n"]'})
        plain = values.dictionary_decode() if pa.types.is_dictionary(values.type) else values
        found = rows_at_prefixes(
            held, pa.table({"k": pa.concat_arrays([plain.slice(0, 1), plain.slice(495, 1)])}), ["k", "n"]
        )
        assert found.start.tolist() == [0, 495] and found.stop.tolist() == [5, 500]


class TestARangeReadRefusesWhatItCannotAnswer:
    def test_a_part_that_does_not_say_it_is_in_key_order_is_refused(self, part: pa.Table) -> None:
        with pytest.raises(PartNotInKeyOrderError):
            rows_at_prefixes(part.replace_schema_metadata(None), _groups(1), _PART_KEY)

    @pytest.mark.parametrize(
        "prefixes",
        [
            pa.table({"item": pa.array([1], pa.int64())}),
            pa.table({"group": pa.array([1], pa.int64()), "sub": pa.array(["00"])}),
            pa.table({"group": pa.array([1], pa.int64()), "value": pa.array([1], pa.int64())}),
            pa.table({}),
        ],
        ids=["not-the-first-column", "past-a-gap", "not-a-key-column", "no-column"],
    )
    def test_a_prefix_that_is_no_leading_slice_of_the_key_is_refused(self, part: pa.Table, prefixes: pa.Table) -> None:
        with pytest.raises(KeyPrefixError):
            rows_at_prefixes(part, prefixes, _PART_KEY)

    def test_a_prefix_longer_than_the_key_is_refused(self, part: pa.Table) -> None:
        asked = pa.table({"group": pa.array([1], pa.int64()), "item": pa.array([1], pa.int64())})
        with pytest.raises(KeyPrefixError):
            rows_at_prefixes(
                part.select(["group", "value"]).replace_schema_metadata(part.schema.metadata), asked, ["group"]
            )

    def test_a_prefix_of_the_wrong_type_is_refused(self, part: pa.Table) -> None:
        with pytest.raises(KeyPrefixError):
            rows_at_prefixes(part, pa.table({"group": pa.array(["one"])}), _PART_KEY)
        with pytest.raises(KeyPrefixError):
            rows_at_prefixes(part, pa.table({"group": pa.array([1.5])}), _PART_KEY)


# -- over a copy's parts ----------------------------------------------------------------------------------------------


@pytest.fixture(scope="module")
def spread(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    """the night keyed by group first, then shard: 1,000,000 rows over 51 shard parts, each group's 40 rows over 40 of
    them (an item's shard is its number's remainder by 51)."""
    parts, _ = _cut(tmp_path_factory.mktemp("spread"), _rows(np.arange(_ROWS) % len(_SHARDS)), GROUP_FIRST)
    return parts


@pytest.fixture(scope="module")
def scoped(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    """the night keyed by shard first: 1,000,000 rows over 51 shard parts, a group's rows in one."""
    shard_of = np.arange(_ROWS) * len(_SHARDS) // _ROWS
    parts, _ = _cut(tmp_path_factory.mktemp("scoped"), _rows(shard_of), SCOPE_FIRST)
    return parts


@pytest.fixture(scope="module")
def located(tmp_path_factory: pytest.TempPathFactory) -> tuple[dict[str, Path], list[pa.Table]]:
    """the night keyed by group without its shard, the group its locator: 51 shard parts and the locator's 51."""
    shard_of = (np.arange(_ROWS) // _GROUP) % len(_SHARDS)
    return _cut(tmp_path_factory.mktemp("located"), _rows(shard_of), BY_LOCATOR)


def _part_rows(parts: dict[str, Path]) -> dict[str, int]:
    return {name: _read(path).num_rows for name, path in parts.items()}


class TestARangeReadOverPartsCostsItsGroups:
    def test_without_the_scope_every_part_is_searched_by_binary_search(self, spread: dict[str, Path]) -> None:
        """Flips if a prefix naming no part is answered by reading a part or the table (1,000,000 rows), or a group
        lying in 40 parts misses a part: 5 groups of 40 rows over 51 parts of ~19,608, each searched at both ends."""
        sizes = _part_rows(spread)
        assert sum(sizes.values()) == _ROWS
        read = keyed_prefix_rows(spread, GROUP_FIRST, _groups(*_ASKED), SCHEMA)
        assert read.counts.parts_mapped == len(_SHARDS)
        bound = sum(len(_ASKED) * _range_bound(1, rows) for rows in sizes.values())
        assert read.counts.compared <= bound == 7_905
        assert read.counts.taken == read.rows.num_rows == len(_ASKED) * _GROUP
        assert sorted(read.rows["item"].to_pylist()) == sorted(
            item for group in _ASKED for item in range(group * _GROUP, (group + 1) * _GROUP)
        )
        # a group lies over 40 parts: a run a part, each run its prefix's
        runs = read.runs.to_pydict()
        assert len(runs["prefix"]) == len(_ASKED) * _GROUP
        groups = read.rows["group"].to_pylist()
        for prefix, offset, count in zip(runs["prefix"], runs["offset"], runs["rows"], strict=True):
            assert groups[offset : offset + count] == [_ASKED[prefix]] * count
        assert sum(runs["rows"]) == read.rows.num_rows
        assert read.absent.num_rows == 0

    def test_with_the_scope_only_its_part_is_searched(self, scoped: dict[str, Path]) -> None:
        sizes = _part_rows(scoped)
        shards = pa.array(np.array(_SHARDS)[np.array(_ASKED) * _GROUP * len(_SHARDS) // _ROWS])
        asked = pa.table({"group": pa.array(_ASKED, pa.int64()), "shard": shards})
        read = keyed_prefix_rows(scoped, SCOPE_FIRST, asked, SCHEMA)
        held = {str(shard) for shard in shards.to_pylist()}
        assert read.counts.parts_mapped == len(held)
        assert read.counts.compared <= sum(_range_bound(2, sizes[str(shard)]) for shard in shards.to_pylist())
        assert read.counts.taken == read.rows.num_rows == len(_ASKED) * _GROUP
        assert read.runs["rows"].to_pylist() == [_GROUP] * len(_ASKED)
        assert read.absent.num_rows == 0

    def test_through_the_locator_the_groups_part_alone_is_searched(
        self, located: tuple[dict[str, Path], list[pa.Table]]
    ) -> None:
        parts, locator = located
        sizes = _part_rows(parts)
        read = keyed_prefix_rows(parts, BY_LOCATOR, _groups(*_ASKED, 10**9), SCHEMA, located=locator)
        assert 0 < read.counts.located <= 6 * sum(math.ceil(math.log2(part.num_rows + 1)) + 1 for part in locator)
        assert read.counts.parts_mapped == len({group % len(_SHARDS) for group in _ASKED})
        assert read.counts.compared <= len(_ASKED) * _range_bound(1, max(sizes.values()))
        assert read.counts.taken == len(_ASKED) * _GROUP
        assert read.absent.to_pylist() == [{"group": 10**9}]

    def test_prefixes_matching_nothing_and_asked_twice(self, spread: dict[str, Path]) -> None:
        read = keyed_prefix_rows(spread, GROUP_FIRST, _groups(-5, 3, 3, 10**9), SCHEMA, columns=["item"])
        assert read.rows.column_names == ["item"]
        assert sorted(read.rows["item"].to_pylist()) == list(range(120, 160))
        assert set(read.runs["prefix"].to_pylist()) == {1}
        assert read.absent.to_pylist() == [{"group": -5}, {"group": 10**9}]

    def test_a_null_prefix_is_absent_and_names_no_part(self, scoped: dict[str, Path]) -> None:
        asked = pa.table({"shard": pa.array([None, "ZZ"], pa.string())})
        read = keyed_prefix_rows(scoped, SCOPE_FIRST, asked, SCHEMA)
        assert read.absent.num_rows == 2
        assert read.counts.parts_mapped == 0 and read.counts.sampled == 1

    def test_the_whole_key_agrees_with_the_exact_read(self, scoped: dict[str, Path]) -> None:
        keys = pa.table(
            {
                "shard": pa.array(["P00", "P02", "P02", "P03", "P50"]),
                "group": pa.array([0, 1_200, 1_200, 1_200, 24_999], pa.int64()),
                "item": pa.array([5, 48_013, 48_013, 1, 999_999], pa.int64()),
            }
        )
        ranged = keyed_prefix_rows(scoped, SCOPE_FIRST, keys, SCHEMA)
        exact = keyed_rows(scoped, SCOPE_FIRST, keys, SCHEMA)
        assert ranged.rows.equals(exact.rows)
        assert ranged.absent.equals(exact.absent)
        assert ranged.rows.num_rows == 3 and ranged.absent.num_rows == 1

    def test_a_group_over_a_part_boundary_is_read_from_both(self, tmp_path: Path) -> None:
        """a group's rows in two parts: both searched, a run each, the group whole."""
        rows = pa.table(
            {
                "group": pa.array([1, 1, 1, 2, 2, 2], pa.int64()),
                "shard": pa.array(["P00", "P00", "P01", "P01", "P01", "P00"]),
                "item": pa.array([0, 1, 2, 3, 4, 5], pa.int64()),
                "value": pa.array([0, 1, 2, 3, 4, 5], pa.int64()),
            },
            schema=SCHEMA,
        )
        parts = {
            shard: _written(
                tmp_path / f"{shard}.arrow", _marked(rows.filter(pc.equal(rows["shard"], shard)), GROUP_FIRST.key)
            )
            for shard in ("P00", "P01")
        }
        read = keyed_prefix_rows(parts, GROUP_FIRST, _groups(2), SCHEMA)
        assert read.rows["item"].to_pylist() == [5, 3, 4]
        assert read.runs.to_pylist() == [{"prefix": 0, "offset": 0, "rows": 1}, {"prefix": 0, "offset": 1, "rows": 2}]

    def test_a_tiered_scope_searches_every_tier_or_its_runs(self, tmp_path: Path) -> None:
        key = ("shard", "run", "item")
        schema = pa.schema([pa.field("shard", pa.string()), pa.field("run", pa.int64()), pa.field("item", pa.int64())])
        rule = PartRule("runs", key, scope_column="shard", run_column="run")
        parts: dict[str, Path] = {}
        for first, last in ((1, 10), (11, 20), (21, 21)):
            runs = np.repeat(np.arange(first, last + 1), 5)
            held = pa.table(
                {
                    "shard": pa.array(["P00"] * len(runs)),
                    "run": pa.array(runs),
                    "item": pa.array(np.tile(np.arange(5), last - first + 1)),
                },
                schema=schema,
            )
            name = tier_part("P00", 0 if first == last else 1, first, last)
            parts[name] = _written(tmp_path / f"{name}.arrow", _marked(held, key))
        whole = keyed_prefix_rows(parts, rule, pa.table({"shard": ["P00"]}), schema)
        assert whole.counts.parts_mapped == 3 and whole.rows.num_rows == 21 * 5
        one = keyed_prefix_rows(parts, rule, pa.table({"shard": ["P00"], "run": pa.array([15], pa.int64())}), schema)
        assert one.counts.parts_mapped == 1 and one.rows["item"].to_pylist() == list(range(5))

    def test_a_packed_scope_reads_its_pack(self, tmp_path: Path) -> None:
        pack = pack_name("P01")
        rows = _rows(np.arange(_ROWS) % 2).slice(0, 400)
        parts = {pack: _written(tmp_path / "pack.arrow", _marked(rows, SCOPE_FIRST.key))}
        packs = pa.table({"value": ["P00", "P01"], "part": [pack, pack]})
        read = keyed_prefix_rows(parts, SCOPE_FIRST, pa.table({"shard": ["P01"]}), SCHEMA, packs=packs)
        assert read.counts.parts_mapped == 1 and read.rows.num_rows == 200


def _tagged(rule: PartRule, prefixes: list[dict[str, object]]) -> pa.Table:
    """prefixes as a delta file's reader answers them: every key column typed, null past each prefix's width, the
    width beside them (``arrow_keys.prefix_table_schema``)."""
    schema = prefix_table_schema([SCHEMA.field(column) for column in rule.key])
    return pa.Table.from_pylist(
        [{**dict.fromkeys(rule.key), **prefix, PREFIX_WIDTH: len(prefix)} for prefix in prefixes], schema=schema
    )


class TestARangeReadTakesADeltaFilesPrefixes:
    def test_one_widths_slice_of_a_files_prefixes_reads_as_its_leading_columns(
        self, located: tuple[dict[str, Path], list[pa.Table]]
    ) -> None:
        """Flips if a width-tagged table (``read_delta_key_rows``' cleared prefixes, one width's slice) is not read as
        the prefixes of its width's leading columns: through the locator, the groups' parts alone, as the untagged
        read; its null columns past the width never compared."""
        parts, locator = located
        tagged = keyed_prefix_rows(
            parts, BY_LOCATOR, _tagged(BY_LOCATOR, [{"group": group} for group in _ASKED]), SCHEMA, located=locator
        )
        plain = keyed_prefix_rows(parts, BY_LOCATOR, _groups(*_ASKED), SCHEMA, located=locator)
        assert tagged.rows.equals(plain.rows) and tagged.runs.equals(plain.runs)
        assert tagged.counts == plain.counts and tagged.counts.taken == len(_ASKED) * _GROUP

    def test_a_tagged_table_of_two_widths_or_the_empty_prefix_is_refused(self, part: pa.Table) -> None:
        """Flips if prefixes of several widths, or the empty prefix (every row), are read as one leading slice."""
        schema = prefix_table_schema([part.schema.field(column) for column in _PART_KEY])
        two = pa.Table.from_pylist(
            [
                {"group": 1, "item": None, "sub": None, PREFIX_WIDTH: 1},
                {"group": 1, "item": 2, "sub": None, PREFIX_WIDTH: 2},
            ],
            schema=schema,
        )
        empty = pa.Table.from_pylist([{"group": None, "item": None, "sub": None, PREFIX_WIDTH: 0}], schema=schema)
        for asked in (two, empty):
            with pytest.raises(KeyPrefixError, match="one width"):
                rows_at_prefixes(part, asked, _PART_KEY)


class TestARangeReadOverPartsRefuses:
    def test_an_unmarked_part_is_refused(self, tmp_path: Path) -> None:
        rows = _rows(np.zeros(_ROWS, dtype=np.int64)).slice(0, 100)
        parts = {"P00": _written(tmp_path / "P00.arrow", rows)}
        with pytest.raises(PartNotInKeyOrderError):
            keyed_prefix_rows(parts, GROUP_FIRST, _groups(1), SCHEMA)

    def test_a_part_holding_another_scopes_rows_is_refused_never_absent(self, tmp_path: Path) -> None:
        rows = _rows(np.ones(_ROWS, dtype=np.int64)).slice(0, 100)
        parts = {"P00": _written(tmp_path / "P00.arrow", _marked(rows, GROUP_FIRST.key))}
        with pytest.raises(MisshapenTableError):
            keyed_prefix_rows(parts, GROUP_FIRST, _groups(10**6), SCHEMA)

    def test_a_bad_prefix_is_refused_even_when_no_part_is_held(self) -> None:
        with pytest.raises(KeyPrefixError):
            keyed_prefix_rows({}, GROUP_FIRST, pa.table({"shard": ["P00"]}), SCHEMA)
        with pytest.raises(KeyPrefixError):
            keyed_prefix_rows({}, GROUP_FIRST, pa.table({"group": ["one"]}), SCHEMA)
        long = pa.table({"group": [1], "shard": ["P00"], "item": [1], "value": [1]})
        with pytest.raises(KeyPrefixError):
            keyed_prefix_rows({}, GROUP_FIRST, long, SCHEMA)


# -- over a version, in a worker --------------------------------------------------------------------------------------


class TestTheRangeReadOverAVersion:
    async def test_a_versions_range_read_in_a_worker_answers_as_shared_arrow(self, tmp_path: Path) -> None:
        """``keyed_prefix_rows_job`` in a pool's worker over a published version: the prefixes handed, the groups'
        rows, their runs and the prefixes matching nothing in the result, mapped here; equal to the direct read."""
        store = SharedArrowStore(tmp_path / "shm", max_bytes=1 << 30)
        backend = SharedCopyBackend(store, {"items": SCHEMA}, {"items": GROUP_FIRST})
        pool = SharedArrowPool(store, workers=1, private_bytes=1 << 30, name="prefix-read-test")
        try:
            await backend.apply(
                [ChangePage(ROWS, "items", _rows(np.arange(_ROWS) % 4).slice(0, 4_000))], whole={"items"}
            )
            current = store.current
            assert current is not None
            asked = _groups(3, 99_999, 17)
            direct = keyed_version_prefix_rows(store.root, current.name, GROUP_FIRST, asked, columns=["group", "item"])
            with store.lease(current.name):
                done = await pool.run(
                    keyed_prefix_rows_job,
                    str(store.root),
                    current.name,
                    GROUP_FIRST,
                    ("group", "item"),
                    read=False,
                    tables={KEYED_PREFIX_TABLES[0]: asked},
                    result_bytes=1 << 20,
                )
            assert done.segment is not None
            try:
                rows = done.segment.tables[KEYED_PREFIX_TABLES[1]]
                runs = done.segment.tables[KEYED_PREFIX_TABLES[2]]
                absent = done.segment.tables[KEYED_PREFIX_TABLES[3]]
                assert rows.equals(direct.rows.combine_chunks())
                assert runs.equals(direct.runs.combine_chunks())
                assert sorted(rows["item"].to_pylist()) == list(range(120, 160)) + list(range(680, 720))
                assert absent.to_pylist() == [{"group": 99_999}]
                assert done.value == direct.counts
                assert done.value.parts_mapped == 4 and done.value.taken == 80
            finally:
                done.segment.close()
        finally:
            await pool.close()
            await backend.close()
