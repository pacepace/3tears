"""A long operation started by one tool call and reported by another: one at a time, its outcome kept."""

from __future__ import annotations

import asyncio
import gc
import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from threetears.core.coordination.lease import KVLease
from threetears.core.testing.kv import FakeKvBucket, FakeNatsClient

from threetears.agent.tools.background_operation import (
    BackgroundOperation,
    OperationOutcome,
    OperationStatusTool,
    RequestOperationTool,
    RunEnded,
    SharedOutcome,
    SharedProgress,
    StartOperationTool,
)
from threetears.agent.tools.base_tool import CONFLICT, TOOL_NOT_READY


@dataclass
class _Gate:
    """an operation body the test releases by hand."""

    release: asyncio.Event
    calls: int = 0
    fail_with: Exception | None = None

    async def __call__(self) -> dict[str, int]:
        self.calls += 1
        await self.release.wait()
        if self.fail_with is not None:
            raise self.fail_with
        return {"rows": 3}


def _gate() -> _Gate:
    return _Gate(release=asyncio.Event())


async def test_a_started_operation_runs_in_the_background_and_keeps_its_result() -> None:
    body = _gate()
    operation = BackgroundOperation("load", body)
    before = operation.state
    assert before == "idle"
    assert operation.start()
    await asyncio.sleep(0)
    assert operation.running
    assert operation.state == "running"
    body.release.set()
    await operation.wait()
    assert not operation.running
    assert operation.state == "succeeded"
    assert operation.last is not None
    assert operation.last.result == {"rows": 3}
    assert operation.last.error is None
    assert operation.last.finished_at >= operation.last.started_at


async def test_a_second_start_while_one_runs_is_refused_and_runs_nothing() -> None:
    body = _gate()
    operation = BackgroundOperation("load", body)
    assert operation.start()
    assert not operation.start()
    body.release.set()
    await operation.wait()
    assert body.calls == 1


async def test_an_operation_that_raises_is_kept_as_failed_with_its_reason() -> None:
    body = _gate()
    body.fail_with = RuntimeError("table geos: 120 of 16320 rows written")
    operation = BackgroundOperation("load", body)
    operation.start()
    body.release.set()
    await operation.wait()
    assert operation.state == "failed"
    assert operation.last is not None
    assert operation.last.result is None
    assert operation.last.error == "RuntimeError: table geos: 120 of 16320 rows written"


async def test_a_failed_operation_can_be_started_again() -> None:
    body = _gate()
    body.fail_with = RuntimeError("boom")
    operation = BackgroundOperation("load", body)
    operation.start()
    body.release.set()
    await operation.wait()
    body.fail_with = None
    assert operation.start()
    await operation.wait()
    assert operation.state == "succeeded"


async def test_start_when_needed_retries_only_the_named_errors_then_starts_once() -> None:
    body = _gate()
    body.release.set()
    operation = BackgroundOperation("load", body)
    answers: list[bool | Exception] = [ConnectionError("no grant yet"), ConnectionError("no grant yet"), True]

    async def needed() -> bool:
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    operation.start_when_needed(needed, retry_on=(ConnectionError,), retry_seconds=0)
    await operation.wait_until_settled()
    assert answers == []
    assert body.calls == 1
    assert operation.state == "succeeded"


async def test_start_when_needed_starts_nothing_when_nothing_is_needed() -> None:
    body = _gate()
    operation = BackgroundOperation("load", body)

    async def needed() -> bool:
        return False

    operation.start_when_needed(needed, retry_on=(ConnectionError,), retry_seconds=0)
    await operation.wait_until_settled()
    assert body.calls == 0
    assert operation.state == "idle"


async def test_start_when_needed_does_not_retry_an_unnamed_error() -> None:
    body = _gate()
    operation = BackgroundOperation("load", body)

    async def needed() -> bool:
        raise ValueError("the check itself is broken")

    operation.start_when_needed(needed, retry_on=(ConnectionError,), retry_seconds=0)
    with pytest.raises(ValueError):
        await operation.wait_until_settled()
    assert body.calls == 0


async def test_an_unnamed_error_ending_the_wait_is_logged_even_when_nobody_waits_for_it(
    caplog: pytest.LogCaptureFixture,
) -> None:
    body = _gate()
    operation = BackgroundOperation("load", body)

    async def needed() -> bool:
        raise ValueError("the check itself is broken")

    operation.start_when_needed(needed, retry_on=(ConnectionError,), retry_seconds=0)
    await asyncio.sleep(0.01)
    # a later wait replaces the finished one, so its error can only be seen in the log
    operation.start_when_needed(needed, retry_on=(ConnectionError,), retry_seconds=0)
    await asyncio.sleep(0.01)
    failures = [
        record
        for record in caplog.records
        if record.levelname == "ERROR" and "the check itself is broken" in str(getattr(record, "extra_data", ""))
    ]
    assert len(failures) == 2
    assert body.calls == 0
    # the replaced wait, once collected, is not logged a second time as an error nobody retrieved
    operation.start_when_needed(needed, retry_on=(ConnectionError,), retry_seconds=0)
    await asyncio.sleep(0.01)
    gc.collect()
    assert not [record for record in caplog.records if "never retrieved" in record.getMessage()]


async def test_a_second_start_when_needed_while_one_waits_is_refused_and_stop_still_ends_the_first() -> None:
    body = _gate()
    operation = BackgroundOperation("load", body)
    answer = asyncio.Event()
    cancelled: list[str] = []

    async def first() -> bool:
        try:
            await answer.wait()
        except asyncio.CancelledError:
            cancelled.append("first")
            raise
        return True

    async def second() -> bool:
        return True

    assert operation.start_when_needed(first, retry_on=(ConnectionError,), retry_seconds=0)
    assert not operation.start_when_needed(second, retry_on=(ConnectionError,), retry_seconds=0)
    await asyncio.sleep(0)
    await operation.stop()
    assert cancelled == ["first"]
    assert body.calls == 0


async def test_wait_until_settled_waits_for_the_first_start_when_needed() -> None:
    body = _gate()
    body.release.set()
    operation = BackgroundOperation("load", body)
    answer = asyncio.Event()

    async def first() -> bool:
        await answer.wait()
        return True

    async def never() -> bool:
        raise AssertionError("a second wait must not replace the first")

    operation.start_when_needed(first, retry_on=(ConnectionError,), retry_seconds=0)
    operation.start_when_needed(never, retry_on=(ConnectionError,), retry_seconds=0)
    settled = asyncio.create_task(operation.wait_until_settled())
    await asyncio.sleep(0)
    assert not settled.done()
    answer.set()
    await settled
    assert body.calls == 1
    assert operation.state == "succeeded"


async def test_stop_cancels_the_running_operation() -> None:
    body = _gate()
    operation = BackgroundOperation("load", body)
    operation.start()
    await asyncio.sleep(0)
    await operation.stop()
    assert not operation.running


def _tools(operation: BackgroundOperation[dict[str, int]] | None) -> tuple[StartOperationTool, OperationStatusTool]:
    start = StartOperationTool(
        name="enr.reload",
        description="Start a load.",
        operation=lambda: operation,
        status_tool="enr.load_status",
    )
    status = OperationStatusTool(name="enr.load_status", description="Report the load.", operation=lambda: operation)
    return start, status


async def test_the_start_tool_answers_at_once_and_the_status_tool_reports_running() -> None:
    body = _gate()
    operation = BackgroundOperation("load", body)
    start, status = _tools(operation)
    started = await start.run()
    assert started.success
    assert "enr.load_status" in started.content
    running = await status.run()
    assert running.success
    assert running.metadata is not None
    assert running.metadata["state"] == "running"
    assert running.metadata["running"] is True
    body.release.set()
    await operation.wait()
    done = await status.run()
    assert done.metadata is not None
    assert done.metadata["state"] == "succeeded"
    assert done.metadata["last"]["result"] == {"rows": 3}
    assert done.metadata["last"]["error"] is None


