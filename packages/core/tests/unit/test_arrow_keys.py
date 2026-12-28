"""Rows matched by a key of several columns in Arrow's hash kernels (:mod:`threetears.core.arrow_keys`), never an
Acero plan: the same rows a semi join, an anti join and a ``group_by`` gave, held to a plain Python reference."""

from __future__ import annotations

import json
import math
import tracemalloc
from datetime import UTC, datetime, timedelta

import numpy as np
import pyarrow as pa
import pyarrow.compute as pc
import pytest
from threetears.core.arrow_keys import (
    KEY_ORDER_MARK,
    PartNotInKeyOrderError,
    distinct_keys,
    distinct_rows,
    greatest_at_keys,
    greatest_rows,
    key_codes,
    last_rows,
    merged_order,
    repeats_a_key,
    rows_named,
    rows_not_named,
    stored_instants,
    utc_micros,
)
from threetears.core.collections.epoch_change import key_text
from threetears.core.process_workers import ProcessWorkers

KEY = ("state", "run_id", "geo", "at")
START = datetime(2026, 11, 3, 23, tzinfo=UTC)


def _rows(rng: np.random.Generator, count: int, chunks: int = 1) -> pa.Table:
    """rows of a four-column key (text, int, text, time) drawn from small domains, so keys repeat, in ``chunks``."""
    pieces = []
    for _ in range(chunks):
        n = count // chunks
        pieces.append(
            pa.table(
                {
                    "state": pa.array(rng.choice(["VA", "NC", "GA"], n)),
                    "run_id": pa.array(rng.integers(0, 4, n), pa.int64()),
                    "geo": pa.array([f"g{v}" for v in rng.integers(0, 6, n)]),
                    "at": pa.array(
                        [START + timedelta(minutes=int(v)) for v in rng.integers(0, 3, n)], pa.timestamp("us", tz="UTC")
                    ),
                    "value": pa.array(rng.random(n)),
                }
            )
        )
    return pa.concat_tables(pieces)


def _keys(table: pa.Table) -> list[tuple[object, ...]]:
    return list(zip(*(table[column].to_pylist() for column in KEY), strict=True))


@pytest.mark.parametrize("seed", range(20))
def test_rows_named_are_the_semi_joins_rows_and_the_rest_the_anti_joins(seed: int) -> None:
    rng = np.random.default_rng(seed)
    held = _rows(rng, 600, chunks=3)
    named = _rows(rng, 40).select(list(KEY))
    wanted = set(_keys(named))
    expected = [row for row, values in enumerate(_keys(held)) if values in wanted]
    assert rows_named(held, named, KEY).tolist() == expected
    assert rows_not_named(held, named, KEY).to_pylist() == [r for r in range(held.num_rows) if r not in set(expected)]


def test_nothing_named_names_no_row_and_leaves_every_row() -> None:
    held = _rows(np.random.default_rng(1), 30)
    empty = held.select(list(KEY)).slice(0, 0)
    assert rows_named(held, empty, KEY).tolist() == []
    assert rows_not_named(held, empty, KEY).to_pylist() == list(range(30))
    assert rows_named(held.slice(0, 0), held, KEY).tolist() == []


def test_a_null_is_a_value_of_its_own() -> None:
    held = pa.table({"a": ["x", None, "x", None], "b": [1, 1, None, None]})
    named = pa.table({"a": [None], "b": [1]})
    assert rows_named(held, named, ("a", "b")).tolist() == [1]


def test_codes_stay_exact_when_the_combined_count_would_pass_an_int64() -> None:
    """the codes so far are coded again before the next column would overflow an int64: seven columns of 1,000
    distinct values each count 1e21 keys combined, past 2**62, so the re-coding runs at a real size, and equal codes
    are still exactly equal keys."""
    rng = np.random.default_rng(3)
    wide = tuple(f"c{n}" for n in range(7))
    held = pa.table({column: pa.array(rng.permutation(1000).astype(np.int64)) for column in wide})
    (codes,) = key_codes([held], wide)
    keys = list(zip(*(held[column].to_pylist() for column in wide), strict=True))
    by_code: dict[int, tuple[object, ...]] = {}
    for code, values in zip(codes.tolist(), keys, strict=True):
        assert by_code.setdefault(code, values) == values
    assert len(by_code) == len(set(keys))
    named = held.take(pa.array(rng.choice(1000, 40, replace=False))).select(list(wide))
    wanted = set(zip(*(named[column].to_pylist() for column in wide), strict=True))
    assert rows_named(held, named, wide).tolist() == [r for r, values in enumerate(keys) if values in wanted]
    # named keys as many as held, 1,000 distinct values a column: rows_named's own codes are re-coded too
    assert rows_named(held, held.select(list(wide)), wide).tolist() == list(range(1000))


