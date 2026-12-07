"""The shared planner of a per-run table's parts (:mod:`threetears.core.collections.run_pieces`, design
``design-copy-writes-only-what-changed.md``, sections 2.3-2.5, order C1).

The contract this pins:

- a run no part's run list names goes to the arrival part, even when its number lies inside a held part's range; only
  the parts naming a held run are probed; a key found goes to its part, a key not found to the arrival part; a run index
  that disagrees with the parts is refused;
- over any sequence of changes, deletes and merges, every key lives in exactly one part, each part's run list is its
  rows' runs, and run ranges may overlap;
- runs are cut oldest first by time into their class's cap, a run never split;
- a part's class comes from its time, its band from its rows (``floor(log4(rows))``), its bucket from its time;
- over a long random sequence of arrivals of mixed sizes, many about 20 rows: small parts per (class, band, bucket)
  never pass 3 after a check, a row is merged at most once out of each (class, band), full parts never merge, and a
  merge never passes its class's cap;
- T10: 1,000 arrivals of 20 rows, and of 3,000 rows, a state: each row copied at most 4 times.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from typing import Any

import numpy as np
import pyarrow as pa
import pytest

from threetears.core.collections.full_pieces import (
    PIECE_ROWS,
    SETTLED_PIECE_BYTES,
    SMALL_PIECES_MERGE_AT,
    YOUNG_PIECE_BYTES,
)
from threetears.core.collections.run_pieces import (
    ARRIVAL,
    INDEX_COLUMNS,
    PART_COLUMNS,
    Merge,
    arrival_cut,
    merges,
    route,
    shapes,
    whole_cut,
)

#: the copy's bytes a row of lsf_projections (27.6 MB / 112,674 rows, run 16's L134934)
_ROW_BYTES = 245
#: lsf_projections' young horizon (120 + 60 minutes) and its County thinning's first tier, a bucket
_YOUNG = 10_800.0
_BUCKET = 3_600.0
#: one pass every 55 s: run 16's 82 applied passes in 75 minutes
_PASS = 55.0
#: the most small parts a (class, band, bucket) holds after a check
_BOUND = SMALL_PIECES_MERGE_AT - 1


def _index(lists: list[list[int]]) -> pa.Table:
    parts = np.concatenate([np.full(len(runs), place, np.int32) for place, runs in enumerate(lists)])
    runs = np.concatenate([np.asarray(runs, np.int64) for runs in lists])
    return pa.table({INDEX_COLUMNS[0]: pa.array(parts, pa.int32()), INDEX_COLUMNS[1]: pa.array(runs, pa.int64())})


def _runs(runs: Any, rows: Any, sizes: Any, times: Any) -> pa.Table:
    return pa.table(
        {
            "run": pa.array(np.asarray(runs, np.int64)),
            "rows": pa.array(np.asarray(rows, np.int64)),
            "bytes": pa.array(np.asarray(sizes, np.int64)),
            "at": pa.array(np.asarray(times, np.float64)),
        }
    )


def _parts(rows: Any, sizes: Any, times: Any) -> pa.Table:
    return pa.table(
        {
            PART_COLUMNS[0]: pa.array(np.asarray(rows, np.int64)),
            PART_COLUMNS[1]: pa.array(np.asarray(sizes, np.int64)),
            PART_COLUMNS[2]: pa.array(np.asarray(times, np.float64)),
        }
    )


class TestRoute:
    def test_a_run_no_list_names_goes_to_the_arrival_part_even_inside_a_held_range(self) -> None:
        # part 0 spans runs 10..50 by range, but holds only 10, 30 and 50: runs 20 and 40 are never held
        index = _index([[10, 30, 50], [60, 70]])
        routed = route(index, pa.array([20, 40, 40, 80], pa.int64()))
        assert routed.held.tolist() == [False, False, False, False]
        assert routed.probe.tolist() == []
        assert routed.places(np.full(4, ARRIVAL)).tolist() == [ARRIVAL] * 4

    def test_only_the_parts_naming_a_held_run_are_probed(self) -> None:
        # run 30 sits in parts 0 and 2 (a run in more than one part); run 70 in part 1; part 3 is not asked
        index = _index([[10, 30], [70], [30, 35], [90]])
        routed = route(index, np.asarray([30, 30, 70, 5], np.int64))
        assert routed.held.tolist() == [True, True, True, False]
        assert routed.probe.tolist() == [0, 1, 2]

    def test_a_key_found_goes_to_its_part_and_one_not_found_to_the_arrival_part(self) -> None:
        routed = route(_index([[10, 30], [70]]), np.asarray([30, 30, 70, 5], np.int64))
        places = routed.places(np.asarray([0, ARRIVAL, 1, ARRIVAL]))
        assert places.tolist() == [0, ARRIVAL, 1, ARRIVAL]
        assert places.dtype == np.int32

    def test_a_key_found_for_a_run_no_list_names_is_refused(self) -> None:
        routed = route(_index([[10, 30]]), np.asarray([30, 40], np.int64))
        with pytest.raises(ValueError, match="no part's run list names"):
            routed.places(np.asarray([ARRIVAL, 0]))

    def test_a_key_found_in_a_part_not_probed_is_refused(self) -> None:
        routed = route(_index([[10, 30], [70]]), np.asarray([30], np.int64))
        with pytest.raises(ValueError, match="not probed"):
            routed.places(np.asarray([1]))

    def test_a_null_run_is_refused(self) -> None:
        with pytest.raises(ValueError, match="null"):
            route(_index([[10]]), pa.array([10, None], pa.int64()))


class TestCuts:
    def test_an_arrival_under_the_caps_is_one_part(self) -> None:
        cut = arrival_cut(_runs([5, 3, 9], [100, 200, 300], [1_000, 2_000, 3_000], [50.0, 40.0, 60.0]), 100.0, _YOUNG)
        assert cut.group.tolist() == [0, 0, 0]
        assert (cut.rows.tolist(), cut.bytes.tolist(), cut.at.tolist()) == ([600], [6_000], [60.0])
        assert (cut.first.tolist(), cut.last.tolist(), cut.young.tolist()) == ([3], [9], [True])

    def test_an_arrival_over_its_cap_is_cut_by_run_never_splitting_one(self) -> None:
        third = YOUNG_PIECE_BYTES // 3
        sizes = [third, third, third, third, 2 * YOUNG_PIECE_BYTES]
        cut = arrival_cut(_runs([1, 2, 3, 4, 5], [10] * 5, sizes, [1.0, 2.0, 3.0, 4.0, 5.0]), 5.0, _YOUNG)
        assert cut.group.tolist() == [0, 0, 0, 1, 2]
        assert cut.bytes.tolist() == [3 * third, third, 2 * YOUNG_PIECE_BYTES]
        assert all(size <= YOUNG_PIECE_BYTES for size in cut.bytes[:2])

    def test_an_arrival_is_judged_against_the_states_newest_time(self) -> None:
        # the change's runs are an old backfill: past the horizon of the state's newest, so settled and its cap
        cut = arrival_cut(_runs([1], [10], [100], [1_000.0]), 1_000.0 + 2 * _YOUNG, _YOUNG)
        assert cut.young.tolist() == [False]

    def test_a_whole_cut_orders_by_time_and_fills_each_class_to_its_cap(self) -> None:
        # runs numbered out of time order; four old ones (settled) and three young ones
        half_settled = SETTLED_PIECE_BYTES // 2
        half_young = YOUNG_PIECE_BYTES // 2
        runs = [7, 1, 2, 3, 4, 5, 6]
        times = [0.0, 10.0, 20.0, 30.0, 50_000.0, 50_010.0, 50_020.0]
        sizes = [half_settled, half_settled, half_settled, half_settled, half_young, half_young, half_young]
        cut = whole_cut(_runs(runs, [100] * 7, sizes, times), _YOUNG)
        assert cut.group.tolist() == [0, 0, 1, 1, 2, 2, 3]
        assert cut.young.tolist() == [False, False, True, True]
        assert (cut.first.tolist(), cut.last.tolist()) == ([1, 2, 4, 6], [7, 3, 5, 6])
        assert cut.rows.tolist() == [200, 200, 200, 100]

    def test_a_whole_cut_caps_rows(self) -> None:
        cut = whole_cut(_runs([1, 2, 3], [PIECE_ROWS // 2, PIECE_ROWS // 2, 1], [10, 10, 10], [1.0, 2.0, 3.0]), None)
        assert cut.group.tolist() == [0, 0, 1]
        assert cut.young.tolist() == [False, True]

    def test_a_run_given_twice_is_refused(self) -> None:
        with pytest.raises(ValueError, match="twice"):
            whole_cut(_runs([1, 1], [1, 1], [1, 1], [1.0, 2.0]), None)

    def test_no_runs_cut_to_no_part(self) -> None:
        cut = whole_cut(_runs([], [], [], []), _YOUNG)
        assert len(cut.group) == 0 and len(cut.rows) == 0


class TestShapes:
    def test_class_band_bucket_and_fullness(self) -> None:
        newest = 100_000.0
        rows = [3, 4, 15, 16, 4_096, PIECE_ROWS // 2, 10]
        sizes = [1, 1, 1, 1, 1, 1, YOUNG_PIECE_BYTES // 2]
        times = [newest, newest - 3_000, newest - _YOUNG + 1, newest - _YOUNG, newest, newest, newest]
        shaped = shapes(_parts(rows, sizes, times), _YOUNG, _BUCKET).to_pydict()
        assert shaped["young"] == [True, True, True, False, True, True, True]
        assert shaped["band"] == [0, 1, 1, 2, 6, 8, 1]
        assert shaped["full"] == [False, False, False, False, False, True, True]
        young_buckets = [int(np.floor(at / _BUCKET)) for at in times]
        assert shaped["bucket"] == [*young_buckets[:3], 0, *young_buckets[4:]]

    def test_a_settled_part_is_full_only_at_half_the_settled_cap(self) -> None:
        sizes = [YOUNG_PIECE_BYTES // 2, SETTLED_PIECE_BYTES // 2, 1]
        shaped = shapes(_parts([10, 10, 10], sizes, [0.0, 0.0, 1e9]), _YOUNG, None).to_pydict()
        assert shaped["young"] == [False, False, True]
        assert shaped["full"] == [False, True, False]
        assert shaped["bucket"] == [0, 0, 0]

    def test_with_no_horizon_only_the_newest_part_is_young(self) -> None:
        shaped = shapes(_parts([1, 1, 1], [1, 1, 1], [5.0, 9.0, 9.0]), None, None).to_pydict()
        assert shaped["young"] == [False, True, True]


class TestMerges:
    def test_three_small_parts_of_a_band_do_not_merge(self) -> None:
        assert merges(_parts([20, 20, 20], [4_900] * 3, [1.0, 2.0, 3.0]), _YOUNG, _BUCKET) == ()

    def test_four_merge_oldest_first_and_climb_a_band(self) -> None:
        # five band-2 parts, given out of time order: the oldest four merge, the newest waits
        times = [5.0, 1.0, 4.0, 2.0, 3.0]
        found = merges(_parts([20] * 5, [4_900] * 5, times), _YOUNG, _BUCKET)
        assert found == (Merge(parts=(1, 3, 4, 2), young=True, band=2, rows=80, bytes=19_600, at=4.0),)
        assert shapes(_parts([80], [1], [0.0]), _YOUNG, None).column("band").to_pylist() == [3]

    def test_full_parts_never_merge(self) -> None:
        full = YOUNG_PIECE_BYTES // 2
        assert merges(_parts([20] * 4, [full, 10, 10, 10], [1.0, 2.0, 3.0, 4.0]), _YOUNG, None) == ()

    def test_young_parts_merge_only_inside_one_bucket(self) -> None:
        times = [10.0, 20.0, 30.0, _BUCKET + 10.0, _BUCKET + 20.0, _BUCKET + 30.0]
        assert merges(_parts([20] * 6, [100] * 6, times), _YOUNG, _BUCKET) == ()
        assert len(merges(_parts([20] * 6, [100] * 6, times), _YOUNG, None)) == 1

    def test_settled_parts_merge_across_buckets(self) -> None:
        times = [10.0, _BUCKET + 10.0, 2 * _BUCKET + 10.0, 3 * _BUCKET + 10.0, 10 * _YOUNG]
        found = merges(_parts([20] * 5, [100] * 5, times), _YOUNG, _BUCKET)
        assert [(one.parts, one.young) for one in found] == [((0, 1, 2, 3), False)]

    def test_a_binding_cap_takes_fewer_and_the_merge_is_full(self) -> None:
        # each under half the young cap, so two fit, three do not; rows are band 7 (16,384-65,535). The two left are
        # under 4 and wait
        size = YOUNG_PIECE_BYTES // 2 - 1
        found = merges(_parts([17_000] * 4, [size] * 4, [1.0, 2.0, 3.0, 4.0]), _YOUNG, None)
        assert [one.parts for one in found] == [(0, 1)]
        assert found[0].bytes <= YOUNG_PIECE_BYTES and found[0].bytes * 2 >= YOUNG_PIECE_BYTES

    def test_a_band_of_eight_gives_two_merges(self) -> None:
        found = merges(_parts([20] * 8, [100] * 8, [float(at) for at in range(8)]), _YOUNG, None)
        assert [one.parts for one in found] == [(0, 1, 2, 3), (4, 5, 6, 7)]

    def test_no_parts_no_merges(self) -> None:
        assert merges(_parts([], [], []), _YOUNG, _BUCKET) == ()


@dataclass
class _Stack:
    """the test's oracle of one state's small and full parts under arrivals and merges: per part its rows, bytes,
    newest time, and per row the band it was last merged out of in each class (-1: never)."""

    rows: list[int] = field(default_factory=list)
    sizes: list[int] = field(default_factory=list)
    times: list[float] = field(default_factory=list)
    out_young: list[Any] = field(default_factory=list)
    out_settled: list[Any] = field(default_factory=list)
    copies: list[Any] = field(default_factory=list)
    merged_rows: int = 0

    def table(self) -> pa.Table:
        return _parts(self.rows, self.sizes, self.times)

    def arrive(self, rows: int, at: float) -> None:
        self.rows.append(rows)
        self.sizes.append(rows * _ROW_BYTES)
        self.times.append(at)
        self.out_young.append(np.full(rows, -1, np.int64))
        self.out_settled.append(np.full(rows, -1, np.int64))
        self.copies.append(np.zeros(rows, np.int64))

    def check(self, young_seconds: float | None, bucket_seconds: float | None) -> None:
        """merge until no merge is due, as the lane asks again after each swap, holding each merge to the rule."""
        while found := merges(self.table(), young_seconds, bucket_seconds):
            shaped = shapes(self.table(), young_seconds, bucket_seconds).to_pydict()
            taken: set[int] = set()
            for one in found:
                assert len(one.parts) >= 2
                assert not taken.intersection(one.parts)
                taken.update(one.parts)
                assert not any(shaped["full"][place] for place in one.parts), "a full part merged"
                assert {shaped["band"][place] for place in one.parts} == {one.band}
                assert {shaped["young"][place] for place in one.parts} == {one.young}
                cap = YOUNG_PIECE_BYTES if one.young else SETTLED_PIECE_BYTES
                assert one.bytes <= cap and one.rows <= PIECE_ROWS, "a merge passed its class's cap"
                assert one.rows == sum(self.rows[place] for place in one.parts)
                merged_band = shapes(_parts([one.rows], [one.bytes], [0.0]), None, None).column("band")[0].as_py()
                full = one.bytes * 2 >= cap or one.rows * 2 >= PIECE_ROWS
                assert merged_band > one.band or full, "a merge neither climbed a band nor made a full part"
                outs = self.out_young if one.young else self.out_settled
                for place in one.parts:
                    assert bool((outs[place] < one.band).all()), "a row merged twice out of one (class, band)"
                    outs[place] = np.full(len(outs[place]), one.band, np.int64)
            for one in found:
                places = list(one.parts)
                self.rows.append(one.rows)
                self.sizes.append(one.bytes)
                self.times.append(one.at)
                self.out_young.append(np.concatenate([self.out_young[place] for place in places]))
                self.out_settled.append(np.concatenate([self.out_settled[place] for place in places]))
                self.copies.append(np.concatenate([self.copies[place] for place in places]) + 1)
                self.merged_rows += one.rows
            kept = [place for place in range(len(self.rows) - len(found)) if place not in taken]
            kept.extend(range(len(self.rows) - len(found), len(self.rows)))
            for name in ("rows", "sizes", "times", "out_young", "out_settled", "copies"):
                values = getattr(self, name)
                setattr(self, name, [values[place] for place in kept])

    def most_small(self, young_seconds: float | None, bucket_seconds: float | None) -> int:
        shaped = shapes(self.table(), young_seconds, bucket_seconds).to_pydict()
        counts = Counter(
            (young, band, bucket)
            for young, full, band, bucket in zip(
                shaped["young"], shaped["full"], shaped["band"], shaped["bucket"], strict=True
            )
            if not full
        )
        return max(counts.values(), default=0)

    def most_copies(self) -> int:
        return max(int(copies.max()) for copies in self.copies if len(copies))


class TestBandRule:
    @pytest.mark.parametrize("bucket_seconds", [_BUCKET, None])
    def test_mixed_arrivals_hold_the_band_bound(self, bucket_seconds: float | None) -> None:
        # many tiny arrivals (about 20 rows), some mid-sized, a few large; passes at uneven times
        draw = np.random.default_rng(20261207)
        stack = _Stack()
        at = 0.0
        for _ in range(1_500):
            kind = draw.random()
            rows = (
                int(draw.integers(15, 26))
                if kind < 0.7
                else int(draw.integers(200, 5_000))
                if kind < 0.95
                else int(draw.integers(5_000, 60_000))
            )
            at += float(draw.uniform(5.0, 120.0))
            stack.arrive(rows, at)
            stack.check(_YOUNG, bucket_seconds)
            assert stack.most_small(_YOUNG, bucket_seconds) <= _BOUND

    @pytest.mark.parametrize(("arrival", "most"), [(20, 4), (3_000, 4)])
    def test_t10_a_row_is_copied_at_most_four_times(self, arrival: int, most: int) -> None:
        # T10: 1,000 arrivals a state at run 16's pass rate, lsf_projections' horizon and bucket. Measured on this
        # commit: 20 rows copy a row at most 4 times (3.7 on average), 3,000 rows at most 3 (2.7). A band floor of
        # 4,096 rows (the design's sketch) copies a 20-row arrival's rows up to 30 times (14.7 on average), and its
        # merges inside band 0 climb no band
        stack = _Stack()
        for step in range(1_000):
            stack.arrive(arrival, step * _PASS)
            stack.check(_YOUNG, _BUCKET)
            assert stack.most_small(_YOUNG, _BUCKET) <= _BOUND
        assert stack.most_copies() <= most
        assert stack.merged_rows <= most * 1_000 * arrival


@dataclass
class _Keys:
    """the test's oracle of one state's parts by key: each part's keys (run, id) as two NumPy arrays."""

    runs: list[Any] = field(default_factory=list)
    ids: list[Any] = field(default_factory=list)

    def index(self) -> pa.Table:
        return _index([np.unique(runs).tolist() for runs in self.runs]) if self.runs else _index([[]])

    def found(self, runs: Any, ids: Any, probe: Any) -> Any:
        """each key's part among the probed ones, or ARRIVAL: a test-only look at the probed parts' keys."""
        places = np.full(len(runs), ARRIVAL, np.int64)
        for place in probe.tolist():
            hit = np.isin(runs * 1_000_000 + ids, self.runs[place] * 1_000_000 + self.ids[place])
            assert not bool((hit & (places != ARRIVAL)).any()), "a key found in two parts"
            places[hit] = place
        return places


