"""executors that keep every finished piece of work, for the tests that a driver is collectable the moment it is dropped.

a :class:`concurrent.futures.ThreadPoolExecutor` worker drops its work item -- the callable, and the future with
its result or exception -- only AFTER the result is set, so the awaiting caller can resume and drop the driver
while the worker still holds them (the 2026-12-03 flake of ``test_init_registers_finalize``). keeping every
submission for the test's length turns that moment into a certainty.

deliberately NOT in the public API: only the test suite imports it.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Any

import pytest

from threetears.datasources.drivers import sync_bridge

__all__ = ["keep_executor_work"]


class _KeepingExecutor(ThreadPoolExecutor):
    """a thread pool that keeps each submission's callable, arguments and future after it finished."""

    def __init__(self, kept: list[Any], *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._kept = kept

    def submit(self, fn: Callable[..., Any], /, *args: Any, **kwargs: Any) -> Future[Any]:
        """run ``fn`` on the pool, and keep it, its arguments and its future.

        :param fn: the callable
        :ptype fn: Callable[..., Any]
        :param args: its positional arguments
        :ptype args: Any
        :param kwargs: its keyword arguments
        :ptype kwargs: Any
        :return: its future
        :rtype: Future[Any]
        """
        future = super().submit(fn, *args, **kwargs)
        self._kept.append((fn, args, kwargs, future))
        return future


def keep_executor_work(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """make the drivers' bridge executors and the running loop's default executor keep all their work.

    call from inside the test's running loop, before the driver is built. the loop shuts its default
    executor down when it closes.

    :param monkeypatch: pytest's attribute patcher; undoes the bridge's executor class at teardown
    :ptype monkeypatch: pytest.MonkeyPatch
    :return: every submission kept so far, as ``(fn, args, kwargs, future)``
    :rtype: list[Any]
    """
    kept: list[Any] = []

    def _executor(*args: Any, **kwargs: Any) -> ThreadPoolExecutor:
        return _KeepingExecutor(kept, *args, **kwargs)

    monkeypatch.setattr(sync_bridge, "ThreadPoolExecutor", _executor)
    asyncio.get_running_loop().set_default_executor(_KeepingExecutor(kept, max_workers=4))
    return kept
