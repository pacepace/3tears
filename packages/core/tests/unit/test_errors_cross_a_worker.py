"""A job's typed error, raised in a pool's worker, reaches the caller as itself, and the pool goes on.

Both pools (:class:`~threetears.core.shared_arrow.SharedArrowPool`, :class:`~threetears.core.process_workers.
ProcessWorkers`) send a job's error back pickled. An error whose ``__init__`` does not take its own ``args`` back
(``MisshapenTableError(rule, found)``) could not be rebuilt in the serving process: the executor's result thread
raised, the pool was broken (``BrokenProcessPool``) and replaced, and the caller never saw the refusal.
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from threetears.core.arrow_keys import PartNotInKeyOrderError
from threetears.core.collections.copy_parts import PartRule
from threetears.core.collections.keyed_parts import MisshapenTableError
from threetears.core.process_workers import ProcessWorkers
from threetears.core.shared_arrow import JobContext, SharedArrowPool, SharedArrowStore

_RULE = PartRule(table="facts", key=("state", "id"), scope_column="state")


class _Unrebuildable(ValueError):
    """an error whose ``__init__`` does not take its own ``args`` back, and that does not say how to rebuild it."""

    def __init__(self, table: str, why: str) -> None:
        super().__init__(f"{table}: {why}")


def _misshapen() -> None:
    raise MisshapenTableError(_RULE, "no locator part, where it holds 3 parts")


def _unordered() -> None:
    raise PartNotInKeyOrderError("facts: a part that does not say it is in key order")


def _unrebuildable() -> None:
    raise _Unrebuildable("facts", "refused")


#: each job, by the name a test asks for it
_RAISES = {"misshapen": _misshapen, "unordered": _unordered, "unrebuildable": _unrebuildable}


def raises_in_shared(context: JobContext, which: str) -> None:
    """a shared Arrow job raising the error named."""
    _RAISES[which]()


def raises_in_plain(which: str) -> None:
    """a process workers job raising the error named."""
    _RAISES[which]()


def pid_in_shared(context: JobContext) -> int:
    """the worker's process id, as a shared Arrow job."""
    return os.getpid()


def _prepare(name: str, value: str) -> None:
    """a pool's initializer: set ``name`` in the worker's environment."""
    os.environ[name] = value


def _environment(name: str) -> str | None:
    """the worker's environment variable ``name``."""
    return os.environ.get(name)


@pytest.fixture
async def shared(tmp_path: Path) -> AsyncIterator[SharedArrowPool]:
    """one shared Arrow worker over a store, shut down after the test."""
    made = SharedArrowPool(
        SharedArrowStore(tmp_path / "shm", max_bytes=16 << 20), workers=1, private_bytes=1 << 40, name="errors"
    )
    yield made
    await made.close()


@pytest.fixture
async def plain() -> AsyncIterator[ProcessWorkers]:
    """one process worker, shut down after the test."""
    made = ProcessWorkers(workers=1, name="errors")
    try:
        yield made
    finally:
        await made.close()


class TestTheSharedArrowPool:
    async def test_a_misshapen_table_arrives_as_itself_and_the_pool_goes_on(self, shared: SharedArrowPool) -> None:
        """Flips if the error breaks the pool (``BrokenProcessPool``) or arrives as another type."""
        before = (await shared.run(pid_in_shared, read=False)).value
        with pytest.raises(MisshapenTableError) as raised:
            await shared.run(raises_in_shared, "misshapen", read=False)
        assert raised.value.table == "facts"
        assert raised.value.rule == _RULE
        assert raised.value.found == "no locator part, where it holds 3 parts"
        assert str(raised.value) == str(MisshapenTableError(_RULE, "no locator part, where it holds 3 parts"))
        assert (await shared.run(pid_in_shared, read=False)).value == before
        assert shared.replaced == 0

    async def test_a_part_not_in_key_order_arrives_as_itself_and_the_pool_goes_on(
        self, shared: SharedArrowPool
    ) -> None:
        before = (await shared.run(pid_in_shared, read=False)).value
        with pytest.raises(PartNotInKeyOrderError, match="does not say it is in key order"):
            await shared.run(raises_in_shared, "unordered", read=False)
        assert (await shared.run(pid_in_shared, read=False)).value == before
        assert shared.replaced == 0

    async def test_an_error_that_cannot_be_rebuilt_arrives_as_its_text_and_the_pool_goes_on(
        self, shared: SharedArrowPool
    ) -> None:
        """Flips if an error that pickles but cannot be rebuilt is sent as itself (it breaks the pool here)."""
        before = (await shared.run(pid_in_shared, read=False)).value
        with pytest.raises(RuntimeError, match=r"^_Unrebuildable: facts: refused$"):
            await shared.run(raises_in_shared, "unrebuildable", read=False)
        assert (await shared.run(pid_in_shared, read=False)).value == before
        assert shared.replaced == 0


class TestProcessWorkers:
    async def test_a_misshapen_table_arrives_as_itself_and_the_pool_goes_on(self, plain: ProcessWorkers) -> None:
        before = await plain.run(os.getpid)
        with pytest.raises(MisshapenTableError) as raised:
            await plain.run(raises_in_plain, "misshapen")
        assert raised.value.rule == _RULE
        assert raised.value.found == "no locator part, where it holds 3 parts"
        assert await plain.run(os.getpid) == before

    async def test_a_part_not_in_key_order_arrives_as_itself_and_the_pool_goes_on(self, plain: ProcessWorkers) -> None:
        before = await plain.run(os.getpid)
        with pytest.raises(PartNotInKeyOrderError, match="does not say it is in key order"):
            await plain.run(raises_in_plain, "unordered")
        assert await plain.run(os.getpid) == before

    async def test_an_error_that_cannot_be_rebuilt_arrives_as_its_text_and_the_pool_goes_on(
        self, plain: ProcessWorkers
    ) -> None:
        before = await plain.run(os.getpid)
        with pytest.raises(RuntimeError, match=r"^_Unrebuildable: facts: refused$"):
            await plain.run(raises_in_plain, "unrebuildable")
        assert await plain.run(os.getpid) == before

    async def test_an_inline_job_s_error_is_its_own(self, plain: ProcessWorkers) -> None:
        """inline, nothing crosses a process: the job's error is raised as it is, rebuildable or not."""
        with pytest.raises(_Unrebuildable):
            await plain.run(raises_in_plain, "unrebuildable", inline=True)


class TestTheProcessWorkersInitializer:
    async def test_each_worker_runs_the_pool_s_initializer_as_it_starts(self) -> None:
        """Flips if a pool's initializer is not run in its workers (a test rig or consumer cannot prepare them)."""
        made = ProcessWorkers(
            workers=2, name="prepared", initializer=_prepare, initargs=("THREETEARS_TEST_PREPARED", "yes")
        )
        try:
            answers = await made.run_each(_environment, [("THREETEARS_TEST_PREPARED",)] * 4)
        finally:
            await made.close()
        assert answers == ["yes"] * 4
        assert os.environ.get("THREETEARS_TEST_PREPARED") is None

    def test_initializer_arguments_that_are_not_plain_data_are_refused(self) -> None:
        with pytest.raises(TypeError, match="initializer arguments"):
            ProcessWorkers(workers=1, name="prepared", initializer=_prepare, initargs=(object(),))
