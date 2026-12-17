"""The copy follower's stage reads the copy's held rows of a pass's keys BY KEY, in the merge's worker
(``copy_key_work.merged_job`` with ``held_at``): the touched states' parts alone, each searched by binary search, so
the read costs the change's keys, never the rows the copy keeps.

Why (dev replay 8, one pod, a forecast update of the same shape 39 commits apart): the stage grew 1.30 -> 1.76 s at
34k rows and 1.98 -> 3.21 s at 69k, with identical keys, pages and parts staged. It scaled with the rows the copy
keeps: the worker's held read hashed every key column of the whole table, every part of it joined
(``arrow_keys.rows_found``), on every pass, so a night of 2,725 events would have reached 90-115 s a pass. The owner's
rule: every read is by key, and a step that slows as the night goes on is not doing diffs.

Counts, never seconds: the rows the held read probes are counted at the kernels themselves (a hash probes every row
it is handed, ``arrow_keys.rows_named``; a binary search one row a step, ``arrow_keys.rows_at_keys``) and by the
job's own answer (the pass line's ``held_read``).
"""

from __future__ import annotations

import math
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

pa = pytest.importorskip("pyarrow")
pc = pytest.importorskip("pyarrow.compute")

import threetears.core.arrow_keys as arrow_keys  # noqa: E402
import threetears.core.collections.keyed_parts as keyed_parts  # noqa: E402
from packages.core.tests.copy_workers_support import as_the_pool  # noqa: E402
from threetears.core.collections.copy_key_work import (  # noqa: E402
    epoch_plan_job,
    ipc_bytes,
    merged_answer,
    merged_job,
)
from threetears.core.collections.copy_parts import PartRule  # noqa: E402
from threetears.core.collections.delta_files import TableDelta, write_delta_file  # noqa: E402
from threetears.core.frozen_state import EMPTY  # noqa: E402
from threetears.core.shared_arrow import SharedArrowStore  # noqa: E402
from threetears.core.testing.published_copy import publish_in_parts  # noqa: E402

_TABLE = "results"
_KEY = ("state", "geo_id")
_TYPES = {"state": pa.string(), "geo_id": pa.int64(), "votes": pa.int64(), "note": pa.string()}
_SCHEMA = pa.schema(list(_TYPES.items()))
#: a part a state, as the copy's backend cuts the table
_RULES = {_TABLE: PartRule(_TABLE, _KEY, scope_column="state")}
#: the rows the copy keeps a state: the touched state's part is this size however many states the copy holds
_PER_STATE = 4_000
#: the states: the first is the one the change touches
_STATES = ("VA", "AZ", "GA", "NC", "PA", "MI", "WI", "NV")
#: the change: five keys of the first state, and one key the copy holds in no state
_CHANGED = (3, 700, 1_999, 2_500, 3_998)
_UNHELD = 9_999


