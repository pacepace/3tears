"""A table loaded from files: the ``l3.load_files`` request, and the SQL store's load on a direct pool.

What the pod sends is the contract the hub's broker implements, so these pin the request body field
for field (the subject, every field, how a constant crosses the rail), how long the pod waits for
the reply, and how a reply is read (a refusal raises as every L3 reply's does, a key already held as
the asyncpg error a direct pool raises, a write's generations are kept, a count other than the
files' is refused). The direct pool's load is pinned on real parquet files read through ``file://``.
"""

from __future__ import annotations

import asyncio
import io
import json
import pickle
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID

import asyncpg
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from threetears.nats import Subject
from threetears.nats.errors import RequestError

from threetears.core.backends.broker_generation import (
    COPY_PREFIXES_FIELD,
    DELTA_FILES_FIELD,
    CopyPrefixesEntry,
    LOAD_LANE_FIELD,
    LOAD_WRITE_VERSION_FIELD,
    STAMPS_EPOCH_FIELD,
    BrokerGenerationSource,
    collecting_load_answers,
    naming_copy_prefixes,
    naming_delta_files,
    read_copy_prefixes,
)
from threetears.core.backends.nats_proxy import (
    CONSTRAINT_VIOLATION_ERROR_CODE,
    NatsProxyL3Backend,
)
from threetears.core.backends.protocol import (
    LOAD_FILES_MAX_WAIT_SECONDS,
    FileLoad,
    LoadAnswer,
    LoadFile,
    LoadingStore,
    LoadOutcome,
    LoadResult,
    load_requests,
    load_wait_seconds,
)
from threetears.core.backends.sql import SqlL3Backend, bound_request_connection
from threetears.core.collections.schema_backed import (
    DATETIMETZ_TYPE,
    INT_TYPE,
    JSONB_TYPE,
    STRING_TYPE,
    UUID_TYPE,
    Column,
    TableSchema,
)
from threetears.core.exceptions import DataLayerUnavailableError, LoadCountMismatchError, LoadFilesBusyError
from threetears.core.testing.l1_tables import TEST_L1_TABLE

SCHEMA = TableSchema(
    name="lsf_rows",
    primary_key=("race", "geo"),
    columns=[
        Column("race", STRING_TYPE),
        Column("geo", STRING_TYPE),
        Column("votes", INT_TYPE, nullable=True),
        Column("source_id", UUID_TYPE, nullable=True),
        Column("loaded_at", DATETIMETZ_TYPE, nullable=True),
        Column("detail", JSONB_TYPE, nullable=True),
    ],
    l1_eviction=TEST_L1_TABLE,
)

_WHEN = datetime(2026, 10, 22, 12, 30, tzinfo=UTC)
_SOURCE = UUID("019d9a00-0000-7000-8000-000000000001")
_FILES = [
    LoadFile(url="https://bucket.s3.amazonaws.com/exports/lsf/0000_part_00.parquet?sig=a", rows=120_000),
    LoadFile(url="https://bucket.s3.amazonaws.com/exports/lsf/0001_part_00.parquet?sig=b", rows=0),
]


class _Broker:
    """the bus a proxy sends on, keeping every request and the wait it gave each, answering each with the next reply."""

    def __init__(self, *replies: dict[str, Any]) -> None:
        self.requests: list[tuple[str, dict[str, Any]]] = []
        self.timeouts: list[timedelta | None] = []
        self._replies = list(replies)

    async def request_raw(self, *, subject: Subject, payload: bytes, timeout: timedelta | None = None) -> bytes:
        self.timeouts.append(timeout)
        self.requests.append((subject.path, json.loads(payload)))
        reply = self._replies.pop(0) if self._replies else _ok()
        return json.dumps(reply).encode("utf-8")

    def proxy(self) -> NatsProxyL3Backend:
        nats = MagicMock()
        nats.request_raw = AsyncMock(side_effect=self.request_raw)
        return NatsProxyL3Backend(
            nats_client=nats,
            namespace_prefix="test",
            agent_id="agent-123",
            identity_token=lambda: "test-identity-token",
        )


def _ok(**fields: Any) -> dict[str, Any]:
    return {
        "success": True,
        "row_count": 120_000,
        "files": [{"index": 0, "rows_loaded": 120_000}, {"index": 1, "rows_loaded": 0}],
        **fields,
    }


async def _load(proxy: NatsProxyL3Backend, **kwargs: Any) -> LoadResult:
    arguments: dict[str, Any] = {
        "columns": ["geo", "votes", "source_id"],
        "constants": {"race": "r1", "loaded_at": _WHEN, "batch": _SOURCE},
        "rows_per_transaction": 50_000,
        "timeout_ms": 60_000,
        **kwargs,
    }
    return await proxy.load_files("lsf_rows", _FILES, **arguments)


# -- l3.load_files --------------------------------------------------------------------------------


