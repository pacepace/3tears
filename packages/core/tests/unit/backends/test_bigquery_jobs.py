"""how the BigQuery store runs one job: off the loop, under its own job id, stopped when its caller is cancelled."""

from __future__ import annotations

import asyncio
import threading
import types
from typing import Any

import asyncpg
import pytest
from google.api_core import exceptions as google_exceptions
from google.cloud import bigquery
from google.cloud.bigquery.table import Row

from packages.core.tests.unit.backends.bigquery_refusals import google_refusal
from threetears.core.backends.bigquery.jobs import Answer, run_job


class _SessionInfo:
    def __init__(self, session_id: str) -> None:
        self.session_id = session_id


class _Job:
    """a query job as the client hands it back."""

    def __init__(
        self,
        rows: list[dict[str, Any]] | None = None,
        *,
        affected: int | None = None,
        session: str | None = None,
        refusal: Exception | None = None,
        held: threading.Event | None = None,
    ) -> None:
        self._rows = rows or []
        self.num_dml_affected_rows = affected
        self.session_info = _SessionInfo(session) if session is not None else None
        self._refusal = refusal
        self._held = held
        self.cancelled = threading.Event()
        self.result_thread: int | None = None

    def result(self) -> list[Row]:
        self.result_thread = threading.get_ident()
        if self._held is not None:
            # a job that runs until it is cancelled, as a long statement does
            self.cancelled.wait(timeout=5)
            raise google_refusal(
                google_exceptions.GoogleAPICallError, "Job execution was cancelled: User requested cancellation"
            )
        if self._refusal is not None:
            raise self._refusal
        return [Row(tuple(row.values()), {name: index for index, name in enumerate(row)}) for row in self._rows]

    def cancel(self) -> bool:
        self.cancelled.set()
        return True


class _Client:
    """the part of ``bigquery.Client`` a job is run through."""

    def __init__(self, job: _Job, *, submit_refusal: Exception | None = None) -> None:
        self.location: str | None = "US"
        self._job = job
        self._submit_refusal = submit_refusal
        self.submitted: list[dict[str, Any]] = []
        self.fetched: list[tuple[str, str | None]] = []

    def query(self, sql: str, *, job_config: bigquery.QueryJobConfig, job_id: str, job_retry: Any) -> _Job:
        self.submitted.append({"sql": sql, "config": job_config, "job_id": job_id, "job_retry": job_retry})
        if self._submit_refusal is not None:
            raise self._submit_refusal
        return self._job

    def get_job(self, job_id: str, *, location: str | None = None) -> _Job:
        self.fetched.append((job_id, location))
        return self._job

    def get_dataset(self, dataset: bigquery.DatasetReference) -> Any:
        return types.SimpleNamespace(location="europe-west2")


async def test_a_job_answers_its_rows_its_count_and_its_session() -> None:
    client = _Client(_Job([{"id": "a", "n": 1}, {"id": "b", "n": 2}], affected=2, session="s-1"))
    answer = await run_job(client, "SELECT id, n FROM t", [])  # type: ignore[arg-type]
    assert answer == Answer(rows=[{"id": "a", "n": 1}, {"id": "b", "n": 2}], affected=2, session="s-1")


async def test_a_statement_that_changes_no_table_counts_no_rows() -> None:
    client = _Client(_Job([{"x": 1}]))
    answer = await run_job(client, "SELECT 1 AS x", [])  # type: ignore[arg-type]
    assert answer.affected == 0
    assert answer.session is None


async def test_a_job_is_sent_once_under_an_id_the_store_chose() -> None:
    client = _Client(_Job())
    parameter = bigquery.ScalarQueryParameter("p1", "STRING", "a")
    await run_job(client, "SELECT @p1", [parameter])  # type: ignore[arg-type]
    await run_job(client, "SELECT @p1", [parameter])  # type: ignore[arg-type]
    first, second = client.submitted
    assert first["job_id"].startswith("tt3_")
    assert first["job_id"] != second["job_id"]
    # the client re-running a statement on its own could write twice
    assert first["job_retry"] is None
    assert first["config"].query_parameters == [parameter]
    assert first["config"].create_session is None
    assert not first["config"].connection_properties


