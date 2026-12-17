"""Where an L3 rail request's time goes on the caller's side: encoding it, waiting for the thread that encodes it, and
its round trip to the broker.

A replay's page writes ran at 0.43 s per 1k rows during a load, six times the database's COPY wire speed, and the
caller's line said only each request's whole time (2026-11-28). :class:`~threetears.core.backends.nats_proxy.
NatsProxyL3Backend` notes, into every :func:`timing_requests` open in the task, the parts it can see:

- ``encode_s``: the request built for the wire on the caller's side: a page's rows laid out as Arrow and written as an
  IPC stream, a statement's parameters converted, the JSON envelope and its proof, whether on a thread or the loop;
- ``encode_wait_s``: an offloaded build waiting for its thread to take it (the one copy build thread, or the default
  executor's): a queue on the caller's side, not the broker's;
- ``round_trip_s``: each request sent to answered (the NATS request), its retries' too; the broker's own parts
  (queued on its subject, its pool, its session's lock, the database) are inside it, and the broker logs those.

Timings only: a request is built, sent and answered exactly as before. Outside a :func:`timing_requests` nothing is
kept. Read on :data:`clock`, never the proxy's own deadline clock, so a test that moves or counts that one sees no
read of this one.

**Why here, not under** ``threetears.core.backends``: this module sends nothing and touches no backend; it is a
per-task counter the L3 handle writes into and its callers read (``collections.cut_update_costs`` meters a files
update with it, a consumer's file making proves with it that it sent no L3 request). Under ``backends`` a consumer's
"no L3 in this code" gate, which treats that whole package as L3 access, read the counter as an L3 read. It lived at
``threetears.core.backends.request_timing`` until 0.97.0; that path still re-exports every name here (the same
objects).
"""

from __future__ import annotations

import time
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

__all__ = [
    "RequestTimings",
    "built_here",
    "clock",
    "note_round_trip",
    "timed_build",
    "timing_requests",
]

#: the clock every part is read on, here and on the build's thread
clock: Callable[[], float] = time.perf_counter

#: every timing open in this task, innermost last: a part is added to each
_OPEN: ContextVar[tuple[RequestTimings, ...]] = ContextVar("l3_request_timings", default=())


@dataclass
class RequestTimings:
    """the caller-side parts of the L3 requests sent while it was open, summed.

    Each part is a float rebound whole on the event loop as a request's part ends, never from a build's thread.

    :ivar encode_s: building requests for the wire, on a thread or the loop
    :ivar encode_wait_s: offloaded builds waiting for their thread to take them
    :ivar round_trip_s: requests sent to answered, every attempt
    :ivar round_trips: how many requests were sent, every attempt
    """

    encode_s: float = 0.0
    encode_wait_s: float = 0.0
    round_trip_s: float = 0.0
    round_trips: int = 0


@contextmanager
def timing_requests() -> Iterator[RequestTimings]:
    """time the parts of every L3 request this task sends until the block ends (a timing inside another adds to both).

    :return: the timings, added to as requests are built and sent
    :rtype: Iterator[RequestTimings]
    """
    timings = RequestTimings()
    token = _OPEN.set((*_OPEN.get(), timings))
    try:
        yield timings
    finally:
        _OPEN.reset(token)


def _note_build(waited: float, ran: float) -> None:
    """add one build's wait for its thread and its own time to every timing open.

    :param waited: seconds it waited for its thread (0 on the loop)
    :ptype waited: float
    :param ran: seconds it ran
    :ptype ran: float
    :return: nothing
    :rtype: None
    """
    for each in _OPEN.get():
        each.encode_wait_s += waited
        each.encode_s += ran


def note_round_trip(seconds: float) -> None:
    """add one request's round trip, sent to answered or failed, to every timing open.

    :param seconds: the round trip
    :ptype seconds: float
    :return: nothing
    :rtype: None
    """
    for each in _OPEN.get():
        each.round_trip_s += seconds
        each.round_trips += 1


def built_here[T](build: Callable[..., T], *args: Any) -> T:
    """``build(*args)`` on the loop, timed as an encode with no wait.

    :param build: the build
    :ptype build: Callable[..., T]
    :param args: its arguments
    :ptype args: Any
    :return: what it returns
    :rtype: T
    """
    began = clock()
    try:
        return build(*args)
    finally:
        _note_build(0.0, clock() - began)


async def timed_build[T](
    run: Callable[[Callable[[], tuple[T, float, float]]], Awaitable[tuple[T, float, float]]],
    build: Callable[..., T],
    *args: Any,
) -> T:
    """``build(*args)`` handed to ``run`` (a thread), timed as an encode: its wait for the thread, then its run.

    The thread reads the clock and returns the readings with the result; the parts are added here, on the loop.

    :param run: hands a callable to a thread and awaits what it returns (``asyncio.to_thread``, the copy build thread)
    :ptype run: Callable[[Callable[[], tuple[T, float, float]]], Awaitable[tuple[T, float, float]]]
    :param build: the build
    :ptype build: Callable[..., T]
    :param args: its arguments
    :ptype args: Any
    :return: what the build returns
    :rtype: T
    """
    handed = clock()

    def timed() -> tuple[T, float, float]:
        """the build, with when it started and ended on its thread.

        :return: its result, its start and its end
        :rtype: tuple[T, float, float]
        """
        started = clock()
        return build(*args), started, clock()

    result, started, ended = await run(timed)
    _note_build(started - handed, ended - started)
    return result