async def test_a_load_sends_one_request_carrying_every_field_of_the_contract() -> None:
    broker = _Broker()
    await _load(broker.proxy())
    [(subject, body)] = broker.requests
    assert subject == "test.l3.load_files"
    assert set(body) == {
        "correlation_id",
        "identity_token",
        "namespace",
        "table",
        "columns",
        "constants",
        "files",
        "format",
        "rows_per_transaction",
        "timeout_ms",
        STAMPS_EPOCH_FIELD,
    }
    # a load the store did not stamp says so (test_stamp_wire)
    assert body[STAMPS_EPOCH_FIELD] is False
    assert body["identity_token"] == "test-identity-token"
    assert body["namespace"] == "agents.agent-123"
    assert body["table"] == "lsf_rows"
    assert body["columns"] == ["geo", "votes", "source_id"]
    assert body["files"] == [{"url": file.url, "rows": file.rows} for file in _FILES]
    assert body["format"] == "parquet"
    assert body["rows_per_transaction"] == 50_000
    assert body["timeout_ms"] == 60_000


async def test_constants_cross_the_rail_as_a_statement_s_parameters_do() -> None:
    broker = _Broker()
    proxy = broker.proxy()
    await _load(proxy)
    constants = broker.requests[0][1]["constants"]
    assert constants == {"race": "r1", "loaded_at": "2026-10-22T12:30:00+00:00", "batch": str(_SOURCE)}
    await proxy.execute("SELECT $1, $2, $3", "r1", _WHEN, _SOURCE)
    assert broker.requests[-1][1]["params"] == list(constants.values())


async def test_a_load_binds_a_namespace_it_is_given_as_a_query_does() -> None:
    broker = _Broker()
    await _load(broker.proxy(), namespace="tools.reports")
    assert broker.requests[0][1]["namespace"] == "tools.reports"


async def test_the_reply_is_read_as_the_rows_written_every_file_s_and_each_file_s() -> None:
    result = await _load(_Broker().proxy())
    assert result == LoadResult(
        row_count=120_000, files=(FileLoad(index=0, rows_loaded=120_000), FileLoad(index=1, rows_loaded=0))
    )


async def test_the_pod_waits_out_every_transaction_the_files_need() -> None:
    # 120 000 rows at 50 000 a transaction is three transactions; the empty file is still fetched,
    # so one more: four, at 60 s each, and the two seconds' grace every L3 request has
    broker = _Broker()
    await _load(broker.proxy())
    assert broker.timeouts == [timedelta(seconds=4 * 60 + 2)]


@pytest.mark.parametrize(
    ("rows", "per_transaction", "timeout_ms", "wait"),
    [
        ([10], 10, 1000, 3.0),
        ([11], 10, 1000, 4.0),
        ([0], 10, 1000, 3.0),
        ([25, 5], 10, 2000, 2 * 4 + 2.0),
        ([], 10, 1000, 3.0),
    ],
)
async def test_the_wait_is_the_bound_on_a_transaction_times_the_transactions(
    rows: list[int], per_transaction: int, timeout_ms: int, wait: float
) -> None:
    files = [LoadFile(url=f"https://x/{index}", rows=count) for index, count in enumerate(rows)]
    broker = _Broker(
        _ok(row_count=sum(rows), files=[{"index": index, "rows_loaded": count} for index, count in enumerate(rows)])
    )
    await broker.proxy().load_files(
        "lsf_rows",
        files,
        columns=["geo"],
        constants={},
        rows_per_transaction=per_transaction,
        timeout_ms=timeout_ms,
    )
    assert broker.timeouts == [timedelta(seconds=wait)]


async def test_a_load_whose_wait_would_pass_the_cap_is_refused_before_anything_is_sent() -> None:
    # 15.5 million rows at the defaults is 310 transactions of 300 s: a day's wait for one reply. A
    # shorter wait would leave the broker committing after the pod gave up, so it is refused instead
    files = [LoadFile(url="https://x/0", rows=15_500_000)]
    broker = _Broker()
    with pytest.raises(ValueError, match="past the 3600 s a pod waits .* send it as several requests"):
        await broker.proxy().load_files(
            "lsf_rows", files, columns=["geo"], constants={}, rows_per_transaction=50_000, timeout_ms=300_000
        )
    assert broker.requests == []


async def test_a_load_whose_wait_reaches_the_cap_exactly_is_sent() -> None:
    # 3598 s of transactions and the two seconds' grace: the cap itself
    files = [LoadFile(url="https://x/0", rows=1799)]
    broker = _Broker(_ok(row_count=1799, files=[{"index": 0, "rows_loaded": 1799}]))
    await broker.proxy().load_files(
        "lsf_rows", files, columns=["geo"], constants={}, rows_per_transaction=1, timeout_ms=2000
    )
    assert broker.timeouts == [timedelta(seconds=LOAD_FILES_MAX_WAIT_SECONDS)]