async def test_a_job_may_open_a_session_or_run_in_one() -> None:
    client = _Client(_Job(session="s-9"))
    opened = await run_job(client, "BEGIN TRANSACTION", [], opens_session=True)  # type: ignore[arg-type]
    await run_job(client, "SELECT 1", [], session=opened.session)  # type: ignore[arg-type]
    first, second = client.submitted
    assert first["config"].create_session is True
    held = second["config"].connection_properties
    assert [(prop.key, prop.value) for prop in held] == [("session_id", "s-9")]


async def test_a_job_looks_unqualified_tables_up_in_the_dataset_it_is_given() -> None:
    client = _Client(_Job())
    dataset = bigquery.DatasetReference("a-project", "a_dataset")
    await run_job(client, "SELECT 1 FROM t", [], dataset=dataset)  # type: ignore[arg-type]
    await run_job(client, "SELECT 1", [])  # type: ignore[arg-type]
    first, second = client.submitted
    assert first["config"].default_dataset == dataset
    assert second["config"].default_dataset is None


async def test_a_job_runs_off_the_loop() -> None:
    job = _Job()
    await run_job(_Client(job), "SELECT 1", [])  # type: ignore[arg-type]
    assert job.result_thread is not None
    assert job.result_thread != threading.get_ident()


async def test_a_refusal_postgres_has_a_class_for_is_raised_as_that_class() -> None:
    client = _Client(_Job(refusal=google_refusal(google_exceptions.BadRequest, "3tears:23505:t_pkey")))
    with pytest.raises(asyncpg.UniqueViolationError) as raised:
        await run_job(client, "SELECT 1", [])  # type: ignore[arg-type]
    assert isinstance(raised.value.__cause__, google_exceptions.BadRequest)


async def test_any_other_refusal_is_raised_as_bigquery_raised_it() -> None:
    client = _Client(_Job(refusal=google_refusal(google_exceptions.BadRequest, "Syntax error")))
    with pytest.raises(google_exceptions.BadRequest, match="Syntax error"):
        await run_job(client, "SELEC 1", [])  # type: ignore[arg-type]


async def test_a_job_whose_id_is_already_taken_is_the_one_an_earlier_send_made() -> None:
    client = _Client(
        _Job([{"x": 1}]), submit_refusal=google_refusal(google_exceptions.Conflict, "Already Exists: Job p:US.tt3_x")
    )
    answer = await run_job(client, "SELECT 1 AS x", [])  # type: ignore[arg-type]
    assert answer.rows == [{"x": 1}]
    assert client.fetched == [(client.submitted[0]["job_id"], "US")]


async def test_a_taken_id_is_looked_up_where_the_dataset_is_when_the_client_names_no_location() -> None:
    client = _Client(
        _Job([{"x": 1}]), submit_refusal=google_refusal(google_exceptions.Conflict, "Already Exists: Job p:EU.tt3_x")
    )
    client.location = None
    await run_job(client, "SELECT 1 AS x", [], dataset=bigquery.DatasetReference("proj", "ds"))  # type: ignore[arg-type]
    assert client.fetched == [(client.submitted[0]["job_id"], "europe-west2")]


async def test_a_cancelled_caller_stops_its_job_and_waits_for_it_to_end() -> None:
    job = _Job(held=threading.Event())
    running = asyncio.create_task(run_job(_Client(job), "SELECT slow()", []))  # type: ignore[arg-type]
    while job.result_thread is None:
        await asyncio.sleep(0.01)
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running
    assert job.cancelled.is_set()


async def test_a_caller_cancelled_before_its_job_is_sent_still_stops_it() -> None:
    job = _Job(held=threading.Event())
    client = _Client(job)
    sending = threading.Event()
    go_on = threading.Event()
    send = client.query

    def slow_send(sql: str, **kwargs: Any) -> _Job:
        sending.set()
        go_on.wait(timeout=5)
        return send(sql, **kwargs)

    client.query = slow_send  # type: ignore[method-assign]
    running = asyncio.create_task(run_job(client, "SELECT slow()", []))  # type: ignore[arg-type]
    await asyncio.to_thread(sending.wait, 5)
    running.cancel()
    await asyncio.sleep(0.05)
    assert not running.done()
    go_on.set()
    with pytest.raises(asyncio.CancelledError):
        await running
    assert job.cancelled.is_set()
