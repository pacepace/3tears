"""A version held for a reader is let go from the event loop by awaiting :meth:`SharedLease.arelease`: the store
retires it (sweeps its directory) while the loop runs, a release that fails is raised to the caller, and a caller
cancelled mid-release leaves the release to finish, its failure then logged and counted, never lost.

Why: a consumer's rule forbids handing a release to a thread itself in product code (reports' pod lets go of its pins
inside its own passes); the let-go is 3tears' to run off the loop, as :meth:`MappedSegment.aclose` runs a result's.
"""

from __future__ import annotations

import asyncio
import threading
from pathlib import Path
from typing import Any

import pyarrow as pa  # type: ignore[import-untyped]
import pytest

from threetears.core import shared_arrow
from threetears.core.shared_arrow import SharedArrowStore, SharedLease

TABLE = "rows"


@pytest.fixture
def store(tmp_path: Path) -> SharedArrowStore:
    return SharedArrowStore(tmp_path / "shm", max_bytes=16 << 20)


def _published(store: SharedArrowStore, version: str) -> None:
    store.publish(version, {TABLE: pa.table({"a": pa.array(range(1000), pa.int64())})})


def _held_past_its_time(store: SharedArrowStore) -> SharedLease:
    """v1 leased, then v2 published: v1 stays only for the lease."""
    _published(store, "v1")
    lease = store.lease()
    _published(store, "v2")
    store.settle()
    assert store.versions() == ("v1", "v2"), "v1 went while it was leased"
    return lease


async def test_awaiting_it_lets_the_version_go_and_twice_is_harmless(store: SharedArrowStore) -> None:
    """Flips if the version is still the store's once the release is awaited, or a second await raises."""
    lease = _held_past_its_time(store)
    await lease.arelease()
    assert store.versions() == ("v2",)
    await lease.arelease()
    assert store.versions() == ("v2",)


async def test_the_release_runs_off_the_loop_which_runs_meanwhile(
    store: SharedArrowStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if the release (its sweep of the store's directory) runs on the event loop's own thread, the loop held
    for the whole let-go. The release waits for a callback the loop runs: run on the loop, it could never run."""
    lease = _held_past_its_time(store)
    loop = asyncio.get_running_loop()
    ran = threading.Event()
    seen: dict[str, Any] = {}
    release = SharedLease.release

    def waiting(self: SharedLease) -> None:
        seen["thread"] = threading.get_ident()
        seen["loop ran"] = threading.get_ident() != loop_thread and ran.wait(timeout=30)
        release(self)

    loop_thread = threading.get_ident()
    monkeypatch.setattr(SharedLease, "release", waiting)
    loop.call_soon(ran.set)
    await lease.arelease()
    assert seen["thread"] != loop_thread, "the release ran on the event loop's thread"
    assert seen["loop ran"], "the loop did not run while the release ran"
    assert store.versions() == ("v2",)


async def test_a_release_that_fails_is_raised_to_the_caller(
    store: SharedArrowStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a failed release is swallowed (logged only): the caller awaiting the let-go hears it."""
    lease = _held_past_its_time(store)

    def failing(self: SharedLease) -> None:
        raise OSError("the version's directory could not be swept")

    monkeypatch.setattr(SharedLease, "release", failing)
    with pytest.raises(OSError, match="could not be swept"):
        await lease.arelease()


async def test_a_caller_cancelled_mid_release_leaves_it_to_finish(
    store: SharedArrowStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if cancelling the awaiting caller abandons the release half done (the version kept for nobody until a
    later sweep) or cancels it: the release finishes on its thread and the version goes."""
    lease = _held_past_its_time(store)
    started, go_on, finished = threading.Event(), threading.Event(), threading.Event()
    release = SharedLease.release

    def held_up(self: SharedLease) -> None:
        started.set()
        go_on.wait(timeout=30)
        release(self)
        finished.set()

    monkeypatch.setattr(SharedLease, "release", held_up)
    letting_go = asyncio.ensure_future(lease.arelease())
    await asyncio.to_thread(started.wait, 30)
    letting_go.cancel()
    with pytest.raises(asyncio.CancelledError):
        await letting_go
    go_on.set()
    assert await asyncio.to_thread(finished.wait, 30), "the release did not finish after its caller was cancelled"
    assert store.versions() == ("v2",)


async def test_a_release_that_fails_after_its_caller_was_cancelled_is_logged_and_counted(
    store: SharedArrowStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a release that fails once nobody awaits it is lost (left to a warning at collection): it is contained,
    logged and counted, naming what failed."""
    lease = _held_past_its_time(store)
    started, go_on = threading.Event(), threading.Event()
    contained: list[tuple[Exception, str]] = []
    said = asyncio.Event()

    def failing_late(self: SharedLease) -> None:
        started.set()
        go_on.wait(timeout=30)
        raise OSError("the version's directory could not be swept")

    def heard(exc: Exception, *, log: Any, what: str, **_: Any) -> None:
        # called on the loop, as the abandoned release's done callback
        contained.append((exc, what))
        said.set()

    monkeypatch.setattr(SharedLease, "release", failing_late)
    monkeypatch.setattr(shared_arrow, "contain", heard)
    letting_go = asyncio.ensure_future(lease.arelease())
    await asyncio.to_thread(started.wait, 30)
    letting_go.cancel()
    with pytest.raises(asyncio.CancelledError):
        await letting_go
    go_on.set()
    await asyncio.wait_for(said.wait(), timeout=30)
    assert len(contained) == 1, contained
    failed, what = contained[0]
    assert isinstance(failed, OSError) and "release failed" in what, contained
