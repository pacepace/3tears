"""What the apply worker hands back to a product's settle (:mod:`threetears.core.collections.shared_copy`): the hooks'
named counts of their own work, added to the serving process's ``shared_copy_hook_counts_total`` (the hooks run in a
worker process, whose metrics no dashboard reads); and the rows a change's writes replaced, as the copy held them
before it (``AppliedTables.replaced_rows``), taken from the rows the splice already found, at the change's cost.

Each event the replaced rows meet has its case here: an ordinary write, a write over held rows, a delete, a write and
a delete in one change, a whole replace and a start, a written row turned away as older, a located key moved to
another scope's part, a part rewritten by its join and a table cut afresh, and the change-cost bound at two held
sizes."""

from __future__ import annotations

import math
import os
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import numpy as np
import pyarrow as pa
import pyarrow.compute as pc
import pytest
from prometheus_client import REGISTRY

from packages.core.tests.unit.collections import copy_hooks
from threetears.core.collections.copy_parts import WHOLE_PART, PartRule
from threetears.core.collections.shared_copy import (
    KEYS,
    ROWS,
    ChangePage,
    SharedCopyBackend,
    held_parts,
)
from threetears.core.shared_arrow import Parts, SharedArrowStore, read_version

_SCHEMA = copy_hooks.HEARD_SCHEMA
_PLAIN = pa.schema([pa.field("scope", pa.string()), pa.field("item", pa.int64()), pa.field("n", pa.int64())])
_BY_SCOPE = PartRule("items", ("scope", "item"), scope_column="scope")
_BY_ITEM = PartRule("items", ("item",), scope_column="scope", locator="item")
_METRIC = "shared_copy_hook_counts_total"
#: the most named counts a job hands back (``shared_copy._MOST_HOOK_COUNTS``)
_MOST_COUNTS = 32


@pytest.fixture
def store(tmp_path: Path) -> SharedArrowStore:
    return SharedArrowStore(tmp_path / "shm", max_bytes=1 << 30)


async def _backend(
    store: SharedArrowStore, schema: pa.Schema = _SCHEMA, rule: PartRule = _BY_SCOPE, **kwargs: Any
) -> SharedCopyBackend:
    """``items`` and the tables :class:`copy_hooks.HeardReplaced` derives, under those hooks unless told others."""
    tables = {
        "items": (schema, rule),
        copy_hooks.HEARD_OVER: (_SCHEMA, PartRule(copy_hooks.HEARD_OVER, ("scope", "item"))),
        copy_hooks.HEARD_GONE: (copy_hooks.HEARD_GONE_SCHEMA, PartRule(copy_hooks.HEARD_GONE, ("scope", "item"))),
    }
    kwargs.setdefault("hooks", copy_hooks.HeardReplaced())
    kwargs.setdefault("pack_below", 0)
    return SharedCopyBackend(
        store,
        {name: table_schema for name, (table_schema, _) in tables.items()},
        {name: table_rule for name, (_, table_rule) in tables.items()},
        preload=(copy_hooks.__name__,),
        **kwargs,
    )


def _rows(scope: str, items: Sequence[int], ns: Sequence[int], epochs: Sequence[int | None] | None = None) -> pa.Table:
    return pa.table(
        {
            "scope": pa.array([scope] * len(items), pa.string()),
            "item": pa.array(items, pa.int64()),
            "n": pa.array(ns, pa.int64()),
            "epoch": pa.array([20] * len(items) if epochs is None else epochs, pa.int64()),
        },
        schema=_SCHEMA,
    )


def _held_rows() -> pa.Table:
    """P00 items 0..9 and P01 items 100..104, each item's ``n`` its own, at epoch 20 (item 8 with none)."""
    return pa.concat_tables(
        [
            _rows("P00", list(range(10)), list(range(10)), [20] * 8 + [None, 20]),
            _rows("P01", list(range(100, 105)), list(range(100, 105))),
        ]
    )


def _version_rows(store: SharedArrowStore, table: str, schema: pa.Schema) -> pa.Table:
    current = store.current
    assert current is not None
    with read_version(store.root, current.name) as mapped:
        rows = mapped.tables.get(table, schema.empty_table())
        return pa.table({name: rows[name].combine_chunks() for name in schema.names}, schema=schema)


def _over(store: SharedArrowStore) -> pa.Table:
    """the rows the last change's writes replaced, as the hooks heard them, in key order."""
    return _version_rows(store, copy_hooks.HEARD_OVER, _SCHEMA).sort_by([("scope", "ascending"), ("item", "ascending")])


def _gone(store: SharedArrowStore) -> set[tuple[str, int]]:
    rows = _version_rows(store, copy_hooks.HEARD_GONE, copy_hooks.HEARD_GONE_SCHEMA)
    return set(zip(rows["scope"].to_pylist(), rows["item"].to_pylist(), strict=True))