def test_distinct_keys_are_each_key_once_in_first_seen_order() -> None:
    held = _rows(np.random.default_rng(5), 400, chunks=4)
    seen: dict[tuple[object, ...], None] = {}
    for values in _keys(held):
        seen.setdefault(values, None)
    distinct = distinct_keys(held, KEY)
    assert distinct.column_names == list(KEY)
    assert _keys(distinct) == list(seen)
    assert distinct_keys(held.slice(0, 0), KEY).num_rows == 0


@pytest.mark.parametrize("seed", range(10))
def test_last_rows_are_the_last_row_of_each_key_in_row_order(seed: int) -> None:
    held = _rows(np.random.default_rng(seed), 300, chunks=3)
    last: dict[tuple[object, ...], int] = {}
    for row, values in enumerate(_keys(held)):
        last[values] = row
    assert last_rows(held, KEY).tolist() == sorted(last.values())
    assert last_rows(held.slice(0, 0), KEY).tolist() == []


def test_last_rows_of_unique_keys_are_every_row() -> None:
    held = pa.table({"a": ["x", "y", None], "b": [1, 1, 1]})
    assert last_rows(held, ("a", "b")).tolist() == [0, 1, 2]


@pytest.mark.parametrize("seed", range(10))
def test_greatest_rows_are_the_rows_acero_max_and_join_back_keep(seed: int) -> None:
    """each key's rows of its greatest value, ties all, nulls and NaNs never greatest: the rows the Acero
    ``group_by(key).aggregate(max)``, joined back and filtered on equal, kept (copy_parts.newest_runs' old plan)."""
    rng = np.random.default_rng(seed)
    held = _rows(rng, 300, chunks=3)
    numbers = rng.integers(0, 4, held.num_rows).astype(np.float64)
    numbers[rng.random(held.num_rows) < 0.1] = np.nan
    values = pa.array(numbers, mask=rng.random(held.num_rows) < 0.1)
    indexed = held.append_column("__v", values).append_column("__row", pa.array(np.arange(held.num_rows)))
    joined = indexed.join(indexed.group_by(list(KEY), use_threads=False).aggregate([("__v", "max")]), list(KEY))
    expected = joined.filter(pc.equal(joined["__v"], joined["__v_max"]))["__row"].to_numpy()
    assert greatest_rows(held, KEY, values).tolist() == sorted(expected.tolist())
    assert greatest_rows(held.slice(0, 0), KEY, values.slice(0, 0)).tolist() == []


def test_greatest_rows_keep_every_tie_and_skip_a_key_of_nulls_alone() -> None:
    held = pa.table({"k": ["a", "a", "a", "b", "c", "c"]})
    values = pa.array([2.0, 5.0, 5.0, None, float("nan"), 1.0])
    assert greatest_rows(held, ("k",), values).tolist() == [1, 2, 5]


@pytest.mark.parametrize("seed", range(10))
def test_greatest_at_keys_is_acero_s_max_joined_onto_the_keys(seed: int) -> None:
    """each asked key's greatest value among the held rows of its key: what the record of recent deletes took from an
    Acero ``group_by(key).aggregate(max)`` hash-joined onto the keys (copy_key_work's floors and bars), with a null
    key matching nothing and a null value never the greatest."""
    rng = np.random.default_rng(seed)
    held = _rows(rng, 300, chunks=3)
    asked = _rows(rng, 120, chunks=2).select(list(KEY))
    values = pa.array(rng.integers(0, 1 << 40, held.num_rows), pa.int64(), mask=rng.random(held.num_rows) < 0.1)
    newest = (
        held.select(list(KEY))
        .append_column("__v", values)
        .group_by(list(KEY), use_threads=False)
        .aggregate([("__v", "max")])
    )
    met = asked.append_column("__row", pa.array(np.arange(asked.num_rows))).join(
        newest, list(KEY), join_type="inner", use_threads=False
    )
    met = met.filter(pc.is_valid(met["__v_max"]))
    expected = dict(zip(met["__row"].to_pylist(), met["__v_max"].to_pylist(), strict=True))
    greatest, found = greatest_at_keys(held, values, asked, KEY)
    assert np.flatnonzero(found).tolist() == sorted(expected)
    assert greatest[found].tolist() == [expected[row] for row in sorted(expected)]


