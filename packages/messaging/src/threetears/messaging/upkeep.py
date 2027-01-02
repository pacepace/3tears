"""what the service does by itself every half minute, on one pod: end what ran out of time, and say what was not heard of.

It is a job of ``threetears.scheduled_jobs``. A service routes :data:`UPKEEP_JOB` to :func:`upkeep_dispatch` in its tick, and
calls :func:`ensure_upkeep` when it starts.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Final
from uuid import UUID

from threetears.conversations.requests import ConversationRequest, Delivery, DeliveryStatus
from threetears.scheduled_jobs import DispatchCallback, JobFireResult, JobTrigger, ScheduledJobCollection
from threetears.scheduled_jobs.entities import ScheduledJobEntity

from threetears.messaging.messenger import Messenger
from threetears.messaging.permissions import named_id

__all__ = ["UPKEEP_JOB", "ensure_upkeep", "look_after", "upkeep_dispatch"]

#: the kind of the job, which a service's tick routes by
UPKEEP_JOB: Final[str] = "messaging.look_after"

#: the job's own ids: there is one for the whole service, whichever pod starts first
_PARTITION: Final[UUID] = UUID("0c5d6ad0-6f0b-5a3f-9f0e-6a1f5f6c2b11")
_JOB: Final[UUID] = UUID("0c5d6ad0-6f0b-5a3f-9f0e-6a1f5f6c2b12")


async def look_after(messenger: Messenger) -> None:
    """look once at everything that is open. Safe to do twice: each thing is told once.

    :param messenger: the messenger
    :ptype messenger: Messenger
    :return: nothing
    :rtype: None
    """
    await messenger.broker.expire_due()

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


def upkeep_dispatch(messenger: Messenger) -> DispatchCallback:
    """the handler a service's tick runs for :data:`UPKEEP_JOB`.

    :param messenger: the messenger
    :ptype messenger: Messenger
    :return: the handler
    :rtype: DispatchCallback
    """

    async def dispatch(_trigger: JobTrigger, _fire_id: UUID) -> JobFireResult:
        await look_after(messenger)
        return JobFireResult(status="succeeded")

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
