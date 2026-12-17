"""Tests for real token-level streaming on the subscription backend (streaming follow-up to
claude-max-convergence Chunk 9; see
``.prawduct/artifacts/3tears-change-claude-max-token-streaming.md`` in metallm for the sign-off).

``ClaudeCodeChatModel._astream`` sets ``include_partial_messages=True`` but never reads the
``StreamEvent`` deltas the SDK subprocess then emits -- a turn arrives as one or two large lumps
instead of a real token stream. ``_SubscriptionChatModel._astream`` (overridden in
``claude_cli.py``) consumes those deltas and yields each one immediately.

These tests mock ``claude_agent_sdk.ClaudeSDKClient`` (the SDK subprocess boundary) and construct
REAL ``StreamEvent``/``AssistantMessage``/``ResultMessage`` instances so the method's own
``isinstance`` branching is exercised exactly as production code sees it -- no LLM call, no real
subprocess.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from typing import Any
from unittest.mock import patch

import pytest
from langchain_core.messages import HumanMessage

pytest.importorskip("langchain_claude_code")
pytest.importorskip("claude_agent_sdk")

from claude_agent_sdk import AssistantMessage, ResultMessage, StreamEvent, TextBlock, ToolUseBlock

from threetears.models import DEFAULT_CHAT_MODEL
from threetears.models.providers.claude_cli import create_subscription_chat


@pytest.fixture(autouse=True)
def _one_off_cli_per_call() -> Any:
    """These pins drive the one-off-client path on purpose, with a fake client that only works as a
    context manager. Pooling is turned off explicitly so that path is chosen, rather than reached by a
    pooled start failing and falling back. The pooled path is pinned in ``test_claude_cli_pooled_chat.py``."""
    from threetears.models import claude_cli_pool

    claude_cli_pool.configure_claude_cli_pool(enabled=False)
    yield
    claude_cli_pool.configure_claude_cli_pool(enabled=True)


def _result_message(**overrides: Any) -> ResultMessage:
    defaults: dict[str, Any] = {
        "subtype": "success",
        "duration_ms": 100,
        "duration_api_ms": 90,
        "is_error": False,
        "num_turns": 1,
        "session_id": "sess-1",
    }
    defaults.update(overrides)
    return ResultMessage(**defaults)


def _text_delta_event(index: int, text: str) -> StreamEvent:
    return StreamEvent(
        uuid="evt-1",
        session_id="sess-1",
        event={
            "type": "content_block_delta",
            "index": index,
            "delta": {"type": "text_delta", "text": text},
        },
    )


# parity-exempt: deliberately narrow -- only __aenter__/__aexit__/query/receive_response, the sole surface _astream calls; ClaudeSDKClient's other public methods (interrupt, rewind_files, set_model, MCP server control, ...) are unrelated to the text-delta streaming behavior under test
class _FakeSDKClient:
    """Async-context-manager stand-in for ``ClaudeSDKClient``: replays a fixed message sequence."""

    def __init__(self, messages: list[Any], *, options: Any = None) -> None:
        self._messages = messages
        self.queried_prompt: str | None = None

    async def __aenter__(self) -> "_FakeSDKClient":
        return self

    async def __aexit__(self, *exc: Any) -> None:
        return None

    async def query(self, prompt: str) -> None:
        self.queried_prompt = prompt

    async def receive_response(self) -> AsyncIterator[Any]:
        for msg in self._messages:
            yield msg


@contextmanager
def _model_streaming(messages: list[Any]) -> Iterator[None]:
    """Build a subscription chat model wired to replay ``messages`` from the fake SDK client."""

    def _client_factory(*, options: Any = None) -> _FakeSDKClient:
        return _FakeSDKClient(messages, options=options)

    with patch("claude_agent_sdk.ClaudeSDKClient", side_effect=_client_factory):
        yield


async def _collect_chunks(messages: list[Any]) -> list[Any]:
    """Every message chunk a caller streaming one call receives, in order."""
    # the model reads ``claude_agent_sdk.ClaudeSDKClient`` as each call opens its session, so the call
    # must run inside the patch, or it would launch a REAL Claude Code CLI subprocess
    with _model_streaming(messages):
        model = create_subscription_chat(DEFAULT_CHAT_MODEL, "sk-ant-oat01-faketokenfortest")
        chunks = [chunk async for chunk in model.astream([HumanMessage(content="hi")])]
    return chunks


class TestTokenLevelStreaming:
    async def test_stream_event_deltas_yield_incrementally(self) -> None:
        """Each StreamEvent text delta arrives as its own chunk, in order."""
        messages = [
            _text_delta_event(0, "Hello "),
            _text_delta_event(0, "world"),
            AssistantMessage(content=[TextBlock(text="Hello world")], model=DEFAULT_CHAT_MODEL),
            _result_message(),
        ]
        chunks = await _collect_chunks(messages)

        text_chunks = [c for c in chunks if c.content]
        assert [c.content for c in text_chunks] == ["Hello ", "world"]

    async def test_assistant_message_text_not_doubled_after_streaming(self) -> None:
        """The terminal AssistantMessage does not re-yield text already streamed via deltas."""
        messages = [
            _text_delta_event(0, "Hello "),
            _text_delta_event(0, "world"),
            AssistantMessage(content=[TextBlock(text="Hello world")], model=DEFAULT_CHAT_MODEL),
            _result_message(),
        ]
        chunks = await _collect_chunks(messages)

        combined = "".join(c.content for c in chunks)
        assert combined == "Hello world"

    async def test_no_stream_events_falls_back_to_whole_message(self) -> None:
        """A block with zero StreamEvent deltas still gets its text emitted (defensive fallback)."""
        messages = [
            AssistantMessage(content=[TextBlock(text="No deltas here")], model=DEFAULT_CHAT_MODEL),
            _result_message(),
        ]
        chunks = await _collect_chunks(messages)

        text_chunks = [c for c in chunks if c.content]
        assert len(text_chunks) == 1
        assert text_chunks[0].content == "No deltas here"

    async def test_streamed_flag_resets_between_assistant_messages(self) -> None:
        """A second AssistantMessage in the same turn (post-tool-call) gets its own
        fallback check -- streaming the first message's text must not suppress the
        second message's whole-text fallback if IT has no deltas of its own."""
        messages = [
            _text_delta_event(0, "First, streamed."),
            AssistantMessage(
                content=[TextBlock(text="First, streamed.")],
                model=DEFAULT_CHAT_MODEL,
            ),
            AssistantMessage(
                content=[TextBlock(text="Second, not streamed.")],
                model=DEFAULT_CHAT_MODEL,
            ),
            _result_message(),
        ]
        chunks = await _collect_chunks(messages)

        combined = "".join(c.content for c in chunks)
        assert combined == "First, streamed.Second, not streamed."

    async def test_non_text_delta_events_are_ignored(self) -> None:
        """StreamEvents that aren't text deltas (e.g. input_json_delta for a tool call
        in progress) are skipped, not misread as text."""
        messages = [
            StreamEvent(
                uuid="evt-2",
                session_id="sess-1",
                event={
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {"type": "input_json_delta", "partial_json": '{"x":'},
                },
            ),
            AssistantMessage(
                content=[ToolUseBlock(id="tu-1", name="echo", input={"x": 1})],
                model=DEFAULT_CHAT_MODEL,
            ),
            _result_message(),
        ]
        chunks = await _collect_chunks(messages)

        assert all(c.content == "" for c in chunks)

    async def test_tool_calls_ride_the_terminal_chunk_after_the_streamed_text(self) -> None:
        """Tool calls are handed back on the last chunk; the text before them still streams."""
        messages = [
            AssistantMessage(
                content=[TextBlock(text="calling a tool"), ToolUseBlock(id="tu-1", name="echo", input={"x": 1})],
                model=DEFAULT_CHAT_MODEL,
            ),
            _result_message(subtype="error_max_turns", is_error=True),
        ]
        chunks = await _collect_chunks(messages)

        assert [c.content for c in chunks] == ["calling a tool", ""]
        final = chunks[-1]
        assert final.tool_call_chunks == [
            {"id": "tu-1", "name": "echo", "args": '{"x": 1}', "index": 0, "type": "tool_call_chunk"},
        ]
        assert final.response_metadata["finish_reason"] == "tool_calls"
        assert "internal_tool_calls" not in final.response_metadata

    async def test_result_message_still_yields_the_terminal_chunk(self) -> None:
        """The ResultMessage -> final chunk_position='last' chunk is unaffected."""
        messages = [
            AssistantMessage(content=[TextBlock(text="hi")], model=DEFAULT_CHAT_MODEL),
            _result_message(total_cost_usd=0.01, session_id="sess-42"),
        ]
        chunks = await _collect_chunks(messages)

        final = chunks[-1]
        assert final.response_metadata["session_id"] == "sess-42"
        assert final.response_metadata["total_cost_usd"] == 0.01
        assert final.response_metadata["finish_reason"] == "stop"


class TestOneClassAProcess:
    """The subscription model class is built once a process, and reads the SDK client at each call (#1548)."""

    def test_every_subscription_model_is_one_class(self) -> None:
        """Flips if each model builds its own class: a build is ~0.3 s of CPU, spent on the caller's loop."""
        first = create_subscription_chat(DEFAULT_CHAT_MODEL, "sk-ant-oat01-faketokenfortest")
        second = create_subscription_chat(DEFAULT_CHAT_MODEL, "sk-ant-oat01-anotherfaketoken")
        assert type(first) is type(second)

    async def test_a_client_patched_after_the_model_was_built_is_the_one_it_runs(self) -> None:
        """Flips if the class keeps the client it saw when built: one class serves every later client."""
        model = create_subscription_chat(DEFAULT_CHAT_MODEL, "sk-ant-oat01-faketokenfortest")
        messages = [
            AssistantMessage(content=[TextBlock(text="from the late client")], model=DEFAULT_CHAT_MODEL),
            _result_message(),
        ]
        with _model_streaming(messages):
            chunks = [chunk async for chunk in model.astream([HumanMessage(content="hi")])]
        assert "from the late client" in "".join(str(chunk.content) for chunk in chunks)
