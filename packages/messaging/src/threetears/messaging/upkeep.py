"""what the service does by itself every half minute, on one pod: end what ran out of time, say what was not heard of, and
take away what was kept long enough.

It is a job of ``threetears.scheduled_jobs``. A service routes :data:`UPKEEP_JOB` to :func:`upkeep_dispatch` in its tick, and
calls :func:`ensure_upkeep` when it starts.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any, Final
from uuid import UUID

from threetears.conversations.requests import ConversationRequest, Delivery, DeliveryStatus
from threetears.core.keyed import delete_before
from threetears.observe import cancel_and_wait, contain, get_logger
from threetears.scheduled_jobs import (
    DispatchCallback,
    JobFireCollection,
    JobFireResult,
    JobTrigger,
    ScheduledJobCollection,
    scheduled_tick_job,
)
from threetears.scheduled_jobs.entities import ScheduledJobEntity

from threetears.messaging.messenger import Messenger
from threetears.messaging.permissions import named_id
from threetears.messaging.rights import ACTS_FOR

__all__ = ["UPKEEP_JOB", "ensure_upkeep", "forget_runs", "looking_after", "upkeep_dispatch"]

log = get_logger(__name__)

#: the kind of the job, which a service's tick routes by
UPKEEP_JOB: Final[str] = "messaging.look_after"

#: the job's own ids: there is one for the whole service, whichever pod starts first
_PARTITION: Final[UUID] = UUID("0c5d6ad0-6f0b-5a3f-9f0e-6a1f5f6c2b11")
_JOB: Final[UUID] = UUID("0c5d6ad0-6f0b-5a3f-9f0e-6a1f5f6c2b12")

#: how many runs one statement takes away, and how many statements one turn has
_STEP: Final[int] = 500
_MOST_STEPS: Final[int] = 10


async def _look_after(messenger: Messenger) -> None:
    """look once at everything that is silent. Safe to do twice: each thing is told once.

    :param messenger: the messenger
    :ptype messenger: Messenger
    :return: nothing
    :rtype: None
    """

    async def why(request: ConversationRequest, row: Delivery) -> str:
        return await messenger.why_waiting(request, row)

    for request, row in await messenger.broker.look_at_silent(why):
        for inbox_id in filter(None, (named_id(address.namespace) for address in request.to)):
            inbox = await messenger.rights.inbox(request.customer_id, inbox_id)
            if inbox is None:
                continue
            about = {
                "why": "silent" if row.status is not DeliveryStatus.PENDING else "waiting",
                "with": str(row.reader),
            }
            for person in await messenger.rights.in_charge_of(inbox):
                await messenger.broker.tell(request, "stuck", to=person, by=row.reader, about=about)


async def _end_overdue(messenger: Messenger) -> None:
    """end what ran out of time. The words of an old question nobody ever read go with it.

    :param messenger: the messenger
    :ptype messenger: Messenger
    :return: nothing
    :rtype: None
    """
    for ended in await messenger.broker.expire_due():
        await messenger.broker.forget_if_unread(ended.request, messenger.rights.limits.kept, keep=(ACTS_FOR,))


def upkeep_dispatch(
    messenger: Messenger, *, sweeps: Mapping[str, Callable[[], Awaitable[object]]] | None = None
) -> DispatchCallback:
    """the handler a service's tick runs for :data:`UPKEEP_JOB`.

    :param messenger: the messenger
    :ptype messenger: Messenger
    :param sweeps: what else is done each time, by what it is called in the log. Each does a little, and may be done twice
    :ptype sweeps: Mapping[str, Callable[[], Awaitable[object]]] | None
    :return: the handler
    :rtype: DispatchCallback
    """
    kept = messenger.rights.limits.kept
    steps: dict[str, Callable[[], Awaitable[object]]] = {
        "ending what ran out of time": lambda: _end_overdue(messenger),
        "ending what nobody took": lambda: messenger.broker.end_unread(kept),
        "taking old words away": lambda: messenger.broker.forget_words(kept, keep=(ACTS_FOR,)),
        "taking the digests of old words away": lambda: messenger.conversations.forget_words(kept),
        "looking after what is open": lambda: _look_after(messenger),
        **(sweeps or {}),
    }

    async def dispatch(_trigger: JobTrigger, _fire_id: UUID) -> JobFireResult:
        failed: list[str] = []
        for name, step in steps.items():
            try:
                await step()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # prawduct:allow prawduct/broad-except -- the other steps still run
                contain(exc, log=log, what=f"the messaging service's upkeep failed at {name}; it is tried again")
                failed.append(f"{name}: {type(exc).__name__}")
        return JobFireResult(status="failed", error="; ".join(failed)) if failed else JobFireResult(status="succeeded")

    return dispatch


async def ensure_upkeep(jobs: ScheduledJobCollection, *, every: timedelta = timedelta(seconds=30)) -> None:
    """have the job there, as often as asked. Every pod may call it as it starts.

    :param jobs: the scheduled jobs
    :ptype jobs: ScheduledJobCollection
    :param every: how often it runs
    :ptype every: timedelta
    :return: nothing
    :rtype: None
    """
    config = {"seconds": int(every.total_seconds())}
    held = await jobs.get((_PARTITION, _JOB))
    if held is not None and held.schedule_config == config:
        return
    now = datetime.now(UTC)
    row = {
        "partition_key": _PARTITION,
        "job_id": _JOB,
        "kind": UPKEEP_JOB,
        "payload": {},
        "schedule_type": "interval",
        "schedule_config": config,
        "status": "active",
        "next_fire_at": now,
        "date_updated": now,
        "missed_fire_policy": "coalesce",
        "name": "messaging upkeep",
    }
    await jobs.save_entity(ScheduledJobEntity(row, is_new=held is None, collection=jobs))


async def forget_runs(fires: JobFireCollection, *, older_than: timedelta = timedelta(days=1)) -> int:
    """take away the record of runs of this job that are long over, a step at a time: there are thousands a day.

    :param fires: the scheduled jobs' runs
    :ptype fires: JobFireCollection
    :param older_than: how long one is kept
    :ptype older_than: timedelta
    :return: how many went
    :rtype: int
    """
    swept = await delete_before(
        "job_fires",
        collection=fires,
        key=("partition_key", "fire_id"),
        column="actual_fired_at",
        before=datetime.now(UTC) - older_than,
        by={"job_id": _JOB},
        page=_STEP,
        most_pages=_MOST_STEPS,
    )
    return swept.deleted


@asynccontextmanager
async def looking_after(
    jobs: ScheduledJobCollection, fires: JobFireCollection, dispatch: DispatchCallback, nats: Any, *, every: timedelta
) -> AsyncGenerator[None]:
    """have the job run for as long as the block lasts, on whichever pod comes first each time.

    A pod that loses the database or NATS goes on with it when they are back.

    :param jobs: the scheduled jobs
    :ptype jobs: ScheduledJobCollection
    :param fires: their runs
    :ptype fires: JobFireCollection
    :param dispatch: what it does (:func:`upkeep_dispatch`)
    :ptype dispatch: DispatchCallback
    :param nats: the connection pods take turns by
    :ptype nats: Any
    :param every: how often it runs
    :ptype every: timedelta
    :return: nothing
    :rtype: AsyncGenerator[None]
    """
    await ensure_upkeep(jobs, every=every)

    async def ticking() -> None:
        while True:
            try:
                await scheduled_tick_job(jobs, fires, {UPKEEP_JOB: dispatch}, nats_client=nats)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # prawduct:allow prawduct/broad-except -- outlives a database that is away
                contain(exc, log=log, what="the messaging service's upkeep could not look for its turn; it looks again")
            # several looks between two runs, so that a pod that ends leaves no long gap
            await asyncio.sleep(every.total_seconds() / 3)

    task = asyncio.create_task(ticking(), name="messaging-upkeep")
    try:
        yield
    finally:
        await cancel_and_wait(task)
