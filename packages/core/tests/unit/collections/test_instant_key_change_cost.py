"""A change to a table keyed by an instant costs the change's rows, not the table's: each of the change's key texts is
read once as an instant and spelled as the copy keeps it (``shared_copy._respelled`` ->
``arrow_keys.instants_respelled`` -> ``arrow_keys.utc_micros``, the one reading of an instant), and no held row is
spelled again, at the night's size of reports' ``result_snapshots_by_id`` (948,033 rows at the 2026-11-12 capture).

Flips if a change's apply respells the held rows (a cost of the table) or makes a Python object a row. That the
upserts find their held rows whatever the spelling is ``test_one_key_two_spellings``'.
"""

from __future__ import annotations

import asyncio
import tracemalloc
from pathlib import Path
from typing import Any

import numpy as np
import pytest

pa = pytest.importorskip("pyarrow")
pc = pytest.importorskip("pyarrow.compute")

from threetears.core import arrow_keys  # noqa: E402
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
from threetears.core.shared_arrow import JobContext, SegmentSlot, SharedArrowStore, read_version  # noqa: E402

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


@pytest.fixture
def night() -> Any:
    """the night's held rows, built in a sync fixture: never on the test's loop. Why: built in the test's own turn, the
    948,033 rows held the loop 0.256-0.264 s of its thread's CPU, past the loop gate's 0.25 s on the pool's busiest
    runners (brooks-14th-mbp, 2026-12-14..16): the test's setup, not the copy's apply this file bounds."""
    return _night()


def _applied(
    store: SharedArrowStore, version: str, pages: dict[str, Any], slot: SegmentSlot, plan: ApplyPlan
) -> tuple[Any, int]:
    """:func:`apply_job` of ``plan`` over ``version``, the pages handed over and the version mapped on the calling
    thread, and the peak bytes of Python objects the job made: the tests call it on a thread, as the copy's worker
    runs a part rewrite off the loop, and as a version's mapping is (its parts' pages fault in from a cold cache)."""
    with store.handing(pages) as handed, handed.mapped() as tables:
        with read_version(store.root, version) as mapped:
            context = JobContext(version=mapped, result=slot, tables=tables)
            tracemalloc.start()
            try:
                outcome = apply_job(context, plan)
                _, peak = tracemalloc.get_traced_memory()
            finally:
                tracemalloc.stop()
    return outcome, peak


async def test_a_five_row_change_beside_the_night_spells_five_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, night: Any
) -> None:
    store = SharedArrowStore(tmp_path / "shm", max_bytes=1 << 30)
    backend = SharedCopyBackend(store, {"snaps": _SCHEMA}, {"snaps": _RULE}, pack_below=0, instants=_INSTANTS)
    held = night
    try:
        await backend.apply([ChangePage(ROWS, "snaps", held)])
    finally:
        await backend.close()
    pages = _change(held)
    spelled: list[int] = []  # the values each call to the copy's respelling was given
    real = arrow_keys.utc_micros  # the reading every respelling the copy makes calls (arrow_keys.instants_respelled)

    def counted(values: Any) -> Any:
        spelled.append(len(values))
        return real(values)

    monkeypatch.setattr(arrow_keys, "utc_micros", counted)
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
    outcome, peak = await asyncio.to_thread(
        _applied, store, current.name, {f"p{at}": page.rows for at, page in enumerate(pages)}, slot, plan
    )
    segment = store.claim(slot)
    assert segment is not None
    try:
        # the change's four upserted keys read once, in one call; the deleted key, named in the one spelling already,
        # is checked and kept, never read; never a held row
        assert spelled == [4], spelled
        # the one state's part rewritten, no other
        assert [(table, part) for table, part, _ in outcome.parts] == [("snaps", "S07")]
        # Arrow and NumPy over the part's rows, never a Python object a held row (18,589 rows in the part)
        assert peak < 1 << 20, f"{peak} bytes of Python objects"
    finally:
        segment.close()


#: the night's snapshots with an instant outside the key too (reports' ``upload_timestamp``), held as an export spells it
_UPLOADED = pa.schema([*_SCHEMA, pa.field("upload_timestamp", pa.string())])
_BOTH = {"snaps": frozenset({"source_timestamp", "upload_timestamp"})}


async def test_a_five_row_change_beside_the_night_spells_its_own_instants_outside_the_key_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, night: Any
) -> None:
    """an instant outside the key costs the change's rows as the key's does: the five rows' texts spelled, and each
    written row's held text read beside it to keep an unchanged instant's spelling (``arrow_keys.held_spellings``),
    never the part's or the table's"""
    store = SharedArrowStore(tmp_path / "shm", max_bytes=1 << 30)
    backend = SharedCopyBackend(store, {"snaps": _UPLOADED}, {"snaps": _RULE}, pack_below=0, instants=_BOTH)
    held = night.append_column("upload_timestamp", night["source_timestamp"])
    try:
        await backend.apply([ChangePage(ROWS, "snaps", held)])
    finally:
        await backend.close()
    upserts = _change(night)[0].rows
    # the rail's upload text of each row: two the same instant as held, two a minute later
    rail = [
        key_text(text, instant=True).replace(".000000+00:00", "Z") for text in upserts["source_timestamp"].to_pylist()
    ]
    later = [text.replace(":00Z", ":59Z") for text in rail[2:]]
    rows = upserts.append_column("upload_timestamp", pa.array([*rail[:2], *later], pa.string()))
    spelled: list[int] = []
    real = arrow_keys.utc_micros

    def counted(values: Any) -> Any:
        spelled.append(len(values))
        return real(values)

    monkeypatch.setattr(arrow_keys, "utc_micros", counted)
    current = store.current
    assert current is not None
    plan = ApplyPlan(
        root=str(store.root),
        schemas=(("snaps", _UPLOADED),),
        rules=(("snaps", _RULE),),
        pages=((ROWS, "snaps"),),
        whole=frozenset(),
        hooks=None,
        instants=tuple(_BOTH.items()),
    )
    slot = store.reserve(256 << 20)
    outcome, peak = await asyncio.to_thread(_applied, store, current.name, {"p0": rows}, slot, plan)
    segment = store.claim(slot)
    assert segment is not None
    try:
        # each of the change's two instant columns spelled once (4 rows each), then its written rows' upload texts
        # beside the held rows they replace (4 and 4): a cost of the change, never of the part's 18,589 rows
        assert max(spelled) <= 4 and sum(spelled) <= 16, spelled
        assert [(table, part) for table, part, _ in outcome.parts] == [("snaps", "S07")]
        assert peak < 1 << 20, f"{peak} bytes of Python objects"
    finally:
        segment.close()