async def test_the_status_tool_reports_the_progress_of_a_run_in_progress() -> None:
    body = _gate()
    operation = BackgroundOperation("load", body)
    done = {"states": 0}
    status = OperationStatusTool(
        name="enr.load_status",
        description="Report the load.",
        operation=lambda: operation,
        progress=lambda: {"summary": f"Loading · {done['states']} of 51 states", "states_done": done["states"]},
    )
    operation.start()
    done["states"] = 37

    running = await status.run()

    assert running.metadata is not None
    assert running.metadata["progress"] == {"summary": "Loading · 37 of 51 states", "states_done": 37}
    assert "Loading · 37 of 51 states" in running.content
    body.release.set()
    await operation.wait()
    assert (await status.run()).metadata["progress"]["states_done"] == 37  # type: ignore[index]


async def test_a_progress_that_fails_still_answers_the_last_runs_error() -> None:
    body = _gate()
    body.fail_with = RuntimeError("the warehouse went away")
    operation = BackgroundOperation("load", body)

    def broken() -> dict[str, Any]:
        raise LookupError("no copy yet")

    status = OperationStatusTool(
        name="enr.load_status", description="Report the load.", operation=lambda: operation, progress=broken
    )
    operation.start()
    body.release.set()
    await operation.wait()

    answer = await status.run()

    assert answer.success and answer.metadata is not None
    assert answer.metadata["last"]["error"] is not None and "warehouse went away" in answer.metadata["last"]["error"]
    assert answer.metadata["progress"]["summary"] == "progress unavailable (LookupError)"


def _refused_when_it_says(result: Any) -> RunEnded | None:
    """the consumer's reading of its result: a load that loaded nothing says it was refused, and why."""
    if isinstance(result, dict) and result.get("refused"):
        return RunEnded("refused", why=str(result["refused"]))
    return None


async def test_a_run_whose_result_says_refused_is_worded_refused_with_its_why_never_succeeded() -> None:
    """Reports' prod, 2026-12-20: every LSF load was refused (waiting for the writer's copy: not_ready on 51 states,
    1,804 runs behind), yet the load status read "Ready" and "the last run succeeded". Late is survivable, wrong is
    not. Flips if a run whose result says it was refused is worded or stated "succeeded" anywhere, or loses its why."""

    async def refused() -> dict[str, Any]:
        return {"refused": "waiting for the writer's copy: not_ready on 51 states, 1,804 runs behind", "rows": 0}

    operation = BackgroundOperation("load", refused)
    status = OperationStatusTool(
        name="enr.load_status",
        description="Report the load.",
        operation=lambda: operation,
        progress=lambda: {"summary": "Ready"},
        ended=_refused_when_it_says,
    )
    operation.start()
    await operation.wait()

    answer = await status.run()

    assert answer.metadata is not None
    assert "succeeded" not in answer.content, answer.content
    assert "the last run was refused at" in answer.content, answer.content
    assert "not_ready on 51 states, 1,804 runs behind" in answer.content, answer.content
    assert answer.metadata["state"] == "refused"
    assert answer.metadata["last"]["ended"] == {
        "ended": "refused",
        "why": "waiting for the writer's copy: not_ready on 51 states, 1,804 runs behind",
    }


async def test_a_caller_declaring_no_ending_still_reads_succeeded() -> None:
    """Flips if a status tool given no ``ended``, or one whose reading says nothing of a result, words a returned run
    as anything but succeeded with its result."""
    for ended in (None, _refused_when_it_says):
        body = _gate()
        operation = BackgroundOperation("load", body)
        status = OperationStatusTool(
            name="enr.load_status", description="Report the load.", operation=lambda: operation, ended=ended
        )
        operation.start()
        body.release.set()
        await operation.wait()

        answer = await status.run()

        assert answer.metadata is not None
        assert answer.metadata["state"] == "succeeded"
        assert "the last run succeeded at" in answer.content and "{'rows': 3}" in answer.content, answer.content
        if ended is None:
            assert "ended" not in answer.metadata["last"], "an unchanged caller's answer gained a key"
        else:
            assert answer.metadata["last"]["ended"] == {"ended": "succeeded", "why": None}


async def test_an_ending_that_cannot_be_read_is_said_failed_never_succeeded() -> None:
    """Flips if a consumer's reading of its result that raises leaves the run said succeeded, or fails the answer."""

    def broken(result: Any) -> RunEnded | None:
        raise KeyError("phase")

    body = _gate()
    operation = BackgroundOperation("load", body)
    status = OperationStatusTool(
        name="enr.load_status", description="Report the load.", operation=lambda: operation, ended=broken
    )
    operation.start()
    body.release.set()
    await operation.wait()

    answer = await status.run()

    assert answer.success and answer.metadata is not None
    assert answer.metadata["state"] == "failed"
    assert "succeeded" not in answer.content and "its outcome could not be read (KeyError" in answer.content


def test_a_refusal_or_failure_says_why() -> None:
    """Flips if a run can be said refused or failed with no why, or end some other way."""
    with pytest.raises(ValueError, match="says why"):
        RunEnded("refused")
    with pytest.raises(ValueError, match="not 'skipped'"):
        RunEnded("skipped")  # type: ignore[arg-type]


async def test_the_start_tool_refuses_a_second_start_as_a_conflict() -> None:
    body = _gate()
    operation = BackgroundOperation("load", body)
    start, _ = _tools(operation)
    await start.run()
    refused = await start.run()
    assert not refused.success
    assert refused.error_code == CONFLICT
    body.release.set()
    await operation.wait()
    assert body.calls == 1


async def test_the_status_tool_reports_a_failure_with_its_reason() -> None:
    body = _gate()
    body.fail_with = RuntimeError("part way")
    operation = BackgroundOperation("load", body)
    _, status = _tools(operation)
    operation.start()
    body.release.set()
    await operation.wait()
    failed = await status.run()
    assert failed.success
    assert failed.metadata is not None
    assert failed.metadata["state"] == "failed"
    assert failed.metadata["last"]["error"] == "RuntimeError: part way"
    assert "part way" in failed.content


async def test_both_tools_refuse_while_the_operation_is_not_built_yet() -> None:
    start, status = _tools(None)
    for tool in (start, status):
        result = await tool.run()
        assert not result.success
        assert result.error is not None
        assert "not ready" in result.error
        assert result.error_code == TOOL_NOT_READY


def test_the_tools_are_named_and_versioned_as_given() -> None:
    start, status = _tools(None)
    assert start.mcp_name() == "enr.reload"
    assert status.mcp_name() == "enr.load_status"
    assert start.mcp_version() == status.mcp_version() == "1.0"
    assert start.mcp_schema().description == "Start a load."
    assert start.face_api and status.face_api


async def test_a_wait_that_fails_with_an_error_it_does_not_retry_is_reported_failed_with_its_reason() -> None:
    operation = BackgroundOperation("load", _gate())

    async def needed() -> bool:
        raise ValueError("the check itself is broken")

    _, status = _tools(operation)
    operation.start_when_needed(needed, retry_on=(ConnectionError,), retry_seconds=0)
    with pytest.raises(ValueError):
        await operation.wait_until_settled()
    assert operation.state == "failed"
    answer = await status.run()
    assert answer.metadata is not None
    assert answer.metadata["state"] == "failed"
    assert answer.metadata["last"]["error"] == "ValueError: the check itself is broken"


async def test_a_failure_is_logged_with_its_traceback(caplog: pytest.LogCaptureFixture) -> None:
    body = _gate()
    body.fail_with = RuntimeError("part way")
    body.release.set()
    operation = BackgroundOperation("load", body)

    async def needed() -> bool:
        raise ValueError("the check itself is broken")

    with caplog.at_level("WARNING"):
        operation.start()
        await operation.wait()
        operation.start_when_needed(needed, retry_on=(ConnectionError,), retry_seconds=0)
        with pytest.raises(ValueError):
            await operation.wait_until_settled()
    failures = [r for r in caplog.records if r.levelname == "ERROR"]
    assert len(failures) == 2
    assert all(r.exc_info is not None for r in failures)


