"""The entry as the service stores it, the 4 KiB rule, and every error crossing a process boundary as itself."""

from __future__ import annotations

import pickle

import pytest

from threetears.numbers import (
    MAX_ENTRY_BYTES,
    AppendOutcomeUnknownError,
    BadRequestError,
    EntryContent,
    EntryTooLargeError,
    FloorNotSetError,
    HeadMovedError,
    KeyRange,
    NotReadyError,
    NotWriterError,
    NumbersError,
    NumbersUnavailableError,
    OutcomeUnknownError,
    TokenReferenceError,
    UnauthorizedError,
    UnexpectedAnswerError,
    WriterHeldError,
)
from threetears.numbers import errors as errors_module
from threetears.numbers.entries import stored_entry_json

_SHA = "0123456789abcdef" * 4

#: Go 1.26's encoding/json of the service's Entry (services/numbers/store.go) for these two entries, printed by a Go
#: program that marshals the same struct: HTML characters and U+2028/U+2029 escaped, \b and \f short, other control
#: characters as \u00XX, DEL and other text as UTF-8
_GO_WROTE_FULL = (
    '{"number":42,"log":"enr_2026","tables":["results","races.county"],"file":"enr_2026/results/n42-w7-x.arrow",'
    f'"sha256":"{_SHA}","ranges":[{{"table":"results","first":"VA|\\u003ca\\u0026b\\u003e\\"q\\"\\\\",'
    '"last":"\u00e9\\u2028\\u2029\\u0001\\b\\f\\n\\r\\t\x7f\U0001f600\\u2028"}],"token":1234567,'
    '"request_id":"load-1:a.b","time":"2026-12-13T04:05:06.123456789Z"}'
)
_GO_WROTE_FULL_BYTES = 388
_GO_WROTE_PLAIN = (
    f'{{"number":1,"log":"a","tables":["t"],"file":"f","sha256":"{_SHA}","ranges":[],"token":9,'
    '"request_id":"r","time":"2026-01-02T03:04:05Z"}'
)
_GO_WROTE_PLAIN_BYTES = 193


class TestTheStoredEntry:
    def test_it_is_what_go_writes_byte_for_byte(self) -> None:
        content = EntryContent(
            tables=("results", "races.county"),
            file="enr_2026/results/n42-w7-x.arrow",
            sha256=_SHA,
            ranges=(KeyRange("results", 'VA|<a&b>"q"\\', "\u00e9\u2028\u2029\x01\b\f\n\r\t\x7f\U0001f600\u2028"),),
        )
        text = stored_entry_json("enr_2026", 42, 1234567, "load-1:a.b", content, "2026-12-13T04:05:06.123456789Z")
        assert text == _GO_WROTE_FULL
        assert len(text.encode("utf-8")) == _GO_WROTE_FULL_BYTES

    def test_no_ranges_is_an_empty_list_as_go_writes_it(self) -> None:
        text = stored_entry_json(
            "a", 1, 9, "r", EntryContent(tables=("t",), file="f", sha256=_SHA), "2026-01-02T03:04:05Z"
        )
        assert text == _GO_WROTE_PLAIN
        assert len(text.encode("utf-8")) == _GO_WROTE_PLAIN_BYTES

    def test_the_time_is_counted_at_its_longest(self) -> None:
        """a time with nanoseconds is the longest Go writes; one without is 10 bytes shorter."""
        content = EntryContent(tables=("t",), file="f", sha256=_SHA)
        counted = len(stored_entry_json("a", 1, 9, "r", content).encode("utf-8"))
        assert counted == _GO_WROTE_PLAIN_BYTES + 10
        assert MAX_ENTRY_BYTES == 4096


def _every_error() -> list[NumbersError]:
    return [
        TokenReferenceError("env://NUMBERS_CALLER_TOKEN", "the environment variable NUMBERS_CALLER_TOKEN is not set"),
        TokenReferenceError("", "give env://NAME or file:///path; never the token itself"),
        NumbersUnavailableError("append", ("http://copy-0:8080: ConnectError: refused",)),
        NotReadyError("read", ("http://copy-0:8080: not ready: waiting",)),
        UnauthorizedError("renew", "http://copy-0:8080", "file:///run/secrets/numbers-caller"),
        BadRequestError("append", "request_id must be 1-128 of A-Z a-z 0-9 _ . : -"),
        EntryTooLargeError(4100, 4096, "the entry would be 4100 bytes once stored"),
        EntryTooLargeError(None, 4096, "the service said so"),
        WriterHeldError("enr", 9),
        NotWriterError("enr", None),
        NotWriterError("enr", 9),
        HeadMovedError("enr", 7, 9),
        FloorNotSetError("enr", 7),
        OutcomeUnknownError("claim", "enr", ("http://copy-0:8080: ReadTimeout: timed out",)),
        AppendOutcomeUnknownError("enr", 7, "req-8", ("http://copy-0:8080: ReadTimeout: timed out",)),
        UnexpectedAnswerError("read", 200, "no entries list"),
    ]


@pytest.mark.parametrize("error", _every_error(), ids=lambda error: type(error).__name__)
def test_every_error_crosses_a_process_boundary_as_itself(error: NumbersError) -> None:
    rebuilt = pickle.loads(pickle.dumps(error))
    assert type(rebuilt) is type(error)
    assert str(rebuilt) == str(error)
    assert rebuilt.args == error.args
    assert vars(rebuilt) == vars(error)


def test_every_public_error_is_covered() -> None:
    named = {name for name in errors_module.__all__ if name != "NumbersError"}
    assert named == {type(error).__name__ for error in _every_error()}