def _held_of(items: Sequence[tuple[str, int]]) -> pa.Table:
    """the held rows (:func:`_held_rows`) of ``items``, in key order: what the change wrote over."""
    held = _held_rows()
    wanted = pa.table({"scope": [scope for scope, _ in items], "item": [item for _, item in items]})
    joined = held.join(wanted, keys=["scope", "item"], join_type="inner")
    return joined.select(_SCHEMA.names).cast(_SCHEMA).sort_by([("scope", "ascending"), ("item", "ascending")])


def _count(name: str) -> float:
    return REGISTRY.get_sample_value(_METRIC, {"name": name}) or 0.0


def _every_count() -> float:
    """the sum of every name's count (no name is created by reading it)."""
    total = 0.0
    for metric in REGISTRY.collect():
        for sample in metric.samples:
            if sample.name == _METRIC:
                total += sample.value
    return total


class TestHookCounts:
    """``DerivedPages.counts``: named ints a hook hands back from the apply worker, added in the serving process."""

    async def test_a_count_made_in_the_worker_shows_in_the_serving_process_metric(
        self, store: SharedArrowStore
    ) -> None:
        """Flips if the hooks' counts stay in the apply worker (no way back but the job's own cost): a change of 5 rows,
        3 of them over held rows, adds 5, 3 and 1 to the serving process's counter by the hooks' names."""
        backend = await _backend(store)
        try:
            await backend.apply([ChangePage(ROWS, "items", _held_rows())], whole={"items"})
            before = {name: _count(name) for name in ("heard_rows", "heard_over_rows", "heard_changes")}
            change = _rows("P00", [1, 2, 3, 50, 51], [-1, -2, -3, -50, -51])
            applied = await backend.apply([ChangePage(ROWS, "items", change)])
            assert applied.worker != os.getpid()
            after = {name: _count(name) - before[name] for name in before}
            assert after == {"heard_rows": 5.0, "heard_over_rows": 3.0, "heard_changes": 1.0}
        finally:
            await backend.close()

    async def test_a_whole_settles_counts_are_added_too(self, store: SharedArrowStore) -> None:
        """Flips if a whole settle's ``derive_whole`` counts are dropped: they are added once it publishes."""
        backend = await _backend(store, hooks=copy_hooks.CountsOnly((("whole_settle_runs", 7),)))
        try:
            backend.defer_hooks_until_whole()
            await backend.apply([ChangePage(ROWS, "items", _held_rows())], whole={"items"})
            before = _count("whole_settle_runs")
            assert await backend.settle_whole() is not None
            assert _count("whole_settle_runs") - before == 7.0
        finally:
            await backend.close()

    async def test_hooks_that_hand_back_no_counts_add_nothing(self, store: SharedArrowStore) -> None:
        """Flips if a hook written before counts existed (a plain ``DerivedPages``, a plain sequence of pages) adds
        any count: the field defaults to none, so an older product's hooks run unchanged."""
        heard = SharedCopyBackend(
            store,
            {
                "items": _SCHEMA,
                copy_hooks.HEARD: copy_hooks.HEARD_SCHEMA,
                copy_hooks.HEARD_TOUCHED: copy_hooks.HEARD_TOUCHED_SCHEMA,
                copy_hooks.HEARD_GONE: copy_hooks.HEARD_GONE_SCHEMA,
            },
            {
                "items": _BY_SCOPE,
                copy_hooks.HEARD: PartRule(copy_hooks.HEARD, ("scope", "item")),
                copy_hooks.HEARD_TOUCHED: PartRule(copy_hooks.HEARD_TOUCHED, ("scope",)),
                copy_hooks.HEARD_GONE: PartRule(copy_hooks.HEARD_GONE, ("scope", "item")),
            },
            hooks=copy_hooks.HeardRows(),
            preload=(copy_hooks.__name__,),
            pack_below=0,
        )
        try:
            before = _every_count()
            await heard.apply([ChangePage(ROWS, "items", _held_rows())], whole={"items"})
            await heard.apply([ChangePage(ROWS, "items", _rows("P00", [1], [-1]))])
            assert _every_count() == before
        finally:
            await heard.close()

    @pytest.mark.parametrize(
        ("counts", "said"),
        [
            (tuple((f"c{at}", 1) for at in range(_MOST_COUNTS + 1)), "past"),
            ((("rows", -1),), "non-negative"),
            ((("", 1),), "non-empty"),
        ],
        ids=["too-many", "negative", "no-name"],
    )
    async def test_counts_past_the_bound_or_not_counts_are_refused(
        self, store: SharedArrowStore, counts: tuple[tuple[str, int], ...], said: str
    ) -> None:
        """Flips if a hook may hand back a count a row (past 32 names), a negative count or a
        nameless one: the change is refused in the worker, loudly, and nothing is added."""
        backend = await _backend(store, hooks=copy_hooks.CountsOnly(counts))
        try:
            before = _every_count()
            with pytest.raises(ValueError, match=said):
                await backend.apply([ChangePage(ROWS, "items", _held_rows())])
            assert _every_count() == before
        finally:
            await backend.close()


