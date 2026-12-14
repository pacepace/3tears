"""A change to a table keyed by an instant costs the change's rows, not the table's: each of the change's key texts is
spelled once as the copy keeps it (``shared_copy._respelled`` -> ``arrow_keys.stored_instants``), and no held row is
spelled again, at the night's size of reports' ``result_snapshots_by_id`` (948,033 rows at the 2026-11-12 capture).

Flips if a change's apply respells the held rows (a cost of the table) or makes a Python object a row. That the
upserts find their held rows whatever the spelling is ``test_one_key_two_spellings``'.
"""

from __future__ import annotations

import tracemalloc
from pathlib import Path
from typing import Any

import numpy as np
import pytest

pa = pytest.importorskip("pyarrow")
pc = pytest.importorskip("pyarrow.compute")

from threetears.core import arrow_keys  # noqa: E402
from threetears.core.collections import shared_copy  # noqa: E402
from threetears.core.collections.copy_parts import PartRule  # noqa: E402
from threetears.core.collections.epoch_change import key_text  # noqa: E402
from threetears.core.collections.shared_copy import (  # noqa: E402
    KEYS,
    ROWS,
    ApplyPlan,
    ChangePage,
    SharedCopyBackend,
    apply_job,
)
from threetears.core.shared_arrow import JobContext, SharedArrowStore, read_version  # noqa: E402

_SCHEMA = pa.schema(
    [
        pa.field("state", pa.string()),
        pa.field("source_timestamp", pa.string()),
        pa.field("candidate_id", pa.int64()),
        pa.field("votes", pa.int64()),
    ]
)
_KEY = ("state", "source_timestamp", "candidate_id")
_RULE = PartRule("snaps", _KEY, scope_column="state")
_INSTANTS = {"snaps": frozenset({"source_timestamp"})}
#: the night's snapshots, over 51 states
_NIGHT_ROWS = 948_033
_STATES = 51


def _night() -> Any:
    """the held rows, as a warehouse export loads them: each instant a naive Arrow timestamp's text (Arrow's cast)."""
    at = np.arange(_NIGHT_ROWS, dtype=np.int64)
    states = pa.array([f"S{n:02d}" for n in range(_STATES)], pa.string()).take(pa.array(at % _STATES))
    stamps = pc.cast(pa.array(1_793_750_400_000_000 + (at // _STATES) * 60_000_000, pa.timestamp("us")), pa.string())
    return pa.table(
        {"state": states, "source_timestamp": stamps, "candidate_id": pa.array(at % 7), "votes": pa.array(at)},
        schema=_SCHEMA,
    )


def _change(held: Any) -> list[ChangePage]:
    """five rows of one state in three spellings: two upserts as the rail spells them, two as an export does, one key
    deleted as its epoch record names it."""
    some = held.filter(pc.equal(held["state"], "S07")).slice(0, 5)
    texts = some["source_timestamp"].to_pylist()  # five values, the test's own
    rail = [key_text(text, instant=True).replace(".000000+00:00", "Z") for text in texts[:2]]
    rows = pa.table(
        {
            "state": some["state"].slice(0, 4),
            "source_timestamp": pa.array([*rail, *(text.replace(" ", "T")[:19] for text in texts[2:4])], pa.string()),
            "candidate_id": some["candidate_id"].slice(0, 4),
            "votes": pa.array([-1, -2, -3, -4], pa.int64()),
        },
        schema=_SCHEMA,
    )
    keys = pa.table(
        {
            "state": some["state"].slice(4),
            "source_timestamp": [key_text(texts[4], instant=True)],
            "candidate_id": pc.cast(some["candidate_id"].slice(4), pa.string()),
        }
    )
    return [ChangePage(ROWS, "snaps", rows), ChangePage(KEYS, "snaps", keys)]


async def test_a_five_row_change_beside_the_night_spells_five_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = SharedArrowStore(tmp_path / "shm", max_bytes=1 << 30)
    backend = SharedCopyBackend(store, {"snaps": _SCHEMA}, {"snaps": _RULE}, pack_below=0, instants=_INSTANTS)
    try:
        held = _night()
        await backend.apply([ChangePage(ROWS, "snaps", held)])
    finally:
        await backend.close()
    pages = _change(held)
    spelled: list[int] = []  # the values each call to the copy's respelling was given
    real = arrow_keys.stored_instants  # what shared_copy binds, read from its own module

    def counted(values: Any) -> Any:
        spelled.append(len(values))
        return real(values)

    monkeypatch.setattr(shared_copy, "stored_instants", counted)
    current = store.current
    assert current is not None
    plan = ApplyPlan(
        root=str(store.root),
        schemas=(("snaps", _SCHEMA),),
        rules=(("snaps", _RULE),),
        pages=tuple((page.kind, page.table) for page in pages),
        whole=frozenset(),
        hooks=None,
        instants=tuple(_INSTANTS.items()),
    )
    slot = store.reserve(256 << 20)
    with store.handing({f"p{at}": page.rows for at, page in enumerate(pages)}) as handed, handed.mapped() as tables:
        with read_version(store.root, current.name) as version:
            context = JobContext(version=version, result=slot, tables=tables)
            tracemalloc.start()
            try:
                outcome = apply_job(context, plan)
                _, peak = tracemalloc.get_traced_memory()
            finally:
                tracemalloc.stop()
    segment = store.claim(slot)
    assert segment is not None
    try:
        # the change's five keys spelled, each once; never a held row
        assert sum(spelled) == 5, spelled
        # the one state's part rewritten, no other
        assert [(table, part) for table, part, _ in outcome.parts] == [("snaps", "S07")]
        # Arrow and NumPy over the part's rows, never a Python object a held row (18,589 rows in the part)
        assert peak < 1 << 20, f"{peak} bytes of Python objects"
    finally:
        segment.close()
