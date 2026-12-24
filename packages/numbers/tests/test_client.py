"""The number service client against a scripted HTTP transport: every answer, and the repeat rule for an append.

Each test scripts what the copies answer, in order, as functions of the request (an answer, a timeout, a refused
connection), through httpx's ``MockTransport``. Nothing listens on a port.
"""

from __future__ import annotations

import json
import logging
import pickle
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest

from threetears.numbers import (
    AppendOutcomeUnknownError,
    BadRequestError,
    Committed,
    EntryContent,
    EntryTooLargeError,
    FloorNotSetError,
    HeadMovedError,
    KeyRange,
    NotReadyError,
    NotWriterError,
    NumbersClient,
    NumbersError,
    NumbersUnavailableError,
    OutcomeUnknownError,
    TokenReferenceError,
    UnauthorizedError,
    UnexpectedAnswerError,
    WriterHeldError,
)

_TOKEN = "caller-token-0123456789-abcdefghijklmnop"
_ENDPOINTS = ("http://copy-0:8080", "http://copy-1:8080", "http://copy-2:8080")
_SHA = "0123456789abcdef" * 4
_CONTENT = EntryContent(tables=("results",), file="enr/results/n8-w77-a", sha256=_SHA)

_Step = Callable[[httpx.Request], httpx.Response]


def _answer(status: int, **body: Any) -> _Step:
    """A step that answers ``status`` with ``body`` as JSON."""

    def step(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, json=body)

    return step


def _timeout(request: httpx.Request) -> httpx.Response:
    """A step whose request times out waiting for the answer: it may have reached the copy."""
    raise httpx.ReadTimeout("timed out", request=request)


def _refused(request: httpx.Request) -> httpx.Response:
    """A step whose connection is refused: the request never reached a copy."""
    raise httpx.ConnectError("connection refused", request=request)


def _entry(number: int, request_id: str, token: int = 77) -> dict[str, Any]:
    """An entry as the service returns it from a read."""
    return {
        "number": number,
        "log": "enr",
        "tables": ["results"],
        "file": "enr/results/n8-w77-a",
        "sha256": _SHA,
        "ranges": None,
        "token": token,
        "request_id": request_id,
        "time": "2026-12-13T04:05:06.123456789Z",
    }


class _Copies:
    """The three copies, scripted: each request takes the next step, and every request is kept."""

    def __init__(self, *steps: _Step) -> None:
        self.steps = list(steps)
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        assert self.steps, f"no step scripted for {request.method} {request.url}"
        return self.steps.pop(0)(request)

    def calls(self) -> list[tuple[str, str, dict[str, Any]]]:
        """(copy, path, body) of every request, in order."""
        return [
            (f"{r.url.scheme}://{r.url.host}:{r.url.port}", r.url.path, json.loads(r.content)) for r in self.requests
        ]


@pytest.fixture(autouse=True)
def _caller_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NUMBERS_TEST_CALLER_TOKEN", _TOKEN)


def _client(copies: _Copies, **kwargs: Any) -> NumbersClient:
    return NumbersClient(
        _ENDPOINTS,
        caller_token_ref="env://NUMBERS_TEST_CALLER_TOKEN",
        first_pause_seconds=0.001,
        max_pause_seconds=0.002,
        transport=httpx.MockTransport(copies),
        **kwargs,
    )


async def _append(copies: _Copies, **kwargs: Any) -> Committed:
    async with _client(copies, **kwargs) as client:
        return await client.append("enr", 7, 77, "req-8", _CONTENT)


