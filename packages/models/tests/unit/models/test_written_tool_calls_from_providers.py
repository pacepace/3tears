"""A chat model built with ``recover_written_tool_calls`` hands back a written call as a made one.

Every answer comes from a scripted provider API through the real provider SDK (:mod:`.provider_wire`),
and every assertion is on what a consumer receives: the summed stream, each chunk as it arrives, and a
finished ``ainvoke`` / ``invoke``.
"""

from __future__ import annotations

from typing import Any

import pytest
from langchain_core.callbacks import AsyncCallbackHandler
from langchain_core.messages import AIMessageChunk

from threetears.models import create_chat_model

from .provider_wire import (
    AnthropicMessagesWire,
    ChatCompletionsWire,
    TextBlock,
    anthropic_model,
    openai_model,
    openrouter_model,
    text_deltas,
)
from .translation_helpers import DottedTool

#: a reply that says a line and then writes its call, split mid-tag across deltas, unclosed
_PARTS = (
    "Working it ",
    "out.\n\n<inv",
    'oke name="threetears_calculator">\n<parameter name="expression">2+2',
    "</parameter>\n",
)


def _summed(chunks: list[AIMessageChunk]) -> AIMessageChunk:
    total = chunks[0]
    for chunk in chunks[1:]:
        total = total + chunk
    return total


def _text(message: Any) -> str:
    content = message.content
    if isinstance(content, str):
        return content
    return "".join(block.get("text", "") for block in content if isinstance(block, dict))


def _streamed_text(chunks: list[AIMessageChunk]) -> list[str]:
    return [_text(chunk) for chunk in chunks if _text(chunk)]


def _assert_promoted(message: Any) -> None:
    assert [(call["name"], call["args"]) for call in message.tool_calls] == [
        ("threetears.calculator", {"expression": "2+2"})
    ]
    assert message.tool_calls[0]["id"].startswith("call_")
    assert _text(message).strip() == "Working it out."


class TestAStreamedReply:
    @pytest.mark.asyncio
    async def test_openai_holds_the_markup_and_hands_the_call_back(self) -> None:
        model = openai_model(ChatCompletionsWire(deltas=text_deltas(*_PARTS)), recover_written_tool_calls=True)
        chunks = [chunk async for chunk in model.bind_tools([DottedTool()]).astream("hi")]

        _assert_promoted(_summed(chunks))
        # the prose streamed as it came; no chunk ever carried any of the markup
        assert "".join(_streamed_text(chunks)) == "Working it out.\n\n"
        assert all("<" not in text for text in _streamed_text(chunks))

    @pytest.mark.asyncio
    async def test_openrouter(self) -> None:
        model = openrouter_model(ChatCompletionsWire(deltas=text_deltas(*_PARTS)), recover_written_tool_calls=True)
        total = _summed([chunk async for chunk in model.bind_tools([DottedTool()]).astream("hi")])
        _assert_promoted(total)

    @pytest.mark.asyncio
    async def test_anthropic_block_content(self) -> None:
        wire = AnthropicMessagesWire(blocks=[TextBlock(list(_PARTS))])
        with wire.serve() as url:
            model = anthropic_model(url, recover_written_tool_calls=True)
            chunks = [chunk async for chunk in model.bind_tools([DottedTool()]).astream("hi")]
        _assert_promoted(_summed(chunks))
        assert all("<" not in text for text in _streamed_text(chunks))

    def test_a_sync_stream_too(self) -> None:
        wire = AnthropicMessagesWire(blocks=[TextBlock(list(_PARTS))])
        with wire.serve() as url:
            model = anthropic_model(url, recover_written_tool_calls=True)
            chunks = list(model.bind_tools([DottedTool()]).stream("hi"))
        _assert_promoted(_summed(chunks))

    @pytest.mark.asyncio
    async def test_a_streaming_callback_never_hears_the_markup(self) -> None:
        heard: list[str] = []

        class _Tokens(AsyncCallbackHandler):
            async def on_llm_new_token(self, token: str | list[str | dict[str, Any]], **kwargs: Any) -> None:
                assert isinstance(token, str)
                heard.append(token)

        wire = ChatCompletionsWire(deltas=text_deltas(*_PARTS))
        model = openai_model(wire, recover_written_tool_calls=True, streaming=True)
        result = await model.bind_tools([DottedTool()]).ainvoke("hi", config={"callbacks": [_Tokens()]})

        _assert_promoted(result)
        assert "".join(heard) == "Working it out.\n\n"

    @pytest.mark.asyncio
    async def test_deepseeks_native_block_split_mid_token_is_held_and_handed_back(self) -> None:
        """Flips if a DeepSeek-native call reaches a streaming reader as its tokens, or is not made a call: scriob's
        production incident (DeepSeek through OpenRouter, 2026-07-22) was exactly this block shown as text."""
        parts = (
            "Working it out.\n\n<｜tool▁ca",
            "lls▁begin｜><｜tool▁call▁begin｜>threetears_calculator<｜tool▁sep｜>",
            '{"expression": "2+2"}<｜tool▁call▁end｜><｜tool▁calls▁end｜>',
        )
        model = openrouter_model(ChatCompletionsWire(deltas=text_deltas(*parts)), recover_written_tool_calls=True)
        chunks = [chunk async for chunk in model.bind_tools([DottedTool()]).astream("hi")]

        _assert_promoted(_summed(chunks))
        assert "".join(_streamed_text(chunks)) == "Working it out.\n\n"
        assert all("｜" not in text for text in _streamed_text(chunks))

    @pytest.mark.asyncio
    async def test_a_call_to_a_tool_that_was_not_bound_is_released_as_written(self) -> None:
        parts = ("Sure.\n\n", '<invoke name="delete_everything">', "</invoke>")
        model = openai_model(ChatCompletionsWire(deltas=text_deltas(*parts)), recover_written_tool_calls=True)
        total = _summed([chunk async for chunk in model.bind_tools([DottedTool()]).astream("hi")])

        assert total.tool_calls == []
        assert total.content == "".join(parts)

    @pytest.mark.asyncio
    async def test_a_lone_angle_bracket_is_released_once_it_cannot_open_a_tag(self) -> None:
        parts = ("2 <", " 3 and 5 <b>bold</b>", " done")
        model = openai_model(ChatCompletionsWire(deltas=text_deltas(*parts)), recover_written_tool_calls=True)
        chunks = [chunk async for chunk in model.bind_tools([DottedTool()]).astream("hi")]

        assert _summed(chunks).content == "".join(parts)
        assert _streamed_text(chunks) == ["2 ", "< 3 and 5 <b>bold</b>", " done"]

    @pytest.mark.asyncio
    async def test_off_by_default(self) -> None:
        model = openai_model(ChatCompletionsWire(deltas=text_deltas(*_PARTS)))
        total = _summed([chunk async for chunk in model.bind_tools([DottedTool()]).astream("hi")])

        assert total.tool_calls == []
        assert total.content == "".join(_PARTS)