class TestReplacedRows:
    """``AppliedTables.replaced_rows``: the held rows of the keys a change wrote, as the copy held them before it."""

    async def test_a_start_and_a_whole_replace_name_none(self, store: SharedArrowStore) -> None:
        """Flips if a first change (nothing held) or a whole replace (read whole by :meth:`AppliedTables.table`) hands
        back rows: neither wrote over a held row by key."""
        backend = await _backend(store)
        try:
            await backend.apply([ChangePage(ROWS, "items", _held_rows())])
            assert _over(store).num_rows == 0
            await backend.apply([ChangePage(ROWS, "items", _held_rows())], whole={"items"})
            assert _over(store).num_rows == 0
        finally:
            await backend.close()

    async def test_an_ordinary_write_of_new_keys_names_none(self, store: SharedArrowStore) -> None:
        """Flips if a key the copy did not hold is handed back as written over."""
        backend = await _backend(store)
        try:
            await backend.apply([ChangePage(ROWS, "items", _held_rows())], whole={"items"})
            await backend.apply([ChangePage(ROWS, "items", _rows("P00", [50, 51], [-50, -51]))])
            assert _over(store).num_rows == 0
        finally:
            await backend.close()

    async def test_a_write_over_held_rows_hands_back_each_held_row_as_it_was(self, store: SharedArrowStore) -> None:
        """Flips if the rows handed back are the written rows, miss one, or carry a new key: two scopes' held rows
        written again beside a new key hand back exactly the held rows, every column as held."""
        backend = await _backend(store)
        try:
            await backend.apply([ChangePage(ROWS, "items", _held_rows())], whole={"items"})
            change = pa.concat_tables([_rows("P00", [1, 8, 50], [-1, -8, -50]), _rows("P01", [103], [-103])])
            await backend.apply([ChangePage(ROWS, "items", change)])
            assert _over(store).equals(_held_of([("P00", 1), ("P00", 8), ("P01", 103)]))
            assert _gone(store) == set()
        finally:
            await backend.close()

    async def test_a_delete_names_none(self, store: SharedArrowStore) -> None:
        """Flips if a deleted key's row is handed back as written over: it is a deleted row alone."""
        backend = await _backend(store)
        try:
            await backend.apply([ChangePage(ROWS, "items", _held_rows())], whole={"items"})
            keys = _rows("P00", [2, 3], [0, 0]).select(["scope", "item"])
            await backend.apply([ChangePage(KEYS, "items", keys)])
            assert _over(store).num_rows == 0
            assert _gone(store) == {("P00", 2), ("P00", 3)}
        finally:
            await backend.close()

    async def test_a_write_and_a_delete_in_one_change_are_told_apart_by_each_keys_last_page(
        self, store: SharedArrowStore
    ) -> None:
        """Flips if a key written then deleted in one change is handed back as written over, or one deleted then
        written is handed back as deleted: item 1 written, 2 written then deleted, 3 deleted then written, 4 deleted."""
        backend = await _backend(store)
        try:
            await backend.apply([ChangePage(ROWS, "items", _held_rows())], whole={"items"})
            pages = [
                ChangePage(ROWS, "items", _rows("P00", [1, 2], [-1, -2])),
                ChangePage(KEYS, "items", _rows("P00", [2, 3, 4], [0, 0, 0]).select(["scope", "item"])),
                ChangePage(ROWS, "items", _rows("P00", [3], [-3])),
            ]
            await backend.apply(pages)
            assert _over(store).equals(_held_of([("P00", 1), ("P00", 3)]))
            assert _gone(store) == {("P00", 2), ("P00", 4)}
            held = _version_rows(store, "items", _SCHEMA)
            p00 = held.filter(pc.equal(held["scope"], "P00"))
            assert sorted(zip(p00["item"].to_pylist(), p00["n"].to_pylist(), strict=True))[:4] == [
                (0, 0),
                (1, -1),
                (3, -3),
                (5, 5),
            ]
        finally:
            await backend.close()

    async def test_a_located_key_moved_to_another_scope_hands_back_its_row_from_the_part_it_left(
        self, store: SharedArrowStore
    ) -> None:
        """Flips if a key a change moves to another scope's part (a located table, keyed without its scope) is not
        handed back, or is handed back as the written row: its held row is read from the part it left."""
        backend = await _backend(store, rule=_BY_ITEM)
        try:
            await backend.apply([ChangePage(ROWS, "items", _held_rows())], whole={"items"})
            await backend.apply(
                [ChangePage(ROWS, "items", pa.concat_tables([_rows("P01", [2], [-2]), _rows("P00", [5], [-5])]))]
            )
            assert _over(store).equals(_held_of([("P00", 2), ("P00", 5)]))
        finally:
            await backend.close()

    @pytest.mark.parametrize("path", ["splice", "join", "afresh"])
    async def test_a_written_row_turned_away_as_older_is_not_handed_back(
        self, store: SharedArrowStore, path: str
    ) -> None:
        """Flips if a written row turned away (``keep_newer``: below its held row's epoch) is handed back as written
        over, on each way a part is rewritten: by key (``splice``), by its join (a part not saying it is in key order,
        ``join``) and cut afresh (its rule changed, ``afresh``). Item 1 at 12 under the held 20 is turned away; items
        2, 3 and 8 replace their held rows; item 4 has no epoch and replaces its own."""
        backend = await _backend(store)
        try:
            await backend.apply([ChangePage(ROWS, "items", _held_rows())], whole={"items"})
            if path == "join":
                current = store.current
                assert current is not None
                with pa.memory_map(str(held_parts(store.root, current.name, "items")["P00"])) as source:
                    part = pa.ipc.open_file(source).read_all()
                order = np.random.default_rng(3).permutation(part.num_rows)
                unordered = part.replace_schema_metadata(None).take(pa.array(order)).combine_chunks()
                store.publish("old-1", {"items": Parts(_SCHEMA, {"P00": unordered})}, base=current.name)
            elif path == "afresh":
                backend.use_rules({**backend.rules, "items": PartRule("items", ("scope", "item"))})
            change = _rows("P00", [1, 2, 3, 8, 4], [-1, -2, -3, -8, -4], [12, 20, 25, 5, None])
            applied = await backend.apply([ChangePage(ROWS, "items", change)], keep_newer=True)
            assert applied.turned_away == 1
            if path == "join":
                assert applied.matched == 10, "the change did not take the join"
            if path == "afresh":
                assert applied.parts["items"].get(WHOLE_PART) is True, applied.parts
            assert _over(store).equals(_held_of([("P00", 2), ("P00", 3), ("P00", 4), ("P00", 8)]))
        finally:
            await backend.close()


