"""a keep rule's per-change form (:mod:`threetears.core.collections.delta_keep`): ``settle`` and ``kept`` applied
change by change give exactly what ``keep`` gives over the folded rows, and the fold can tell a rule that has no
per-change form at configuration."""

from __future__ import annotations

import random
from collections.abc import Callable, Mapping, Sequence
from typing import Any

import pytest

pa = pytest.importorskip("pyarrow")
pc = pytest.importorskip("pyarrow.compute")

from threetears.core.collections.delta_files import joined_key_texts, key_text_table  # noqa: E402
from threetears.core.collections.delta_keep import (  # noqa: E402
    DeltaKeepRule,
    KeptChange,
    Removed,
    has_per_change_form,
)

_KEY = ("grp", "run", "item")
_SCHEMA = pa.schema([("grp", pa.string()), ("run", pa.int64()), ("item", pa.int64()), ("t", pa.float64())])
_INDEX = pa.schema([("grp", pa.string()), ("run", pa.int64()), ("t", pa.float64())])
#: the toy window: a group keeps the runs at most this many seconds older than its newest
_WINDOW = 30.0
#: seconds between runs: the window keeps a group's newest run and the three before it
_RUN_SECONDS = 10.0


def _runs_of(rows: Any) -> Any:
    """each distinct (group, run) of ``rows``, with its time (one time a run)."""
    if rows.num_rows == 0:
        return _INDEX.empty_table()
    runs = rows.group_by(["grp", "run"]).aggregate([("t", "max")])
    return runs.select(["grp", "run", "t_max"]).rename_columns(["grp", "run", "t"]).cast(_INDEX)


def _within(runs: Any) -> Any:
    """per row of ``runs`` (a group, a run, its time), whether it lies inside its group's window."""
    newest = runs.group_by("grp").aggregate([("t", "max")])
    joined = runs.join(newest, keys="grp")
    return joined, pc.greater_equal(joined.column("t"), pc.subtract(joined.column("t_max"), _WINDOW))


class _Window(DeltaKeepRule):
    """a toy monotone rule, both ways: each group keeps its runs at most :data:`_WINDOW` seconds older than its newest.

    Its index is each held (group, run) with the run's time. A change that only writes renews it from its own rows; one
    that removes rows asks the fold for its groups' held runs back, since only the rows tell whether a run still holds
    any (the index has no count of a run's rows), as reports' settle reads a group back after a delete.
    """

    young_seconds = _WINDOW

    @classmethod
    def keep(cls, rows: Any) -> Any:
        if rows.num_rows == 0:
            return rows
        joined, inside = _within(rows)
        return joined.filter(inside).select(rows.column_names)

    @classmethod
    def index(cls, rows: Any) -> Any:
        return _runs_of(rows)

    @classmethod
    def settle(cls, index: Any, written: Any, removed: Removed, held: Callable[[Any], Any]) -> KeptChange:
        prefixed = pa.array([prefix["grp"] for prefix in removed.prefixes], pa.string())
        removing = pc.unique(pa.concat_arrays([removed.keys.column("grp").combine_chunks(), prefixed]))
        touched = pc.unique(pa.concat_arrays([written.column("grp").combine_chunks(), removing]))
        mine = pc.is_in(index.column("grp"), value_set=touched)
        others = index.filter(pc.invert(mine))
        runs = index.filter(mine)
        back = pc.is_in(runs.column("grp"), value_set=removing)
        asked = runs.filter(back)
        if asked.num_rows:
            # the removing groups' runs, read back as the change leaves them: which still hold a row
            rows = held(pc.unique(asked.column("run")))
            rows = rows.filter(pc.is_in(rows.column("grp"), value_set=removing))
            runs = pa.concat_tables([runs.filter(pc.invert(back)), _runs_of(rows)])
        runs = _runs_of(pa.concat_tables([runs, _runs_of(written)]))
        if runs.num_rows == 0:
            return KeptChange(index=others, let_go=None)
        joined, inside = _within(runs)
        kept = joined.filter(inside).select(["grp", "run", "t"])
        let_go = joined.filter(pc.invert(inside)).select(["grp", "run"])
        return KeptChange(index=pa.concat_tables([others, kept]), let_go=let_go)


class _KeepOnly(DeltaKeepRule):
    """a rule with only its whole-state form."""

    @classmethod
    def keep(cls, rows: Any) -> Any:
        return rows.slice(0, 1)


class _IndexOnly(DeltaKeepRule):
    """a rule with an index but no settle: half a per-change form is none."""

    @classmethod
    def keep(cls, rows: Any) -> Any:
        return rows

    @classmethod
    def index(cls, rows: Any) -> Any:
        return _runs_of(rows)


class _SubWindow(_Window):
    """a subclass of a rule with a per-change form inherits it."""