async def test_a_load_logs_its_start_and_wait_and_a_reply_that_never_came(caplog: pytest.LogCaptureFixture) -> None:
    nats = MagicMock()
    nats.request_raw = AsyncMock(side_effect=RequestError("timed out"))
    proxy = NatsProxyL3Backend(
        nats_client=nats, namespace_prefix="test", agent_id="agent-123", identity_token=lambda: "token"
    )
    with caplog.at_level("INFO"), pytest.raises(DataLayerUnavailableError, match="NATS request failed"):
        await _load(proxy)
    [sent] = [record for record in caplog.records if record.getMessage().startswith("l3.load_files sent")]
    assert sent.extra_data == {  # type: ignore[attr-defined]
        "table": "lsf_rows",
        "namespace": "agents.agent-123",
        "files": 2,
        "rows": 120_000,
        "wait_s": 4 * 60 + 2,
    }
    [lost] = [record for record in caplog.records if "got no reply" in record.getMessage()]
    assert lost.levelname == "ERROR"
    assert "may still be loading" in lost.getMessage()


async def test_any_other_request_still_waits_the_backend_s_own_bound() -> None:
    broker = _Broker({"success": True, "rows": []})
    await broker.proxy().fetch("SELECT 1")
    assert broker.timeouts == [timedelta(seconds=5 + 2)]


async def test_a_refused_load_raises_as_every_l3_refusal_does() -> None:
    broker = _Broker({"success": False, "error_code": "FORBIDDEN", "error_message": "not a declared table"})
    with pytest.raises(DataLayerUnavailableError, match="L3 load_files failed: FORBIDDEN"):
        await _load(broker.proxy())


async def test_a_load_naming_a_key_already_held_raises_the_unique_violation_a_direct_pool_raises() -> None:
    broker = _Broker(
        {
            "success": False,
            "error_code": CONSTRAINT_VIOLATION_ERROR_CODE,
            "error_message": "duplicate key value violates unique constraint",
            "sqlstate": "23505",
            "constraint_name": "lsf_rows_pkey",
            "table_name": "lsf_rows",
        }
    )
    with pytest.raises(asyncpg.UniqueViolationError):
        await _load(broker.proxy())


@pytest.mark.parametrize("sqlstate", ["40001", "40P01"])
async def test_a_load_the_database_refused_part_way_is_not_the_error_that_asks_to_run_it_again(sqlstate: str) -> None:
    """Flips if a load stopped by a conflict in one of its transactions raises the asyncpg error a caller runs its unit
    again on: the transactions before it stay committed, so run again it would write their rows twice."""
    refused = {"success": False, "error_code": "QUERY_FAILED", "error_message": "conflict", "sqlstate": sqlstate}
    with pytest.raises(DataLayerUnavailableError, match=f"L3 load_files failed: QUERY_FAILED: conflict .*{sqlstate}"):
        await _load(_Broker(refused).proxy())


#: a stopped load's reply as the hub answers it (L3LoadFilesError): its committed rows, each file's, and its outcome
_STOPPED_OUTCOME: dict[str, Any] = {
    "rows_committed": 0,
    "whole_files": 0,
    "stopped_file": 0,
    "stopped_file_rows": 0,
    "rows_in_doubt": 0,
    "not_started_from": 1,
}
_STOPPED: dict[str, Any] = {
    "success": False,
    "error_code": "QUERY_FAILED",
    "error_message": "TimeoutError",
    "row_count": 0,
    "files": [{"index": 0, "rows_loaded": 0}, {"index": 1, "rows_loaded": 0}],
    "outcome": _STOPPED_OUTCOME,
}


async def test_a_stopped_load_s_answer_carries_each_file_s_rows_and_exactly_what_landed() -> None:
    """Flips if a pod reads a stopped load's answer as its row count alone: the hub's per-file counts and its outcome
    (nothing committed, no COMMIT in doubt) are what let the pod drop and advance nothing, and keep its file only when
    rows may have landed."""
    answers: list[LoadAnswer] = []
    with collecting_load_answers(answers), pytest.raises(DataLayerUnavailableError, match="QUERY_FAILED"):
        await _load(_Broker(_STOPPED).proxy())
    [answer] = answers
    assert answer.files == (0, 0)
    assert answer.outcome == LoadOutcome(
        rows_committed=0, whole_files=0, stopped_file=0, stopped_file_rows=0, rows_in_doubt=0, not_started_from=1
    )
    assert answer.nothing_landed


@pytest.mark.parametrize(
    "outcome",
    [
        None,
        "none",
        {"rows_committed": 0},
        {**_STOPPED_OUTCOME, "rows_in_doubt": -1},
        {**_STOPPED_OUTCOME, "stopped_file": "x"},
    ],
    ids=["absent", "not-a-mapping", "fields-missing", "negative", "stopped-file-not-a-count"],
)
async def test_a_stopped_load_naming_no_whole_outcome_is_read_as_any_row_may_have_landed(outcome: Any) -> None:
    """Flips if an answer from a hub before the outcome, or one naming it malformed, is read as nothing landed: a row
    that landed would then be missed by every replica."""
    reply = {**_STOPPED, "outcome": outcome}
    answers: list[LoadAnswer] = []
    with collecting_load_answers(answers), pytest.raises(DataLayerUnavailableError):
        await _load(_Broker(reply).proxy())
    [answer] = answers
    assert answer.outcome is None and not answer.nothing_landed