async def test_a_wait_failing_after_a_run_finished_keeps_that_run_as_the_last_outcome() -> None:
    """the status reports the newest thing that happened: a run that ended after the wait began
    is newer than the wait's failure, so the failure does not replace it."""
    body = _gate()
    operation = BackgroundOperation("load", body)
    deciding = asyncio.Event()
    decide = asyncio.Event()

    async def needed() -> bool:
        deciding.set()
        await decide.wait()
        raise ValueError("the check itself is broken")

    operation.start_when_needed(needed, retry_on=(ConnectionError,), retry_seconds=0)
    await deciding.wait()
    assert operation.start()
    body.release.set()
    await operation.wait()
    decide.set()
    with pytest.raises(ValueError):
        await operation.wait_until_settled()

    assert operation.state == "succeeded"
    assert operation.last is not None and operation.last.result == {"rows": 3}


async def test_the_request_tool_records_a_request_and_starts_the_operation() -> None:
    body = _gate()
    requests: list[str] = []

    async def request() -> None:
        requests.append("asked")

    operation = BackgroundOperation("refresh", body, request=request)
    tool = RequestOperationTool(
        name="enr.reload",
        description="refresh",
        operation=lambda: operation,
        status_tool="enr.load_status",
    )

    first = await tool.run()
    second = await tool.run()

    assert requests == ["asked", "asked"], "a request was not recorded"
    assert first.success and first.metadata == {"started": True, "run_id": operation.run_id}
    # a request while the operation runs is not refused: the run that follows the one in progress takes it
    assert second.success and second.metadata is not None
    assert second.metadata["started"] is False
    assert second.metadata["run_id"] not in (None, operation.run_id)
    assert "after the run in progress" in second.content
    body.release.set()
    await operation.wait()
    # the run in progress is followed by exactly one more, which takes the request it may have missed
    assert body.calls == 2


async def test_the_request_tool_refuses_while_the_operation_is_not_built_yet() -> None:
    tool = RequestOperationTool(name="enr.reload", description="refresh", operation=lambda: None, status_tool="s")

    refused = await tool.run()

    assert (refused.success, refused.error_code) == (False, TOOL_NOT_READY)


async def test_a_request_made_after_the_drains_last_check_still_runs() -> None:
    """the lost wake-up: the run has looked for requests for the last time but has not ended yet."""
    wanted = 0
    taken: list[int] = []
    past_last_check = asyncio.Event()
    finish = asyncio.Event()

    async def request() -> None:
        nonlocal wanted
        wanted += 1

    async def drain() -> int:
        # as CoalescedRun.drain: run while a request is waiting, then end
        nonlocal wanted
        runs = 0
        while wanted:
            wanted -= 1
            runs += 1
        taken.append(runs)
        past_last_check.set()
        await finish.wait()  # still running, its last look for requests already made
        return runs

    operation = BackgroundOperation("refresh", drain, request=request)
    tool = RequestOperationTool(name="enr.reload", description="refresh", operation=lambda: operation, status_tool="s")

    await tool.run()
    await past_last_check.wait()
    late = await tool.run()  # recorded now, after the drain's last check, while it still runs
    finish.set()
    await operation.wait()

    assert late.success and late.metadata is not None and late.metadata["started"] is False
    assert operation.last is not None and late.metadata["run_id"] == operation.last.run_id, "the run that took it"
    assert wanted == 0, "a request was recorded and no run took it"
    assert taken == [1, 1]


async def test_an_operation_built_without_a_request_step_refuses_a_request() -> None:
    operation = BackgroundOperation("refresh", _gate())

    with pytest.raises(TypeError, match="request="):
        await operation.request()
    assert not operation.running


# -- the outcome shared across replicas ---------------------------------------------------------

_OUTCOME_KEY = "enr.enr-load.outcome"


def _replica(
    client: FakeNatsClient, pod_id: str, body: Any, *, render_result: Any = None, ran: Any = None
) -> tuple[BackgroundOperation[Any], OperationStatusTool, SharedOutcome]:
    """one replica of a pod: its own lease factory over the shared bucket, its operation and status tool."""
    lease = KVLease(client, pod_id=pod_id, key_scope="enr")
    shared = SharedOutcome(lease, "enr-load", render_result=render_result, ran=ran)
    operation: BackgroundOperation[Any] = BackgroundOperation("enr-load", body, shared=shared)
    status = OperationStatusTool(
        name="enr.load_status", description="Report the load.", operation=lambda: operation, render_result=render_result
    )
    return operation, status, shared


async def _finish(operation: BackgroundOperation[Any], body: _Gate) -> None:
    operation.start()
    body.release.set()
    await operation.wait()


async def _bucket(client: FakeNatsClient) -> FakeKvBucket:
    return await client.kv_bucket(name="leases")


def _ended(at: datetime, **how: Any) -> OperationOutcome[Any]:
    return OperationOutcome(started_at=at - timedelta(seconds=5), finished_at=at, **how)


_NOON = datetime(2026, 10, 12, 12, 0, tzinfo=UTC)


async def test_a_replica_that_ran_nothing_reports_the_run_another_replica_finished() -> None:
    client = FakeNatsClient()
    body = _gate()
    ran, ran_status, _ = _replica(client, "replica-a", body)
    idle, idle_status, _ = _replica(client, "replica-b", _gate())

    await _finish(ran, body)
    assert ran.last is not None
    elsewhere = await idle_status.run()
    here = await ran_status.run()

    assert idle.last is None
    assert elsewhere.metadata is not None and here.metadata is not None
    assert elsewhere.metadata["state"] == "succeeded"
    assert elsewhere.metadata["last"] == {
        "started_at": ran.last.started_at.isoformat(),
        "finished_at": ran.last.finished_at.isoformat(),
        "result": {"rows": 3},
        "error": None,
        "run_id": ran.last.run_id,
        "replica": "replica-a",
        "other_replica": True,
    }
    assert (
        f"the last run, on another replica (replica-a), succeeded at {ran.last.finished_at.isoformat()}"
        in elsewhere.content
    )
    assert here.metadata["last"] == {**elsewhere.metadata["last"], "other_replica": False}
    assert "another replica" not in here.content
    assert f"the last run succeeded at {ran.last.finished_at.isoformat()}" in here.content


async def test_every_replica_reports_the_newest_run_when_each_has_one_of_its_own() -> None:
    client = FakeNatsClient()
    first_body, second_body = _gate(), _gate()
    first, first_status, _ = _replica(client, "replica-a", first_body)
    second, second_status, _ = _replica(client, "replica-b", second_body)

    await _finish(first, first_body)
    await asyncio.sleep(0.002)
    second_body.fail_with = RuntimeError("the warehouse went away")
    await _finish(second, second_body)
    assert first.state == "succeeded" and second.last is not None

    answers = [await first_status.run() for _ in range(3)] + [await second_status.run() for _ in range(3)]

    assert {answer.metadata["last"]["finished_at"] for answer in answers if answer.metadata} == {
        second.last.finished_at.isoformat()
    }
    assert {answer.metadata["state"] for answer in answers if answer.metadata} == {"failed"}
    stale = answers[0]
    assert stale.metadata is not None
    assert stale.metadata["last"]["error"] == "RuntimeError: the warehouse went away"
    assert stale.metadata["last"]["replica"] == "replica-b" and stale.metadata["last"]["other_replica"] is True
    assert "the last run, on another replica (replica-b), failed at" in stale.content


async def test_a_run_that_finished_earlier_never_replaces_a_later_one_in_the_record() -> None:
    client = FakeNatsClient()
    _, _, late = _replica(client, "replica-a", _gate())
    _, _, early = _replica(client, "replica-b", _gate())

    assert await late.publish(_ended(_NOON, result={"rows": 9}))
    assert not await early.publish(_ended(_NOON - timedelta(minutes=4), result={"rows": 1}))

    recorded = await early.read()
    assert recorded is not None
    assert recorded.outcome.finished_at == _NOON and recorded.outcome.result == {"rows": 9}
    assert recorded.replica == "replica-a" and not recorded.own
    # a later finish does replace it, and the replica that wrote it reads it as its own
    assert await early.publish(_ended(_NOON + timedelta(minutes=1), error="RuntimeError: part way"))
    newest = await early.read()
    assert newest is not None and newest.own and newest.outcome.error == "RuntimeError: part way"