class TestAFinishedReply:
    @pytest.mark.asyncio
    async def test_openai_ainvoke(self) -> None:
        wire = ChatCompletionsWire(message={"role": "assistant", "content": "".join(_PARTS)})
        model = openai_model(wire, recover_written_tool_calls=True)
        _assert_promoted(await model.bind_tools([DottedTool()]).ainvoke("hi"))

    def test_openai_invoke(self) -> None:
        wire = ChatCompletionsWire(message={"role": "assistant", "content": "".join(_PARTS)})
        model = openai_model(wire, recover_written_tool_calls=True)
        _assert_promoted(model.bind_tools([DottedTool()]).invoke("hi"))

    @pytest.mark.asyncio
    async def test_anthropic_ainvoke_and_the_next_round_sends_the_call_as_a_tool_use(self) -> None:
        wire = AnthropicMessagesWire(blocks=[TextBlock(["".join(_PARTS)])])
        with wire.serve() as url:
            bound = anthropic_model(url, recover_written_tool_calls=True).bind_tools([DottedTool()])
            result = await bound.ainvoke("hi")
            _assert_promoted(result)

            from langchain_core.messages import HumanMessage, ToolMessage

            call = result.tool_calls[0]
            await bound.ainvoke([HumanMessage("hi"), result, ToolMessage("4", tool_call_id=call["id"])])
        assert wire.sent_tool_use_names() == ["threetears_calculator"]

    @pytest.mark.asyncio
    async def test_create_chat_model_turns_it_on(self) -> None:
        wire = ChatCompletionsWire(message={"role": "assistant", "content": "".join(_PARTS)})
        import httpx

        transport = httpx.MockTransport(wire.handle)
        model = create_chat_model(
            "gpt-4o",
            api_key="sk-test",
            provider="openai",
            recover_written_tool_calls=True,
            max_retries=0,
            http_async_client=httpx.AsyncClient(transport=transport),
        )
        _assert_promoted(await model.bind_tools([DottedTool()]).ainvoke("hi"))