@pytest.fixture
def _volume(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    volume = tmp_path / "volume"
    volume.mkdir()
    monkeypatch.setenv("THREETEARS_DELTA_FILES_DIR", str(volume))
    yield volume


def _kept(states: int) -> Any:
    """the rows the copy keeps: ``_PER_STATE`` a state over the first ``states`` states, each row's note its own."""
    names = [state for state in _STATES[:states] for _ in range(_PER_STATE)]
    geos = [geo for _ in range(states) for geo in range(_PER_STATE)]
    return pa.table(
        {
            "state": pa.array(names, pa.string()),
            "geo_id": pa.array(geos, pa.int64()),
            "votes": pa.array([1] * len(geos), pa.int64()),
            "note": pa.array([f"{state}-{geo}" for state, geo in zip(names, geos, strict=True)], pa.string()),
        },
        schema=_SCHEMA,
    )


class _Probes:
    """the rows each keyed kernel probes, counted where it runs (in this process: the job is called here)."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.hashed: list[int] = []
        self.searched: list[int] = []
        # the kernels as keyed_parts binds them by name: the search spied where it is called
        named, at_keys = arrow_keys.rows_named, arrow_keys.rows_at_keys

        def counted_named(held: Any, asked: Any, key: Any) -> Any:
            # a hash probes every row it is handed
            self.hashed.append(held.num_rows)
            return named(held, asked, key)

        def counted_at_keys(held: Any, asked: Any, key: Any, casts: Any = EMPTY) -> Any:
            hit = at_keys(held, asked, key, casts)
            # a binary search compares one row's key columns a step
            self.searched.append(hit.compared // len(key))
            return hit

        monkeypatch.setattr(arrow_keys, "rows_named", counted_named)
        monkeypatch.setattr(keyed_parts, "rows_at_keys", counted_at_keys)

    @property
    def rows(self) -> int:
        return sum(self.hashed) + sum(self.searched)


def _pass(tmp_path: Path, volume: Path, states: int, monkeypatch: pytest.MonkeyPatch) -> tuple[Any, Any, int]:
    """one pass of the merge job over the change's keys, the copy keeping ``states`` states' rows: its answer read
    back, its raw answer, and the rows the keyed kernels probed meanwhile. The change's file sets votes alone, so a key
    merged onto its held row keeps that row's note: the merged rows show what the held read found."""
    store = SharedArrowStore(tmp_path / f"shm-{states}", max_bytes=1 << 30)
    publish_in_parts(store, "c-0", {_TABLE: _kept(states)}, _RULES)
    geos = [*_CHANGED, _UNHELD]
    delta = TableDelta(name=_TABLE, types=_TYPES, key=_KEY)
    delta.arrow(
        pa.table(
            {
                "state": pa.array(["VA"] * len(geos), pa.string()),
                "geo_id": pa.array(geos, pa.int64()),
                "votes": pa.array([500] * len(geos), pa.int64()),
                "note": pa.array([None] * len(geos), pa.string()),
            },
            schema=_SCHEMA,
        ),
        [*_KEY, "votes"],
    )
    name = write_delta_file(volume, delta, f"w{states}")
    keys = pa.table({"state": pa.array(["VA"] * len(geos)), "geo_id": pa.array([str(geo) for geo in geos])})
    pairs = pa.table({"__epoch": pa.array(["inc:9"] * len(geos)), "__at": pa.array(range(len(geos)), pa.int64())})
    plan = as_the_pool(epoch_plan_job, ipc_bytes(pairs), len(geos))
    probes = _Probes(monkeypatch)
    answer = as_the_pool(
        merged_job,
        _TABLE,
        _KEY,
        frozenset(),
        ipc_bytes(keys),
        ipc_bytes(_SCHEMA.empty_table()),
        plan,
        (("inc:9", name),),
        (),
        str(volume),
        b"",
        None,
        b"",
        b"",
        None,
        (str(store.root), "c-0", (), (), False),
    )
    monkeypatch.undo()
    return merged_answer(answer), answer, probes.rows


def test_the_held_read_probes_the_changes_keys_never_the_rows_the_copy_keeps(
    tmp_path: Path, _volume: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if the stage's read of the copy's held rows probes more rows as the copy keeps more (two states against
    eight, the touched state's part the same size), or more than five binary searches of the touched state's part,
    or answers other held rows than the copy holds of the keys."""
    few_read, _, few = _pass(tmp_path, _volume, 2, monkeypatch)
    many_read, answer, many = _pass(tmp_path, _volume, len(_STATES), monkeypatch)
    for read in (few_read, many_read):
        wait, rows = read[0], read[1]
        assert wait is None, wait
        merged = {(row["state"], row["geo_id"]): (row["votes"], row["note"]) for row in rows.to_pylist()}
        # each held key merged onto its own held row (its note kept), the key the copy holds nowhere onto nothing
        assert merged == {
            **{("VA", geo): (500, f"VA-{geo}") for geo in _CHANGED},
            ("VA", _UNHELD): (500, None),
        }
    # the keys asked, each a binary search of the touched state's part: at most ceil(log2(rows + 1)) + 1 rows a key.
    # Measured on the old code (every key column of the whole table hashed, every part joined): 8,000 rows probed
    # at two states, 32,000 at eight. By key: 75 at either, under the bound of 78
    bound = (len(_CHANGED) + 1) * (math.ceil(math.log2(_PER_STATE + 1)) + 1)
    assert many == few, f"the held read probed {few} rows over 2 states' rows and {many} over 8: it grows with history"
    assert many <= bound, f"the held read probed {many} rows for {len(_CHANGED) + 1} keys, past {bound}"
    # the pass line's figures (copy_follower's stage_sources.held_read): one part asked, the rows probed, none hashed
    assert len(answer) == 10, f"the merge's answer carries no held-read counts: {len(answer)} items"
    parts, probed, unordered = answer[9]
    assert (parts, unordered) == (1, 0), answer[9]
    assert probed == many, (probed, many)


def test_a_part_not_saying_it_is_in_key_order_is_probed_whole_alone_and_counted() -> None:
    """Flips if the held read's fallback for a part written before the order mark (``keyed_rows``'
    ``by_hash_unordered``) probes more than that part, leaves it uncounted, answers other rows than the whole-table
    hash answered (``arrow_keys.rows_found``, a key held twice in the unmarked part answered twice, as there), or if a
    read without the fallback stops refusing the part."""
    kept = _kept(2)
    ordered = kept.filter(pc.equal(kept["state"], "AZ")).replace_schema_metadata(
        {arrow_keys.KEY_ORDER_MARK: b'["state", "geo_id"]'}
    )
    # VA's part out of order, one of its keys held twice: no writer would mark it
    va = kept.filter(pc.equal(kept["state"], "VA"))
    unordered = pa.concat_tables([va.take(pa.array(range(va.num_rows - 1, -1, -1))), va.slice(700, 1)])
    parts = {"AZ": ordered, "VA": unordered}
    keys = pa.table(
        {
            "state": pa.array(["VA", "VA", "AZ", "AZ", "VA"]),
            "geo_id": pa.array(["700", "3", "12", "3999", str(_UNHELD)]),
        }
    )
    rule = _RULES[_TABLE]
    read = keyed_parts.keyed_rows(parts, rule, keys, _SCHEMA, by_hash_unordered=True)
    whole = arrow_keys.rows_found(pa.concat_tables([ordered, unordered]), keys, _KEY)

    def sorted_rows(rows: Any) -> list[tuple[Any, ...]]:
        return sorted(tuple(row.values()) for row in rows.to_pylist())

    assert sorted_rows(read.rows) == sorted_rows(whole)
    assert read.rows.num_rows == 5, "the key VA's part holds twice was not answered twice, as the old read answered it"
    assert read.absent.to_pylist() == [{"state": "VA", "geo_id": str(_UNHELD)}]
    assert (read.counts.unordered, read.counts.unordered_rows) == (1, unordered.num_rows), read.counts
    assert read.counts.parts_mapped == 2, read.counts
    with pytest.raises(arrow_keys.PartNotInKeyOrderError):
        keyed_parts.keyed_rows(parts, rule, keys, _SCHEMA)