def test_greatest_at_keys_match_no_null_key_and_skip_a_key_of_null_values() -> None:
    held = pa.table({"k": ["a", "a", None, "b", "c"], "n": [1, 1, 1, 1, 1]})
    values = pa.array([3, 7, 9, None, 2], pa.int64())
    asked = pa.table({"k": ["c", None, "a", "b", "z", "a"], "n": [1, 1, 1, 1, 1, 2]})
    greatest, found = greatest_at_keys(held, values, asked, ("k", "n"))
    assert found.tolist() == [True, False, True, False, False, False]
    assert greatest[found].tolist() == [2, 7]
    nothing, none = greatest_at_keys(held.slice(0, 0), values.slice(0, 0), asked, ("k", "n"))
    assert not none.any() and nothing.tolist() == [0] * asked.num_rows


#: instants as the rail, change records, files and hand-typed keys spell them, and text that is no instant: each held
#: to key_text's (``instant``), the one spelling the writer's fold and its records name a ``timestamptz`` key by
_SPELLINGS = (
    "2026-11-03T23:59:00Z",
    "2026-11-03T23:59:00.000000+00:00",
    "2026-11-03T23:59:00+05:30",
    "2026-11-03 23:59:00-0400",
    "2026-11-03T23:59:00+05",
    "2026-11-03T23:59:00.000+0000",
    "2026-11-03T23:59:00,5Z",
    "2026-11-03T23:59:00.123456789+00:00",
    "2026-11-03T23:59:00-23:59",
    "2026-01-01T00:30:00+01:00",
    "20261103T235900Z",
    "2026-11-03T235900Z",
    "2026-11-03T23:59",
    "2026-11-03T23",
    "2026-11-03",
    "20261103",
    "20261103T2359",
    "2026-11-03T2359",
    "2026-11-03x23:59:00",
    "2026-11-03+00:00",
    "2026-11-03T23:59:00.123",
    "2026-11-03T23:59:00.1234567",
    "0001-01-01T00:00:00",
    "2026-02-30T00:00:00",
    "2026-11-03T23:59:60",
    "2026-11-03T23:59:00z",
    "2026-11-03T23:59:00+25:00",
    "2026-11-03T23:59:00 ",
    "not a time",
    "12345",
    "",
)


def _named(text: str) -> str:
    """``text`` as an epoch record names a ``timestamptz`` key: a naive one read as UTC."""
    return key_text(text, instant=True)


def test_stored_instants_spell_each_instant_as_key_text() -> None:
    assert stored_instants(pa.array([*_SPELLINGS, None])).to_pylist() == [*(_named(text) for text in _SPELLINGS), None]


def test_a_column_of_naive_instants_alone_is_read_as_utc() -> None:
    """every value with no offset (a warehouse export's rows, a delete marker of an Arrow timestamp key): Arrow's cast to
    a naive instant takes the column whole, each read as UTC and spelled as key_text names it"""
    naive = [
        "2026-11-03T23:59:00",
        "2026-11-03 23:59:00.000000",
        "2026-11-03T23:59:00.5",
        "2026-11-03T23:59",
        "2026-11-03",
        "1970-01-01 00:00:00",
    ]
    pc.cast(pa.array(naive), pa.timestamp("us"))  # the column Arrow's cast takes whole
    assert stored_instants(pa.array([*naive, None])).to_pylist() == [*(_named(text) for text in naive), None]
    assert len({*stored_instants(pa.array(naive[:2])).to_pylist(), _named("2026-11-03T23:59:00Z")}) == 1


def test_a_column_of_zoned_instants_alone_is_spelled_as_key_text() -> None:
    """every value carrying its offset: the column is read by Arrow's own cast, held to the same reference"""
    zoned = [
        "2026-11-03T23:59:00Z",
        "2026-11-03T23:59:00.000000+00:00",
        "2026-11-03T23:59:00+05:30",
        "2026-11-03 23:59:00-0400",
        "2026-11-03T23:59:00+05",
        "2026-11-03T23:59:00.000+0000",
        "2026-11-03T23:59:00-23:59",
        "2026-01-01T00:30:00+01:00",
    ]
    pc.cast(pa.array(zoned), pa.timestamp("us", tz="UTC"))  # the column Arrow's cast takes whole
    assert stored_instants(pa.array(zoned)).to_pylist() == [_named(text) for text in zoned]
    stored = [_named(text) for text in zoned]
    assert stored_instants(pa.array(stored)).to_pylist() == stored


