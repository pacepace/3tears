"""Where the engine's time and ids come from: a clock and an id source a caller may hand in, and their defaults.

The engine stamps what it stores with the time and gives it fresh ids. Each is handed in at one door. The clock goes to
:class:`~threetears.evals.kernel.EvalStorage` (``clock=``), which checks every reading of it (a time with no zone is
refused, an aware one answered in UTC) and hands it on as :attr:`~threetears.evals.kernel.EvalStorage.clock`: the job
manager stamps a run's ending on it, and a :class:`~threetears.evals.run.LaunchHost` over that storage stamps the runs
it launches, their subject snapshots and their take-ups on it. The id source goes to the
:class:`~threetears.evals.run.LaunchHost` (``ids=``), which names its leases' holder, every launch group it forms and
every run it launches from it; :class:`~threetears.evals.kernel.JobLeases` and
:class:`~threetears.evals.storage.SqliteDocumentStore` (its etags) take one of their own. A
:class:`~threetears.evals.run.LaunchGroup` keeps neither: its runs are stamped and named by the host they launch
under. A test that supplies them reads no wall clock and draws no id it did not supply on those paths; a host that
supplies none gets :func:`system_clock` and :func:`fresh_id`, which are what the engine has always read.

An id source answers a :class:`uuid.UUID`, so each caller formats it as it stores it (a document id as its string, an
etag as its hex) from one source. Ids stay time-ordered: a supplied source answers ids that sort in the order they
were minted, as :func:`uuid.uuid7` does, or the cursor-paged reads that order by id read out of order.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from datetime import UTC, datetime

__all__ = ["Clock", "IdSource", "fresh_id", "system_clock"]

#: What returns the current instant, timezone-aware (UTC). The engine's objects take one so a caller can fix it.
Clock = Callable[[], datetime]

#: What returns a fresh, time-ordered id. The engine's objects take one so a caller can fix it.
IdSource = Callable[[], uuid.UUID]


def system_clock() -> datetime:
    """The current instant on this process's clock, in UTC: the :data:`Clock` an object given none reads.

    :return: An aware datetime, in UTC.
    """
    return datetime.now(UTC)


def fresh_id() -> uuid.UUID:
    """A fresh uuid7: the :data:`IdSource` an object given none reads.

    :return: The id.
    """
    return uuid.uuid7()