@pytest.mark.parametrize("later_first", [True, False])
async def test_of_two_replicas_writing_at_once_the_later_finish_stands(later_first: bool) -> None:
    client = FakeNatsClient()
    _, _, one = _replica(client, "replica-a", _gate())
    _, _, other = _replica(client, "replica-b", _gate())
    later = one.publish(_ended(_NOON, result="later"))
    earlier = other.publish(_ended(_NOON - timedelta(seconds=1), result="earlier"))

    await asyncio.gather(*((later, earlier) if later_first else (earlier, later)))

    recorded = await one.read()
    assert recorded is not None and recorded.outcome.result == "later"


@dataclass
class _Measured:
    """a run's result with a figure that fills in after the run ended (a measure it handed off)."""

    rows: int
    seconds: float | None = None


def _render_measured(result: _Measured) -> dict[str, Any]:
    return {"rows": result.rows, "seconds": result.seconds}


async def _measured_run(
    client: FakeNatsClient, pod_id: str
) -> tuple[BackgroundOperation[Any], SharedOutcome, _Measured]:
    """a replica whose run ended with its figure still unmeasured, recorded so."""
    measured = _Measured(rows=3)

    async def body() -> _Measured:
        return measured

    operation, _, shared = _replica(client, pod_id, body, render_result=_render_measured)
    operation.start()
    await operation.wait()
    return operation, shared, measured


async def test_a_run_republished_once_its_figure_is_measured_fills_the_same_record_for_every_reader() -> None:
    client = FakeNatsClient()
    operation, shared, measured = await _measured_run(client, "replica-a")
    _, other_status, _ = _replica(client, "replica-b", _gate(), render_result=_render_measured)
    bucket = await _bucket(client)
    first = await bucket.get_entry(key=_OUTCOME_KEY)
    assert first is not None and json.loads(first[0])["result"] == {"rows": 3, "seconds": None}
    assert operation.last is not None and operation.last.run_id is not None
    watch = bucket.watch_key(key=_OUTCOME_KEY)
    assert json.loads((await anext(watch)).value or b"")["result"]["seconds"] is None

    measured.seconds = 1.25
    assert await operation.republish(operation.last.run_id)

    # the same key at a later revision, and the watch hears it: nobody asks again on a timer
    pushed = await asyncio.wait_for(anext(watch), timeout=1)
    await watch.aclose()
    again = await bucket.get_entry(key=_OUTCOME_KEY)
    assert again is not None and again[1] > first[1] and pushed.revision == again[1]
    assert json.loads(again[0])["result"] == {"rows": 3, "seconds": 1.25}
    elsewhere = await other_status.run()
    assert elsewhere.metadata is not None
    assert elsewhere.metadata["last"]["result"] == {"rows": 3, "seconds": 1.25}
    assert elsewhere.metadata["last"]["run_id"] == operation.last.run_id
    # the run is the one it was: its times and id unchanged
    recorded = await shared.read()
    assert recorded is not None and recorded.outcome.finished_at == operation.last.finished_at


async def test_a_late_republish_never_replaces_a_newer_runs_record() -> None:
    client = FakeNatsClient()
    older, older_shared, measured = await _measured_run(client, "replica-a")
    assert older.last is not None and older.last.run_id is not None
    older_run = older.last.run_id
    await asyncio.sleep(0.002)
    # a newer run, on another replica, takes the record
    newer, _, newer_measured = await _measured_run(client, "replica-b")
    assert newer.last is not None
    bucket = await _bucket(client)
    held = await bucket.get_entry(key=_OUTCOME_KEY)
    assert held is not None

    measured.seconds = 9.0
    assert not await older.republish(older_run)
    assert not await older_shared.republish(older.last)

    after = await bucket.get_entry(key=_OUTCOME_KEY)
    assert after == held
    recorded = await older_shared.read()
    assert recorded is not None and recorded.replica == "replica-b" and recorded.outcome.run_id == newer.last.run_id
    assert recorded.outcome.result == {"rows": 3, "seconds": None}

    # a newer run of the same replica: the older run is no longer its last, and is never written again
    first_newer = newer.last.run_id
    assert first_newer is not None
    await asyncio.sleep(0.002)
    newer.start()
    await newer.wait()
    assert newer.last.run_id != first_newer
    newest = await bucket.get_entry(key=_OUTCOME_KEY)
    newer_measured.seconds = 0.5
    assert not await newer.republish(first_newer)
    assert await bucket.get_entry(key=_OUTCOME_KEY) == newest


async def test_a_republished_record_is_read_by_a_reader_of_the_first_form() -> None:
    client = FakeNatsClient()
    operation, _, measured = await _measured_run(client, "replica-a")
    bucket = await _bucket(client)
    first = await bucket.get_entry(key=_OUTCOME_KEY)
    assert first is not None and operation.last is not None and operation.last.run_id is not None

    measured.seconds = 2.0
    assert await operation.republish(operation.last.run_id)

    again = await bucket.get_entry(key=_OUTCOME_KEY)
    assert again is not None
    # the fields and their forms are the first write's: an older reader parses it as it parsed that one
    assert set(json.loads(again[0])) == set(json.loads(first[0]))
    # a reader that predates run ids reads the fields it always read, and the filled figure
    old_reader = json.loads(again[0])
    assert datetime.fromisoformat(old_reader["finished_at"]) == operation.last.finished_at
    assert old_reader["replica"] == "replica-a" and old_reader["error"] is None
    assert old_reader["result"] == {"rows": 3, "seconds": 2.0}


async def test_a_replica_whose_own_run_is_newer_than_the_record_reports_its_own(
    caplog: pytest.LogCaptureFixture,
) -> None:
    client = FakeNatsClient()
    first_body, second_body = _gate(), _gate()
    first, _, _ = _replica(client, "replica-a", first_body)
    second, second_status, _ = _replica(client, "replica-b", second_body)
    await _finish(first, first_body)
    bucket = await _bucket(client)

    # the record cannot be written when the second replica's run ends: the run still ends as it did
    bucket.become_unreachable(ConnectionError("the broker is away"))
    await asyncio.sleep(0.002)
    await _finish(second, second_body)
    bucket.become_reachable()

    assert second.state == "succeeded" and second.last is not None
    answer = await second_status.run()
    assert answer.metadata is not None
    assert answer.metadata["last"]["finished_at"] == second.last.finished_at.isoformat()
    assert answer.metadata["last"]["replica"] == "replica-b" and answer.metadata["last"]["other_replica"] is False
    assert "another replica" not in answer.content
    assert any(
        record.levelname == "WARNING" and "the broker is away" in str(getattr(record, "extra_data", ""))
        for record in caplog.records
    )


async def test_a_record_that_cannot_be_reached_leaves_the_status_answering_with_the_replicas_own_run(
    caplog: pytest.LogCaptureFixture,
) -> None:
    client = FakeNatsClient()
    body = _gate()
    operation, status, _ = _replica(client, "replica-a", body)
    await _finish(operation, body)
    (await _bucket(client)).become_unreachable(TimeoutError("no answer from the broker"))

    answer = await status.run()

    assert answer.success and answer.metadata is not None
    assert answer.metadata["state"] == "succeeded"
    assert answer.metadata["last"]["result"] == {"rows": 3}
    assert any(
        record.levelname == "WARNING" and "no answer from the broker" in str(getattr(record, "extra_data", ""))
        for record in caplog.records
    )


