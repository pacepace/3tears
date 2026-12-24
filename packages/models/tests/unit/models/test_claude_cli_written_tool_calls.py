"""A subscription model hands back a tool call the model wrote as text, as it hands back a made one.

On the Claude subscription route the caller's tools are served to the CLI over MCP, and the model
sometimes ends its reply with ``<invoke name="...">`` -- bare, often unclosed, under the tool's own
name or the CLI's ``mcp__langchain-tools__<name>`` -- instead of calling the tool. The CLI then
finishes normally with no tool use, and the caller's loop ended the turn on the markup. The CLI's
answer is scripted at its door (:mod:`.claude_cli_recorder`); everything after it is the model's own.
"""

from __future__ import annotations

from typing import Any

import pytest

pytest.importorskip("langchain_claude_code")
pytest.importorskip("claude_agent_sdk")

from claude_agent_sdk import AssistantMessage, ResultMessage, StreamEvent, TextBlock, ToolUseBlock  # noqa: E402
from langchain_core.messages import AIMessageChunk  # noqa: E402

from threetears.models import DEFAULT_CHAT_MODEL  # noqa: E402

from .claude_cli_recorder import recording_cli, subscription_model  # noqa: E402
from .translation_helpers import DottedTool  # noqa: E402

_WRITTEN = (
    "Let me work that out.\n\n"
    '<invoke name="mcp__langchain-tools__threetears_calculator">\n'
    '<parameter name="expression">2+2</parameter>\n'
)


def _delta(text: str) -> StreamEvent:
    return StreamEvent(
        uuid="evt",
        session_id="s",
        event={"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": text}},
    )


def _ended(*, tool_use: bool = False) -> ResultMessage:
    return ResultMessage(
        subtype="error_max_turns" if tool_use else "success",
        duration_ms=1,
        duration_api_ms=1,
        is_error=tool_use,
        num_turns=2 if tool_use else 1,
        session_id="s",
        stop_reason="tool_use" if tool_use else "end_turn",
    )


def _writes(*deltas: str) -> list[Any]:
    """what the CLI sends for a reply written as text: its deltas, the whole message, a normal end."""
    return [
        *(_delta(part) for part in deltas),
        AssistantMessage(content=[TextBlock(text="".join(deltas))], model=DEFAULT_CHAT_MODEL),
        _ended(),
    ]


def _assert_promoted(message: Any) -> None:
    assert [(call["name"], call["args"]) for call in message.tool_calls] == [
        ("threetears.calculator", {"expression": "2+2"})
    ]
    assert message.tool_calls[0]["id"].startswith("call_")
    assert message.content.strip() == "Let me work that out."


@pytest.mark.asyncio
async def test_ainvoke_hands_the_written_call_back_under_the_bound_name() -> None:
    with recording_cli(answer=_writes(_WRITTEN)):
        result = await subscription_model(recover_written_tool_calls=True).bind_tools([DottedTool()]).ainvoke("hi")
    _assert_promoted(result)


@pytest.mark.asyncio
async def test_astream_holds_the_markup_and_hands_the_call_back_on_the_last_chunk() -> None:
    parts = ("Let me work that out.\n\n<in", _WRITTEN[len("Let me work that out.\n\n<in") :])
    with recording_cli(answer=_writes(*parts)):
        model = subscription_model(recover_written_tool_calls=True).bind_tools([DottedTool()])
        streamed = [chunk async for chunk in model.astream("hi")]
    chunks = [chunk for chunk in streamed if isinstance(chunk, AIMessageChunk)]
    assert len(chunks) == len(streamed)  # a stream hands back chunks only
    total = chunks[0]
    for chunk in chunks[1:]:
        total = total + chunk

    _assert_promoted(total)
    texts = [chunk.content for chunk in chunks if chunk.content]
    # the prose as the finished reply has it: the blank line before the cut markup was the markup's
    assert texts == ["Let me work that out."]
    # the call rides the last chunk, as a call the model made does
    assert chunks[-1].chunk_position == "last"
    assert [fragment["name"] for fragment in chunks[-1].tool_call_chunks] == ["threetears.calculator"]


@pytest.mark.asyncio
async def test_a_made_call_is_handed_back_as_it_was() -> None:
    made = ToolUseBlock(id="toolu_1", name="mcp__langchain-tools__threetears_calculator", input={"expression": "1"})
    answer = [
        AssistantMessage(content=[TextBlock(text=_WRITTEN), made], model=DEFAULT_CHAT_MODEL),
        _ended(tool_use=True),
    ]
    with recording_cli(answer=answer):
        result = await subscription_model(recover_written_tool_calls=True).bind_tools([DottedTool()]).ainvoke("hi")
    assert [(call["id"], call["args"]) for call in result.tool_calls] == [("toolu_1", {"expression": "1"})]


@pytest.mark.asyncio
async def test_off_by_default() -> None:
    with recording_cli(answer=_writes(_WRITTEN)):
        result = await subscription_model().bind_tools([DottedTool()]).ainvoke("hi")
    assert result.tool_calls == []
    assert result.content == _WRITTEN


@pytest.mark.asyncio
async def test_astream_holds_a_bracketed_call_copied_from_the_history_and_hands_it_back() -> None:
    """The flattened history shows past calls as ``[Tool calls: name({...})]``; a model that copies the form has
    its call held back while it streams and made, as with the tag forms."""
    parts = ("Let me work that out.\n\n[Tool", " calls: threetears.calculator({'expression': ", "'2+2'})]")
    with recording_cli(answer=_writes(*parts)):
        model = subscription_model(recover_written_tool_calls=True).bind_tools([DottedTool()])
        streamed = [chunk async for chunk in model.astream("hi")]
    chunks = [chunk for chunk in streamed if isinstance(chunk, AIMessageChunk)]
    assert len(chunks) == len(streamed)  # a stream hands back chunks only
    total = chunks[0]
    for chunk in chunks[1:]:
        total = total + chunk
    _assert_promoted(total)
    assert [chunk.content for chunk in chunks if chunk.content] == ["Let me work that out."]
