"""
timeouts through scheduled-jobs.

a request with ``expires_at`` times out through the same settle path an answer
takes (:meth:`~threetears.conversations.requests.broker.RequestBroker.expire`),
so the consumer gets a resume value and audit fires as for any other outcome.

the consumer schedules a one-shot job of kind :data:`EXPIRY_JOB_KIND` at the
request's ``expires_at`` with :func:`expiry_job_payload` as its payload, and
routes that kind to :func:`expiry_dispatch` in its tick's ``DispatchRoutes``.
a consumer without scheduled-jobs calls
:meth:`~threetears.conversations.requests.broker.RequestBroker.expire_due` from
its own loop instead.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any, Final
from uuid import UUID

from threetears.conversations.requests.broker import AnswerResult, RequestBroker
from threetears.conversations.requests.model import ConversationRequest, RequestRefused
from threetears.observe import get_logger
from threetears.scheduled_jobs import JobFireResult, JobTrigger

__all__ = [
    "EXPIRY_JOB_KIND",
    "expiry_dispatch",
    "expiry_job_payload",
]

log = get_logger(__name__)

#: the scheduled-jobs kind a request's timeout fires as.
EXPIRY_JOB_KIND: Final[str] = "conversation_request.expire"

#: what a timed-out request hands the consumer: its resume value goes to the paused graph.
ExpiredCallback = Callable[[AnswerResult], Awaitable[None]]


def expiry_job_payload(request: ConversationRequest) -> dict[str, Any]:
    """
    the payload of a request's timeout job.

    :param request: the request with ``expires_at``
    :ptype request: ConversationRequest
    :return: ``{"customer_id", "request_id"}`` as strings
    :rtype: dict[str, Any]
    """
    return {"customer_id": str(request.customer_id), "request_id": str(request.request_id)}


def expiry_dispatch(
    broker: RequestBroker,
    on_expired: ExpiredCallback,
) -> Callable[[JobTrigger, UUID], Awaitable[JobFireResult]]:
    """
    the dispatch callback for :data:`EXPIRY_JOB_KIND`.

    the fire expires the request and hands the result to ``on_expired``, which
    resumes the paused graph with ``result.resume`` when there is one. a request
    an answer settled first is reported settled and left alone.

    :param broker: the broker
    :ptype broker: RequestBroker
    :param on_expired: called with what the expiry did
    :ptype on_expired: ExpiredCallback
    :return: the callback for the tick's ``DispatchRoutes``
    :rtype: Callable[[JobTrigger, UUID], Awaitable[JobFireResult]]
    """

    async def dispatch(trigger: JobTrigger, fire_id: UUID) -> JobFireResult:
        """
        expire one request.

        :param trigger: the fire; its payload names the request
        :ptype trigger: JobTrigger
        :param fire_id: the fire's id
        :ptype fire_id: UUID
        :return: ``succeeded``, or ``failed`` with the refusal
        :rtype: JobFireResult
        """
        customer_id = UUID(str(trigger.payload["customer_id"]))
        request_id = UUID(str(trigger.payload["request_id"]))
        try:
            result = await broker.expire(customer_id, request_id)
        except RequestRefused as refused:
            log.warning(
                "a request's timeout fire was refused",
                extra={"request_id": str(request_id), "fire_id": str(fire_id), "refusal": refused.code},
            )
            return JobFireResult(status="failed", error=refused.code)
        await on_expired(result)
        return JobFireResult(output={"status": result.request.status.value})

    return dispatch