#: the hub's answer to a load that queued past its pod's whole wait: nothing ran
_BUSY: dict[str, Any] = {
    "success": False,
    "error_code": "LOAD_FILES_BUSY",
    "error_message": "nothing ran: the request queued past the 242000ms its caller waits for the whole load",
}


class _ClockedBroker(_Broker):
    """a bus whose broker answers each request near the end of the wait the proxy gave it, as the hub answers
    LOAD_FILES_BUSY (only once less than half a second of the request's whole wait is left), on a clock of its own that
    every send and every pause the proxy takes move on."""

    def __init__(self, *replies: dict[str, Any]) -> None:
        super().__init__(*replies)
        self.now = 0.0

    async def request_raw(self, *, subject: Subject, payload: bytes, timeout: timedelta | None = None) -> bytes:
        assert timeout is not None
        self.now += timeout.total_seconds() - 0.3
        return await super().request_raw(subject=subject, payload=payload, timeout=timeout)


@pytest.fixture
def _clocked(monkeypatch: pytest.MonkeyPatch) -> _ClockedBroker:
    """a clocked broker answering busy to every request; a pause the proxy takes moves its clock on, taken at once."""
    broker = _ClockedBroker(*([_BUSY] * 200))

    async def pause(seconds: float) -> None:
        broker.now += seconds

    monkeypatch.setattr(asyncio, "sleep", pause)
    return broker


async def test_a_load_answered_busy_is_sent_once_and_raised_as_nothing_ran(_clocked: _ClockedBroker) -> None:
    """Flips if a load the hub answered LOAD_FILES_BUSY (nothing ran) is sent again by the client, or reaches the
    caller as anything but the busy error saying nothing landed: the caller sends it again after a wait of its own, and
    a failure read as rows that may have landed would send every replica to L3 for the load's prefixes."""
    answers: list[LoadAnswer] = []
    with collecting_load_answers(answers), pytest.raises(LoadFilesBusyError, match="nothing ran"):
        await _load(_clocked.proxy())
    assert len(_clocked.requests) == 1
    [answer] = answers
    assert answer.nothing_landed
    assert issubclass(LoadFilesBusyError, DataLayerUnavailableError), "every caller catching a refused load catches it"


async def test_a_load_answered_busy_ends_within_its_own_one_wait(_clocked: _ClockedBroker) -> None:
    """Flips if a load answered busy near the end of each wait is held past the request's own wait: the hub answers
    busy only in the last half second of it, so each send again costs a whole wait, and a client bounding only its
    pauses held one load for many times its wait (13 sends of a 242 s wait, close to an hour)."""
    wait = load_wait_seconds(_FILES, rows_per_transaction=50_000, timeout_ms=60_000)
    with pytest.raises(DataLayerUnavailableError, match="LOAD_FILES_BUSY"):
        await _load(_clocked.proxy())
    assert _clocked.now <= wait


async def test_the_generation_a_load_s_reply_names_is_handed_to_the_advance_after_it() -> None:
    await _load(_Broker(_ok(generations={"lsf_rows": "inc:12"})).proxy())
    assert await BrokerGenerationSource().advance("lsf_rows") == "inc:12"


async def test_a_reply_counting_other_than_the_files_hold_is_refused() -> None:
    broker = _Broker(_ok(row_count=119_999))
    with pytest.raises(DataLayerUnavailableError, match="answered 119999 rows; its files hold 120000"):
        await _load(broker.proxy())


async def test_a_reply_counting_other_than_the_files_hold_names_each_file_s_counts_on_its_error() -> None:
    """Flips if a count mismatch reaches the caller as a bare failure of the whole request: it carries each file's
    declared and committed rows, so the files that landed whole are told from the one in question."""
    broker = _Broker(
        _ok(row_count=119_999, files=[{"index": 0, "rows_loaded": 119_999}, {"index": 1, "rows_loaded": 0}])
    )
    with pytest.raises(LoadCountMismatchError) as raised:
        await _load(broker.proxy())
    assert (raised.value.declared, raised.value.committed, raised.value.rows) == ((120_000, 0), (119_999, 0), 119_999)
    assert raised.value.files_in_question == (0,)


@pytest.mark.parametrize(
    "reply",
    [_ok(row_count=None), _ok(files={"0": 1}), _ok(files=[{"index": 0, "rows_loaded": "many"}]), _ok(files=[3])],
    ids=["no-count", "files-not-a-list", "count-not-a-count", "file-not-an-object"],
)
async def test_a_reply_whose_counts_are_not_counts_is_refused(reply: dict[str, Any]) -> None:
    with pytest.raises(DataLayerUnavailableError, match="L3 load_files answered"):
        await _load(_Broker(reply).proxy())