async def test_beside_a_replica_that_writes_no_record_a_replica_reports_its_own_runs() -> None:
    client = FakeNatsClient()
    old_body, new_body = _gate(), _gate()
    # the replica on the code without the record: it writes none and reads none
    older: BackgroundOperation[Any] = BackgroundOperation("enr-load", old_body)
    older_status = OperationStatusTool(name="enr.load_status", description="Report.", operation=lambda: older)
    newer, status, shared = _replica(client, "replica-b", new_body)

    before = await status.run()
    assert before.metadata is not None
    assert before.metadata["state"] == "idle" and before.metadata["last"] is None
    assert before.content == "idle"
    assert await shared.read() is None

    # the old replica's run ends: it leaves no record, and the new replica is as it was
    await _finish(older, old_body)
    assert older.last is not None
    assert await shared.read() is None
    beside = await status.run()
    assert beside.metadata is not None
    assert beside.metadata["state"] == "idle" and beside.metadata["last"] is None

    await asyncio.sleep(0.002)
    await _finish(newer, new_body)
    assert newer.last is not None
    after = await status.run()
    assert after.metadata is not None
    assert after.metadata["state"] == "succeeded" and after.metadata["last"]["other_replica"] is False
    assert after.metadata["last"]["finished_at"] == newer.last.finished_at.isoformat()

    # the old replica reports its own run only, in the shape it always has
    old_answer = await older_status.run()
    assert old_answer.metadata == older.status()
    assert old_answer.metadata["last"] == {
        "started_at": older.last.started_at.isoformat(),
        "finished_at": older.last.finished_at.isoformat(),
        "result": {"rows": 3},
        "error": None,
        "run_id": older.last.run_id,
    }
    assert "another replica" not in old_answer.content

    # a later run on the old replica is still unknown to the new one, which reports the record's
    await asyncio.sleep(0.002)
    old_body.release.clear()
    await _finish(older, old_body)
    assert older.last.finished_at > newer.last.finished_at
    still = await status.run()
    assert still.metadata is not None
    assert still.metadata["last"]["finished_at"] == newer.last.finished_at.isoformat()
    assert still.metadata["last"]["replica"] == "replica-b"


@pytest.mark.parametrize(
    "stored",
    [
        b"\xff\xfe not json",
        b"[1, 2]",
        json.dumps({"finished_at": "2026-10-12T12:00:00+00:00"}).encode(),
        json.dumps(
            {"replica": "replica-z", "started_at": "soon", "finished_at": "later", "result": 1, "error": None}
        ).encode(),
        json.dumps(
            {
                "replica": "replica-z",
                "started_at": "2099-01-01T00:00:00",
                "finished_at": "2099-01-01T00:00:05",
                "result": 1,
                "error": None,
            }
        ).encode(),
        json.dumps(
            {
                "replica": 7,
                "started_at": "2099-01-01T00:00:00+00:00",
                "finished_at": "2099-01-01T00:00:05+00:00",
                "result": 1,
                "error": {"why": "x"},
            }
        ).encode(),
    ],
)
async def test_a_record_this_code_cannot_read_is_ignored_and_replaced_by_the_next_run(
    stored: bytes, caplog: pytest.LogCaptureFixture
) -> None:
    client = FakeNatsClient()
    body = _gate()
    operation, status, shared = _replica(client, "replica-a", body)
    await (await _bucket(client)).put(key=_OUTCOME_KEY, value=stored)

    unread = await status.run()

    assert unread.success and unread.metadata is not None
    assert unread.metadata["state"] == "idle" and unread.metadata["last"] is None
    assert any(
        record.levelname == "WARNING" and "not in a form this reads" in record.message for record in caplog.records
    )

    await _finish(operation, body)
    recorded = await shared.read()
    assert recorded is not None and recorded.own and recorded.outcome.result == {"rows": 3}
    assert (await status.run()).metadata["state"] == "succeeded"  # type: ignore[index]


@pytest.mark.expect_contained(
    TypeError, why="the test returns an object() result, which does not JSON-encode, to drive the share failure"
)
async def test_a_result_that_cannot_be_stored_ends_the_run_as_it_ended_and_stays_on_its_replica(
    caplog: pytest.LogCaptureFixture,
) -> None:
    client = FakeNatsClient()
    unstorable = object()

    async def body() -> object:
        return unstorable

    operation, status, shared = _replica(client, "replica-a", body)
    _, other_status, _ = _replica(client, "replica-b", _gate())

    operation.start()
    await operation.wait()

    assert operation.state == "succeeded" and operation.last is not None
    assert operation.last.result is unstorable
    assert await shared.read() is None
    assert (await status.run()).metadata["last"]["result"] is unstorable  # type: ignore[index]
    assert (await other_status.run()).metadata["state"] == "idle"  # type: ignore[index]
    assert any(
        record.levelname == "WARNING" and "not JSON serializable" in str(getattr(record, "extra_data", ""))
        for record in caplog.records
    )


async def test_a_render_that_raises_ends_the_run_as_it_ended() -> None:
    client = FakeNatsClient()
    body = _gate()

    def render(result: Any) -> Any:
        raise LookupError("no such field")

    broken, _, shared = _replica(client, "replica-a", body, render_result=render)

    await _finish(broken, body)

    assert broken.state == "succeeded" and broken.last is not None and broken.last.result == {"rows": 3}
    assert await shared.read() is None


@dataclass(frozen=True)
class _Loaded:
    """a result that is not JSON as it is: the status tool and the record both render it."""

    rows: int
    at: datetime


def _render_loaded(result: _Loaded) -> dict[str, Any]:
    return {"rows": result.rows, "at": result.at.isoformat()}


async def test_another_replicas_result_is_reported_as_it_was_rendered_and_not_rendered_again() -> None:
    client = FakeNatsClient()

    async def body() -> _Loaded:
        return _Loaded(rows=16320, at=_NOON)

    ran, ran_status, _ = _replica(client, "replica-a", body, render_result=_render_loaded)
    _, idle_status, _ = _replica(client, "replica-b", _gate(), render_result=_render_loaded)

    ran.start()
    await ran.wait()
    here = await ran_status.run()
    elsewhere = await idle_status.run()

    assert here.metadata is not None and elsewhere.metadata is not None
    assert here.metadata["last"]["result"] == {"rows": 16320, "at": _NOON.isoformat()}
    assert elsewhere.metadata["last"]["result"] == here.metadata["last"]["result"]
    assert "{'rows': 16320" in elsewhere.content


async def test_an_operation_that_shares_nothing_reports_across_replicas_exactly_its_own_status() -> None:
    body = _gate()
    operation = BackgroundOperation("load", body)
    _, status = _tools(operation)
    await _finish(operation, body)

    across = await operation.status_across_replicas()

    assert across == operation.status()
    assert set(across["last"]) == {"started_at", "finished_at", "result", "error", "run_id"}
    answer = await status.run()
    assert answer.metadata == across
    assert answer.content == status.answer(operation).content
    assert answer.content == f"succeeded; the last run succeeded at {across['last']['finished_at']}: {{'rows': 3}}"


# -- a run that did nothing, a write that did not land, and the ties ----------------------------


def _did_load(result: dict[str, int]) -> bool:
    """a load's result says how many rows it wrote; a replica that could not hold the lease wrote none."""
    return result["rows"] > 0


async def _nothing_ran() -> dict[str, int]:
    return {"rows": 0}


async def _run(operation: BackgroundOperation[Any]) -> None:
    operation.start()
    await operation.wait()


async def test_a_run_that_ran_nothing_leaves_the_record_as_it_was() -> None:
    client = FakeNatsClient()
    body = _gate()
    loaded, _, _ = _replica(client, "replica-a", body, ran=_did_load)
    waited, _, shared = _replica(client, "replica-b", _nothing_ran, ran=_did_load)
    await _finish(loaded, body)
    assert loaded.last is not None

    await asyncio.sleep(0.002)
    await _run(waited)

    # the run that ran nothing is not a run: it is not this replica's last, and not the record's
    assert waited.state == "idle" and waited.last is None
    recorded = await shared.read()
    assert recorded is not None
    assert recorded.replica == "replica-a" and recorded.outcome.result == {"rows": 3}
    nothing = _ended(datetime.now(UTC), result={"rows": 0})
    assert nothing.finished_at > loaded.last.finished_at
    assert not shared.records(nothing)
    assert not await shared.publish(nothing)
    assert (await shared.read()) == recorded


