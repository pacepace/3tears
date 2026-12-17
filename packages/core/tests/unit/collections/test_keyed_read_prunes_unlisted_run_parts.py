"""A keyed read of a per-run table searches a part with no run list only for the keys whose run its name's range holds.

**Why** (dev replay, two pods, 2026-12-11): the copy writes no run list on its per-run parts, and the keyed read
searched a list-less part for every asked key of its state, so one 34,001-key forecast update's held read searched
117 parts, then 901 later in the same replay (24 tiers a state x 51 states at the bound), though a new run's keys miss
in every older tier. Night-size shape here: 51 states x 20 copy-written tiers, none carrying a run list, read as a
mapped version passes them (``TableParts.runs``: an empty mapping when no part has a list). Counts, never seconds.
"""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pyarrow as pa  # type: ignore[import-untyped]
import pyarrow.ipc as ipc  # type: ignore[import-untyped]
import pytest

from threetears.core.arrow_keys import KEY_ORDER_MARK
from threetears.core.collections.copy_parts import PartRule, tier_part
from threetears.core.collections.keyed_parts import MisshapenTableError, keyed_rows

_KEY = ("state", "run_id", "candidate_id")
SCHEMA = pa.schema(
    [
        pa.field("state", pa.string()),
        pa.field("run_id", pa.int64()),
        pa.field("candidate_id", pa.int64()),
        pa.field("votes", pa.int64()),
    ]
)
RULE = PartRule("lsf_projections", _KEY, scope_column="state", run_column="run_id")
_STATES = tuple(f"S{n:02d}" for n in range(51))
#: runs a tier, candidates a run
_RUNS_A_TIER = 5
_CANDIDATES = 8


def _rows(state: str, runs: np.ndarray) -> pa.Table:
    """every candidate of each run, in key order, saying so as the copy's writer does."""
    run = np.repeat(runs, _CANDIDATES)
    candidate = np.tile(np.arange(_CANDIDATES, dtype=np.int64), len(runs))
    rows = pa.table(
        {
            "state": pa.array(np.full(len(run), state), pa.string()),
            "run_id": pa.array(run, pa.int64()),
            "candidate_id": pa.array(candidate, pa.int64()),
            "votes": pa.array(run * 100 + candidate, pa.int64()),
        },
        schema=SCHEMA,
    )
    ordered = rows.sort_by([(column, "ascending") for column in _KEY]).combine_chunks()
    return ordered.replace_schema_metadata({KEY_ORDER_MARK: json.dumps(list(_KEY)).encode()})


def _written(path: Path, rows: pa.Table) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with pa.OSFile(str(path), "wb") as sink, ipc.new_file(sink, rows.schema) as writer:
        writer.write_table(rows)
    return path


def _tier_runs(tier: int) -> np.ndarray:
    first = 1000 + tier * _RUNS_A_TIER
    return np.arange(first, first + _RUNS_A_TIER, dtype=np.int64)


def _night(root: Path, tiers: int) -> dict[str, Path]:
    """51 states x ``tiers`` copy-written tiers (unmarked names, as the copy writes them), no run list on any."""
    parts: dict[str, Path] = {}
    for state in _STATES:
        for tier in range(tiers):
            runs = _tier_runs(tier)
            name = tier_part(state, 0 if tier == tiers - 1 else 1, int(runs[0]), int(runs[-1]))
            parts[name] = _written(root / f"{name}.arrow", _rows(state, runs))
    return parts


