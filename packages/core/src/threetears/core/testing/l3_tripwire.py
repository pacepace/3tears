"""Every way to L3 rigged to fail loudly, in the test's process and in each worker a pool starts: how a test shows a
run sent no L3 statement, never infers it.

A file set that follows a copy is made with no L3 statement (owner, 2026-12-02). Its stages take no L3 handle, so
"none sent" is shown by making every L3 handle unusable while they run: every function of the 3tears L3 handles
(``NatsProxyL3Backend``, every request of which goes through its ``nats_request_bytes``; ``SqlL3Backend``), the
driver's connects (``asyncpg.connect``, ``asyncpg.create_pool``), the whole-table copies' reads
(``complete_copy.read_l3_rows``, ``read_l3_arrow``), and any TCP connect at all (L3 and the broker are reached over
TCP; a pool's own pipes are Unix sockets and pass). Each use writes one line to a record file, then raises
:class:`L3TouchedError`: the record says it even where a caller swallows the error.

A pool's workers are rigged by :func:`install` as the pool's initializer (``SharedArrowPool(initializer=install,
initargs=(record,))``; a ``ProcessWorkers``' worker by running :func:`install` as its first job, which holds for the
process's life); the test's process by :func:`tripwires` under ``monkeypatch``. Moved here from the reports product's
tests with the update pass (``cut_updates``), so both repos' tests rig the same doors.
"""

from __future__ import annotations

import inspect
import os
import socket
from collections.abc import Callable
from pathlib import Path
from typing import Any

import asyncpg

from threetears.core.backends.nats_proxy import NatsProxyL3Backend
from threetears.core.backends.sql import SqlL3Backend
from threetears.core.collections import complete_copy
from threetears.core.shared_arrow import JobContext

__all__ = ["L3TouchedError", "install", "touch_l3_job", "tripwires", "uses"]

#: the L3 handles every function of which fails
_HANDLES: tuple[type, ...] = (NatsProxyL3Backend, SqlL3Backend)
#: the network families L3 is reached over
_TCP = frozenset({socket.AF_INET, socket.AF_INET6})


class L3TouchedError(RuntimeError):
    """L3 was used while it was rigged to fail."""


def _touched(record: str, what: str) -> L3TouchedError:
    with Path(record).open("a") as written:
        written.write(f"{os.getpid()} {what}\n")
    return L3TouchedError(f"L3 used while a file-set update was made: {what}")


def _failing(record: str, what: str) -> Callable[..., Any]:
    def failing(*_args: Any, **_kwargs: Any) -> Any:
        raise _touched(record, what)

    return failing


def _failing_connect(record: str, connect: Callable[..., Any]) -> Callable[..., Any]:
    def guarded(self: socket.socket, address: Any) -> Any:
        if self.family in _TCP:
            raise _touched(record, f"TCP connect to {address!r}")
        return connect(self, address)

    return guarded


def tripwires(record: str) -> list[tuple[object, str, Any]]:
    """each ``(owner, name, replacement)`` that rigs L3 to fail, for ``monkeypatch.setattr`` in the test's process.

    :param record: the file each use is written to
    :ptype record: str
    :return: the replacements
    :rtype: list[tuple[object, str, Any]]
    """
    found: list[tuple[object, str, Any]] = []
    for handle in _HANDLES:
        for name, member in vars(handle).items():
            if not name.startswith("__") and inspect.isfunction(member):
                found.append((handle, name, _failing(record, f"{handle.__name__}.{name}")))
    found += [
        (asyncpg, "connect", _failing(record, "asyncpg.connect")),
        (asyncpg, "create_pool", _failing(record, "asyncpg.create_pool")),
        (complete_copy, "read_l3_rows", _failing(record, "complete_copy.read_l3_rows")),
        (complete_copy, "read_l3_arrow", _failing(record, "complete_copy.read_l3_arrow")),
        (socket.socket, "connect", _failing_connect(record, socket.socket.connect)),
        (socket.socket, "connect_ex", _failing_connect(record, socket.socket.connect_ex)),
    ]
    return found


def install(record: str) -> None:
    """rig L3 to fail in this process for good: a pool worker's initializer, or a worker's first job.

    :param record: the file each use is written to
    :ptype record: str
    :return: nothing
    :rtype: None
    """
    for owner, name, replacement in tripwires(record):
        setattr(owner, name, replacement)


def uses(record: str) -> list[str]:
    """each use written so far, ``pid what``, from every process rigged with ``record``.

    :param record: the file
    :ptype record: str
    :return: the lines
    :rtype: list[str]
    """
    path = Path(record)
    return path.read_text().splitlines() if path.exists() else []


def touch_l3_job(context: JobContext, what: str) -> str:
    """a worker job that uses L3, for the tripwire's own test: a statement on the rail's handle, or a TCP connect.

    :param context: the job's context
    :ptype context: JobContext
    :param what: ``statement`` or ``connect``
    :ptype what: str
    :return: what it caught
    :rtype: str
    """
    del context
    caught = "nothing"
    try:
        if what == "statement":
            NatsProxyL3Backend.fetch(None, "SELECT 1")  # type: ignore[arg-type,unused-coroutine]
        else:
            socket.create_connection(("127.0.0.1", 5432), timeout=1)
    except L3TouchedError as raised:
        caught = str(raised)
    return caught