def test_the_spellings_the_form_does_not_take_are_kept_as_written() -> None:
    """a week date, an offset in seconds and 24:00 are instants to fromisoformat; kept as written here (the docstring)"""
    odd = ["2026-W45-2", "2026-11-03T23:59:00.5+00:00:30", "2026-11-03T24:00:00"]
    assert stored_instants(pa.chunked_array([odd[:1], odd[1:]])).to_pylist() == odd


def _python_peak_of_stored_instants() -> int:
    """the most Python memory :func:`stored_instants` of 50k mixed spellings held at once, as a worker's job: the bytes
    of every Python object, Arrow's buffers not traced."""
    rng = np.random.default_rng(1)
    picks = pa.array(np.asarray(_SPELLINGS, dtype=object)[rng.integers(0, len(_SPELLINGS), 50_000)].tolist())
    tracemalloc.start()
    try:
        stored_instants(picks)
        return tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()


async def test_stored_instants_make_no_python_object_a_value() -> None:
    """50k instants of mixed spellings, offsets and naive ones among them (reports read such a column value by value):
    one Python object a value would be 50k strings of 32 bytes and more.

    Traced in a worker process that runs nothing else: ``tracemalloc`` counts every thread, so in this process another
    thread's objects (a runner's heartbeat, a thread an earlier test left) counted too. Beside a thread making strings
    the same call read 1.09 MB here, and 11 KB with none."""
    worker = ProcessWorkers(workers=1, name="arrow keys, traced")
    try:
        peak = await worker.run(_python_peak_of_stored_instants)
    finally:
        await worker.close()
    assert peak < 256 << 10, f"{peak} bytes of Python objects for 50k instants"


# -- a match told its instant columns: one instant in any spelling is one value ----------------------------------------

#: one instant, as a warehouse export spells it (no zone), as the rail does (``Z``) and as a record does (``+00:00``),
#: each with and without a fraction: the spellings a copy's text column holds of it (cobalt dev 2026-12-14)
_ONE_INSTANT = (
    "2026-11-03T21:49:00",
    "2026-11-03T21:49:00Z",
    "2026-11-03T21:49:00+00:00",
    "2026-11-03T21:49:00.000000",
    "2026-11-03T21:49:00.000Z",
    "2026-11-03T21:49:00.000000+00:00",
)


def _runs(times: list[str | None], labels: list[str] | None = None) -> pa.Table:
    """rows keyed by (run, data_time), a ``timestamptz`` column held as text, with a text column beside it."""
    return pa.table(
        {
            "run": pa.array(range(len(times)), pa.int64()),
            "data_time": pa.array(times, pa.string()),
            "label": pa.array(labels if labels is not None else ["x"] * len(times), pa.string()),
        }
    )


def test_one_instant_spelt_bare_z_or_offset_matches_when_told_it_is_an_instant() -> None:
    """each spelling against every other: each row named and its key one code; as text only its own spelling
    matches"""
    for spelt in _ONE_INSTANT:
        held = _runs([spelt] * len(_ONE_INSTANT))
        named = _runs(list(_ONE_INSTANT))
        whole = list(held.column_names)
        assert rows_named(held, named, whole, instants={"data_time"}).tolist() == list(range(len(_ONE_INSTANT)))
        assert len(rows_not_named(held, named, whole, instants={"data_time"})) == 0
        ours, theirs = key_codes([held, named], ["run", "data_time"], instants=frozenset({"data_time"}))
        assert ours.tolist() == theirs.tolist()
        assert len(rows_named(held, named, whole)) == 1


def test_instants_a_sub_second_apart_stay_apart() -> None:
    """a microsecond, a millisecond and a microsecond past a second off, across spellings: never one value"""
    held = _runs(["2026-11-03T21:49:00", "2026-11-03T21:49:00.5Z", "2026-11-03T21:49:01+00:00"])
    named = _runs(["2026-11-03T21:49:00.000001Z", "2026-11-03T21:49:00.501", "2026-11-03T21:49:01.000001"])
    assert rows_named(held, named, list(held.column_names), instants={"data_time"}).tolist() == []
    ours, theirs = key_codes([held, named], ["data_time"], instants={"data_time"})
    assert not set(ours.tolist()) & set(theirs.tolist())


