"""A copied table's parts (:mod:`threetears.core.collections.copy_parts`): cut by its declared scope column at every
size (Pace, 2026-11-29), one part with no scope column, a key without the scope column found through its locator, and
all of it in Arrow, never a Python object a row."""

from __future__ import annotations

import tracemalloc
from collections.abc import Callable
from typing import Any

import numpy as np
import pyarrow as pa
import pyarrow.compute as pc
import pytest

from threetears.core.collections.copy_follower import FollowedTable
from threetears.core.collections.copy_parts import (
    TIER_FLOOR_BYTES,
    WHOLE_PART,
    DeclaredTable,
    Locator,
    PartDeclaration,
    PartRule,
    part_rules,
    parts_of_keys,
    tier_of,
    tier_part,
)
from threetears.core.collections.schema_backed import BIGINT_TYPE, STRING_TYPE, Column

_STATES = pa.array(["VA", "NC", "GA", "PA", "AZ"], pa.string())


def _followed(name: str, key: tuple[str, ...], *, scope: str | None = "state") -> FollowedTable:
    columns = (
        Column(name="state", column_type=STRING_TYPE),
        Column(name="office_key", column_type=STRING_TYPE),
        Column(name="candidate_id", column_type=BIGINT_TYPE),
        Column(name="votes", column_type=BIGINT_TYPE),
    )
    return FollowedTable(name=name, key=key, columns=columns, scope=None if scope is None else (scope, f"{scope}:"))


