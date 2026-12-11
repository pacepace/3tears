"""Each awaitable store call is its blocking twin run off the event loop: :meth:`SharedArrowStore.areserve`,
``aclaim``, ``adiscard``, ``ahand``, ``arelease`` and ``alease``, and :func:`atables_bytes`. Each gives its twin's answer
and raises its twin's error, runs its twin on a thread while the loop runs, and, its caller cancelled, leaves its twin to
finish there and lets go of what it made (the slot discarded, the result closed, the hand-off or the lease released);
a twin that fails once nobody awaits it is logged and counted, never lost.

Why: a consumer's serving process may await IO but may not hand work to a thread itself (reports' rule, owner ruling
2026-12-11); the hand-off is the store's, in the pattern :meth:`SharedLease.arelease` and :meth:`MappedSegment.aclose`
set (their own tests: ``test_shared_arrow_arelease.py``, ``test_shared_arrow_aclose.py``).
"""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pyarrow as pa  # type: ignore[import-untyped]
import pytest

from threetears.core import shared_arrow
from threetears.core.shared_arrow import (
    HandedTables,
    MappedSegment,
    Parts,
    SegmentSlot,
    SharedArrowFullError,
    SharedArrowStore,
    SharedLease,
    atables_bytes,
    version_files,
)

TABLE = "rows"
OTHER = "other"


def _rows(n: int = 1000) -> Any:
    return pa.table({"a": pa.array(range(n), pa.int64())})


@pytest.fixture
def store(tmp_path: Path) -> SharedArrowStore:
    return SharedArrowStore(tmp_path / "shm", max_bytes=16 << 20)


def _written_slot(store: SharedArrowStore) -> SegmentSlot:
    slot = store.reserve(1 << 20)
    slot.write({TABLE: _rows()})
    return slot


def _held_past_its_time(store: SharedArrowStore) -> SharedLease:
    """v1 published and leased, then v2 made current: v1 stays only while a lease holds it."""
    store.publish("v1", {TABLE: Parts(_rows(10).schema, {"p1": _rows(10), "p2": _rows(20)}), OTHER: _rows(30)})
    guard = store.lease()
    store.publish("v2", {TABLE: _rows(5)})
    store.settle()
    return guard


@dataclass(frozen=True)
class Case:
    """one awaitable store call beside its blocking twin.

    ``target`` is where the twin lives (the class or module, the attribute), patched to watch or stall it; ``let_go``
    is where the let-go of what the call makes lives, None for a call that makes nothing; ``gone`` says whether a
    cancelled call's effect has fully landed: what it made let go, or what it was asked done."""

    name: str
    setup: Callable[[SharedArrowStore], Any]
    blocking: Callable[[SharedArrowStore, Any], Any]
    awaited: Callable[[SharedArrowStore, Any], Awaitable[Any]]
    same: Callable[[Any, Any], bool]
    target: tuple[Any, str]
    let_go: tuple[Any, str] | None
    gone: Callable[[SharedArrowStore, Any], bool]


def _no_setup(store: SharedArrowStore) -> None:
    return None


def _two_slots(store: SharedArrowStore) -> tuple[SegmentSlot, SegmentSlot]:
    return _written_slot(store), _written_slot(store)


def _two_reserved(store: SharedArrowStore) -> tuple[SegmentSlot, SegmentSlot]:
    return store.reserve(1 << 20), store.reserve(1 << 20)


def _two_handed(store: SharedArrowStore) -> tuple[HandedTables, HandedTables]:
    return store.hand({TABLE: _rows()}), store.hand({TABLE: _rows()})


def _same_slot(a: SegmentSlot, b: SegmentSlot) -> bool:
    return (a.root, a.max_bytes) == (b.root, b.max_bytes) and a.slot_id != b.slot_id


def _same_segment(a: MappedSegment | None, b: MappedSegment | None) -> bool:
    return (
        a is not None and b is not None and set(a.tables) == set(b.tables) and a.tables[TABLE].equals(b.tables[TABLE])
    )


def _same_handed(a: HandedTables, b: HandedTables) -> bool:
    return (a.root, tuple(a.tables), a.nbytes) == (b.root, tuple(b.tables), b.nbytes)


def _same_lease(a: SharedLease, b: SharedLease) -> bool:
    return a.version.name == b.version.name == "v1"


def _both_none(a: Any, b: Any) -> bool:
    return a is None and b is None


def _reports_sum(store: SharedArrowStore) -> int:
    """what reports' ``_slot_bytes`` summed: each table's whole file or parts, its columns-only file left out."""
    files = version_files(store.root, "v1")
    return sum(
        held.nbytes
        for name, held in files.items()
        if name in (f"{TABLE}.arrow", f"{OTHER}.arrow")
        or (name.startswith(f"{TABLE}@") and name.endswith(".arrow") and name != f"{TABLE}@.arrow")
    )