def _sorted(rows: Any) -> Any:
    return rows.sort_by([(column, "ascending") for column in rows.column_names])


def _rows(grp: str, run: int, items: Sequence[int]) -> Any:
    return pa.table(
        {
            "grp": [grp] * len(items),
            "run": [run] * len(items),
            "item": list(items),
            "t": [run * _RUN_SECONDS] * len(items),
        },
        schema=_SCHEMA,
    )


def _keys_in(rows: Any, keys: Any) -> Any:
    """per row of ``rows``, whether its key is one of ``keys``."""
    if keys.num_rows == 0 or rows.num_rows == 0:
        return pa.array([False] * rows.num_rows, pa.bool_())
    named = joined_key_texts(key_text_table(keys, _KEY), _KEY)
    return pc.is_in(joined_key_texts(key_text_table(rows, _KEY), _KEY), value_set=named)


def _under(rows: Any, prefixes: Sequence[Mapping[str, str]]) -> Any:
    """per row of ``rows``, whether it lies under one of ``prefixes`` (each column compared as text)."""
    under = pa.array([False] * rows.num_rows, pa.bool_())
    for prefix in prefixes:
        within = pa.array([True] * rows.num_rows, pa.bool_())
        for column, value in prefix.items():
            within = pc.and_(within, pc.equal(pc.cast(rows.column(column), pa.string()), value))
        under = pc.or_(under, within)
    return under


def _applied(rows: Any, written: Any, removed: Removed) -> Any:
    """``rows`` with a change applied, as the fold applies it: the prefixes cleared, the deleted keys and the written
    keys out, the written rows in."""
    gone = pc.or_(pc.or_(_under(rows, removed.prefixes), _keys_in(rows, removed.keys)), _keys_in(rows, written))
    return pa.concat_tables([rows.filter(pc.invert(gone)), written])


def _change(draw: random.Random, state: Any, newest: int, adds_only: bool) -> tuple[Any, Removed, int]:
    """a random change of the toy table: new runs, late runs, rewrites, deleted keys and cleared prefixes."""
    groups = ["a", "b", "c", "d"]
    written = []
    for grp in draw.sample(groups, draw.randint(0, 3)):
        roll = draw.random()
        if roll < 0.6:
            newest += draw.randint(1, 3)
            run = newest
        elif roll < 0.8:
            run = max(0, newest - draw.randint(1, 8))  # a late run, maybe older than the window
        else:
            run = newest  # a rewrite of the newest run
        written.append(_rows(grp, run, sorted(draw.sample(range(6), draw.randint(1, 4)))))
    rows = pa.concat_tables(written) if written else _SCHEMA.empty_table()
    keys = _SCHEMA.empty_table().select(list(_KEY))
    prefixes: list[dict[str, str]] = []
    if not adds_only and state.num_rows and draw.random() < 0.5:
        picked = sorted(draw.sample(range(state.num_rows), min(state.num_rows, draw.randint(1, 4))))
        keys = state.take(pa.array(picked, pa.int64())).select(list(_KEY))
        keys = keys.filter(pc.invert(_keys_in(keys, rows)))
        if draw.random() < 0.3:
            keys = pa.concat_tables([keys, _rows("e", 999, [0]).select(list(_KEY))])  # a key the state never held
    if not adds_only and state.num_rows and draw.random() < 0.25:
        at = draw.randrange(state.num_rows)
        grp = state.column("grp")[at].as_py()
        if draw.random() < 0.5:
            prefixes.append({"grp": grp})
        else:
            prefixes.append({"grp": grp, "run": str(state.column("run")[at].as_py())})
    return rows, Removed(keys=keys, prefixes=tuple(prefixes)), newest


class _HeldReader:
    """the fold's ``held``: the state's rows of the runs named, as the change leaves them; it counts each call and its
    runs."""

    def __init__(self, rows: Any) -> None:
        self._rows = rows
        self.asked: list[Any] = []

    def __call__(self, runs: Any) -> Any:
        self.asked.append(runs)
        return self._rows.filter(pc.is_in(self._rows.column("run"), value_set=runs))


