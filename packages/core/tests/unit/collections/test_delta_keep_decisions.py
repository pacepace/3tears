"""a keep rule's decisions-record contract (:mod:`threetears.core.collections.delta_keep`): the base keeps no record
and refuses to decide, a rule of a higher version names its runs and decides them, and a rebuild's prefixes name each
kept run once."""

from __future__ import annotations

from typing import Any, ClassVar

import pytest

pa = pytest.importorskip("pyarrow")
pc = pytest.importorskip("pyarrow.compute")

from threetears.core.collections.delta_keep import DeltaKeepRule, has_records  # noqa: E402


class _Recorded(DeltaKeepRule):
    """a rule of version 1 that keeps a decisions record and overrides nothing but its version."""

    version: ClassVar[int] = 1


def _kept(run_ids: list[int]) -> Any:
    """one state's kept decisions, only the columns the base's prefixes read."""
    return pa.table({"run_id": pa.array(run_ids, pa.int64()), "kept": pa.array([True] * len(run_ids), pa.bool_())})


def test_base_rule_has_no_record() -> None:
    """Flips if the base rule claims a record, or decides runs at version 0 rather than refusing."""
    assert DeltaKeepRule.version == 0
    assert DeltaKeepRule.run_columns == ()
    assert not has_records(None)
    assert not has_records(DeltaKeepRule)
    with pytest.raises(TypeError, match="version is 0"):
        DeltaKeepRule.runs_of("lsf_feed_race", pa.table({"run_id": pa.array([1], pa.int64())}))
    with pytest.raises(TypeError, match="version is 0"):
        DeltaKeepRule.decide(pa.table({"run_id": pa.array([1], pa.int64())}))
    with pytest.raises(TypeError, match="version is 0"):
        DeltaKeepRule.kept_prefixes(_kept([1]))


def test_a_rule_of_a_higher_version_has_records_and_must_say_how_it_decides() -> None:
    """Flips if a rule raised to version 1 reads as keeping no record, or silently decides with the base's form."""
    assert has_records(_Recorded)
    with pytest.raises(TypeError, match="name its runs"):
        _Recorded.runs_of("lsf_feed_race", pa.table({"run_id": pa.array([1], pa.int64())}))
    with pytest.raises(TypeError, match="decide its runs"):
        _Recorded.decide(pa.table({"run_id": pa.array([1], pa.int64())}))


def test_base_kept_prefixes_name_each_kept_run_once_by_its_run_id() -> None:
    """Flips if the base's prefixes repeat a run, or name anything past the run (the whole run is read)."""
    prefixes = _Recorded.kept_prefixes(_kept([7, 3, 7, 9]))
    assert prefixes.column_names == ["run_id"]
    assert prefixes.schema.field("run_id").type == pa.int64()
    assert sorted(prefixes.column("run_id").to_pylist()) == [3, 7, 9]