def _same_bytes_as_reports(store: SharedArrowStore) -> Callable[[int, int], bool]:
    return lambda a, b: a == b == _reports_sum(store) and a > 0


CASES = (
    Case(
        name="reserve",
        setup=_no_setup,
        blocking=lambda store, _: store.reserve(1 << 20),
        awaited=lambda store, _: store.areserve(1 << 20),
        same=_same_slot,
        target=(SharedArrowStore, "reserve"),
        let_go=(SharedArrowStore, "discard"),
        gone=lambda store, _: store.status()["slots_open"] == 0,
    ),
    Case(
        name="claim",
        setup=_two_slots,
        blocking=lambda store, slots: store.claim(slots[0]),
        awaited=lambda store, slots: store.aclaim(slots[1]),
        same=_same_segment,
        target=(SharedArrowStore, "claim"),
        let_go=(MappedSegment, "close"),
        gone=lambda store, _: store.status()["segments_claimed"] == 0,
    ),
    Case(
        name="discard",
        setup=_two_reserved,
        blocking=lambda store, slots: store.discard(slots[0]),
        awaited=lambda store, slots: store.adiscard(slots[1]),
        same=_both_none,
        target=(SharedArrowStore, "discard"),
        let_go=None,
        gone=lambda store, _: store.status()["slots_open"] <= 1,
    ),
    Case(
        name="hand",
        setup=_no_setup,
        blocking=lambda store, _: store.hand({TABLE: _rows()}),
        awaited=lambda store, _: store.ahand({TABLE: _rows()}),
        same=_same_handed,
        target=(SharedArrowStore, "hand"),
        let_go=(SharedArrowStore, "release"),
        gone=lambda store, _: store.handoffs() == () and store.status()["handoffs_open"] == 0,
    ),
    Case(
        name="release",
        setup=_two_handed,
        blocking=lambda store, handed: store.release(handed[0]),
        awaited=lambda store, handed: store.arelease(handed[1]),
        same=_both_none,
        target=(SharedArrowStore, "release"),
        let_go=None,
        gone=lambda store, _: store.status()["handoffs_open"] <= 1,
    ),
    Case(
        name="lease",
        setup=_held_past_its_time,
        blocking=lambda store, _: store.lease("v1"),
        awaited=lambda store, _: store.alease("v1"),
        same=_same_lease,
        target=(SharedArrowStore, "lease"),
        let_go=(SharedLease, "release"),
        gone=lambda store, guard: (guard.release(), store.versions())[1] == ("v2",),
    ),
    Case(
        name="tables_bytes",
        setup=_held_past_its_time,
        # its blocking twin is the store's own (private); held to what reports summed itself, which it replaces
        blocking=lambda store, _: _reports_sum(store),
        awaited=lambda store, _: atables_bytes(store.root, "v1", (TABLE, OTHER, "absent")),
        same=lambda a, b: a == b and a > 0,
        target=(shared_arrow, "_tables_bytes"),
        let_go=None,
        gone=lambda store, _: True,
    ),
)


@pytest.fixture(params=CASES, ids=[case.name for case in CASES])
def case(request: pytest.FixtureRequest) -> Case:
    given: Case = request.param
    return given


async def test_it_answers_as_its_blocking_twin(store: SharedArrowStore, case: Case) -> None:
    """Flips if an awaitable form answers other than its blocking twin with the same arguments."""
    given = case.setup(store)
    plain = case.blocking(store, given)
    awaited = await case.awaited(store, given)
    assert case.same(plain, awaited), (case.name, plain, awaited)


async def test_the_byte_count_is_what_reports_summed(store: SharedArrowStore) -> None:
    """Flips if the byte count differs from reports' own sum over ``version_files`` (the parts and whole files of the
    tables named, the columns-only file left out), which it replaces."""
    guard = _held_past_its_time(store)
    try:
        assert await atables_bytes(store.root, "v1", (TABLE, OTHER)) == _reports_sum(store)
        assert await atables_bytes(store.root, "v1", ("absent",)) == 0
    finally:
        guard.release()