def _night(seed: int, changes: int, adds_only: bool) -> None:
    """a night of ``changes`` random changes, each folded both ways and compared, with ``held`` checked."""
    draw = random.Random(seed)
    full = _SCHEMA.empty_table()
    everything = _SCHEMA.empty_table()
    index = _Window.index(full)
    newest = 0
    reads = 0
    for step in range(changes):
        written, removed, newest = _change(draw, full, newest, adds_only)
        candidate = _applied(full, written, removed)
        reader = _HeldReader(candidate)
        settled = _Window.settle(index, written, removed, reader)
        prefixed = pa.array([prefix["grp"] for prefix in removed.prefixes], pa.string())
        removing = pc.unique(pa.concat_arrays([removed.keys.column("grp").combine_chunks(), prefixed]))
        touched = pc.unique(pa.concat_arrays([written.column("grp").combine_chunks(), removing]))
        # held is asked only on a change that removes rows of a group holding runs, once, for that group's runs
        mine = index.filter(pc.is_in(index.column("grp"), value_set=removing))
        assert len(reader.asked) == (1 if mine.num_rows else 0), step
        for runs in reader.asked:
            allowed = index.filter(pc.is_in(index.column("grp"), value_set=touched)).column("run")
            assert pc.all(pc.is_in(runs, value_set=allowed)).as_py(), step
        reads += len(reader.asked)
        folded = _Window.kept(candidate, settled.let_go)
        # the oracle: today's fold, the whole rule over the previous full with the change applied
        assert _sorted(folded).equals(_sorted(_Window.keep(candidate))), step
        assert _sorted(settled.index).equals(_sorted(_Window.index(folded))), step
        if adds_only:
            # a monotone rule over adds alone: the same as the rule over every row ever written
            everything = _applied(everything, written, removed)
            assert _sorted(folded).equals(_sorted(_Window.keep(everything))), step
        full, index = folded, settled.index
    if not adds_only:
        assert reads, "the night removed no held rows: the held path went untested"


@pytest.mark.parametrize("seed", range(6))
def test_per_change_settle_and_kept_equal_keep_over_a_night(seed: int) -> None:
    _night(seed, changes=60, adds_only=False)


@pytest.mark.parametrize("seed", range(3))
def test_per_change_over_adds_equals_keep_of_every_row_written(seed: int) -> None:
    _night(seed, changes=60, adds_only=True)


def test_held_is_asked_only_for_the_changes_groups_runs() -> None:
    full = pa.concat_tables([_rows("a", 1, [0, 1]), _rows("a", 2, [0]), _rows("b", 2, [0]), _rows("c", 7, [0])])
    index = _Window.index(full)
    removed = Removed(keys=_rows("a", 1, [0]).select(list(_KEY)), prefixes=())
    written = _rows("b", 3, [0])
    candidate = _applied(full, written, removed)
    reader = _HeldReader(candidate)
    settled = _Window.settle(index, written, removed, reader)
    assert len(reader.asked) == 1
    assert sorted(reader.asked[0].to_pylist()) == [1, 2]  # group a's held runs, never c's run 7
    assert _sorted(_Window.kept(candidate, settled.let_go)).equals(_sorted(_Window.keep(candidate)))


def test_a_rule_with_no_per_change_form_is_reported() -> None:
    assert has_per_change_form(None)
    assert has_per_change_form(DeltaKeepRule)  # keeps every row: nothing to settle
    assert has_per_change_form(_Window)
    assert has_per_change_form(_SubWindow)
    assert not has_per_change_form(_KeepOnly)
    assert not has_per_change_form(_IndexOnly)
    # its defaults never answer for it: a whole-state rule's index or settle would keep rows its keep drops
    with pytest.raises(TypeError, match="no per-change form"):
        _KeepOnly.index(_rows("a", 1, [0]))
    with pytest.raises(TypeError, match="no per-change form"):
        _IndexOnly.settle(
            _INDEX.empty_table(),
            _SCHEMA.empty_table(),
            Removed(keys=_SCHEMA.empty_table().select(list(_KEY)), prefixes=()),
            _HeldReader(None),
        )


def test_no_index_means_settle_passes_rows_through() -> None:
    rows = pa.concat_tables([_rows("a", 1, [0, 1]), _rows("b", 2, [0])])
    assert DeltaKeepRule.index(rows) is None
    assert DeltaKeepRule.young_seconds is None
    reader = _HeldReader(rows)
    removed = Removed(keys=_rows("a", 1, [0]).select(list(_KEY)), prefixes=({"grp": "b"},))
    settled = DeltaKeepRule.settle(None, _rows("c", 3, [0]), removed, reader)
    assert settled == KeptChange(index=None, let_go=None)
    assert reader.asked == []
    assert DeltaKeepRule.kept(rows, settled.let_go) is rows
    assert DeltaKeepRule.kept(rows, _INDEX.empty_table().select(["grp", "run"])).equals(rows)


def test_kept_drops_the_rows_let_go_names() -> None:
    rows = pa.concat_tables([_rows("a", 1, [0, 1]), _rows("a", 2, [0]), _rows("b", 1, [0])])
    let_go = pa.table({"grp": ["a"], "run": [1]}, schema=pa.schema([("grp", pa.string()), ("run", pa.int64())]))
    assert DeltaKeepRule.kept(rows, let_go).equals(pa.concat_tables([_rows("a", 2, [0]), _rows("b", 1, [0])]))


def test_kept_change_is_immutable() -> None:
    settled = KeptChange(index=None, let_go=None)
    with pytest.raises(AttributeError):
        settled.index = _INDEX.empty_table()  # type: ignore[misc]