async def test_a_replica_whose_later_run_ran_nothing_reports_the_other_replicas_real_run() -> None:
    client = FakeNatsClient()
    body = _gate()
    body.fail_with = RuntimeError("the warehouse went away")
    loaded, _, _ = _replica(client, "replica-a", body, ran=_did_load)
    waited, waited_status, _ = _replica(client, "replica-b", _nothing_ran, ran=_did_load)
    await _finish(loaded, body)
    assert loaded.last is not None

    await asyncio.sleep(0.002)
    await _run(waited)
    assert waited.last is None

    answer = await waited_status.run()

    assert answer.metadata is not None
    assert answer.metadata["state"] == "failed"
    assert answer.metadata["last"]["error"] == "RuntimeError: the warehouse went away"
    assert answer.metadata["last"]["finished_at"] == loaded.last.finished_at.isoformat()
    assert answer.metadata["last"]["replica"] == "replica-a" and answer.metadata["last"]["other_replica"] is True
    assert "the last run, on another replica (replica-a), failed at" in answer.content


async def test_a_replica_whose_only_run_ran_nothing_and_that_sees_no_record_reports_idle() -> None:
    client = FakeNatsClient()
    waited, status, shared = _replica(client, "replica-b", _nothing_ran, ran=_did_load)
    await _run(waited)

    answer = await status.run()

    # a run that did nothing is not a run: with none of its own and none recorded, there is none
    assert waited.last is None and waited.state == "idle"
    assert answer.metadata is not None
    assert answer.metadata["state"] == "idle" and answer.metadata["last"] is None
    assert answer.content == "idle"
    # asking for the status does not record it either
    assert await shared.read() is None


async def test_a_run_that_ran_nothing_after_a_wait_that_failed_leaves_the_failure_reported() -> None:
    client = FakeNatsClient()
    operation, status, _ = _replica(client, "replica-a", _nothing_ran, ran=_did_load)

    async def needed() -> bool:
        raise ValueError("the check itself is broken")

    operation.start_when_needed(needed, retry_on=(ConnectionError,), retry_seconds=0)
    with pytest.raises(ValueError, match="the check itself is broken"):
        await operation.wait_until_settled()
    await _run(operation)

    answer = await status.run()
    assert answer.metadata is not None
    assert answer.metadata["state"] == "failed"
    assert answer.metadata["last"]["error"] == "ValueError: the check itself is broken"


async def test_a_failed_run_is_recorded_without_asking_whether_it_ran() -> None:
    client = FakeNatsClient()
    body = _gate()
    body.fail_with = RuntimeError("part way")
    # asked of a failed run's result (None), this ``ran`` would raise
    failed, _, shared = _replica(client, "replica-a", body, ran=_did_load)
    _, other_status, _ = _replica(client, "replica-b", _gate(), ran=_did_load)

    await _finish(failed, body)

    recorded = await shared.read()
    assert recorded is not None and recorded.outcome.error == "RuntimeError: part way"
    answer = await other_status.run()
    assert answer.metadata is not None
    assert answer.metadata["state"] == "failed" and answer.metadata["last"]["other_replica"] is True


async def test_without_ran_a_result_saying_nothing_ran_is_recorded_like_any_other() -> None:
    client = FakeNatsClient()
    waited, _, shared = _replica(client, "replica-a", _nothing_ran)
    _, other_status, _ = _replica(client, "replica-b", _gate())

    await _run(waited)

    assert waited.last is not None and shared.records(waited.last)
    answer = await other_status.run()
    assert answer.metadata is not None
    assert answer.metadata["last"]["result"] == {"rows": 0}
    assert answer.metadata["last"]["replica"] == "replica-a" and answer.metadata["last"]["other_replica"] is True


async def test_a_ran_that_raises_ends_the_run_as_it_ended_and_the_status_still_answers(
    caplog: pytest.LogCaptureFixture,
) -> None:
    client = FakeNatsClient()
    body = _gate()

    def ran(result: Any) -> bool:
        raise LookupError("no such count")

    operation, status, shared = _replica(client, "replica-a", body, ran=ran)

    await _finish(operation, body)
    answer = await status.run()

    assert operation.state == "succeeded"
    assert answer.success and answer.metadata is not None
    assert answer.metadata["state"] == "succeeded" and answer.metadata["last"]["result"] == {"rows": 3}
    assert await shared.read() is None
    assert any(
        record.levelname == "WARNING" and "no such count" in str(getattr(record, "extra_data", ""))
        for record in caplog.records
    )


async def test_a_wait_that_failed_is_reported_by_its_replica_and_never_recorded() -> None:
    client = FakeNatsClient()
    operation, status, shared = _replica(client, "replica-a", _gate())

    async def needed() -> bool:
        raise ValueError("the check itself is broken")

    operation.start_when_needed(needed, retry_on=(ConnectionError,), retry_seconds=0)
    with pytest.raises(ValueError, match="the check itself is broken"):
        await operation.wait_until_settled()

    answer = await status.run()

    assert answer.metadata is not None
    assert answer.metadata["state"] == "failed"
    assert answer.metadata["last"]["error"] == "ValueError: the check itself is broken"
    assert await shared.read() is None


async def test_a_run_whose_record_could_not_be_written_is_written_when_its_replica_is_next_asked() -> None:
    client = FakeNatsClient()
    first_body, second_body = _gate(), _gate()
    first, first_status, _ = _replica(client, "replica-a", first_body)
    second, second_status, _ = _replica(client, "replica-b", second_body)
    await _finish(first, first_body)
    assert first.last is not None
    bucket = await _bucket(client)
    bucket.become_unreachable(ConnectionError("the broker is away"))
    await asyncio.sleep(0.002)
    await _finish(second, second_body)
    bucket.become_reachable()
    assert second.last is not None

    # until the replica that ran it is asked, the other replica knows only the record's older run
    unaware = await first_status.run()
    assert unaware.metadata is not None
    assert unaware.metadata["last"]["finished_at"] == first.last.finished_at.isoformat()

    own = await second_status.run()
    assert own.metadata is not None
    assert own.metadata["last"]["finished_at"] == second.last.finished_at.isoformat()
    assert own.metadata["last"]["other_replica"] is False

    aware = await first_status.run()
    assert aware.metadata is not None
    assert aware.metadata["last"]["finished_at"] == second.last.finished_at.isoformat()
    assert aware.metadata["last"]["replica"] == "replica-b" and aware.metadata["last"]["other_replica"] is True


async def test_a_replica_whose_run_is_the_records_writes_nothing_when_asked_its_status() -> None:
    client = FakeNatsClient()
    body = _gate()
    operation, status, _ = _replica(client, "replica-a", body)
    await _finish(operation, body)
    bucket = await _bucket(client)
    written = await bucket.get_entry(key=_OUTCOME_KEY)

    await status.run()
    await status.run()

    assert written is not None
    assert await bucket.get_entry(key=_OUTCOME_KEY) == written


async def test_another_replicas_run_that_finished_at_the_same_instant_is_the_one_reported() -> None:
    client = FakeNatsClient()
    body = _gate()
    operation, status, _ = _replica(client, "replica-b", body)
    _, _, other = _replica(client, "replica-a", _gate())
    await _finish(operation, body)
    assert operation.last is not None
    # the other replica's write came second, so the record kept it
    assert await other.publish(_ended(operation.last.finished_at, result={"rows": 9}))

    answer = await status.run()

    assert answer.metadata is not None
    assert answer.metadata["last"]["result"] == {"rows": 9}
    assert answer.metadata["last"]["replica"] == "replica-a" and answer.metadata["last"]["other_replica"] is True
    recorded = await other.read()
    assert recorded is not None and recorded.replica == "replica-a"


async def test_of_two_runs_that_finished_at_the_same_instant_the_later_write_stands() -> None:
    client = FakeNatsClient()
    _, _, one = _replica(client, "replica-a", _gate())
    _, _, other = _replica(client, "replica-b", _gate())

    assert await one.publish(_ended(_NOON, result="first written"))
    assert await other.publish(_ended(_NOON, result="second written"))

    recorded = await one.read()
    assert recorded is not None
    assert recorded.outcome.result == "second written" and recorded.replica == "replica-b"


