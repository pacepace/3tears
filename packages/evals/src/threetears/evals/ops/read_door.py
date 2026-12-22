"""What the blind read's door and the claim read's share: whether the job a read names still holds it.

The two doors (:mod:`threetears.evals.ops.blind_reads`, :mod:`threetears.evals.ops.claim_reads`) keep their own
documents, words and rules; a step both take the same way is here once, so a fix to it reaches both.
"""

from __future__ import annotations

from threetears.evals.kernel.errors import NotFoundError
from threetears.evals.ops.host import OpsHost
from threetears.evals.ops.jobs import ACTION_JOB_PREFIX, job_poll

__all__ = ["job_under_way"]


async def job_under_way(host: OpsHost, record_id: str | None, scope_id: str) -> bool:
    """Whether the job a read names as its latest is still running, so another may not start.

    A job whose record is gone has ended: a core reset deletes job records and keeps the reads, which are durable, and
    a read that waited on a record nothing will write again could never be taken up.

    :param host: The host whose store holds the job's record.
    :param record_id: The job's record id, as the read names it; None where it names none.
    :param scope_id: The scope the read lives in.
    :return: Whether the job is running.
    """
    if record_id is None:
        return False
    try:
        return not (await job_poll(host, f"{ACTION_JOB_PREFIX}{record_id}", scope_id)).done
    except NotFoundError:
        return False