@pytest.fixture(scope="module")
def night_20(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    return _night(tmp_path_factory.mktemp("night20"), 20)


@pytest.fixture(scope="module")
def night_2(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    return _night(tmp_path_factory.mktemp("night2"), 2)


def _asked(run: int) -> pa.Table:
    """every candidate of ``run`` in every state: a forecast update's keys."""
    return pa.table(
        {
            "state": pa.array(np.repeat(_STATES, _CANDIDATES), pa.string()),
            "run_id": pa.array(np.full(len(_STATES) * _CANDIDATES, run), pa.int64()),
            "candidate_id": pa.array(np.tile(np.arange(_CANDIDATES, dtype=np.int64), len(_STATES)), pa.int64()),
        }
    )


def test_a_new_runs_keys_search_no_part(night_20: dict[str, Path]) -> None:
    newest = int(_tier_runs(19)[-1])
    read = keyed_rows(night_20, RULE, _asked(newest + 1), SCHEMA, runs={})
    assert read.counts.parts_mapped == 0
    assert read.counts.compared == 0
    assert read.absent.num_rows == len(_STATES) * _CANDIDATES
    assert read.rows.num_rows == 0


@pytest.mark.parametrize("tiers", [2, 20])
def test_a_held_runs_keys_search_only_the_parts_whose_range_holds_it(
    tiers: int, night_2: dict[str, Path], night_20: dict[str, Path]
) -> None:
    parts = night_2 if tiers == 2 else night_20
    run = int(_tier_runs(1)[2])
    read = keyed_rows(parts, RULE, _asked(run), SCHEMA, runs={})
    # one tier a state holds the run, whatever the state's tier count
    assert read.counts.parts_mapped == len(_STATES)
    assert read.absent.num_rows == 0
    assert read.rows.num_rows == len(_STATES) * _CANDIDATES
    assert set(read.rows.column("run_id").to_pylist()) == {run}
    assert read.rows.column("votes").to_pylist() == [run * 100 + c for _ in _STATES for c in range(_CANDIDATES)]


def test_a_part_whose_name_carries_no_range_is_refused_never_pruned_to_an_absent_key(tmp_path: Path) -> None:
    # a marked name of a scope over 60 characters drops its range (``tier_part``), so no name range can prune it. The
    # read never answers a key of its scope absent for it: the shape check (``copy_parts.shape_mismatch``, reading
    # tiers by ``tier_of``) does not read such a name as a tier, so the read is refused whole, a held run (2) and an
    # unheld one (99) alike
    scope = "X" * 70
    name = tier_part(scope, 0, 1, 3, origin="c", seq=1, ordinal=0)
    assert "-r-" in name
    parts = {name: _written(tmp_path / f"{name}.arrow", _rows(scope, np.arange(1, 4, dtype=np.int64)))}
    asked = pa.table(
        {
            "state": pa.array([scope, scope], pa.string()),
            "run_id": pa.array([2, 99], pa.int64()),
            "candidate_id": pa.array([5, 0], pa.int64()),
        }
    )
    with pytest.raises(MisshapenTableError, match="not cut by run"):
        keyed_rows(parts, RULE, asked, SCHEMA, runs={})


def _run_list(runs: np.ndarray) -> pa.Table:
    return pa.table(
        {
            "run": pa.array(runs, pa.int64()),
            "rows": pa.array(np.full(len(runs), _CANDIDATES), pa.int64()),
            "at": pa.array(np.zeros(len(runs)), pa.float64()),
        }
    )


def test_parts_carrying_run_lists_are_chosen_by_them_not_their_names(tmp_path: Path) -> None:
    # one part's name range holds runs 1-10, its list only 1-5; the other's range and list hold 6-10
    listed = tier_part("VA", 1, 1, 10, origin="w", seq=1, ordinal=0)
    other = tier_part("VA", 0, 6, 10, origin="w", seq=2, ordinal=0)
    parts = {
        listed: _written(tmp_path / f"{listed}.arrow", _rows("VA", np.arange(1, 6, dtype=np.int64))),
        other: _written(tmp_path / f"{other}.arrow", _rows("VA", np.arange(6, 11, dtype=np.int64))),
    }
    runs = {
        listed: _run_list(np.arange(1, 6, dtype=np.int64)),
        other: _run_list(np.arange(6, 11, dtype=np.int64)),
    }

    def read(run: int) -> tuple[str, ...]:
        asked = pa.table(
            {
                "state": pa.array(["VA"], pa.string()),
                "run_id": pa.array([run], pa.int64()),
                "candidate_id": pa.array([1], pa.int64()),
            }
        )
        found = keyed_rows(parts, RULE, asked, SCHEMA, runs=runs)
        assert found.rows.column("votes").to_pylist() == [run * 100 + 1]
        return found.searched

    assert read(3) == (listed,)
    # inside the first part's name range but not its list: the list rules, so only the other part is searched
    assert read(7) == (other,)


def test_a_key_inside_two_overlapping_ranges_is_searched_in_both_and_found(tmp_path: Path) -> None:
    low = tier_part("VA", 1, 1, 10, origin="w", seq=1, ordinal=0)
    high = tier_part("VA", 1, 5, 15, origin="w", seq=1, ordinal=1)
    parts = {
        low: _written(tmp_path / f"{low}.arrow", _rows("VA", np.array([1, 2, 3, 9, 10], dtype=np.int64))),
        high: _written(tmp_path / f"{high}.arrow", _rows("VA", np.array([5, 6, 7, 15], dtype=np.int64))),
    }
    asked = pa.table(
        {
            "state": pa.array(["VA", "VA", "VA"], pa.string()),
            "run_id": pa.array([7, 9, 15], pa.int64()),
            "candidate_id": pa.array([2, 3, 4], pa.int64()),
        }
    )
    read = keyed_rows(parts, RULE, asked, SCHEMA, runs={})
    # runs 7 and 9 lie in both ranges, 15 in the high one alone: each key searched in each range holding it
    assert read.searched == (low, high)
    assert read.counts.parts_mapped == 2
    assert sorted(read.rows.column("votes").to_pylist()) == [702, 903, 1504]
    assert read.absent.num_rows == 0