class TestThePass:
    async def test_a_claim_gives_the_pass_and_its_token(self) -> None:
        copies = _Copies(_answer(200, result="claimed", token=77, head=7))
        async with _client(copies) as client:
            writer = await client.claim("enr", "loader-1", 15)
        assert (writer.log, writer.writer_id, writer.token, writer.head) == ("enr", "loader-1", 77, 7)
        assert copies.calls() == [
            ("http://copy-0:8080", "/v1/claim", {"log": "enr", "writer_id": "loader-1", "ttl_seconds": 15})
        ]
        assert copies.requests[0].headers["Authorization"] == f"Bearer {_TOKEN}"

    async def test_a_held_pass_is_writer_held_with_the_head(self) -> None:
        copies = _Copies(_answer(409, result="writer_held", token=0, head=9))
        async with _client(copies) as client:
            with pytest.raises(WriterHeldError) as caught:
                await client.claim("enr", "loader-1", 15)
        assert (caught.value.log, caught.value.head) == ("enr", 9)

    async def test_a_claim_with_an_unknown_outcome_is_never_repeated(self) -> None:
        """the first claim may have taken the pass under a token nobody heard; a repeat would only be refused."""
        copies = _Copies(_timeout)
        async with _client(copies) as client:
            with pytest.raises(OutcomeUnknownError) as caught:
                await client.claim("enr", "loader-1", 15)
        assert caught.value.call == "claim"
        assert len(copies.requests) == 1

    async def test_a_claim_moves_to_the_next_copy_when_a_connection_fails(self) -> None:
        copies = _Copies(_refused, _answer(200, result="claimed", token=78, head=7))
        async with _client(copies) as client:
            writer = await client.claim("enr", "loader-1", 15)
        assert writer.token == 78
        assert [copy for copy, _, _ in copies.calls()] == ["http://copy-0:8080", "http://copy-1:8080"]

    async def test_a_renew_answers_or_says_not_writer(self) -> None:
        copies = _Copies(_answer(200, result="renewed"), _answer(409, result="not_writer"))
        async with _client(copies) as client:
            await client.renew("enr", 77)
            with pytest.raises(NotWriterError):
                await client.renew("enr", 77)
        assert copies.calls()[0][1:] == ("/v1/renew", {"log": "enr", "token": 77})

    async def test_a_renew_is_repeated_after_an_unknown_answer(self) -> None:
        copies = _Copies(
            _answer(503, result="unknown", error="context deadline exceeded"), _answer(200, result="renewed")
        )
        async with _client(copies) as client:
            await client.renew("enr", 77)
        assert len(copies.requests) == 2

    async def test_a_release_answers_or_says_not_writer(self) -> None:
        copies = _Copies(_answer(200, result="released"), _answer(409, result="not_writer"))
        async with _client(copies) as client:
            await client.release("enr", 77)
            with pytest.raises(NotWriterError):
                await client.release("enr", 77)

    async def test_a_release_whose_repeat_finds_the_pass_gone_is_released(self) -> None:
        copies = _Copies(_timeout, _answer(409, result="not_writer"))
        async with _client(copies) as client:
            await client.release("enr", 77)
        assert len(copies.requests) == 2

    async def test_a_release_with_no_known_outcome_says_so(self) -> None:
        copies = _Copies(_timeout, _refused, _refused)
        async with _client(copies, attempts=3) as client:
            with pytest.raises(OutcomeUnknownError) as caught:
                await client.release("enr", 77)
        assert caught.value.call == "release"

    async def test_a_ttl_out_of_range_is_refused_before_sending(self) -> None:
        copies = _Copies()
        async with _client(copies) as client:
            with pytest.raises(ValueError, match="ttl_seconds"):
                await client.claim("enr", "loader-1", 61)
        assert copies.requests == []