def _counted(count: int) -> pa.Table:
    """``count`` items over 51 scopes, item ``2 * i`` in scope ``i // per``, its ``n`` the item plus one."""
    per = -(-count // 51)
    places = np.arange(count, dtype=np.int64)
    names = pa.array([f"P{index:02d}" for index in range(51)], pa.string())
    return pa.table(
        {"scope": names.take(pa.array(places // per)), "item": pa.array(2 * places), "n": pa.array(2 * places + 1)},
        schema=_PLAIN,
    )


@pytest.fixture(scope="module", params=[100_000, 1_000_000], ids=["100k", "1m"])
def held_items(request: pytest.FixtureRequest) -> tuple[int, pa.Table]:
    """the held copy at each of two sizes, built in a sync fixture (never on a test's event loop)."""
    count: int = request.param
    return count, _counted(count)


async def test_five_keys_written_over_hand_back_their_five_rows_at_the_changes_cost(
    store: SharedArrowStore, held_items: tuple[int, pa.Table]
) -> None:
    """the change-cost test of ``AppliedTables.replaced_rows`` at two held sizes: five held keys over three scopes
    written again hand back exactly their five held rows, the parts read are the three their keys land in, and the key
    values compared stay ``c * log2(n)`` at both sizes, never the part or the table. Flips if the rows written over are
    found by a read of their own (a part hashed whole, ``matched``; another part mapped, ``mapped``) or handed back as
    more or fewer rows than were written over."""
    count, held = held_items
    per = -(-count // 51)
    backend = await _backend(store, schema=_PLAIN)
    try:
        await backend.apply([ChangePage(ROWS, "items", held)], whole={"items"})
        places = np.array([3, per + 7, per + 9, 2 * per + 1, 2 * per + 2], dtype=np.int64)
        previous = held.take(pa.array(places))
        change = previous.set_column(2, "n", pa.array(-previous["n"].to_numpy(), pa.int64()))
        before = _count("heard_over_rows")
        applied = await backend.apply([ChangePage(ROWS, "items", change)])
        over = _over(store)
        expected = previous.append_column("epoch", pa.nulls(5, pa.int64())).cast(_SCHEMA)
        assert over.equals(expected), (over, expected)
        assert _count("heard_over_rows") - before == 5.0
        # rows handed back = rows changed; parts mapped = the parts the five keys live in, the same at both sizes
        assert applied.mapped == 3, applied.mapped
        assert applied.matched == 0, applied.matched
        assert 0 < applied.ordered <= 2 * change.num_rows * (math.ceil(math.log2(per + 1)) + 4) * 2, applied.ordered
    finally:
        await backend.close()