@pytest.mark.parametrize(
    ("kwargs", "match"),
    [
        ({"rows_per_transaction": 0}, "rows_per_transaction must be at least 1"),
        ({"timeout_ms": 0}, "timeout_ms must be at least 1"),
        ({"columns": []}, "none were named"),
    ],
)
async def test_a_load_that_cannot_run_is_refused_before_anything_is_sent(kwargs: dict[str, Any], match: str) -> None:
    broker = _Broker()
    with pytest.raises(ValueError, match=match):
        await _load(broker.proxy(), **kwargs)
    assert broker.requests == []


async def test_a_sql_store_over_the_rail_loads_through_the_broker() -> None:
    broker = _Broker()
    store = SqlL3Backend(broker.proxy())
    store.register_schema("lsf_rows", SCHEMA)
    result = await store.load_files(
        "lsf_rows",
        _FILES,
        columns=["geo", "votes"],
        constants={"race": "r1"},
        rows_per_transaction=50_000,
        timeout_ms=60_000,
    )
    assert result.row_count == 120_000
    assert [subject for subject, _ in broker.requests] == ["test.l3.load_files"]


# -- a load under a writer lane: l3.load_lane_files ------------------------------------------------------------------


async def test_a_lane_s_load_goes_on_its_own_door_naming_the_lane_and_its_write() -> None:
    """Flips if a load under a writer lane goes on ``l3.load_files`` (which a hub before lanes takes, ignoring the
    lane, and stamps the scopes' own rows), or its request does not name the lane and the write it is part of, or
    carries anything else differently from a default-lane load's."""
    broker = _Broker()
    await _load(broker.proxy(), lane="lsf", write_version=4242)
    await _load(broker.proxy())
    [(laned_subject, laned), (subject, plain)] = broker.requests
    assert laned_subject == "test.l3.load_lane_files" and subject == "test.l3.load_files"
    assert laned[LOAD_LANE_FIELD] == "lsf" and laned[LOAD_WRITE_VERSION_FIELD] == 4242
    assert LOAD_LANE_FIELD not in plain and LOAD_WRITE_VERSION_FIELD not in plain
    differing = {name for name in set(laned) | set(plain) if laned.get(name) != plain.get(name)}
    assert differing == {"correlation_id", LOAD_LANE_FIELD, LOAD_WRITE_VERSION_FIELD}


async def test_a_lane_s_load_to_a_hub_before_lanes_is_refused_and_never_sent_on_the_default_door(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Flips if a lane's load that no broker answers (a hub before lanes serves no ``l3.load_lane_files``: no
    responder, or the subject not granted) is retried on ``l3.load_files``, where it would be stamped as the default
    lane's, or is not raised loudly."""
    sent: list[str] = []

    async def no_responder(*, subject: Subject, payload: bytes, timeout: timedelta | None = None) -> bytes:
        sent.append(subject.path)
        raise RequestError("no responders available for request")

    nats = MagicMock()
    nats.request_raw = AsyncMock(side_effect=no_responder)
    proxy = NatsProxyL3Backend(
        nats_client=nats, namespace_prefix="test", agent_id="agent-123", identity_token=lambda: "test-identity-token"
    )
    with pytest.raises(DataLayerUnavailableError, match="no responders"):
        await _load(proxy, lane="lsf", write_version=7)
    assert sent == ["test.l3.load_lane_files"]
    assert any("predates lanes" in record.getMessage() for record in caplog.records)


@pytest.mark.parametrize(
    ("lane", "match"), [({"lane": "lsf"}, "write_version"), ({"lane": "LSF|x", "write_version": 1}, "lane's name")]
)
async def test_a_lane_s_load_without_its_write_or_with_no_lane_s_name_is_refused_before_anything_is_sent(
    lane: dict[str, Any], match: str
) -> None:
    broker = _Broker()
    with pytest.raises(ValueError, match=match):
        await _load(broker.proxy(), **lane)
    assert broker.requests == []


async def test_a_sql_store_over_the_rail_names_the_lane_only_for_a_lane_s_load() -> None:
    """Flips if the store drops a load's lane on the way to the broker, or names one for a default-lane load (whose
    request must stay exactly today's)."""
    broker = _Broker()
    store = SqlL3Backend(broker.proxy())
    store.register_schema("lsf_rows", SCHEMA)
    arguments: dict[str, Any] = {
        "columns": ["geo", "votes"],
        "constants": {"race": "r1"},
        "rows_per_transaction": 50_000,
        "timeout_ms": 60_000,
    }
    await store.load_files("lsf_rows", _FILES, lane="lsf", write_version=11, **arguments)
    await store.load_files("lsf_rows", _FILES, **arguments)
    [(laned_subject, laned), (subject, plain)] = broker.requests
    assert laned_subject == "test.l3.load_lane_files" and (laned["lane"], laned["write_version"]) == ("lsf", 11)
    assert subject == "test.l3.load_files" and "lane" not in plain and "write_version" not in plain