class TestAppendAnswers:
    async def test_committed(self) -> None:
        copies = _Copies(_answer(200, result="committed", number=8, revision=1234, head=8))
        commit = await _append(copies)
        assert commit == Committed(log="enr", number=8, head=8, revision=1234, read_back=False)
        assert copies.calls() == [
            (
                "http://copy-0:8080",
                "/v1/append",
                {
                    "log": "enr",
                    "expect_head": 7,
                    "token": 77,
                    "request_id": "req-8",
                    "tables": ["results"],
                    "file": "enr/results/n8-w77-a",
                    "sha256": _SHA,
                    "ranges": [],
                },
            )
        ]

    @pytest.mark.parametrize(
        ("result", "error"),
        [("head_moved", HeadMovedError), ("not_writer", NotWriterError), ("floor_not_set", FloorNotSetError)],
    )
    async def test_a_refusal_is_named_carries_the_head_and_is_never_repeated(
        self, result: str, error: type[NumbersError]
    ) -> None:
        copies = _Copies(_answer(409, result=result, head=9))
        with pytest.raises(error) as caught:
            await _append(copies)
        assert getattr(caught.value, "head") == 9
        assert len(copies.requests) == 1

    async def test_bad_request(self) -> None:
        copies = _Copies(_answer(400, result="bad_request", error="request_id must be 1-128 of A-Z a-z 0-9 _ . : -"))
        with pytest.raises(BadRequestError, match="request_id must be"):
            await _append(copies)

    async def test_too_large_from_the_service(self) -> None:
        copies = _Copies(_answer(413, result="too_large", error="entry is 4100 bytes; the limit is 4096. An entry ..."))
        with pytest.raises(EntryTooLargeError) as caught:
            await _append(copies)
        assert (caught.value.size, caught.value.limit) == (4100, 4096)

    async def test_unauthorized_names_the_reference_and_the_copy(self) -> None:
        copies = _Copies(_answer(401, result="unauthorized", error="missing or wrong bearer token for this route"))
        with pytest.raises(UnauthorizedError) as caught:
            await _append(copies)
        assert caught.value.endpoint == "http://copy-0:8080"
        assert caught.value.reference == "env://NUMBERS_TEST_CALLER_TOKEN"

    async def test_an_answer_the_client_does_not_understand(self) -> None:
        copies = _Copies(_answer(418, result="teapot"))
        with pytest.raises(UnexpectedAnswerError):
            await _append(copies)

    async def test_an_entry_over_4_kib_once_stored_is_refused_before_sending(self) -> None:
        copies = _Copies()
        big = EntryContent(tables=("results",), file="f", sha256=_SHA, ranges=(KeyRange("results", "a" * 4000, "b"),))
        async with _client(copies) as client:
            with pytest.raises(EntryTooLargeError) as caught:
                await client.append("enr", 7, 77, "req-8", big)
        assert caught.value.size is not None and caught.value.size > 4096
        assert copies.requests == []