def test_a_column_not_named_an_instant_still_compares_as_text() -> None:
    """``label`` holds two spellings of one instant: not named an instant, they are two values"""
    held = _runs(["2026-11-03T21:49:00Z"], ["2026-11-03T21:49:00"])
    named = _runs(["2026-11-03T21:49:00"], ["2026-11-03T21:49:00Z"])
    assert rows_named(held, named, list(held.column_names), instants={"data_time"}).tolist() == []
    assert rows_named(held, named, ["run", "data_time"], instants={"data_time"}).tolist() == [0]


def test_a_null_instant_stays_a_null_equal_only_to_a_null() -> None:
    held = _runs([None, "2026-11-03T21:49:00"])
    named = _runs([None, None])
    assert rows_named(held, named, ["run", "data_time"], instants={"data_time"}).tolist() == [0]
    assert utc_micros(pa.array([None, "1970-01-01T00:00:01Z"], pa.string())).to_pylist() == [None, 1_000_000]


@pytest.mark.parametrize("odd", ["not a time", "2026-11-03T21:49:00.123456789Z", ""])
def test_an_instant_no_reading_takes_fails_loudly(odd: str) -> None:
    """never matched and never passed over: the match raises"""
    held = _runs(["2026-11-03T21:49:00Z", odd])
    named = _runs(["2026-11-03T21:49:00Z", "2026-11-03T21:49:00Z"])
    with pytest.raises(pa.ArrowInvalid):
        rows_named(held, named, ["run", "data_time"], instants={"data_time"})
    with pytest.raises(pa.ArrowInvalid):
        key_codes([held, named], ["data_time"], instants={"data_time"})


def test_instant_micros_reads_a_timestamp_and_its_text_alike() -> None:
    """a naive timestamp is the rail's UTC kept without its zone, a zoned one its instant: both the text's number"""
    at = datetime(2026, 11, 3, 21, 49, 0, 250_000)
    text = utc_micros(pa.array(["2026-11-03T21:49:00.25", "2026-11-03T22:49:00.25+01:00"]))
    naive = utc_micros(pa.array([at, at], pa.timestamp("us")))
    zoned = utc_micros(pa.array([at.replace(tzinfo=UTC)] * 2, pa.timestamp("ms", tz="UTC")))
    assert text.to_pylist() == naive.to_pylist() == zoned.to_pylist()


# -- a k-way merge of parts each in key order (``merged_order``) ------------------------------------------------------

#: a key whose run is not its first column: tiers of one scope cut by run interleave in it
_MERGE_KEY = ("item", "run")


def _part(items: np.ndarray, run: int) -> pa.Table:
    """one run's rows of ``items``, in key order and saying so, as a copy's writer leaves a tier."""
    rows = pa.table(
        {
            "item": pc.cast(pa.array(np.sort(items)), pa.string()),
            "run": pa.array(np.full(len(items), run), pa.int64()),
            "votes": pa.array(np.arange(len(items)), pa.int64()),
        }
    )
    ordered = rows.sort_by([(column, "ascending") for column in _MERGE_KEY]).combine_chunks()
    return ordered.replace_schema_metadata({KEY_ORDER_MARK: json.dumps(list(_MERGE_KEY)).encode()})


def _merged(parts: list[pa.Table], order: np.ndarray) -> pa.Table:
    return pa.concat_tables([part.replace_schema_metadata(None) for part in parts]).take(pa.array(order))


def _pair_bound(shorter: int, longer: int, columns: int) -> int:
    """``merged_order``'s bound for one merge: the shorter run's rows, each ``ceil(log2(longer + 1))`` probes and one
    more, every key column, plus the four end compares."""
    return (shorter * (math.ceil(math.log2(longer + 1)) + 1) + 4) * columns


