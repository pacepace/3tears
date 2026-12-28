"""message_text reads a chat message's text blocks only, the way BaseMessage.text does."""

from __future__ import annotations

from typing import Any

import pytest
from langchain_core.messages import AIMessage, HumanMessage

from threetears.interfaces.message_text import message_text

_THINKING = {"type": "thinking", "thinking": "the user named a city", "signature": "abc"}
_REASONING = {"type": "reasoning", "reasoning": "weighing it"}
_TOOL_USE = {"type": "tool_use", "id": "t1", "name": "search", "input": {"q": "x"}}
_IMAGE = {"type": "image_url", "image_url": {"url": "https://example.test/a.png"}}
#: a file's contents: it carries a ``text`` key, but it is not what the reply says
_PLAIN_FILE = {"type": "text-plain", "text": "an attached file", "mime_type": "text/plain"}

_CASES: list[tuple[str | list[Any], str]] = [
    ('{"worthy": true}', '{"worthy": true}'),
    ([_THINKING, {"type": "text", "text": '{"worthy": true}'}], '{"worthy": true}'),
    ([_REASONING, {"type": "text", "text": "an answer"}], "an answer"),
    ([{"type": "text", "text": "The capital is "}, {"type": "text", "text": "Paris."}], "The capital is Paris."),
    (["bare ", {"type": "text", "text": "and block"}, _IMAGE], "bare and block"),
    ([_PLAIN_FILE, {"type": "text", "text": "the answer"}], "the answer"),
    ([_THINKING], ""),
    ([_THINKING, _TOOL_USE], ""),
    ([], ""),
    ("", ""),
]


@pytest.mark.parametrize(("content", "expected"), _CASES)
def test_an_ai_message_reads_its_text_blocks_only(content: str | list[Any], expected: str) -> None:
    assert message_text(AIMessage(content=content)) == expected


@pytest.mark.parametrize(("content", "expected"), _CASES)
def test_it_reads_what_langchain_reads_as_a_messages_text(content: str | list[Any], expected: str) -> None:
    """the library's own reading of a message is the contract; this one only also takes a stand-in."""
    message = AIMessage(content=content)
    assert message_text(message) == message.text == expected


class _StandIn:
    """not a BaseMessage, but carries content, as a test double or a provider wrapper does."""

    def __init__(self, content: object) -> None:
        self.content = content


def test_a_stand_in_with_block_content_is_read_by_its_text_blocks() -> None:
    assert message_text(_StandIn([_THINKING, {"type": "text", "text": "[1, 2]"}])) == "[1, 2]"


def test_a_human_message_with_parts_reads_its_text() -> None:
    assert message_text(HumanMessage(content=[{"type": "text", "text": "find it"}, _IMAGE])) == "find it"


def test_a_bare_string_is_its_own_text() -> None:
    assert message_text("plain") == "plain"


def test_a_text_block_whose_text_is_not_a_string_contributes_nothing() -> None:
    assert message_text(_StandIn([{"type": "text", "text": None}, {"type": "text", "text": "kept"}])) == "kept"


@pytest.mark.parametrize("stand_in", [_StandIn(None), _StandIn(42), object()])
def test_something_with_no_text_content_is_refused(stand_in: object) -> None:
    with pytest.raises(TypeError, match="has no text content to read"):
        message_text(stand_in)