class _AlwaysBeaten:
    """a bucket in which every compare-and-swap loses, as to a replica that always writes first."""

    def __init__(self, bucket: FakeKvBucket) -> None:
        self._bucket = bucket
        self.rounds = 0

    async def get_entry(self, *, key: str) -> tuple[bytes, int] | None:
        return await self._bucket.get_entry(key=key)

    async def get(self, *, key: str) -> bytes | None:
        return await self._bucket.get(key=key)

    async def create(self, *, key: str, value: bytes) -> int | None:
        self.rounds += 1
        return None

    async def update(self, *, key: str, value: bytes, revision: int) -> int | None:
        self.rounds += 1
        return None


@pytest.mark.parametrize("already_recorded", [False, True])
async def test_a_write_that_loses_every_round_gives_up_and_says_so(
    already_recorded: bool, caplog: pytest.LogCaptureFixture
) -> None:
    client = FakeNatsClient()
    _, _, earlier = _replica(client, "replica-a", _gate())
    if already_recorded:
        assert await earlier.publish(_ended(_NOON - timedelta(minutes=1), result="earlier"))
    beaten = _AlwaysBeaten(await _bucket(client))
    lease = KVLease(None, bucket=beaten, pod_id="replica-b", key_scope="enr")  # type: ignore[arg-type]
    shared = SharedOutcome(lease, "enr-load", attempts=3)

    assert not await shared.publish(_ended(_NOON, result="later"))

    assert beaten.rounds == 3
    recorded = await earlier.read()
    assert (recorded is not None and recorded.outcome.result == "earlier") if already_recorded else recorded is None
    lost = [record for record in caplog.records if "every attempt lost" in record.message]
    assert len(lost) == 1 and lost[0].levelname == "WARNING"
    assert getattr(lost[0], "extra_data", None) == {"key": _OUTCOME_KEY, "attempts": 3}


# -- the last run that did something, a run in progress elsewhere, and a progress that is awaited --


async def test_a_run_that_did_nothing_does_not_replace_this_replicas_last_run_that_did() -> None:
    client = FakeNatsClient()
    results = [{"rows": 3}, {"rows": 0}]

    async def body() -> dict[str, int]:
        return results.pop(0)

    operation, status, shared = _replica(client, "replica-a", body, ran=_did_load)
    _, other_status, _ = _replica(client, "replica-b", _gate(), ran=_did_load)
    bucket = await _bucket(client)

    # the run that loaded could not be recorded when it ended
    bucket.become_unreachable(ConnectionError("the broker is away"))
    await _run(operation)
    loaded = operation.last
    bucket.become_reachable()
    assert loaded is not None and loaded.result == {"rows": 3}

    await _run(operation)

    # the run that did nothing is not this replica's last run, so the one that loaded is still the
    # one reported, and still the one written to the record that lacks it
    assert results == [] and operation.last is loaded
    answer = await status.run()
    assert answer.metadata is not None and answer.metadata["last"]["result"] == {"rows": 3}
    recorded = await shared.read()
    assert recorded is not None and recorded.outcome.result == {"rows": 3}
    elsewhere = await other_status.run()
    assert elsewhere.metadata is not None
    assert elsewhere.metadata["last"]["result"] == {"rows": 3} and elsewhere.metadata["last"]["other_replica"] is True


async def test_an_operation_that_shares_no_progress_asks_no_lease_and_names_no_run_elsewhere() -> None:
    client = FakeNatsClient()
    operation, status, _ = _replica(client, "replica-a", _gate())
    await KVLease(client, pod_id="replica-b", key_scope="enr").acquire("enr-load", ttl_seconds=30)

    answer = await status.run()

    assert answer.metadata is not None
    assert "elsewhere" not in answer.metadata
    assert answer.metadata["state"] == "idle" and answer.metadata["running"] is False
    assert await operation.running_elsewhere() is None


async def test_clearing_progress_removes_this_replicas_entry_and_leaves_another_replicas() -> None:
    client = FakeNatsClient()
    mine = SharedProgress(KVLease(client, pod_id="replica-a", key_scope="enr"), "enr-load")
    theirs = SharedProgress(KVLease(client, pod_id="replica-b", key_scope="enr"), "enr-load")
    bucket = await _bucket(client)

    assert not await mine.clear()
    # the record's own fields are not the run's to write: a run does not end itself by its progress
    await theirs.publish({"summary": "Loading", "holder": "somebody else", "work_over": True})
    assert json.loads(await bucket.get(key="enr.enr-load.progress") or b"") == {
        "summary": "Loading",
        "holder": "replica-b",
    }
    assert not await mine.clear()
    assert await bucket.get(key="enr.enr-load.progress") is not None

    assert await theirs.clear()
    assert await bucket.get(key="enr.enr-load.progress") is None


async def test_the_status_tool_awaits_a_progress_that_is_a_coroutine_function() -> None:
    body = _gate()
    operation = BackgroundOperation("load", body)

    async def progress() -> dict[str, Any]:
        await asyncio.sleep(0)
        return {"summary": "Loading · 37 of 51 states", "states_done": 37}

    status = OperationStatusTool(
        name="enr.load_status", description="Report the load.", operation=lambda: operation, progress=progress
    )

    answer = await status.run()

    assert answer.metadata is not None
    assert answer.metadata["progress"] == {"summary": "Loading · 37 of 51 states", "states_done": 37}
    assert answer.content == "idle; now: Loading · 37 of 51 states"
    # asked without a call of the tool, it cannot be awaited: said, and nothing is left unawaited
    direct = status.answer(operation)
    assert direct.metadata is not None
    assert direct.metadata["progress"] == {"summary": "progress unavailable (it is read when the tool is called)"}


async def test_an_awaited_progress_that_fails_still_answers_the_last_runs_error() -> None:
    body = _gate()
    body.fail_with = RuntimeError("the warehouse went away")
    operation = BackgroundOperation("load", body)

    async def broken() -> dict[str, Any]:
        raise LookupError("no copy yet")

    status = OperationStatusTool(
        name="enr.load_status", description="Report the load.", operation=lambda: operation, progress=broken
    )
    await _finish(operation, body)

    answer = await status.run()

    assert answer.success and answer.metadata is not None
    assert "warehouse went away" in answer.metadata["last"]["error"]
    assert answer.metadata["progress"] == {"summary": "progress unavailable (LookupError)", "error": "no copy yet"}


async def test_a_replica_that_holds_the_lease_itself_or_runs_here_reports_no_run_elsewhere() -> None:
    client = FakeNatsClient()
    mine = KVLease(client, pod_id="replica-a", key_scope="enr")
    theirs = KVLease(client, pod_id="replica-b", key_scope="enr")
    progress = SharedProgress(mine, "enr-load")
    body = _gate()
    operation: BackgroundOperation[Any] = BackgroundOperation("enr-load", body, shared_progress=progress)
    status = OperationStatusTool(name="enr.load_status", description="Report.", operation=lambda: operation)

    # this replica's own lease is not a run elsewhere
    held = await mine.acquire("enr-load", ttl_seconds=30)
    assert await progress.running_elsewhere() is None
    await held.release()

    # while a run is in progress here it is the one reported, whoever holds the lease
    await theirs.acquire("enr-load", ttl_seconds=30)
    assert await progress.running_elsewhere() is not None
    operation.start()
    await asyncio.sleep(0)
    answer = await status.run()
    assert answer.metadata is not None
    assert answer.metadata["elsewhere"] is None and answer.content.startswith("running since ")
    body.release.set()
    await operation.wait()
    assert (await status.run()).content.startswith("running on another replica (replica-b)")