def _rows(count: int, seed: int = 3) -> pa.Table:
    """rows over five states, unsorted, each race (``office_key``) in one state."""
    rng = np.random.default_rng(seed)
    race = rng.integers(0, max(count // 4, 1), count)
    return pa.table(
        {
            "state": _STATES.take(pa.array(race % len(_STATES))),
            "office_key": pc.cast(pa.array(race), pa.string()),
            "candidate_id": pa.array(np.arange(count, dtype=np.int64)),
            "votes": pa.array(rng.integers(0, 1_000, count)),
        }
    )


_SCOPED_KEY = ("state", "office_key", "candidate_id")
_RACE_KEY = ("office_key", "candidate_id")


class TestPartRules:
    def test_a_scoped_table_is_cut_by_its_scope_at_every_size(self) -> None:
        """Flips if a small scoped table is held whole: one state's change then rewrote every state's rows of it."""
        rules = part_rules([_followed("results", _SCOPED_KEY)])
        assert rules["results"] == PartRule("results", _SCOPED_KEY, scope_column="state")
        assert rules["results"].split

    def test_a_table_with_no_scope_column_is_one_part(self) -> None:
        rules = part_rules([_followed("catalog", _SCOPED_KEY, scope=None)])
        assert not rules["catalog"].split

    def test_a_key_without_its_scope_column_needs_a_locator(self) -> None:
        table = [_followed("results", _RACE_KEY)]
        with pytest.raises(ValueError, match="needs a locator"):
            part_rules(table)
        rules = part_rules(table, locators={"results": "office_key"})
        assert rules["results"] == PartRule("results", _RACE_KEY, scope_column="state", locator="office_key")

    def test_a_locator_must_be_a_key_column_of_a_scoped_copied_table(self) -> None:
        with pytest.raises(ValueError, match="not a key column"):
            part_rules([_followed("results", _RACE_KEY)], locators={"results": "votes"})
        with pytest.raises(ValueError, match="declares none"):
            part_rules([_followed("catalog", _RACE_KEY, scope=None)], locators={"catalog": "office_key"})
        with pytest.raises(ValueError, match="not copied"):
            part_rules([_followed("results", _SCOPED_KEY)], locators={"other": "office_key"})

    def test_the_rules_are_read_only(self) -> None:
        rules = part_rules([_followed("results", _SCOPED_KEY)])
        with pytest.raises(TypeError):
            rules["other"] = PartRule("other", ("k",))  # type: ignore[index]


class TestLocator:
    _RULE = PartRule("results", _RACE_KEY, scope_column="state", locator="office_key")

    def test_keys_without_the_scope_find_their_rows_part(self) -> None:
        rows = _rows(1_000)
        locator = Locator().extended(self._RULE, rows)
        keys = rows.select(list(_RACE_KEY))
        assert parts_of_keys(self._RULE, keys, locator).equals(rows["state"].combine_chunks())

    def test_a_locator_value_never_held_has_no_part(self) -> None:
        locator = Locator().extended(self._RULE, _rows(100))
        keys = pa.table({"office_key": pa.array(["no such race"]), "candidate_id": pa.array([1], pa.int64())})
        assert parts_of_keys(self._RULE, keys, locator).to_pylist() == [None]

    def test_a_value_moved_to_another_part_is_found_in_its_newest(self) -> None:
        first = pa.table({"state": ["VA", "NC"], "office_key": ["r1", "r2"], "candidate_id": [1, 2], "votes": [0, 0]})
        moved = pa.table({"state": ["GA"], "office_key": ["r1"], "candidate_id": [1], "votes": [0]})
        locator = Locator().extended(self._RULE, first).extended(self._RULE, moved)
        keys = pa.table({"office_key": ["r1", "r2"], "candidate_id": pa.array([1, 2], pa.int64())})
        assert parts_of_keys(self._RULE, keys, locator).to_pylist() == ["GA", "NC"]
        assert locator.located.num_rows == 2

    def test_rows_naming_one_locator_value_in_two_parts_are_refused(self) -> None:
        rows = pa.table({"state": ["VA", "NC"], "office_key": ["r1", "r1"], "candidate_id": [1, 2], "votes": [0, 0]})
        with pytest.raises(ValueError, match="two state"):
            Locator().extended(self._RULE, rows)

    def test_a_key_holding_its_scope_needs_no_locator(self) -> None:
        rule = PartRule("results", _SCOPED_KEY, scope_column="state")
        rows = _rows(50)
        assert parts_of_keys(rule, rows.select(list(_SCOPED_KEY))).equals(rows["state"].combine_chunks())

    def test_every_key_of_a_whole_table_is_in_its_one_part(self) -> None:
        keys = _rows(5).select(list(_SCOPED_KEY))
        assert parts_of_keys(PartRule("results", _SCOPED_KEY), keys).to_pylist() == [WHOLE_PART] * 5

    def test_a_located_table_without_its_locator_is_refused(self) -> None:
        keys = _rows(5).select(list(_RACE_KEY))
        with pytest.raises(ValueError, match="through its locator"):
            parts_of_keys(self._RULE, keys)


class TestRuns:
    """A per-run table is cut by its scope and its run, in tiers named so a scope's parts sort by their runs."""

    _RUN_KEY = ("state", "run_id", "candidate_id")

    def test_a_per_run_table_is_tiered_from_the_tier_floor_and_a_part_a_state_under_it(self) -> None:
        """Flips if a small per-run table is tiered (a file a state and run: ~1,200 a table on reports' night) or a
        big one is not (Pace, 2026-11-29)."""
        # the test table's integer key column stands in for a run
        table = [_followed("runs", _SCOPED_KEY)]
        runs = {"runs": "candidate_id"}
        rules = part_rules(table, {"runs": TIER_FLOOR_BYTES}, runs=runs)
        assert rules["runs"] == PartRule("runs", _SCOPED_KEY, scope_column="state", run_column="candidate_id")
        small = part_rules(table, {"runs": TIER_FLOOR_BYTES - 1}, runs=runs)["runs"]
        assert small == PartRule("runs", _SCOPED_KEY, scope_column="state")
        assert part_rules(table, runs=runs)["runs"] == small

    def test_a_per_run_table_declaring_its_own_floor_is_tiered_at_it(self) -> None:
        """Flips if a per-run table declaring a floor of its own (``PartDeclaration.floors``) is cut by the copy's
        floor: a small table a change appends a run to is tiered at every size at 0 (Pace, 2026-12-11), and every
        other per-run table keeps the copy's floor."""
        table = [_followed("runs", _SCOPED_KEY), _followed("other", _SCOPED_KEY)]
        runs = {"runs": "candidate_id", "other": "candidate_id"}
        declared = PartDeclaration(tuple(table), runs=runs, floors={"runs": 0})
        rules = declared.rules({"runs": 1, "other": 1})
        assert rules["runs"] == PartRule("runs", _SCOPED_KEY, scope_column="state", run_column="candidate_id")
        assert rules["other"] == PartRule("other", _SCOPED_KEY, scope_column="state")
        assert declared.rules()["runs"].run_column == "candidate_id"
        with pytest.raises(ValueError, match="per-run table"):
            part_rules(table, runs={"runs": "candidate_id"}, floors={"other": 0})
        with pytest.raises(ValueError, match="0 or more"):
            part_rules(table, runs=runs, floors={"runs": -1})

    def test_a_tiered_table_stays_tiered_down_to_half_the_floor(self) -> None:
        table = [_followed("runs", _SCOPED_KEY)]
        runs = {"runs": "candidate_id"}
        held = part_rules(table, {"runs": TIER_FLOOR_BYTES}, runs=runs)
        assert part_rules(table, {"runs": TIER_FLOOR_BYTES // 2}, runs=runs, held=held)["runs"].run_column
        assert part_rules(table, {"runs": TIER_FLOOR_BYTES // 2 - 1}, runs=runs, held=held)["runs"].run_column is None

    def test_a_run_column_needs_a_scope_and_a_key_column(self) -> None:
        with pytest.raises(ValueError, match="cut by its scope"):
            PartRule("runs", self._RUN_KEY, run_column="run_id")
        with pytest.raises(ValueError, match="not a key column"):
            PartRule("runs", ("state", "candidate_id"), scope_column="state", run_column="run_id")
        with pytest.raises(ValueError, match="declares none"):
            part_rules([_followed("runs", _SCOPED_KEY, scope=None)], runs={"runs": "candidate_id"})

    def test_a_tier_names_its_scope_level_and_runs_and_sorts_by_them(self) -> None:
        assert tier_of(tier_part("VA", 1, 5001, 5010)) == ("VA", 1, 5001, 5010)
        assert tier_of("VA") is None
        named = [tier_part("VA", 0, 11, 11), tier_part("VA", 1, 1, 10), tier_part("VA", 0, 12, 12)]
        assert sorted(named) == [tier_part("VA", 1, 1, 10), tier_part("VA", 0, 11, 11), tier_part("VA", 0, 12, 12)]

    def test_a_tier_of_runs_past_twelve_digits_reads_back(self) -> None:
        """Flips if a tier named for a real LSF run id (14 digits) is not read back as a tier: every whole change of a
        per-run table then failed its apply, "a merge takes tiers alone" (replay of 2026-11-03, run 2026-11-27)."""
        run = 17937446339260
        assert tier_of(tier_part("AL", 0, run, run)) == ("AL", 0, run, run)
        assert tier_of(tier_part("AL", 2, run, run + 5)) == ("AL", 2, run, run + 5)


class TestArrowEndToEnd:
    """Arrow's buffers live in its own memory pool, which ``tracemalloc`` does not see; every Python object does (and
    every NumPy buffer). A locator and a lookup over 200k rows allocate a few KB of them (one a part), where
    one object a row would be megabytes."""

    _ROWS = 200_000
    #: well under a byte a row: one Python object a row (a 28-byte int, a 50-byte str) is 5-10 MB here
    _BOUND = 256 << 10

    @staticmethod
    def _python_bytes(run: Callable[[], Any]) -> int:
        tracemalloc.start()
        try:
            run()
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        return peak

    def test_a_locator_and_a_lookup_make_no_python_object_a_key(self) -> None:
        rows = _rows(self._ROWS)
        rule = PartRule("results", _RACE_KEY, scope_column="state", locator="office_key")
        keys = rows.select(list(_RACE_KEY))
        assert self._python_bytes(lambda: Locator().extended(rule, rows)) < self._BOUND
        locator = Locator().extended(rule, rows)
        assert isinstance(locator.located, pa.Table)
        assert self._python_bytes(lambda: parts_of_keys(rule, keys, locator)) < self._BOUND
        assert self._python_bytes(lambda: parts_of_keys(PartRule("results", _RACE_KEY), keys)) < self._BOUND


def test_a_table_kept_across_scopes_is_one_part_with_its_bound_and_takes_no_scope() -> None:
    """Flips if a table kept across scopes (``across_scopes``: a derived table with no scope, at most that many rows)
    loses its bound on the way to its part rule, or is taken with a scope or a bound under one row."""
    columns = (Column(name="model", column_type=STRING_TYPE), Column(name="finished", column_type=BIGINT_TYPE))
    rules = part_rules(
        [
            DeclaredTable("models", ("model",), across_scopes=300),
            FollowedTable(name="finish", key=("model",), columns=columns, across_scopes=200),
        ]
    )
    assert rules["models"] == PartRule("models", ("model",), across_scopes=300)
    assert rules["finish"] == PartRule("finish", ("model",), across_scopes=200)
    assert not rules["models"].split
    with pytest.raises(ValueError, match="declares no scope and a positive row bound"):
        DeclaredTable("models", ("model",), scope=("model", "m:"), across_scopes=300)
    with pytest.raises(ValueError, match="declares no scope and a positive row bound"):
        DeclaredTable("models", ("model",), across_scopes=0)
    with pytest.raises(ValueError, match="one part with no scope column"):
        PartRule("models", ("model",), scope_column="model", across_scopes=300)
