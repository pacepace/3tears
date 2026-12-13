"""how the BigQuery store runs one job.

Every statement the store sends is one query job, run the same way:

* **off the loop.** The client is synchronous; sending a job and waiting for it happen on a worker thread.
* **once.** The store names the job itself and tells the client not to re-run it, so a statement that writes is
  never sent twice by a retry the caller cannot see. A send the network repeated is refused by BigQuery as an id
  already taken, and the job the first send made is the one waited for.
* **to its end.** A caller cancelled while its job runs asks BigQuery to stop the job and waits until it has ended
  before the cancellation is raised, so nothing the caller does next can run beside it.

A refusal Postgres has an exception class for is raised as that class (:mod:`.errors`).
"""

from __future__ import annotations

import asyncio
import threading
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final

from google.api_core import exceptions as google_exceptions
from google.cloud import bigquery

from threetears.core.backends.bigquery.errors import as_postgres
from threetears.observe import contained, get_logger

if TYPE_CHECKING:
    from threetears.core.backends.bigquery.values import QueryParameter

__all__ = ["Answer", "outlast", "run_job"]

log = get_logger(__name__)

_JOB_ID_PREFIX: Final = "tt3_"
_SESSION_PROPERTY: Final = "session_id"


@dataclass(frozen=True, slots=True)
class Answer:
    """what one job answered."""

    #: the rows it returned, each keyed by column; empty for a statement that returns none
    rows: list[dict[str, Any]]
    #: how many rows a statement that writes changed; ``0`` for any other
    affected: int
    #: the session the job ran in or opened; ``None`` when it ran in none
    session: str | None


class _Flight:
    """one job between its caller and the worker thread that sends it.

    The thread tells it the job once BigQuery has it; a cancelled caller tells it the job is abandoned. Whichever
    comes second sees the other, so an abandoned job is always asked to stop.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._job: bigquery.QueryJob | None = None
        self._abandoned = False

    def sent(self, job: bigquery.QueryJob) -> bool:
        """record that BigQuery has ``job``.

        :param job: the job
        :ptype job: bigquery.QueryJob
        :return: ``True`` when the caller has already abandoned it
        :rtype: bool
        """
        with self._lock:
            self._job = job
            return self._abandoned

    def abandon(self) -> bigquery.QueryJob | None:
        """record that the caller no longer waits.

        :return: the job when BigQuery already has it, else ``None``
        :rtype: bigquery.QueryJob | None
        """
        with self._lock:
            self._abandoned = True
            return self._job


def _stop(job: bigquery.QueryJob) -> None:
    """ask BigQuery to stop ``job``; a job that cannot be asked still ends on its own.

    :param job: the job
    :ptype job: bigquery.QueryJob
    :return: nothing
    :rtype: None
    """
    with contained("bigquery job not cancelled", log=log, extra={"job_id": getattr(job, "job_id", None)}):
        job.cancel()


def _abandon(flight: _Flight) -> None:
    """stop the job of ``flight`` if BigQuery has it; otherwise its thread stops it once sent.

    :param flight: the job's flight
    :ptype flight: _Flight
    :return: nothing
    :rtype: None
    """
    job = flight.abandon()
    if job is not None:
        _stop(job)


def _fly(
    client: bigquery.Client,
    flight: _Flight,
    sql: str,
    parameters: Sequence[QueryParameter],
    session: str | None,
    opens_session: bool,
    dataset: bigquery.DatasetReference | None,
) -> Answer:
    """send one job and wait for its answer; runs on a worker thread.

    :param client: the client
    :ptype client: bigquery.Client
    :param flight: the job's flight
    :ptype flight: _Flight
    :param sql: the statement or script, in GoogleSQL
    :ptype sql: str
    :param parameters: its parameters
    :ptype parameters: Sequence[QueryParameter]
    :param session: the session to run it in, or ``None``
    :ptype session: str | None
    :param opens_session: whether the job opens a session
    :ptype opens_session: bool
    :param dataset: the dataset an unqualified table name is looked up in, or ``None``
    :ptype dataset: bigquery.DatasetReference | None
    :return: what it answered
    :rtype: Answer
    :raises google.api_core.exceptions.GoogleAPICallError: when BigQuery refuses the job or it fails
    """
    config = bigquery.QueryJobConfig(query_parameters=list(parameters))
    if dataset is not None:
        config.default_dataset = dataset
    if opens_session:
        config.create_session = True
    if session is not None:
        config.connection_properties = [bigquery.ConnectionProperty(_SESSION_PROPERTY, session)]
    job_id = f"{_JOB_ID_PREFIX}{uuid.uuid7().hex}"
    try:
        job = client.query(sql, job_config=config, job_id=job_id, job_retry=None)
    except google_exceptions.Conflict:
        # the id is this call's own, so the job holding it is the one an earlier send of this request made
        # a job is looked up where it runs, which is where the dataset is when the client names no location
        where = client.location
        if where is None and dataset is not None:
            where = client.get_dataset(dataset).location
        job = client.get_job(job_id, location=where)  # type: ignore[assignment]
    if flight.sent(job):
        _stop(job)
    rows = [dict(row.items()) for row in job.result()]
    held = job.session_info
    return Answer(
        rows=rows,
        affected=job.num_dml_affected_rows or 0,
        session=held.session_id if held is not None else session,
    )


async def outlast(running: asyncio.Future[Any]) -> None:
    """wait for ``running`` to end, through any further cancellation, which is raised once it has.

    :param running: what is waited for
    :ptype running: asyncio.Future[Any]
    :return: nothing
    :rtype: None
    :raises asyncio.CancelledError: when the awaiting task is cancelled again, after ``running`` has ended
    """
    try:
        await asyncio.wait({running})
    except asyncio.CancelledError:
        await outlast(running)
        raise
    finally:
        if running.done() and not running.cancelled():
            running.exception()  # retrieved, so the loop does not report it as never retrieved


async def run_job(
    client: bigquery.Client,
    sql: str,
    parameters: Sequence[QueryParameter],
    *,
    session: str | None = None,
    opens_session: bool = False,
    dataset: bigquery.DatasetReference | None = None,
) -> Answer:
    """run one job and answer what it returned.

    :param client: the client
    :ptype client: bigquery.Client
    :param sql: the statement or script, in GoogleSQL
    :ptype sql: str
    :param parameters: its parameters
    :ptype parameters: Sequence[QueryParameter]
    :param session: the session to run it in, or ``None``
    :ptype session: str | None
    :param opens_session: whether the job opens a session, which the answer then names
    :ptype opens_session: bool
    :param dataset: the dataset an unqualified table name is looked up in, or ``None``
    :ptype dataset: bigquery.DatasetReference | None
    :return: what it answered
    :rtype: Answer
    :raises asyncpg.PostgresError: for a refusal Postgres has a class for (:func:`.errors.as_postgres`)
    :raises google.api_core.exceptions.GoogleAPICallError: for any other refusal or failure
    :raises asyncio.CancelledError: when the caller was cancelled, after the job has ended
    """
    flight = _Flight()
    running = asyncio.ensure_future(
        asyncio.to_thread(_fly, client, flight, sql, parameters, session, opens_session, dataset)
    )
    try:
        return await asyncio.shield(running)
    except asyncio.CancelledError:
        stopping = asyncio.ensure_future(asyncio.to_thread(_abandon, flight))
        await outlast(asyncio.gather(stopping, running, return_exceptions=True))
        raise
    except google_exceptions.GoogleAPICallError as exc:
        raised = as_postgres(exc)
        if raised is None:
            raise
        raise raised from exc