class TestAMergeOfPartsInKeyOrder:
    """The order a copy's tier merge writes its tiers in (2026-12-02: a merge of tiers whose keys interleave wrote
    them one after another and said nothing, and the keyed read and the apply refused the version). Counted, never
    timed: the merge compares the short runs' rows times ``log2`` of the long ones, never sorts them together."""

    def test_interleaved_parts_merge_into_the_order_a_sort_gives(self) -> None:
        rng = np.random.default_rng(11)
        parts = [_part(rng.choice(5_000, size=size, replace=False), run) for run, size in enumerate((900, 40, 300, 7))]
        found = merged_order(parts, _MERGE_KEY)
        merged = _merged(parts, found.order)
        expected = pa.concat_tables([part.replace_schema_metadata(None) for part in parts]).sort_by(
            [(column, "ascending") for column in _MERGE_KEY]
        )
        assert merged.equals(expected)
        assert found.strict
        assert sorted(found.order.tolist()) == list(range(merged.num_rows))

    def test_a_big_part_and_small_ones_cost_the_small_ones_rows(self) -> None:
        """Flips if the merge sorts the parts together: 100,000 rows and three of 100 interleaved through them are
        merged in at most the small parts' rows times ``log2`` of the growing run, never the big part's rows."""
        rng = np.random.default_rng(12)
        big = _part(np.arange(0, 200_000, 2), 1)
        small = [_part(rng.choice(np.arange(1, 200_000, 2), size=100, replace=False), run) for run in (2, 3, 4)]
        found = merged_order([big, *small], _MERGE_KEY)
        # the two smallest first: 100 into 100, then 100 into 200, then 300 into 100,000
        bound = sum(
            _pair_bound(shorter, longer, len(_MERGE_KEY))
            for shorter, longer in ((100, 100), (100, 200), (300, 100_000))
        )
        assert 0 < found.compared <= bound, (found.compared, bound)
        assert found.compared < big.num_rows
        assert _merged([big, *small], found.order).equals(
            pa.concat_tables([part.replace_schema_metadata(None) for part in (big, *small)]).sort_by(
                [(column, "ascending") for column in _MERGE_KEY]
            )
        )

    def test_runs_of_one_size_cost_a_few_compares_a_row(self) -> None:
        """Flips if each row is searched over the whole longer run again (``log2`` of it a row, more than a sort):
        each row is searched between its placed neighbours, so two runs of one size cost a few compares a row."""
        rng = np.random.default_rng(13)
        parts = [_part(rng.choice(400_000, size=40_000, replace=False), run) for run in range(10)]
        found = merged_order(parts, _MERGE_KEY)
        runs, bound = [40_000] * 10, 0
        while len(runs) > 1:
            runs.sort()
            shorter, longer = runs[0], runs[1]
            bound += (shorter * (math.ceil(math.log2(longer / shorter + 1)) + 3) + 4) * len(_MERGE_KEY)
            runs = [shorter + longer, *runs[2:]]
        rows = 400_000
        assert 0 < found.compared <= bound, (found.compared, bound)
        assert found.compared < rows * math.log2(rows) * len(_MERGE_KEY) / 2
        assert _merged(parts, found.order).equals(
            pa.concat_tables([part.replace_schema_metadata(None) for part in parts]).sort_by(
                [(column, "ascending") for column in _MERGE_KEY]
            )
        )

    def test_parts_whose_keys_ascend_cost_their_ends_alone(self) -> None:
        """tiers of a key leading with its run, each wholly after the one before: four end compares a merge at most."""
        widened = [
            pa.table(
                {
                    "item": pa.array([f"{run:02d}{at:04d}" for at in range(100)], pa.string()),
                    "run": pa.array(np.full(100, run), pa.int64()),
                }
            ).replace_schema_metadata({KEY_ORDER_MARK: json.dumps(list(_MERGE_KEY)).encode()})
            for run in range(1, 9)
        ]
        found = merged_order(widened, _MERGE_KEY)
        assert found.compared <= (len(widened) - 1) * 4 * len(_MERGE_KEY)
        assert found.order.tolist() == list(range(800))

    def test_parts_whose_keys_ascend_cost_one_compare_a_boundary_whatever_their_sizes(self) -> None:
        """Flips if parts given in key order, each wholly after the one before, are merged two shortest first: short
        tiers that are not neighbours are paired, and the tier between them is then searched row by row into the
        pair (a newest-first start's tier merges, 2026-12-14: 40.4 s of a start's merge jobs). One compare a key
        column a boundary, nothing searched."""
        sizes = (300, 20, 300, 20, 300)
        parts = [
            pa.table(
                {
                    "item": pa.array([f"{run:02d}{at:04d}" for at in range(size)], pa.string()),
                    "run": pa.array(np.full(size, run), pa.int64()),
                }
            ).replace_schema_metadata({KEY_ORDER_MARK: json.dumps(list(_MERGE_KEY)).encode()})
            for run, size in enumerate(sizes, start=1)
        ]
        found = merged_order(parts, _MERGE_KEY)
        assert found.compared == (len(parts) - 1) * len(_MERGE_KEY)
        assert found.strict
        assert found.order.tolist() == list(range(sum(sizes)))

    def test_ascending_stretches_between_interleaved_parts_merge_into_the_order_a_sort_gives(self) -> None:
        """parts in key order, some wholly after the one before and some interleaved with it, an empty one among
        them: merged as a sort orders them, each key once."""
        rng = np.random.default_rng(14)
        low = _part(np.arange(0, 100), 1)
        high = _part(np.arange(9_000, 9_100), 2)
        mixed = _part(rng.choice(np.arange(100, 9_000), size=300, replace=False), 3)
        empty = _part(np.array([], dtype=np.int64), 4)
        parts = [low, empty, high, mixed, _part(np.arange(9_100, 9_150), 5)]
        found = merged_order(parts, _MERGE_KEY)
        assert found.strict
        assert _merged(parts, found.order).equals(
            pa.concat_tables([part.replace_schema_metadata(None) for part in parts]).sort_by(
                [(column, "ascending") for column in _MERGE_KEY]
            )
        )

    def test_a_key_in_two_parts_is_merged_and_said_not_strict(self) -> None:
        one, two = _part(np.array([1, 3, 5]), 1), _part(np.array([3, 4]), 1)
        found = merged_order([one, two], _MERGE_KEY)
        assert not found.strict
        assert _merged([one, two], found.order)["item"].to_pylist() == ["1", "3", "3", "4", "5"]

    def test_a_part_that_does_not_say_it_is_in_key_order_is_refused(self) -> None:
        with pytest.raises(PartNotInKeyOrderError):
            merged_order(
                [_part(np.array([1, 2]), 1), _part(np.array([3]), 2).replace_schema_metadata(None)], _MERGE_KEY
            )