class TestTheRepeatRule:
    """A timeout, a dropped connection or a 503 means unknown: the same request again, then a read-back."""

    async def test_timeout_then_committed_on_the_repeat(self) -> None:
        copies = _Copies(_timeout, _answer(200, result="committed", number=8, revision=1300, head=8))
        commit = await _append(copies)
        assert commit.number == 8 and commit.read_back is False
        (first_copy, _, first), (second_copy, _, second) = copies.calls()
        assert first == second, "a repeat carries the same request id, expected head and token"
        assert (first_copy, second_copy) == ("http://copy-0:8080", "http://copy-1:8080")

    async def test_timeout_then_committed_found_by_reading_it_back(self) -> None:
        copies = _Copies(
            _timeout,
            _timeout,
            _timeout,
            _answer(200, entries=[_entry(8, "req-8")], head=8),
        )
        commit = await _append(copies, attempts=3)
        assert commit == Committed(log="enr", number=8, head=8, revision=None, read_back=True)
        appends = [body for _, path, body in copies.calls() if path == "/v1/append"]
        assert len(appends) == 3 and all(body == appends[0] for body in appends)
        assert copies.calls()[-1][1:] == ("/v1/read", {"log": "enr", "after": 7, "limit": 1, "wait_seconds": 0.0})

    async def test_timeout_then_not_committed_when_the_entry_holds_another_request(self) -> None:
        copies = _Copies(_timeout, _timeout, _answer(200, entries=[_entry(8, "someone-else")], head=9))
        with pytest.raises(HeadMovedError) as caught:
            await _append(copies, attempts=2)
        assert caught.value.head == 9

    async def test_timeout_then_not_committed_when_the_same_id_came_from_another_token(self) -> None:
        copies = _Copies(_timeout, _answer(200, entries=[_entry(8, "req-8", token=78)], head=8))
        with pytest.raises(HeadMovedError):
            await _append(copies, attempts=1)

    async def test_timeout_then_head_moved_on_the_repeat_is_read_back_before_it_is_believed(self) -> None:
        copies = _Copies(
            _timeout,
            _answer(409, result="head_moved", head=8),
            _answer(200, entries=[_entry(8, "req-8")], head=8),
        )
        commit = await _append(copies)
        assert commit.read_back is True, "the entry holds this request: committed, whatever the repeat was told"

    async def test_timeout_then_not_writer_on_the_repeat_with_no_entry_is_not_committed(self) -> None:
        """a token that lost the pass never holds it again, so an attempt still in flight cannot land."""
        copies = _Copies(_timeout, _answer(409, result="not_writer", head=7), _answer(200, entries=[], head=7))
        with pytest.raises(NotWriterError):
            await _append(copies)

    async def test_timeout_then_not_committed_when_a_floor_moved_the_head_past_the_number(self) -> None:
        copies = _Copies(_timeout, _answer(200, entries=[_entry(1000, "after-floor")], head=1000))
        with pytest.raises(HeadMovedError):
            await _append(copies, attempts=1)

    async def test_timeout_then_still_unknown_when_nothing_is_there_yet(self) -> None:
        """the head is still the expected one: an attempt in flight may still land, so nothing is known."""
        copies = _Copies(_timeout, _timeout, _answer(200, entries=[], head=7))
        with pytest.raises(AppendOutcomeUnknownError) as caught:
            await _append(copies, attempts=2)
        assert (caught.value.log, caught.value.expect_head, caught.value.request_id) == ("enr", 7, "req-8")

    async def test_timeout_then_still_unknown_when_the_entry_was_pruned(self) -> None:
        copies = _Copies(_timeout, _answer(200, entries=[], head=20, pruned_through=10))
        with pytest.raises(AppendOutcomeUnknownError, match="pruned"):
            await _append(copies, attempts=1)

    async def test_timeout_then_still_unknown_when_the_read_back_fails(self) -> None:
        copies = _Copies(_timeout, _refused, _refused)
        with pytest.raises(AppendOutcomeUnknownError, match="reading entry 8 back failed"):
            await _append(copies, attempts=1)

    async def test_floor_not_set_on_a_repeat_is_not_believed_while_the_head_has_not_passed(self) -> None:
        copies = _Copies(_timeout, _answer(409, result="floor_not_set", head=7), _answer(200, entries=[], head=7))
        with pytest.raises(AppendOutcomeUnknownError):
            await _append(copies)

    @pytest.mark.parametrize(
        "unknown",
        [
            _timeout,
            _answer(503, result="unknown", error="etcdserver: request timed out"),
            _answer(502),
        ],
        ids=["timeout", "503-unknown", "502-from-a-proxy"],
    )
    async def test_every_kind_of_unknown_answer_is_repeated_with_the_same_request(self, unknown: _Step) -> None:
        copies = _Copies(unknown, _answer(200, result="committed", number=8, revision=1, head=8))
        await _append(copies)
        bodies = [body for _, _, body in copies.calls()]
        assert len(bodies) == 2 and bodies[0] == bodies[1]

    async def test_a_dropped_connection_is_unknown_too(self) -> None:
        def dropped(request: httpx.Request) -> httpx.Response:
            raise httpx.RemoteProtocolError("Server disconnected without sending a response.", request=request)

        copies = _Copies(dropped, _answer(200, result="committed", number=8, revision=1, head=8))
        assert (await _append(copies)).number == 8

    async def test_no_copy_reached_is_not_committed_and_nothing_is_read_back(self) -> None:
        copies = _Copies(_refused, _refused, _refused)
        with pytest.raises(NumbersUnavailableError) as caught:
            await _append(copies, attempts=3)
        assert not isinstance(caught.value, NotReadyError)
        assert len(caught.value.reasons) == 3
        assert all(path == "/v1/append" for _, path, _ in copies.calls())

    async def test_every_copy_not_ready_is_not_ready(self) -> None:
        not_ready = _answer(503, result="not_ready", error="waiting to compare this copy's data with a peer")
        copies = _Copies(not_ready, not_ready, not_ready)
        with pytest.raises(NotReadyError):
            await _append(copies, attempts=3)

    async def test_an_unknown_answer_before_refused_connections_is_settled_not_called_unavailable(self) -> None:
        copies = _Copies(_timeout, _refused, _answer(200, entries=[_entry(8, "req-8")], head=8))
        commit = await _append(copies, attempts=2)
        assert commit.read_back is True

    async def test_the_next_call_starts_at_the_copy_that_last_answered(self) -> None:
        copies = _Copies(
            _refused,
            _answer(200, result="committed", number=8, revision=1, head=8),
            _answer(200, entries=[], head=8),
        )
        async with _client(copies) as client:
            await client.append("enr", 7, 77, "req-8", _CONTENT)
            await client.read("enr", after=8)
        assert [copy for copy, _, _ in copies.calls()] == [
            "http://copy-0:8080",
            "http://copy-1:8080",
            "http://copy-1:8080",
        ]


