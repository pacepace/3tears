"""message_text reads the text of anything with ``content``: its text blocks and bare strings, nothing else.

LangChain's own messages are read in 3tears-langgraph's tests, against ``BaseMessage.text``; these read stand-ins,
which need no third-party type, as this package imports none.
"""

from __future__ import annotations

import pytest

from threetears.interfaces.message_text import message_text

_THINKING = {"type": "thinking", "thinking": "the user named a city", "signature": "abc"}


class _Reply:
    """anything that carries ``content``, as a chat message does."""

    def __init__(self, content: object) -> None:
        self.content = content


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        ("an answer", "an answer"),
        ([_THINKING, {"type": "text", "text": "[1, 2]"}], "[1, 2]"),
        (["bare ", {"type": "text", "text": "and block"}], "bare and block"),
        ([{"type": "text", "text": None}, {"type": "text", "text": "kept"}], "kept"),
        ([_THINKING], ""),
    ],
)
def test_a_reply_reads_its_text_items_only(content: object, expected: str) -> None:
    """Flips if a thinking block is read as the answer, or a bare string item of a content list is dropped."""
    assert message_text(_Reply(content)) == expected


def test_a_bare_string_is_its_own_text() -> None:
    assert message_text("plain") == "plain"


@pytest.mark.parametrize("reply", [_Reply(None), _Reply(42), object()])
def test_something_with_no_text_content_is_refused(reply: object) -> None:
    with pytest.raises(TypeError, match="has no text content to read"):
        message_text(reply)