@pytest.mark.parametrize("seed", range(5))
def test_repeats_a_key_says_what_a_python_set_of_the_keys_says(seed: int) -> None:
    rng = np.random.default_rng(seed)
    rows = _rows(rng, 40, chunks=2)
    keys = [tuple(row[name] for name in KEY) for row in rows.to_pylist()]
    assert repeats_a_key(rows, KEY) is (len(set(keys)) != len(keys))
    once = rows.take(pa.array(sorted({key: at for at, key in enumerate(keys)}.values())))
    assert repeats_a_key(once, KEY) is False


def test_repeats_a_key_takes_two_nulls_as_one_key_and_a_row_alone_as_none() -> None:
    assert repeats_a_key(pa.table({"k": pa.array([None, "a", None], pa.string())}), ["k"]) is True
    assert repeats_a_key(pa.table({"k": pa.array(["a"], pa.string())}), ["k"]) is False
    assert repeats_a_key(pa.table({"k": pa.array([], pa.string())}), ["k"]) is False


@pytest.mark.parametrize("seed", range(5))
def test_distinct_rows_are_each_combination_once_in_first_seen_order_and_each_rows_place(seed: int) -> None:
    rng = np.random.default_rng(seed)
    rows = _rows(rng, 60, chunks=3)
    columns = ["state", "run_id"]
    distinct, places = distinct_rows(rows, columns)
    values = [tuple(row[name] for name in columns) for row in rows.to_pylist()]
    expected = list(dict.fromkeys(values))
    assert [tuple(row.values()) for row in distinct.to_pylist()] == expected
    assert [expected[place] for place in places.tolist()] == values


def test_distinct_rows_keep_a_null_as_a_value_of_its_own() -> None:
    rows = pa.table({"state": pa.array(["NC", None, "NC", None, "GA"], pa.string())})
    distinct, places = distinct_rows(rows, ["state"])
    assert distinct.column("state").to_pylist() == ["NC", None, "GA"]
    assert places.tolist() == [0, 1, 0, 1, 2]
    empty, none = distinct_rows(rows.slice(0, 0), ["state"])
    assert (empty.num_rows, len(none)) == (0, 0)