class TestRead:
    async def test_entries_in_order_with_the_head(self) -> None:
        entry = _entry(8, "req-8") | {"ranges": [{"table": "results", "first": "VA|1", "last": "VA|9"}]}
        copies = _Copies(_answer(200, entries=[_entry(5, "req-5"), entry], head=8, pruned_through=3))
        async with _client(copies) as client:
            page = await client.read("enr", after=4, limit=2)
        assert [e.number for e in page.entries] == [5, 8]
        assert (page.head, page.pruned_through) == (8, 3)
        assert page.entries[1].ranges == (KeyRange("results", "VA|1", "VA|9"),)
        assert page.entries[1].time.isoformat() == "2026-12-13T04:05:06.123456+00:00"

    async def test_a_wait_lengthens_the_timeout_by_the_wait(self) -> None:
        copies = _Copies(_answer(200, entries=[], head=8))
        async with _client(copies, timeout_seconds=10.0) as client:
            await client.read("enr", after=8, wait_seconds=30)
        assert copies.requests[0].extensions["timeout"]["read"] == 40.0

    async def test_a_read_is_repeated_on_another_copy_after_an_unknown_answer(self) -> None:
        copies = _Copies(_timeout, _answer(200, entries=[], head=8))
        async with _client(copies) as client:
            page = await client.read("enr", after=8)
        assert page.head == 8 and len(copies.requests) == 2

    async def test_a_read_no_copy_answers_is_unavailable(self) -> None:
        copies = _Copies(_timeout, _timeout)
        async with _client(copies, attempts=2) as client:
            with pytest.raises(NumbersUnavailableError):
                await client.read("enr", after=8)

    async def test_an_entry_not_as_the_service_writes_one(self) -> None:
        copies = _Copies(_answer(200, entries=[{"number": "eight"}], head=8))
        async with _client(copies) as client:
            with pytest.raises(UnexpectedAnswerError):
                await client.read("enr", after=7)

    async def test_a_success_whose_body_is_not_json_is_unknown_not_believed(self) -> None:
        def garbled(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, content=b"<html>")

        copies = _Copies(garbled, _answer(200, entries=[], head=8))
        async with _client(copies) as client:
            assert (await client.read("enr", after=8)).head == 8
        assert len(copies.requests) == 2