class TestEveryKeyInOnePart:
    def test_random_changes_deletes_and_merges_keep_every_key_in_exactly_one_part(self) -> None:
        draw = np.random.default_rng(7)
        state = _Keys()
        overlapped = False
        next_id = 0
        for step in range(400):
            held = np.unique(np.concatenate(state.runs)) if state.runs else np.zeros(0, np.int64)
            # a change: some never-held runs, numbered anywhere (inside held ranges too), some held runs
            fresh = draw.choice(np.setdiff1d(np.arange(1, 2_000), held), size=int(draw.integers(1, 4)), replace=False)
            asked = draw.choice(held, size=min(len(held), int(draw.integers(0, 3))), replace=False)
            runs_list, ids_list = [], []
            for run in [*fresh.tolist(), *asked.tolist()]:
                count = int(draw.integers(5, 40))
                new_ids = np.arange(next_id, next_id + count)
                next_id += count
                old = np.concatenate(
                    [ids[runs == run] for runs, ids in zip(state.runs, state.ids, strict=True)] or [np.zeros(0)]
                ).astype(np.int64)
                again = draw.choice(old, size=min(len(old), count // 2), replace=False) if len(old) else old
                runs_list.append(np.full(count + len(again), run, np.int64))
                ids_list.append(np.concatenate([new_ids, again]))
            runs = np.concatenate(runs_list)
            ids = np.concatenate(ids_list)
            deleting = step % 5 == 4 and bool(state.runs)
            routed = route(state.index(), runs)
            # no held part is opened for a never-held run
            assert not bool(routed.held[np.isin(runs, fresh)].any())
            places = routed.places(state.found(runs, ids, routed.probe))
            arrival = places == ARRIVAL
            if deleting:
                # the change's keys of held runs are deleted: only parts holding one are rewritten
                for place in np.unique(places[~arrival]).tolist():
                    gone = np.isin(
                        state.runs[place] * 1_000_000 + state.ids[place],
                        runs[places == place] * 1_000_000 + ids[places == place],
                    )
                    state.runs[place], state.ids[place] = state.runs[place][~gone], state.ids[place][~gone]
                arrival = arrival & np.isin(runs, fresh)
            # a found key's row replaces the held row in its part (same key): the part's keys are unchanged
            if arrival.any():
                state.runs.append(runs[arrival])
                state.ids.append(ids[arrival])
            emptied = [place for place, keys in enumerate(state.runs) if not len(keys)]
            state.runs = [keys for place, keys in enumerate(state.runs) if place not in emptied]
            state.ids = [keys for place, keys in enumerate(state.ids) if place not in emptied]
            # merges by the band rule: the merged part holds its inputs' keys, its run list their union
            times = [float(step - place) for place in range(len(state.runs))][::-1]
            sizes = [len(keys) * _ROW_BYTES for keys in state.runs]
            found = merges(_parts([len(keys) for keys in state.runs], sizes, times), None, None)
            taken = {place for one in found for place in one.parts}
            merged_runs = [np.concatenate([state.runs[place] for place in one.parts]) for one in found]
            merged_ids = [np.concatenate([state.ids[place] for place in one.parts]) for one in found]
            state.runs = [keys for place, keys in enumerate(state.runs) if place not in taken] + merged_runs
            state.ids = [keys for place, keys in enumerate(state.ids) if place not in taken] + merged_ids
            # every key in exactly one part; each part's run list is its rows' runs (the index is built from them)
            codes = np.concatenate([runs * 1_000_000 + ids for runs, ids in zip(state.runs, state.ids, strict=True)])
            assert len(np.unique(codes)) == len(codes), "a key lives in two parts"
            ranges = sorted((int(keys.min()), int(keys.max())) for keys in state.runs)
            overlapped = overlapped or any(low[1] >= high[0] for low, high in zip(ranges, ranges[1:], strict=False))
        assert overlapped, "the sequence never made two parts' run ranges overlap"
