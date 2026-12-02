"""loads_in_turns: a long reply made text and decoded a piece at a time answers what ``json.loads`` answers, and fails
as it fails, the thread taking its turn between pieces (each a bounded hold of the interpreter lock).

Every case is compared with ``json.loads`` of the same bytes, at piece sizes down to one byte, so a value, a key, a
number and a multi-byte character each fall across a piece's end somewhere.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

import threetears.core.loop_turns as loop_turns
from threetears.core.backends.json_in_turns import loads_in_turns
from threetears.core.loop_turns import LoopTurns

#: a piece larger than any document here: the whole document in one piece
_WHOLE = 1 << 20

#: piece sizes that cut every kind of token somewhere, and one larger than any document here
_PIECES = (1, 2, 3, 7, 64, _WHOLE)


def _outcome(call: Any) -> tuple[str, Any]:
    """what ``call()`` answered, or the type and text of what it raised."""
    try:
        return ("answered", call())
    except ValueError as exc:
        return ("raised", (type(exc), str(exc)))


def _same_as_json(document: bytes) -> None:
    expected = _outcome(lambda: json.loads(document))
    for piece in _PIECES:
        got = _outcome(lambda piece=piece: loads_in_turns(document, LoopTurns(None), piece=piece))
        assert repr(got) == repr(expected), (document[:120], piece)


@pytest.mark.parametrize(
    "document",
    [
        b"{}",
        b' \n{ "rows" : [ ] } \t',
        b'{"success": true, "rows": [{"id": "r000001", "n": 1}]}',
        b'{"success": true, "truncated": false, "rows": [{"a": [1, 2.5, -0.0, 1e300]}, {"b": {"rows": [null]}}], "n": 12}',
        b'{"rows": null, "max_reply_bytes": 123456789012345678901234567890}',
        b'{"a": 1, "a": 2, "rows": [1, "two", [3]]}',
        b'{"a": NaN, "b": Infinity, "c": -Infinity}',
        '{"text": "é€\U0001f600", "rows": [{"k": "€€€"}]}'.encode(),
        b'{"escaped": "\\u20ac \\" \\\\ \\n", "rows": [{"k": "\\ud83d\\ude00"}]}',
        '{"rows": [{"k": "€"}]}'.encode("utf-16"),
        b'\xef\xbb\xbf{"rows": [{"k": 1}]}',
    ],
    ids=[
        "empty-object",
        "empty-rows-in-whitespace",
        "one-row",
        "rows-with-nested-values",
        "rows-null-and-a-long-number",
        "a-duplicate-key-and-rows-of-any-value",
        "non-finite-numbers",
        "multi-byte-characters",
        "escapes-and-a-surrogate-pair",
        "utf-16-with-a-mark",
        "utf-8-with-a-mark",
    ],
)
def test_a_document_decodes_as_json_loads_decodes_it_at_every_piece_size(document: bytes) -> None:
    """Flips if a piece's end inside a key, a value, a number or a character changes the answer."""
    _same_as_json(document)


def test_a_row_longer_than_a_piece_is_decoded_whole() -> None:
    """Flips if a row longer than a piece is cut, or decoded as a shorter value, at any piece size."""
    long_row = {"id": "r1", "text": "x" * 5000, "nested": {"values": list(range(500))}}
    document = json.dumps({"success": True, "rows": [{"id": "r0"}, long_row, {"id": "r2"}]}).encode()
    assert len(json.dumps(long_row)) > 64
    _same_as_json(document)


@pytest.mark.parametrize(
    "document",
    [
        b"",
        b"   ",
        b"[1, 2]",
        b'"rows"',
        b"{",
        b'{"rows": [1, 2,]}',
        b'{"rows": [1 2]}',
        b'{"a": 1,}',
        b'{"a" 1}',
        b"{,}",
        b'{"a": tru}',
        b'{"a": true',
        b'{"a": 1} x',
        b'{"a": "\xff"}',
        b"{1: 2}",
    ],
    ids=[
        "empty",
        "whitespace",
        "an-array",
        "a-string",
        "unclosed",
        "a-trailing-comma-in-rows",
        "a-missing-comma-in-rows",
        "a-trailing-comma",
        "a-missing-colon",
        "a-bare-comma",
        "a-cut-literal",
        "an-unclosed-object",
        "extra-data",
        "invalid-utf-8",
        "a-number-key",
    ],
)
def test_a_document_that_is_not_one_object_answers_or_fails_exactly_as_json_loads(document: bytes) -> None:
    """Flips if an unreadable reply raises another error, or another message, than ``json.loads`` gives it (the
    caller names the message), or if a valid document that is not one object answers otherwise."""
    _same_as_json(document)


def test_every_object_reaches_the_hook_and_the_document_s_own_last() -> None:
    """Flips if an object is not handed to ``object_hook`` (the caller's turns are taken there), or the document is
    not answered as the hook answers it."""
    document = json.dumps({"success": True, "rows": [{"a": {"b": 1}}, {"c": 2}]}).encode()
    seen: list[dict[str, Any]] = []

    def hook(value: dict[str, Any]) -> dict[str, Any]:
        seen.append(value)
        return value

    answered = loads_in_turns(document, LoopTurns(None), object_hook=hook, piece=_WHOLE)
    assert answered == json.loads(document)
    assert seen == [{"b": 1}, {"a": {"b": 1}}, {"c": 2}, answered]
    assert seen[-1] is answered


def test_the_thread_takes_its_turn_after_every_piece(monkeypatch: pytest.MonkeyPatch) -> None:
    """Flips if a document is made text in one call again, or more than a piece without a look at the turn."""
    looks: list[int] = []
    taken = LoopTurns.take

    def counting(self: LoopTurns) -> None:
        looks.append(1)
        taken(self)

    monkeypatch.setattr(loop_turns.LoopTurns, "take", counting)
    rows = [{"id": f"r{index:06d}", "value": "v" * 40} for index in range(2000)]
    document = json.dumps({"success": True, "rows": rows}).encode()
    piece = 4096
    assert loads_in_turns(document, LoopTurns(None), piece=piece) == json.loads(document)
    assert len(looks) >= len(document) // piece