async def test_a_load_s_last_request_names_its_drops_from_the_copy_only_to_the_broker_and_no_other_does() -> None:
    """Flips if the request a load names its drops from the copy only on (its last, ``SchemaBackedCollection.
    load_files``) does not carry them to the broker beside its delta file, in the field and shape the broker reads
    (``COPY_PREFIXES_FIELD``, ``read_copy_prefixes``), or a request naming none carries the field: the broker records
    the drop on the request's record only from it."""
    broker = _Broker(_ok(), _ok())
    proxy = broker.proxy()
    entry = CopyPrefixesEntry(copy=[{"race": "r0"}], reach=[{"race": "r1"}])
    with naming_delta_files({"lsf_rows": "lsf_rows/v7-last.arrow"}), naming_copy_prefixes({"lsf_rows": entry}):
        await _load(proxy, key_prefixes=[{"race": "r1"}])
    with naming_delta_files({"lsf_rows": "lsf_rows/v7-first.arrow"}):
        await _load(proxy, key_prefixes=[{"race": "r1"}])
    [(_, last), (_, first)] = broker.requests
    assert last[DELTA_FILES_FIELD] == {"lsf_rows": "lsf_rows/v7-last.arrow"}
    assert read_copy_prefixes(last[COPY_PREFIXES_FIELD]) == {
        "lsf_rows": {"copy": [{"race": "r0"}], "reach": [{"race": "r1"}]}
    }
    assert COPY_PREFIXES_FIELD not in first


async def test_a_sql_store_over_the_rail_names_the_load_s_key_prefixes_to_the_broker() -> None:
    broker = _Broker()
    store = SqlL3Backend(broker.proxy())
    store.register_schema("lsf_rows", SCHEMA)
    await store.load_files(
        "lsf_rows",
        _FILES,
        columns=["geo", "votes"],
        constants={"race": "r1"},
        rows_per_transaction=50_000,
        timeout_ms=60_000,
        key_prefixes=[{"race": "r1"}],
    )
    [(_, body)] = broker.requests
    assert body["key_prefixes"] == [{"race": "r1"}], "the broker's epoch record and the load's notes name them"


@pytest.mark.parametrize(
    ("kwargs", "match"),
    [
        ({"columns": ["geo", "nowhere"]}, "has no column 'nowhere'"),
        ({"columns": ["geo", "race"]}, "named twice"),
        ({"columns": ["votes"]}, "every key column; 'geo'"),
        ({"columns": []}, "none were named"),
        ({"rows_per_transaction": 0}, "rows_per_transaction must be at least 1"),
        ({"timeout_ms": 0}, "timeout_ms must be at least 1"),
    ],
)
async def test_a_sql_store_over_the_rail_refuses_what_a_direct_pool_refuses_before_anything_is_sent(
    kwargs: dict[str, Any], match: str
) -> None:
    broker = _Broker()
    store = SqlL3Backend(broker.proxy())
    store.register_schema("lsf_rows", SCHEMA)
    arguments: dict[str, Any] = {
        "columns": ["geo", "votes"],
        "constants": {"race": "r1"},
        "rows_per_transaction": 50_000,
        "timeout_ms": 60_000,
        **kwargs,
    }
    with pytest.raises(ValueError, match=match):
        await store.load_files("lsf_rows", _FILES, **arguments)
    assert broker.requests == []


async def test_a_sql_store_over_the_rail_needs_the_table_s_schema() -> None:
    broker = _Broker()
    with pytest.raises(ValueError, match="schema of 'lsf_rows' registered"):
        await SqlL3Backend(broker.proxy()).load_files(
            "lsf_rows", _FILES, columns=["geo"], constants={"race": "r1"}, rows_per_transaction=1, timeout_ms=1
        )
    assert broker.requests == []


def test_every_sql_backend_and_the_proxy_can_load_files() -> None:
    assert isinstance(SqlL3Backend(object()), LoadingStore)
    assert isinstance(_Broker().proxy(), LoadingStore)


@pytest.mark.parametrize(("url", "rows"), [("", 1), ("https://x", -1), ("https://x", True)])
def test_a_load_file_with_no_url_or_no_count_is_refused(url: str, rows: Any) -> None:
    with pytest.raises(ValueError, match="LoadFile"):
        LoadFile(url=url, rows=rows)


# -- the SQL store's load on a direct pool --------------------------------------------------------


class _Conn:
    """an asyncpg-shaped connection keeping each copy and whether its transaction committed."""

    def __init__(self, pool: _Pool) -> None:
        self._pool = pool

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[None]:
        copies: list[tuple[str, list[tuple[Any, ...]], list[str]]] = []
        self._pool.open = copies
        yield
        self._pool.committed.append(copies)

    async def execute(self, query: str, *args: Any) -> str:
        self._pool.settings.append(args)
        return "SELECT 1"

    async def copy_records_to_table(self, table_name: str, *, records: Any, columns: Any) -> str:
        if self._pool.fail_on is not None and any(record[0] == self._pool.fail_on for record in records):
            raise asyncpg.UniqueViolationError("duplicate key value violates unique constraint")
        self._pool.open.append((table_name, list(records), list(columns)))
        return f"COPY {len(records)}"


