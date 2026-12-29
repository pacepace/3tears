"""run a unit of statements again when YugabyteDB answers it with a transaction conflict it asks the client to retry:
a serialization conflict (SQLSTATE ``40001``) or a deadlock (``40P01``).

YugabyteDB answers a write that meets a concurrently committed one with ``SerializationError`` ("conflict with
concurrently committed data", kConflict) and asks the client to retry. Under READ COMMITTED it retries a statement
itself, but not always: the message says when it could not ("query layer retry isn't possible, ... some data was
already sent to the user"), and the conflict reaches the caller. PostgreSQL under READ COMMITTED raises no such
error for a plain write, so on PostgreSQL the unit runs once.

A deadlock is the same race met another way. One YugabyteDB statement writes its row and each of its index entries to
their own tablets at once, so two racing inserts of the same row can each take some of its keys first and wait on the
other for the rest; YugabyteDB's deadlock detector aborts one ("aborted to break a deadlock cycle", ``40P01``, its
query layer unable to retry it, as for the conflict above). ``NamespaceCollection.ensure_namespace``'s racing inserts
met it 113 times in 23,280 rounds of eight racers, its row's key and six index tablets in the cycle (2026-11-26).
PostgreSQL inserts a row's keys one at a time in one order, and its losers wait on the first, so it never deadlocks
there. PostgreSQL documents a deadlock failure as one to retry like a serialization failure (13.4, "Serialization
Failure Handling"); the attempt was aborted, so retrying it is safe on the same terms.

The unit is re-run whole, so it must be safe to run again: idempotent, or reading again what it decides on (a
lookup before an insert). A conflict or a deadlock aborts the statement's transaction, so a unit that is ONE
transaction left nothing written when it failed. A unit of several is run again from its first, those that committed
included: each must be safe to repeat (an upsert, a delete by key). One store or collection call that commits as it
goes, a load from files or a batch run statement by statement among them, never raises these errors
(``utils/_run_again.py`` names each), so handed here it is run once.

**A unit run again says so.** A refusal that is run again reaches no caller, so it is recorded here: a WARNING at the
unit's first refusal; an INFO with its runs and seconds when a later run answers (one refused at its last run is raised,
the caller's to report); and ``threetears_serialization_reruns_total{what}``, counted at every refusal run again. So a unit
logs two lines at most however often it is refused, and contention is a rate to watch.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable, Mapping
from typing import Any, TypeVar

from threetears.core.utils._run_again import RUN_AGAIN_ERRORS
from threetears.observe import get_logger
from threetears.observe.metrics import counter

__all__ = ["retry_serialization_conflicts"]

log = get_logger(__name__)

_RERUNS = counter(
    "threetears_serialization_reruns_total",
    description="units of statements the database refused with a conflict or a deadlock that were run again, by unit",
    label_names=("what",),
)

_T = TypeVar("_T")


async def retry_serialization_conflicts(
    attempt: Callable[[], Awaitable[_T]],
    *,
    attempts: int,
    first_wait: float,
    what: str = "a unit of statements",
    extra: Mapping[str, Any] | None = None,
) -> _T:
    """``attempt()``'s answer, run again while it raises ``asyncpg.SerializationError`` or
    ``asyncpg.DeadlockDetectedError``; any other error, or the conflict on the last attempt, is raised.

    :param attempt: the unit, re-runnable (see the module)
    :ptype attempt: Callable[[], Awaitable[_T]]
    :param attempts: the runs tried, at least one
    :ptype attempts: int
    :param first_wait: seconds before the first retry, doubled for each after
    :ptype first_wait: float
    :param what: the unit in the log and the metric, one of a few fixed phrases (it is a metric's label): "a load's
        transaction"
    :ptype what: str
    :param extra: what else the log names of this unit (its table, its index)
    :ptype extra: Mapping[str, Any] | None
    :return: what the first attempt that did not conflict answered
    :rtype: _T
    :raises asyncpg.SerializationError: when every attempt conflicts (the last one's error)
    :raises asyncpg.DeadlockDetectedError: when every attempt conflicts and the last was a deadlock
    :raises ValueError: when ``attempts`` is under one
    """
    if attempts < 1:
        raise ValueError(f"a unit is tried at least once, not {attempts!r} times")
    wait = first_wait
    began = time.monotonic()
    for tried in range(1, attempts + 1):
        try:
            answer = await attempt()
        except RUN_AGAIN_ERRORS as refused:
            if tried == attempts:
                raise
            _RERUNS.labels(what=what).inc()
            if tried == 1:
                log.warning(
                    "the database refused this work and asks for it to be run again; running it again",
                    extra={
                        "extra_data": {
                            **(extra or {}),
                            "what": what,
                            "sqlstate": refused.sqlstate,
                            "error": str(refused),
                            "runs_allowed": attempts,
                        }
                    },
                )
            await asyncio.sleep(wait)
            wait *= 2
            continue
        if tried > 1:
            log.info(
                "work the database refused went through when run again",
                extra={
                    "extra_data": {
                        **(extra or {}),
                        "what": what,
                        "runs": tried,
                        "seconds": round(time.monotonic() - began, 3),
                    }
                },
            )
        return answer
    raise AssertionError("unreachable: the last attempt returns or raises")