async def test_progress_reported_with_no_run_in_progress_here_is_not_shown_as_a_run() -> None:
    client = FakeNatsClient()
    progress = SharedProgress(KVLease(client, pod_id="replica-a", key_scope="enr"), "enr-load")
    body = _gate()
    operation: BackgroundOperation[Any] = BackgroundOperation("enr-load", body, shared_progress=progress)
    status = OperationStatusTool(name="enr.load_status", description="Report.", operation=lambda: operation)
    progress.report({"summary": "Loading", "holder": "x", "work_over": True})
    assert progress.reported() == {"summary": "Loading"}

    idle = await status.run()
    assert idle.metadata is not None
    assert idle.metadata["run_progress"] is None and idle.content == "idle"

    operation.start()
    await asyncio.sleep(0)
    running = await status.run()
    assert running.metadata is not None
    assert running.metadata["run_progress"] == {"summary": "Loading"}
    assert running.content == f"running since {running.metadata['started_at']}: Loading"
    progress.report(None)
    assert progress.reported() is None
    body.release.set()
    await operation.wait()


# -- each run's id: a caller waits for exactly the run that took its call ---------------------------


async def test_a_waiter_tells_its_own_run_from_another_replicas_that_ended_later() -> None:
    """two replicas and no shared record: the status a caller reads may be the other replica's."""
    calls: list[str] = []

    async def request() -> None:
        calls.append("asked")

    mine_body, theirs_body = _gate(), _gate()
    mine = BackgroundOperation("refresh", mine_body, request=request)
    theirs = BackgroundOperation("refresh", theirs_body, request=request)
    asked = RequestOperationTool(name="enr.reload", description="Reload.", operation=lambda: mine, status_tool="s")
    status_mine = OperationStatusTool(name="s", description="Report.", operation=lambda: mine)
    status_theirs = OperationStatusTool(name="s", description="Report.", operation=lambda: theirs)

    # the other replica's run began first; the caller's request starts a run here
    assert theirs.start()
    answer = await asked.run()
    assert answer.metadata is not None and answer.metadata["started"] is True
    run_id = answer.metadata["run_id"]
    assert isinstance(run_id, str) and run_id == mine.run_id

    # the other replica's run ends while the caller's still runs, and that replica answers the status
    theirs_body.release.set()
    await theirs.wait()
    other = (await status_theirs.run()).metadata
    assert other is not None and other["state"] == "succeeded"
    assert other["last"]["run_id"] != run_id and run_id not in other["ended_run_ids"], "not the caller's run"

    # this replica says the caller's run is the one in progress, then that it ended
    running = (await status_mine.run()).metadata
    assert running is not None and running["run_id"] == run_id and running["last"] is None
    mine_body.release.set()
    await mine.wait()
    ended = (await status_mine.run()).metadata
    assert ended is not None and ended["run_id"] is None
    assert ended["last"]["run_id"] == run_id and ended["ended_run_ids"] == [run_id]


async def test_the_start_tool_answers_the_id_of_the_run_it_started() -> None:
    body = _gate()
    operation = BackgroundOperation("load", body)
    start, status = _tools(operation)

    started = await start.run()
    assert started.metadata == {"started": True, "run_id": operation.run_id}
    body.release.set()
    await operation.wait()
    assert operation.last is not None and operation.last.run_id == started.metadata["run_id"]
    assert (await status.run()).metadata["last"]["run_id"] == started.metadata["run_id"]  # type: ignore[index]


async def test_the_shared_record_carries_the_run_id_and_one_written_without_it_reads_as_none() -> None:
    client = FakeNatsClient()
    body = _gate()
    operation, status, shared = _replica(client, "replica-a", body)
    _, other_status, _ = _replica(client, "replica-b", _gate())

    await _finish(operation, body)
    assert operation.last is not None and operation.last.run_id is not None
    recorded = await shared.read()
    assert recorded is not None and recorded.outcome.run_id == operation.last.run_id
    elsewhere = (await other_status.run()).metadata
    assert elsewhere is not None and elsewhere["last"]["run_id"] == operation.last.run_id

    # a record written by code that gave runs no ids
    await (await _bucket(client)).put(
        key=_OUTCOME_KEY,
        value=json.dumps(
            {
                "replica": "replica-c",
                "started_at": "2099-01-01T00:00:00+00:00",
                "finished_at": "2099-01-01T00:00:05+00:00",
                "result": {"rows": 1},
                "error": None,
            }
        ).encode(),
    )
    older = await shared.read()
    assert older is not None and older.replica == "replica-c" and older.outcome.run_id is None
    reported = (await other_status.run()).metadata
    assert reported is not None and reported["last"]["replica"] == "replica-c" and reported["last"]["run_id"] is None


# the shared record's bounds, as numbers: the record shares the platform's bounded leases bucket with every lease
# (background_operation._OUTCOME_RECORD_MAX_BYTES, _RECORDED_ERROR_CHARS)
_RECORD_MAX_BYTES = 4096
_ERROR_CHARS = 512


async def test_a_failed_runs_reason_is_kept_short_in_the_shared_record_and_whole_on_its_replica() -> None:
    client = FakeNatsClient()
    body = _gate()
    # a reason with a traceback's length in it: a driver error quoting its statement, a group of errors
    reason = "statement: " + "SELECT x FROM t WHERE y IN (...);\n" * 3000
    body.fail_with = RuntimeError(reason)
    operation, status, shared = _replica(client, "replica-a", body)
    _, other_status, _ = _replica(client, "replica-b", _gate())

    await _finish(operation, body)

    stored = await (await _bucket(client)).get(key=_OUTCOME_KEY)
    assert stored is not None and len(stored) <= _RECORD_MAX_BYTES
    recorded = await shared.read()
    assert recorded is not None and recorded.outcome.error is not None
    assert len(recorded.outcome.error) <= _ERROR_CHARS
    assert recorded.outcome.error.startswith("RuntimeError: statement: SELECT x FROM t")
    # the replica that ran it keeps the whole reason; another reports the short one, saying it failed
    assert operation.last is not None and operation.last.error == f"RuntimeError: {reason}"
    elsewhere = (await other_status.run()).metadata
    assert elsewhere is not None and elsewhere["state"] == "failed"
    assert elsewhere["last"]["error"] == recorded.outcome.error


async def test_a_result_too_large_for_the_shared_record_is_named_by_its_size_and_whole_on_its_replica() -> None:
    client = FakeNatsClient()
    # a drain's rendered result grows with its units: here 300 of ~1 KB each
    large = {"refreshes": [{"table": f"t{n}", "timings": "x" * 1000} for n in range(300)]}

    async def body() -> dict[str, Any]:
        return large

    operation, status, shared = _replica(client, "replica-a", body)
    _, other_status, _ = _replica(client, "replica-b", _gate())

    operation.start()
    await operation.wait()

    stored = await (await _bucket(client)).get(key=_OUTCOME_KEY)
    assert stored is not None and len(stored) <= _RECORD_MAX_BYTES
    recorded = await shared.read()
    assert recorded is not None and recorded.outcome.error is None
    assert isinstance(recorded.outcome.result, dict) and "omitted" in recorded.outcome.result
    assert (await status.run()).metadata["last"]["result"] is large  # type: ignore[index]
    elsewhere = (await other_status.run()).metadata
    assert elsewhere is not None and elsewhere["state"] == "succeeded"
    assert elsewhere["last"]["result"] == recorded.outcome.result


async def test_a_full_runs_record_never_leaves_the_bounded_leases_bucket_refusing_a_lease() -> None:
    # the platform's leases bucket: bounded, discard new (the hub's declaration, scaled down)
    client = FakeNatsClient()
    await client.ensure_kv_bucket(name="leases", max_bytes=32 * 1024)
    large = {"refreshes": [{"table": f"t{n}", "timings": "x" * 1000} for n in range(30)]}

    async def body() -> dict[str, Any]:
        return large

    operation, _, _ = _replica(client, "replica-a", body)
    operation.start()
    await operation.wait()

    # every lease a pod takes after it is a new key: each must land
    leases = KVLease(client, pod_id="replica-a", key_scope="enr")
    taken = [await leases.acquire(f"cut.{n}", ttl_seconds=30, max_wait_seconds=0) for n in range(40)]
    assert len(taken) == 40