class TestTheCallerToken:
    async def test_it_is_read_at_each_call_not_once(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rotated = "rotated-token-0123456789-abcdefghijklmn"
        copies = _Copies(_answer(200, result="renewed"), _answer(200, result="renewed"))
        async with _client(copies) as client:
            await client.renew("enr", 77)
            monkeypatch.setenv("NUMBERS_TEST_CALLER_TOKEN", rotated)
            await client.renew("enr", 77)
        assert [r.headers["Authorization"] for r in copies.requests] == [f"Bearer {_TOKEN}", f"Bearer {rotated}"]

    async def test_a_file_reference_is_read_and_trimmed(self, tmp_path: Path) -> None:
        token_file = tmp_path / "caller-token"
        token_file.write_text(_TOKEN + "\n", encoding="utf-8")
        copies = _Copies(_answer(200, result="renewed"))
        async with NumbersClient(
            _ENDPOINTS, caller_token_ref=f"file://{token_file}", transport=httpx.MockTransport(copies)
        ) as client:
            await client.renew("enr", 77)
        assert copies.requests[0].headers["Authorization"] == f"Bearer {_TOKEN}"

    async def test_a_file_token_is_its_exact_bytes_as_its_env_twin_is(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """an interior ``\\r`` is part of the token: read from a file it is sent as the same token the environment gives,
        never rewritten to ``\\n`` as text mode's universal newlines would."""
        token = "caller-token-0123456789\rabcdefghijklmnop"
        token_file = tmp_path / "caller-token"
        token_file.write_bytes(token.encode("utf-8"))
        monkeypatch.setenv("NUMBERS_TEST_CALLER_TOKEN", token)
        copies = _Copies(_answer(200, result="renewed"), _answer(200, result="renewed"))
        async with NumbersClient(
            _ENDPOINTS, caller_token_ref=f"file://{token_file}", transport=httpx.MockTransport(copies)
        ) as from_file:
            await from_file.renew("enr", 77)
        async with NumbersClient(
            _ENDPOINTS, caller_token_ref="env://NUMBERS_TEST_CALLER_TOKEN", transport=httpx.MockTransport(copies)
        ) as from_env:
            await from_env.renew("enr", 77)
        sent = [request.headers["Authorization"] for request in copies.requests]
        assert sent == [f"Bearer {token}", f"Bearer {token}"]

    def test_a_value_given_in_place_of_a_reference_is_refused_and_never_shown(self) -> None:
        with pytest.raises(TokenReferenceError) as caught:
            NumbersClient(_ENDPOINTS, caller_token_ref=_TOKEN)
        assert _TOKEN not in str(caught.value) and _TOKEN not in repr(caught.value)
        assert caught.value.reference == ""

    async def test_an_unset_or_short_token_is_refused_before_sending(self, monkeypatch: pytest.MonkeyPatch) -> None:
        copies = _Copies()
        async with _client(copies) as client:
            monkeypatch.setenv("NUMBERS_TEST_CALLER_TOKEN", "short")
            with pytest.raises(TokenReferenceError, match="fewer than 32"):
                await client.renew("enr", 77)
            monkeypatch.delenv("NUMBERS_TEST_CALLER_TOKEN")
            with pytest.raises(TokenReferenceError, match="is not set"):
                await client.renew("enr", 77)
        assert copies.requests == []

    async def test_it_never_appears_in_a_log_line_an_error_or_a_repr(self, caplog: pytest.LogCaptureFixture) -> None:
        """every path that logs or raises, at DEBUG for every logger, httpx's own included."""
        caplog.set_level(logging.DEBUG)
        raised: list[BaseException] = []
        scripts: list[tuple[_Copies, Callable[[NumbersClient], Any]]] = [
            (
                _Copies(_timeout, _timeout, _timeout, _answer(200, entries=[], head=7)),
                lambda c: c.append("enr", 7, 77, "r", _CONTENT),
            ),
            (_Copies(_refused, _refused, _refused), lambda c: c.renew("enr", 77)),
            (_Copies(_answer(401, result="unauthorized")), lambda c: c.release("enr", 77)),
            (_Copies(_timeout), lambda c: c.claim("enr", "w", 15)),
            (_Copies(_answer(409, result="writer_held", head=1)), lambda c: c.claim("enr", "w", 15)),
            (_Copies(*[_answer(503, result="not_ready", error="waiting")] * 3), lambda c: c.read("enr", after=0)),
        ]
        for copies, call in scripts:
            async with _client(copies, attempts=3) as client:
                assert _TOKEN not in repr(client)
                try:
                    await call(client)
                except NumbersError as exc:
                    raised.append(exc)
        assert len(raised) == len(scripts)
        for error in raised:
            assert _TOKEN not in str(error) and _TOKEN not in repr(error)
            assert _TOKEN.encode() not in pickle.dumps(error)
            assert error.__cause__ is None, "no cause is kept: an httpx error holds the request, and its headers"
        assert caplog.records, "the failed attempts were logged"
        for record in caplog.records:
            assert _TOKEN not in record.getMessage()
            assert _TOKEN not in repr(record.__dict__)


class TestConstruction:
    @pytest.mark.parametrize("endpoint", ["copy-0:8080", "http://copy-0:8080/v1", "ftp://copy-0", "http://copy 0"])
    def test_an_endpoint_must_be_a_base_url(self, endpoint: str) -> None:
        with pytest.raises(ValueError, match="base URL"):
            NumbersClient([endpoint], caller_token_ref="env://NUMBERS_TEST_CALLER_TOKEN")

    def test_at_least_one_endpoint(self) -> None:
        with pytest.raises(ValueError, match="at least one"):
            NumbersClient([], caller_token_ref="env://NUMBERS_TEST_CALLER_TOKEN")
