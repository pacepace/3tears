"""Where the search leaf's CPU runs: the host's worker pool, or the caller's own thread when it has none.

A fetched body is CPU that grows with the body: decoding it, fingerprinting it, reading it to text. On an event loop
that work holds every other task on the loop for as long as it runs (a 20 MB PDF's SHA-256 alone is ~9 ms on a
laptop). So the leaf hands each such job to the host's :class:`PageWorkers` (3tears-core's ``ProcessWorkers`` is one),
as a module function of a module that imports only what the job needs, with the body's bytes and plain values in and
plain values out. A host that passes no workers (an embedded consumer with no pool) runs the same functions on its own
thread, as it always has.

This module imports nothing but the standard library, so :mod:`threetears.search.extract` and
:mod:`threetears.search.standalone` share it without either importing the other's extra.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, Protocol

__all__ = ["PageWorkers", "run_job"]


class PageWorkers(Protocol):
    """Where the leaf runs a fetched body's CPU: decoding, fingerprinting and reading it to text, off the caller's loop.

    A host passes its worker pool (3tears-core's ``ProcessWorkers`` is one): each job is a module function of
    :mod:`threetears.search.page_read` or :mod:`threetears.search.received`, the body's bytes and plain values in,
    plain values out. The fetch stays on the caller's loop. Without one, the same functions run on the caller's
    thread, as an embedded host with no pool reads.
    """

    async def run(self, job: Callable[..., Any], *args: Any) -> Any:
        """``job(*args)`` in a worker; the caller's loop only waits.

        :param job: a module function, importable by name in a fresh process
        :ptype job: Callable[..., Any]
        :param args: its arguments: plain data
        :ptype args: Any
        :return: its answer: plain data
        :rtype: Any
        :raises concurrent.futures.process.BrokenProcessPool: when its worker died; Extract records the read failed,
            "try again", and the standalone transport raises it as ``TransportFailed``, "try again"
        :raises Exception: what the job raised, as the job raised it
        """
        ...


async def run_job(workers: PageWorkers | None, job: Callable[..., Any], *args: Any) -> Any:
    """``job(*args)`` in ``workers``, or here when there are none.

    :param workers: the host's pool, or None
    :ptype workers: PageWorkers | None
    :param job: a module function of :mod:`threetears.search.page_read` or :mod:`threetears.search.received`
    :ptype job: Callable[..., Any]
    :param args: its arguments
    :ptype args: Any
    :return: its answer
    :rtype: Any
    """
    if workers is None:
        return job(*args)
    return await workers.run(job, *args)