class _Pool:
    """an asyncpg-shaped pool: each committed transaction's copies, in order."""

    def __init__(self) -> None:
        self.committed: list[list[tuple[str, list[tuple[Any, ...]], list[str]]]] = []
        self.open: list[tuple[str, list[tuple[Any, ...]], list[str]]] = []
        self.fail_on: str | None = None
        #: the arguments of each statement a transaction ran beside its copies (the whole-note setting)
        self.settings: list[tuple[Any, ...]] = []

    @asynccontextmanager
    async def _acquire(self) -> AsyncIterator[_Conn]:
        yield _Conn(self)

    def acquire(self) -> Any:
        return self._acquire()


def _store(pool: _Pool) -> SqlL3Backend:
    store = SqlL3Backend(pool)
    store.register_schema("lsf_rows", SCHEMA)
    return store


def _parquet_file(path: Path, rows: list[dict[str, Any]]) -> LoadFile:
    sink = io.BytesIO()
    pq.write_table(pa.Table.from_pylist(rows), sink)
    path.write_bytes(sink.getvalue())
    return LoadFile(url=path.as_uri(), rows=len(rows))


def _geo_rows(*geos: str) -> list[dict[str, Any]]:
    return [
        {"geo": geo, "votes": index, "source_id": str(_SOURCE), "extra": "ignored"} for index, geo in enumerate(geos)
    ]


async def _direct(store: SqlL3Backend, files: list[LoadFile], **kwargs: Any) -> LoadResult:
    arguments: dict[str, Any] = {
        "columns": ["geo", "votes", "source_id"],
        "constants": {"race": "r1", "loaded_at": _WHEN},
        "rows_per_transaction": 2,
        "timeout_ms": 10_000,
        **kwargs,
    }
    return await store.load_files("lsf_rows", files, **arguments)


async def test_a_direct_load_copies_each_file_ordered_by_key_in_transactions_of_the_size_asked(
    tmp_path: Path,
) -> None:
    pool = _Pool()
    files = [
        _parquet_file(tmp_path / "a.parquet", _geo_rows("g3", "g1", "g2")),
        _parquet_file(tmp_path / "b.parquet", _geo_rows("g9")),
    ]
    result = await _direct(_store(pool), files)
    assert result == LoadResult(row_count=4, files=(FileLoad(0, 3), FileLoad(1, 1)))
    assert [[len(records) for _, records, _ in copies] for copies in pool.committed] == [[2], [1], [1]]
    assert pool.settings == [], "no transaction is marked whole: no change note is written since the ring retired"
    [(table, records, columns)] = pool.committed[0]
    assert table == "lsf_rows"
    assert columns == ["geo", "votes", "source_id", "race", "loaded_at"]
    # the file's columns, then the constants; ordered by the key (race, geo); a uuid as an insert binds it
    assert records == [("g1", 1, _SOURCE, "r1", _WHEN), ("g2", 2, _SOURCE, "r1", _WHEN)]
    assert pool.committed[1][0][1] == [("g3", 0, _SOURCE, "r1", _WHEN)]


async def test_a_direct_load_sets_no_note_setting_for_its_key_prefixes(tmp_path: Path) -> None:
    """Flips if a direct load still names its key prefixes to a change note's session setting: no trigger reads it
    since the ring retired, so it would be a statement a transaction for nothing."""
    pool = _Pool()
    files = [_parquet_file(tmp_path / "a.parquet", _geo_rows("g3", "g1", "g2"))]
    await _direct(_store(pool), files, key_prefixes=[{"race": "r1"}])
    assert pool.settings == []


async def test_a_key_already_held_stops_the_load_at_that_transaction(tmp_path: Path) -> None:
    pool = _Pool()
    pool.fail_on = "g3"
    files = [_parquet_file(tmp_path / "a.parquet", _geo_rows("g1", "g2", "g3", "g4"))]
    with pytest.raises(asyncpg.UniqueViolationError):
        await _direct(_store(pool), files)
    assert [[record[0] for record in copies[0][1]] for copies in pool.committed] == [["g1", "g2"]]


async def test_a_file_holding_other_than_its_declared_rows_is_refused_before_its_rows_are_written(
    tmp_path: Path,
) -> None:
    pool = _Pool()
    file = _parquet_file(tmp_path / "a.parquet", _geo_rows("g1", "g2"))
    with pytest.raises(ValueError, match="file 0 holds 2 rows; the load declares 3"):
        await _direct(_store(pool), [LoadFile(url=file.url, rows=3)])
    assert pool.committed == []


async def test_a_file_lacking_a_column_is_refused(tmp_path: Path) -> None:
    pool = _Pool()
    file = _parquet_file(tmp_path / "a.parquet", [{"geo": "g1"}])
    with pytest.raises(ValueError, match="file 0: the file holds no column 'votes'"):
        await _direct(_store(pool), [file])
    assert pool.committed == []