async def test_it_runs_its_twin_off_the_loop_which_runs_meanwhile(
    store: SharedArrowStore, case: Case, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if the twin runs on the event loop's own thread (the loop held for the whole store call). The twin
    waits for a callback the loop runs: run on the loop, it could never run."""
    given = case.setup(store)
    loop = asyncio.get_running_loop()
    loop_thread = threading.get_ident()
    ran = threading.Event()
    seen: dict[str, Any] = {}
    owner, attr = case.target
    twin = getattr(owner, attr)

    def waiting(*args: Any, **kwargs: Any) -> Any:
        seen["thread"] = threading.get_ident()
        seen["loop ran"] = threading.get_ident() != loop_thread and ran.wait(timeout=30)
        return twin(*args, **kwargs)

    monkeypatch.setattr(owner, attr, waiting)
    loop.call_soon(ran.set)
    await case.awaited(store, given)
    assert seen["thread"] != loop_thread, f"{case.name} ran on the event loop's thread"
    assert seen["loop ran"], f"the loop did not run while {case.name} ran"


async def test_its_twins_failure_is_raised_to_the_caller(
    store: SharedArrowStore, case: Case, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a failed store call is swallowed (logged only): the caller awaiting it hears its twin's error."""
    given = case.setup(store)
    owner, attr = case.target

    def failing(*args: Any, **kwargs: Any) -> Any:
        raise OSError(f"the store's directory could not be read ({case.name})")

    monkeypatch.setattr(owner, attr, failing)
    with pytest.raises(OSError, match=f"could not be read \\({case.name}\\)"):
        await case.awaited(store, given)


async def test_the_store_s_own_refusals_are_the_twins(store: SharedArrowStore) -> None:
    """Flips if an awaitable form raises another error than its twin's for the same refused call."""
    with pytest.raises(SharedArrowFullError):
        store.reserve(1 << 30)
    with pytest.raises(SharedArrowFullError):
        await store.areserve(1 << 30)
    slot = store.reserve(1 << 20)
    store.discard(slot)
    with pytest.raises(KeyError):
        store.claim(slot)
    with pytest.raises(KeyError):
        await store.aclaim(slot)
    with pytest.raises(LookupError):
        store.lease("v9")
    with pytest.raises(LookupError):
        await store.alease("v9")
    with pytest.raises(ValueError):
        store.hand({"a/b": _rows()})
    with pytest.raises(ValueError):
        await store.ahand({"a/b": _rows()})
    with pytest.raises(FileNotFoundError):
        version_files(store.root, "v9")
    with pytest.raises(FileNotFoundError):
        await atables_bytes(store.root, "v9", (TABLE,))
    assert store.status()["slots_open"] == 0 and store.status()["handoffs_open"] == 0


async def test_a_caller_cancelled_mid_call_leaves_it_to_finish_and_lets_go_what_it_made(
    store: SharedArrowStore, case: Case, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if cancelling the awaiting caller abandons the call half done, or leaves what it made (a slot reserved,
    a result mapped, a hand-off or a version held) for nobody: the twin finishes on its thread, and what it made is
    let go there."""
    given = case.setup(store)
    started, go_on, finished, let_go_done = threading.Event(), threading.Event(), threading.Event(), threading.Event()
    owner, attr = case.target
    twin = getattr(owner, attr)

    def held_up(*args: Any, **kwargs: Any) -> Any:
        started.set()
        go_on.wait(timeout=30)
        try:
            return twin(*args, **kwargs)
        finally:
            finished.set()

    monkeypatch.setattr(owner, attr, held_up)
    if case.let_go is not None:
        let_owner, let_attr = case.let_go
        let_go = getattr(let_owner, let_attr)

        def letting_go(*args: Any, **kwargs: Any) -> Any:
            try:
                return let_go(*args, **kwargs)
            finally:
                let_go_done.set()

        monkeypatch.setattr(let_owner, let_attr, letting_go)
    calling = asyncio.ensure_future(case.awaited(store, given))
    assert await asyncio.to_thread(started.wait, 30)
    calling.cancel()
    with pytest.raises(asyncio.CancelledError):
        await calling
    go_on.set()
    assert await asyncio.to_thread(finished.wait, 30), f"{case.name} did not finish after its caller was cancelled"
    if case.let_go is not None:
        assert await asyncio.to_thread(let_go_done.wait, 30), f"what {case.name} made was not let go"
    assert case.gone(store, given), f"{case.name} left something held after its caller was cancelled"


async def test_a_call_that_fails_after_its_caller_was_cancelled_is_logged_and_counted(
    store: SharedArrowStore, case: Case, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a store call that fails once nobody awaits it is lost (left to a warning at collection): it is
    contained, logged and counted, naming what failed."""
    given = case.setup(store)
    started, go_on = threading.Event(), threading.Event()
    contained: list[tuple[Exception, str]] = []
    said = asyncio.Event()
    owner, attr = case.target

    def failing_late(*args: Any, **kwargs: Any) -> Any:
        started.set()
        go_on.wait(timeout=30)
        raise OSError(f"the store's directory could not be read ({case.name})")

    def heard(exc: Exception, *, log: Any, what: str, **_: Any) -> None:
        contained.append((exc, what))
        said.set()

    monkeypatch.setattr(owner, attr, failing_late)
    monkeypatch.setattr(shared_arrow, "contain", heard)
    calling = asyncio.ensure_future(case.awaited(store, given))
    assert await asyncio.to_thread(started.wait, 30)
    calling.cancel()
    with pytest.raises(asyncio.CancelledError):
        await calling
    go_on.set()
    await asyncio.wait_for(said.wait(), timeout=30)
    assert len(contained) == 1, contained
    failed, what = contained[0]
    assert isinstance(failed, OSError) and "failed" in what, contained
