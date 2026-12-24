"""A chat model built with ``recover_written_tool_calls`` hands back a written call as a made one.

Every answer comes from a scripted provider API through the real provider SDK (:mod:`.provider_wire`),
and every assertion is on what a consumer receives: the summed stream, each chunk as it arrives, and a
finished ``ainvoke`` / ``invoke``.
"""

from __future__ import annotations

import logging
from typing import Any

import pytest
from langchain_core.callbacks import AsyncCallbackHandler
from langchain_core.messages import AIMessageChunk

from threetears.models import create_chat_model
from threetears.models.written_tool_calls import WRITTEN_CALLS_DROPPED, strip_written_tool_calls

from .provider_wire import (
    AnthropicMessagesWire,
    ChatCompletionsWire,
    TextBlock,
    anthropic_model,
    openai_model,
    openrouter_model,
    text_deltas,
    tool_call_delta,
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
        # the prose streamed as it came, as the finished reply has it; no chunk ever carried any of the markup
        assert "".join(_streamed_text(chunks)) == "Working it out."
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
        assert "".join(heard) == "Working it out."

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
        assert "".join(_streamed_text(chunks)) == "Working it out."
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
        # trailing whitespace goes out with the text after it, so it is never released ahead of markup
        assert _streamed_text(chunks) == ["2", " < 3 and 5 <b>bold</b>", " done"]

    @pytest.mark.asyncio
    async def test_off_by_default(self) -> None:
        model = openai_model(ChatCompletionsWire(deltas=text_deltas(*_PARTS)))
        total = _summed([chunk async for chunk in model.bind_tools([DottedTool()]).astream("hi")])

        assert total.tool_calls == []
        assert total.content == "".join(_PARTS)


class TestDroppingWhatCannotBePromoted:
    """``drop_unpromoted_written_calls``: a host whose reader must never see call syntax, written to a tool it did
    not bind or beside a call the model made, has it cut rather than released as written."""

    @pytest.mark.asyncio
    async def test_a_call_to_a_tool_that_was_not_bound_is_cut_from_the_stream(self) -> None:
        parts = ("Sure.\n\n", '<invoke name="delete_everything">', "</invoke>")
        model = openai_model(
            ChatCompletionsWire(deltas=text_deltas(*parts)),
            recover_written_tool_calls=True,
            drop_unpromoted_written_calls=True,
        )
        chunks = [chunk async for chunk in model.bind_tools([DottedTool()]).astream("hi")]
        total = _summed(chunks)

        assert total.tool_calls == []
        assert _text(total).strip() == "Sure."
        assert all("<" not in text for text in _streamed_text(chunks))

    @pytest.mark.asyncio
    async def test_a_finished_reply_is_cut_too(self) -> None:
        parts = ("Sure.\n\n", '<invoke name="delete_everything">', "</invoke>")
        model = openai_model(
            ChatCompletionsWire(message={"role": "assistant", "content": "".join(parts)}),
            recover_written_tool_calls=True,
            drop_unpromoted_written_calls=True,
        )
        result = await model.bind_tools([DottedTool()]).ainvoke("hi")

        assert result.tool_calls == []
        assert _text(result).strip() == "Sure."

    @pytest.mark.asyncio
    async def test_a_bound_call_is_still_promoted(self) -> None:
        model = openrouter_model(
            ChatCompletionsWire(deltas=text_deltas(*_PARTS)),
            recover_written_tool_calls=True,
            drop_unpromoted_written_calls=True,
        )
        _assert_promoted(_summed([chunk async for chunk in model.bind_tools([DottedTool()]).astream("hi")]))

    @pytest.mark.asyncio
    async def test_off_it_is_released_as_written(self) -> None:
        parts = ("Sure.\n\n", '<invoke name="delete_everything">', "</invoke>")
        model = openai_model(ChatCompletionsWire(deltas=text_deltas(*parts)), recover_written_tool_calls=True)
        total = _summed([chunk async for chunk in model.bind_tools([DottedTool()]).astream("hi")])
        assert total.content == "".join(parts)

    @pytest.mark.asyncio
    async def test_create_chat_model_passes_it_through(self) -> None:
        import httpx

        parts = ("Sure.\n\n", '<invoke name="delete_everything">', "</invoke>")
        wire = ChatCompletionsWire(message={"role": "assistant", "content": "".join(parts)})
        model = create_chat_model(
            "gpt-4o",
            api_key="sk-test",
            provider="openai",
            recover_written_tool_calls=True,
            drop_unpromoted_written_calls=True,
            max_retries=0,
            http_async_client=httpx.AsyncClient(transport=httpx.MockTransport(wire.handle)),
        )
        result = await model.bind_tools([DottedTool()]).ainvoke("hi")
        assert result.tool_calls == []
        assert _text(result).strip() == "Sure."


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


def _call(expression: str, name: str = "threetears_calculator") -> str:
    return f'<invoke name="{name}">\n<parameter name="expression">{expression}</parameter>\n</invoke>'


#: replies with markup in them, and the text a reader is given once the markup is cut
_CUT_CASES = {
    "between paragraphs": ("A.\n{c1}\n{c2}\nB.", "A.\n\nB."),
    "between paragraphs, blank lines kept": ("A.\n\n{c1}\n\nB.", "A.\n\nB."),
    "at the start": ("{c1}\n\nB.", "B."),
    "at the end": ("A.\n\n{c1}\n", "A."),
    "at the end, unclosed": ("A. {u1}", "A."),
    "inside a line": ("Reading {c1} now.", "Reading now."),
    "inside a line, DeepSeek V3.1": ("Reading {d1} now.", "Reading now."),
    "inside a line, tool_call json": ("Reading {t1} now.", "Reading now."),
    "inside a line, glued": ("Reading{c1}now.", "Readingnow."),
    "before a line break": ("A. {c1}\nB.", "A.\nB."),
    "several blocks with prose between": ("A.\n\n{c1}\n\nmid.\n\n{c2}\n\nB.", "A.\n\nmid.\n\nB."),
    "crlf": ("A.\r\n{c1}\r\n{c2}\r\nB.", "A.\r\n\r\nB."),
    "crlf, blank lines kept": ("A.\r\n\r\n{c1}\r\n\r\nB.", "A.\r\n\r\nB."),
    "crlf, several blocks with prose between": (
        "A.\r\n\r\n{c1}\r\n\r\nmid.\r\n\r\n{c2}\r\n\r\nB.",
        "A.\r\n\r\nmid.\r\n\r\nB.",
    ),
}


def _reply(template: str, name: str) -> str:
    blocks = {
        "{c1}": _call("1+1", name),
        "{c2}": _call("2+2", name),
        "{u1}": f'<invoke name="{name}">\n<parameter name="expression">3+3',
        # DeepSeek V3.1's native block, as scriob saw it through OpenRouter
        "{d1}": (
            f'<｜tool▁calls▁begin｜><｜tool▁call▁begin｜>{name}<｜tool▁sep｜>{{"expression": "5+5"}}'
            "<｜tool▁call▁end｜><｜tool▁calls▁end｜>"
        ),
        "{t1}": f'<tool_call>{{"name": "{name}", "arguments": {{"expression": "4+4"}}}}</tool_call>',
    }
    for slot, block in blocks.items():
        template = template.replace(slot, block)
    return template


class TestTheStreamCutsAsTheWholeReplyIsCut:
    """A stream that cuts markup gives the reader the text ``strip_written_tool_calls`` makes of the whole reply,
    paragraph breaks included, whether the calls are promoted or (``drop_unpromoted_written_calls``) dropped,
    however the text is split across chunks, and the same as the finished reply."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("split", ["whole", "per character"])
    @pytest.mark.parametrize("name", ["threetears_calculator", "delete_everything"], ids=["promoted", "dropped"])
    @pytest.mark.parametrize(("template", "expected"), list(_CUT_CASES.values()), ids=list(_CUT_CASES))
    async def test_stream_and_whole_text_agree(self, template: str, expected: str, name: str, split: str) -> None:
        reply = _reply(template, name)
        parts = (reply,) if split == "whole" else tuple(reply)
        settings: dict[str, Any] = {"recover_written_tool_calls": True, "drop_unpromoted_written_calls": True}
        streamed = openai_model(ChatCompletionsWire(deltas=text_deltas(*parts)), **settings)
        chunks = [chunk async for chunk in streamed.bind_tools([DottedTool()]).astream("hi")]
        finished = openai_model(ChatCompletionsWire(message={"role": "assistant", "content": reply}), **settings)
        result = await finished.bind_tools([DottedTool()]).ainvoke("hi")

        # OpenRouter's invoke is collected from its stream (it has a deadline), as scriob's DeepSeek route is
        routed = openrouter_model(ChatCompletionsWire(deltas=text_deltas(*parts)), **settings)
        routed_result = await routed.bind_tools([DottedTool()]).ainvoke("hi")

        assert strip_written_tool_calls(reply) == expected
        assert "".join(_streamed_text(chunks)) == expected
        assert _text(result) == expected
        assert _text(routed_result) == expected
        promoted = name == "threetears_calculator"
        assert bool(_summed(chunks).tool_calls) is promoted
        assert bool(result.tool_calls) is promoted
        assert bool(routed_result.tool_calls) is promoted


class TestACutCallThatCannotRunIsNamed:
    """A reply whose calls the model cannot run has them cut and named in ``response_metadata``, prose left or not,
    streamed or finished, so a reader still knows the model wrote a call that did not run."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("streaming", [False, True], ids=["finished", "streamed"])
    @pytest.mark.parametrize(
        ("reply", "names", "prose"),
        [
            ('<invoke name="delete_everything">\n<parameter name="all">yes</parameter>\n', ["delete_everything"], ""),
            ('\n<invoke name="threetears_calculat', [], ""),
            ("Sure.\n\n" + _call("1+1", "delete_everything"), ["delete_everything"], "Sure."),
        ],
        ids=["an unbound call", "a tag cut off before its name closed", "prose and an unbound call"],
    )
    async def test_the_cut_calls_are_named(self, reply: str, names: list[str], prose: str, streaming: bool) -> None:
        wire = ChatCompletionsWire(deltas=text_deltas(reply), message={"role": "assistant", "content": reply})
        model = openai_model(
            wire, recover_written_tool_calls=True, drop_unpromoted_written_calls=True, streaming=streaming
        )
        result = await model.bind_tools([DottedTool()]).ainvoke("hi")

        assert result.tool_calls == []
        assert _text(result) == prose
        assert result.response_metadata[WRITTEN_CALLS_DROPPED] == names

    @pytest.mark.asyncio
    @pytest.mark.parametrize("streaming", [False, True], ids=["finished", "streamed"])
    async def test_the_cut_is_logged_with_its_names(self, streaming: bool, caplog: pytest.LogCaptureFixture) -> None:
        """Flips if the stream's cut goes unlogged: OpenRouter's invoke is collected from the stream."""
        reply = "Sure.\n\n" + _call("1+1", "delete_everything")
        wire = ChatCompletionsWire(deltas=text_deltas(reply), message={"role": "assistant", "content": reply})
        model = openai_model(
            wire, recover_written_tool_calls=True, drop_unpromoted_written_calls=True, streaming=streaming
        )
        with caplog.at_level(logging.INFO, logger="threetears.models.written_tool_calls"):
            await model.bind_tools([DottedTool()]).ainvoke("hi")

        [record] = [r for r in caplog.records if r.getMessage().startswith("written tool calls that could not run")]
        assert record.levelno == logging.WARNING
        assert record.__dict__["extra_data"] == {
            "count": 1,
            "tool_names": ["delete_everything"],
            "beside_a_made_call": False,
        }

    @pytest.mark.asyncio
    @pytest.mark.parametrize("streaming", [False, True], ids=["finished", "streamed"])
    async def test_an_echo_beside_a_made_call_is_cut_and_not_flagged(self, streaming: bool) -> None:
        """Flips if a reply whose own call runs is marked as a call that did not."""
        made = tool_call_delta({"index": 0, "id": "call_1", "name": "threetears_calculator", "arguments": "{}"})
        echo = _call("1+1")
        wire = ChatCompletionsWire(
            deltas=[*text_deltas("Looking.\n\n", echo), made],
            message={
                "role": "assistant",
                "content": "Looking.\n\n" + echo,
                "tool_calls": [
                    {
                        "id": "call_1",
                        "type": "function",
                        "function": {"name": "threetears_calculator", "arguments": "{}"},
                    }
                ],
            },
            finish="tool_calls",
        )
        model = openai_model(
            wire, recover_written_tool_calls=True, drop_unpromoted_written_calls=True, streaming=streaming
        )
        result = await model.bind_tools([DottedTool()]).ainvoke("hi")

        assert [call["id"] for call in result.tool_calls] == ["call_1"]
        assert _text(result) == "Looking."
        assert WRITTEN_CALLS_DROPPED not in result.response_metadata

    @pytest.mark.asyncio
    @pytest.mark.parametrize("streaming", [False, True], ids=["finished", "streamed"])
    async def test_drop_off_flags_nothing(self, streaming: bool) -> None:
        reply = _call("1+1", "delete_everything")
        wire = ChatCompletionsWire(deltas=text_deltas(reply), message={"role": "assistant", "content": reply})
        model = openai_model(wire, recover_written_tool_calls=True, streaming=streaming)
        result = await model.bind_tools([DottedTool()]).ainvoke("hi")

        assert _text(result) == reply
        assert WRITTEN_CALLS_DROPPED not in result.response_metadata