@pytest.mark.parametrize(
    ("kwargs", "match"),
    [
        ({"columns": ["geo", "nowhere"]}, "has no column 'nowhere'"),
        ({"columns": ["geo", "race"]}, "named twice"),
        ({"columns": ["votes"]}, "every key column; 'geo'"),
        ({"columns": ["geo", "detail"]}, "cannot write the jsonb column 'detail'"),
        ({"columns": []}, "none were named"),
        ({"rows_per_transaction": 0}, "rows_per_transaction must be at least 1"),
        ({"timeout_ms": 0}, "timeout_ms must be at least 1"),
    ],
)
async def test_a_load_that_cannot_run_is_refused_before_any_file_is_fetched(kwargs: dict[str, Any], match: str) -> None:
    pool = _Pool()
    nowhere = LoadFile(url="file:///nowhere/at/all.parquet", rows=1)
    with pytest.raises(ValueError, match=match):
        await _direct(_store(pool), [nowhere], **kwargs)
    assert pool.committed == []


async def test_a_direct_load_needs_the_table_s_schema() -> None:
    with pytest.raises(ValueError, match="schema of 'lsf_rows' registered"):
        await _direct(SqlL3Backend(_Pool()), [])


async def test_a_load_is_refused_inside_a_request_s_bound_transaction() -> None:
    async with bound_request_connection(object()):
        with pytest.raises(ValueError, match="commits its own transactions"):
            await _direct(_store(_Pool()), [])


async def test_a_url_of_another_scheme_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="not 'ftp'"):
        await _direct(_store(_Pool()), [LoadFile(url="ftp://host/a.parquet", rows=1)])


@pytest.mark.parametrize(
    "url",
    [
        "http://169.254.169.254/latest/meta-data/a.parquet",
        "http://internal.service.cluster.local/a.parquet",
        "http://bucket.s3.amazonaws.com/a.parquet",
    ],
)
async def test_plain_http_off_this_machine_is_refused_before_any_file_is_fetched(tmp_path: Path, url: str) -> None:
    pool = _Pool()
    good = _parquet_file(tmp_path / "a.parquet", _geo_rows("g1"))
    with pytest.raises(ValueError, match="plain http only from this machine"):
        await _direct(_store(pool), [good, LoadFile(url=url, rows=1)])
    assert pool.committed == []


async def test_a_file_url_a_filesystem_store_presigns_is_loaded(tmp_path: Path) -> None:
    pool = _Pool()
    result = await _direct(_store(pool), [_parquet_file(tmp_path / "a.parquet", _geo_rows("g1"))])
    assert result.row_count == 1


# -- a load cut into requests that fit the wait ---------------------------------------------------


@pytest.mark.parametrize(
    ("rows", "timeout_ms", "requests"),
    [
        ([], 60_000, []),
        ([1], 60_000, [[1]]),
        # 1 000 000 ms a transaction leaves room for three in one request (3 * 1000 + 2 <= 3600)
        ([2, 1, 2, 1], 1_000_000, [[2, 1], [2, 1]]),
        ([3, 3, 3], 1_000_000, [[3], [3], [3]]),
        ([1, 1, 1, 1, 0], 1_000_000, [[1, 1, 1], [1, 0]]),
    ],
)
def test_a_load_is_cut_into_requests_of_whole_files_in_order_each_within_the_cap(
    rows: list[int], timeout_ms: int, requests: list[list[int]]
) -> None:
    files = [LoadFile(url=f"https://x/{index}", rows=count) for index, count in enumerate(rows)]
    planned = load_requests(files, rows_per_transaction=1, timeout_ms=timeout_ms)
    assert [[file.rows for file in request] for request in planned] == requests
    assert [file for request in planned for file in request] == files
    assert all(
        load_wait_seconds(request, rows_per_transaction=1, timeout_ms=timeout_ms) <= LOAD_FILES_MAX_WAIT_SECONDS
        for request in planned
    )


def test_one_file_too_long_for_the_wait_on_its_own_is_refused() -> None:
    # 60 transactions of 50 000 rows at a minute each: 3602 s, past the cap
    files = [LoadFile(url="https://x/0", rows=1), LoadFile(url="https://x/1", rows=3_000_000)]
    with pytest.raises(ValueError, match="file 1 of the load holds 3000000 rows: 60 transactions"):
        load_requests(files, rows_per_transaction=50_000, timeout_ms=60_000)


@pytest.mark.parametrize(("per_transaction", "timeout_ms"), [(0, 1000), (1, 0)])
def test_a_plan_with_a_bound_under_one_is_refused(per_transaction: int, timeout_ms: int) -> None:
    with pytest.raises(ValueError, match="must be at least 1"):
        load_requests(
            [LoadFile(url="https://x/0", rows=1)], rows_per_transaction=per_transaction, timeout_ms=timeout_ms
        )


def test_a_count_mismatch_crosses_a_process_whole() -> None:
    """the refused load comes back pickled as itself: its type, text and each file's counts."""
    refused = LoadCountMismatchError("rows differ", declared=(2, 3), committed=(2, 1), rows=3)
    back = pickle.loads(pickle.dumps(refused))
    assert type(back) is LoadCountMismatchError
    assert str(back) == "rows differ"
    assert (back.declared, back.committed, back.rows) == ((2, 3), (2, 1), 3)
    assert back.files_in_question == (1,)
