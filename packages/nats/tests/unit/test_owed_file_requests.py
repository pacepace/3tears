"""a tool pod tells the hub it wrote an owed file of a bracket, and the hub removes the file's cleanup hold."""

from __future__ import annotations

from datetime import timedelta
from uuid import uuid7

import pytest
from pydantic import SecretStr, ValidationError

from threetears.nats.errors import RequestTimeoutError
from threetears.nats.owed_file_requests import (
    OWED_FILE_REQUEST_ERROR_CODES,
    OwedFileRequestRefusedError,
    OwedFileRequestUnavailableError,
    OwedFileWrittenReply,
    OwedFileWrittenRequest,
    report_owed_file_written,
)
from threetears.nats.subject_permissions import Principal, build_permissions
from threetears.nats.subjects import Subject, Subjects, set_default_namespace

_TABLE = "race_results"
_FILE = f"{_TABLE}/owed-{'ab' * 16}.arrow"
_S_MIN = (1_800_000_000_000 << 15) | 3


@pytest.fixture(autouse=True)
def _namespace() -> None:
    set_default_namespace("3tears")


class _Hub:
    """answers an owed-file-written report the way a hub does, or not at all."""

    def __init__(self, reply: OwedFileWrittenReply | None = None, error: Exception | None = None) -> None:
        self.reply = reply
        self.error = error
        self.asked: list[OwedFileWrittenRequest] = []
        self.subjects: list[str] = []

    async def request_raw(self, *, subject: Subject, payload: bytes, timeout: timedelta | None = None) -> bytes:
        del timeout
        self.subjects.append(subject.path)
        request = OwedFileWrittenRequest.model_validate_json(payload)
        self.asked.append(request)
        if self.error is not None:
            raise self.error
        assert self.reply is not None
        return self.reply.model_copy(update={"correlation_id": request.correlation_id}).model_dump_json().encode()


class TestTheSubjectAndItsGrant:
    def test_the_subject_name(self) -> None:
        assert Subjects.hub_owed_file_written().path == "3tears.hub.owed.file.written"

    def test_a_tool_pod_publishes_and_the_hub_answers(self) -> None:
        tool_pod = build_permissions(Principal.TOOL_POD, pod_id=str(uuid7()))
        hub = build_permissions(Principal.HUB, conn_id="hub-1")
        agent = build_permissions(Principal.AGENT_POD, agent_id=str(uuid7()), pod_id=str(uuid7()))
        subject = "3tears.hub.owed.file.written"
        assert subject in tool_pod.publish and subject not in tool_pod.subscribe
        assert subject in hub.subscribe
        assert subject not in agent.publish


class TestTheRequest:
    def test_it_round_trips_with_the_token_on_the_wire_and_redacted_elsewhere(self) -> None:
        request = OwedFileWrittenRequest(
            identity_token=SecretStr("s3cret-value"), correlation_id=uuid7(), table=_TABLE, file=_FILE, s_min=_S_MIN
        )
        wire = request.model_dump_json()
        assert '"identity_token":"s3cret-value"' in wire
        assert "s3cret-value" not in repr(request)
        assert OwedFileWrittenRequest.model_validate_json(wire) == request

    def test_it_names_no_schema(self) -> None:
        """Flips if the request carries a schema: the hub takes it from the verified pod alone."""
        assert "schema" not in OwedFileWrittenRequest.model_fields
        with pytest.raises(ValidationError):
            OwedFileWrittenRequest.model_validate(
                {
                    "identity_token": "tok",
                    "correlation_id": str(uuid7()),
                    "table": _TABLE,
                    "file": _FILE,
                    "s_min": _S_MIN,
                    "schema": "another_pod",
                }
            )

    @pytest.mark.parametrize(
        ("table", "file", "s_min"),
        [
            ("other_table", _FILE, _S_MIN),
            (_TABLE, f"{_TABLE}/0123.arrow", _S_MIN),
            (_TABLE, _FILE, 0),
            (_TABLE, _FILE, 1 << 63),
            ("", _FILE, _S_MIN),
            ("a/b", _FILE, _S_MIN),
        ],
        ids=["file-of-another-table", "not-an-owed-name", "no-epoch", "past-bigint", "no-table", "table-with-slash"],
    )
    def test_a_file_no_record_names_is_refused_before_it_is_sent(self, table: str, file: str, s_min: int) -> None:
        with pytest.raises(ValidationError):
            OwedFileWrittenRequest(
                identity_token=SecretStr("tok"), correlation_id=uuid7(), table=table, file=file, s_min=s_min
            )

    def test_the_reply_round_trips(self) -> None:
        reply = OwedFileWrittenReply(success=True, correlation_id=uuid7(), removed=True)
        assert OwedFileWrittenReply.model_validate_json(reply.model_dump_json()) == reply


class TestThePodsReport:
    async def test_the_hub_is_told_the_table_file_and_s_min(self) -> None:
        hub = _Hub(OwedFileWrittenReply(success=True, removed=True))
        reply = await report_owed_file_written(hub, identity_token="tok", table=_TABLE, file=_FILE, s_min=_S_MIN)
        assert reply.success and reply.removed
        assert hub.subjects == [Subjects.hub_owed_file_written().path]
        asked = hub.asked[0]
        assert (asked.table, asked.file, asked.s_min) == (_TABLE, _FILE, _S_MIN)

    async def test_a_hold_already_gone_is_a_success(self) -> None:
        hub = _Hub(OwedFileWrittenReply(success=True, removed=False))
        reply = await report_owed_file_written(hub, identity_token="tok", table=_TABLE, file=_FILE, s_min=_S_MIN)
        assert reply.success and not reply.removed

    async def test_a_hub_that_does_not_answer_is_unavailable(self) -> None:
        with pytest.raises(OwedFileRequestUnavailableError):
            await report_owed_file_written(
                _Hub(error=RequestTimeoutError("no answer")), identity_token="tok", table=_TABLE, file=_FILE, s_min=1
            )

    @pytest.mark.parametrize(
        ("code", "raised"),
        [
            ("IDENTITY_REFUSED", OwedFileRequestRefusedError),
            ("INVALID_REQUEST", OwedFileRequestRefusedError),
            ("CONFIRM_FAILED", OwedFileRequestUnavailableError),
        ],
    )
    async def test_a_refusal_is_refused_and_a_hub_failure_is_unavailable(
        self, code: str, raised: type[Exception]
    ) -> None:
        hub = _Hub(OwedFileWrittenReply(success=False, error_code=code, error_message="no"))
        with pytest.raises(raised):
            await report_owed_file_written(hub, identity_token="tok", table=_TABLE, file=_FILE, s_min=_S_MIN)

    async def test_no_token_asks_nothing(self) -> None:
        hub = _Hub(OwedFileWrittenReply(success=True))
        with pytest.raises(OwedFileRequestUnavailableError):
            await report_owed_file_written(hub, identity_token="", table=_TABLE, file=_FILE, s_min=_S_MIN)
        assert hub.asked == []


def test_a_responder_answers_with_these_codes_and_only_a_confirm_failure_is_retried() -> None:
    assert OWED_FILE_REQUEST_ERROR_CODES == {"INVALID_REQUEST", "IDENTITY_REFUSED", "CONFIRM_FAILED"}
