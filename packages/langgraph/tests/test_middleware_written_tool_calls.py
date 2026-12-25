"""``WrittenToolCallMiddleware``: a tool call the model wrote as text runs, or the model is asked again.

Every test runs a real ``create_agent`` graph, with an in-memory checkpointer, over a scripted chat
model, so what is pinned is what a consumer gets: the turn's messages as saved, the tools that ran,
and for every model call what it was shown and its ``tool_choice``.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

import httpx

import pytest
from langchain.agents import create_agent
from langchain.agents.middleware import AgentMiddleware, HumanInTheLoopMiddleware, ModelRequest, ModelResponse
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, AIMessageChunk, BaseMessage, HumanMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult
from langchain_core.tools import tool
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command
from pydantic import Field

from threetears.langgraph import ToolLoopBudgetMiddleware, recursion_limit_for, without_corrections
from threetears.langgraph.middleware_written_tool_calls import WrittenToolCallMiddleware
from threetears.models.written_tool_calls import WRITTEN_CALLS_DROPPED

from packages.models.tests.unit.models.provider_wire import (
    AnthropicMessagesWire,
    ChatCompletionsWire,
    TextBlock,
    anthropic_model,
    openai_model,
    text_deltas,
    tool_call_delta,
)

#: the middleware's default texts, read through its front door
_CORRECTIVE_TEXT = WrittenToolCallMiddleware().corrective_text
_FALLBACK_TEXT = WrittenToolCallMiddleware().fallback_text

ran: list[str] = []


@tool
def read_note(topic: str) -> str:
    """Read the note about a topic."""
    ran.append(topic)
    return f"the note about {topic}"


@pytest.fixture(autouse=True)
def _nothing_ran() -> None:
    ran.clear()


#: the reply the Claude subscription route wrote: prose, then a bare, unclosed call
_WRITTEN = 'Let me look.\n\n<invoke name="read_note">\n<parameter name="topic">tides</parameter>\n'

#: a written call to a tool the agent does not have
_UNKNOWN = '<invoke name="delete_everything">\n<parameter name="all">yes</parameter>\n'


class _ScriptedModel(BaseChatModel):
    """Answers call ``i`` with ``replies[i]`` and records what each call was offered and shown."""

    replies: list[AIMessage]
    tool_choice: Any = None
    offered: list[str] = Field(default_factory=list)
    calls: list[dict[str, Any]] = Field(default_factory=list)

    @property
    def _llm_type(self) -> str:
        return "scripted"

    def bind_tools(self, tools: Sequence[Any], *, tool_choice: Any = None, **kwargs: Any) -> Any:
        del kwargs
        names = [t["name"] if isinstance(t, dict) else t.name for t in tools]
        # a shallow copy shares ``calls``, so the bound copy records into the same list
        return self.model_copy(update={"offered": names, "tool_choice": tool_choice})

    def _respond(self, messages: list[BaseMessage]) -> ChatResult:
        index = len(self.calls)
        self.calls.append({"offered": list(self.offered), "tool_choice": self.tool_choice, "messages": list(messages)})
        return ChatResult(generations=[ChatGeneration(message=self.replies[index])])

    def _generate(self, messages: list[BaseMessage], *args: Any, **kwargs: Any) -> ChatResult:
        return self._respond(messages)

    async def _agenerate(self, messages: list[BaseMessage], *args: Any, **kwargs: Any) -> ChatResult:
        return self._respond(messages)


def _agent(model: _ScriptedModel, *middleware: AgentMiddleware[Any, Any, Any]) -> Any:
    chosen: list[AgentMiddleware[Any, Any, Any]] = list(middleware) or [WrittenToolCallMiddleware()]
    return create_agent(
        model=model,
        tools=[read_note],
        middleware=chosen,
        checkpointer=InMemorySaver(),
    )


_CONFIG: Any = {"configurable": {"thread_id": "t"}}


class TestAWrittenCallRuns:
    @pytest.mark.asyncio
    async def test_the_call_runs_and_the_saved_turn_reads_as_a_made_call(self) -> None:
        model = _ScriptedModel(replies=[AIMessage(content=_WRITTEN), AIMessage(content="The tide turns at six.")])
        agent = _agent(model)

        state = await agent.ainvoke({"messages": [HumanMessage(content="tides?")]}, _CONFIG)

        assert ran == ["tides"]
        human, asked, result, answer = state["messages"]
        assert isinstance(asked, AIMessage)
        assert asked.content == "Let me look."
        assert [(c["name"], c["args"]) for c in asked.tool_calls] == [("read_note", {"topic": "tides"})]
        assert isinstance(result, ToolMessage) and result.tool_call_id == asked.tool_calls[0]["id"]
        assert answer.content == "The tide turns at six."
        # the next model call read the call and its result as ordinary history
        assert model.calls[1]["messages"][1].tool_calls == asked.tool_calls
        # the saved history reloads as the same messages
        saved = (await agent.aget_state(_CONFIG)).values["messages"]
        assert [m.id for m in saved] == [m.id for m in state["messages"]]
        assert saved[1].tool_calls == asked.tool_calls

    def test_sync_too(self) -> None:
        model = _ScriptedModel(replies=[AIMessage(content=_WRITTEN), AIMessage(content="Six.")])
        state = _agent(model).invoke({"messages": [HumanMessage(content="tides?")]}, _CONFIG)
        assert ran == ["tides"]
        assert state["messages"][-1].content == "Six."

    @pytest.mark.asyncio
    async def test_a_reply_that_made_its_call_is_left_alone(self) -> None:
        made = AIMessage(content="Looking.", tool_calls=[{"name": "read_note", "args": {"topic": "moon"}, "id": "c1"}])
        model = _ScriptedModel(replies=[made, AIMessage(content="Done.")])
        state = await _agent(model).ainvoke({"messages": [HumanMessage(content="moon?")]}, _CONFIG)
        assert ran == ["moon"]
        assert state["messages"][1].tool_calls[0]["id"] == "c1"


class TestACallThatCannotRun:
    @pytest.mark.asyncio
    async def test_the_model_is_told_and_asked_again(self) -> None:
        model = _ScriptedModel(
            replies=[AIMessage(content=_UNKNOWN), AIMessage(content=_WRITTEN), AIMessage(content="Six.")]
        )
        state = await _agent(model).ainvoke({"messages": [HumanMessage(content="tides?")]}, _CONFIG)

        assert ran == ["tides"]
        kinds = [type(m).__name__ for m in state["messages"]]
        assert kinds == ["HumanMessage", "AIMessage", "HumanMessage", "AIMessage", "ToolMessage", "AIMessage"]
        assert state["messages"][2].content == _CORRECTIVE_TEXT
        # the second call saw the written reply and the correction, last
        assert [m.content for m in model.calls[1]["messages"][-2:]] == [_UNKNOWN, _CORRECTIVE_TEXT]

    @pytest.mark.asyncio
    async def test_a_host_rendering_the_saved_thread_leaves_the_corrective_round_out(self) -> None:
        """the rejected reply and the request are marked; the person's message, the call and the answer are not."""
        model = _ScriptedModel(
            replies=[AIMessage(content=_UNKNOWN), AIMessage(content=_WRITTEN), AIMessage(content="Six.")]
        )
        agent = _agent(model)
        await agent.ainvoke({"messages": [HumanMessage(content="tides?")]}, _CONFIG)

        saved = (await agent.aget_state(_CONFIG)).values["messages"]
        shown = without_corrections(saved)

        assert [type(m).__name__ for m in shown] == ["HumanMessage", "AIMessage", "ToolMessage", "AIMessage"]
        assert [m.content for m in shown if isinstance(m, HumanMessage)] == ["tides?"]
        assert _UNKNOWN not in [m.content for m in shown]
        assert shown[-1].content == "Six."
        # the model still read the round: the thread it is given holds both marked messages
        assert len(saved) == len(shown) + 2
        assert [m.content for m in model.calls[1]["messages"][-2:]] == [_UNKNOWN, _CORRECTIVE_TEXT]

    @pytest.mark.asyncio
    async def test_after_the_cap_the_reply_keeps_only_its_prose_and_the_last_try_must_call(self) -> None:
        replies = [AIMessage(content=_UNKNOWN), AIMessage(content=_UNKNOWN), AIMessage(content="Hm.\n\n" + _UNKNOWN)]
        model = _ScriptedModel(replies=replies)
        middleware = WrittenToolCallMiddleware(last_try_tool_choice="any")
        state = await _agent(model, middleware).ainvoke({"messages": [HumanMessage(content="go")]}, _CONFIG)

        assert len(model.calls) == 3
        assert [call["tool_choice"] for call in model.calls] == [None, None, "any"]
        assert state["messages"][-1].content == "Hm."
        assert state["messages"][-1].tool_calls == []
        assert ran == []

    @pytest.mark.asyncio
    async def test_a_capped_reply_with_no_prose_says_the_fallback(self) -> None:
        model = _ScriptedModel(replies=[AIMessage(content=_UNKNOWN)])
        middleware = WrittenToolCallMiddleware(max_corrections=0)
        state = await _agent(model, middleware).ainvoke({"messages": [HumanMessage(content="go")]}, _CONFIG)
        assert state["messages"][-1].content == _FALLBACK_TEXT

    @pytest.mark.asyncio
    async def test_the_count_starts_again_on_the_next_turn(self) -> None:
        replies = [AIMessage(content=_UNKNOWN), AIMessage(content="Fine."), AIMessage(content=_UNKNOWN)]
        model = _ScriptedModel(replies=[*replies, AIMessage(content="Ok.")])
        agent = _agent(model, WrittenToolCallMiddleware(max_corrections=1))
        await agent.ainvoke({"messages": [HumanMessage(content="one")]}, _CONFIG)
        state = await agent.ainvoke({"messages": [HumanMessage(content="two")]}, _CONFIG)
        assert state["messages"][-1].content == "Ok."
        assert len(model.calls) == 4

    def test_a_negative_cap_is_refused(self) -> None:
        with pytest.raises(ValueError, match="max_corrections"):
            WrittenToolCallMiddleware(max_corrections=-1)


class TestInterrupts:
    @pytest.mark.asyncio
    async def test_a_promoted_call_is_put_to_a_person_and_the_turn_resumes(self) -> None:
        model = _ScriptedModel(
            replies=[AIMessage(content=_WRITTEN), AIMessage(content="Six."), AIMessage(content="Still six.")]
        )
        review = HumanInTheLoopMiddleware(interrupt_on={"read_note": True})
        agent = _agent(model, review, WrittenToolCallMiddleware())

        state = await agent.ainvoke({"messages": [HumanMessage(content="tides?")]}, _CONFIG)
        [paused] = state["__interrupt__"]
        assert [request["name"] for request in paused.value["action_requests"]] == ["read_note"]
        assert ran == []

        state = await agent.ainvoke(Command(resume={"decisions": [{"type": "approve"}]}), _CONFIG)
        assert ran == ["tides"]
        assert state["messages"][-1].content == "Six."

        # the saved history is valid for a later turn: every call has its result
        state = await agent.ainvoke({"messages": [HumanMessage(content="and tomorrow?")]}, _CONFIG)
        assert state["messages"][-1].content == "Still six."
        shown = model.calls[-1]["messages"]
        answered = {m.tool_call_id for m in shown if isinstance(m, ToolMessage)}
        assert all(c["id"] in answered for m in shown if isinstance(m, AIMessage) for c in m.tool_calls)


class TestTheRecursionLimit:
    def test_each_model_call_may_cost_its_corrections_too(self) -> None:
        budget = ToolLoopBudgetMiddleware(max_tool_calls=2)
        plain = recursion_limit_for(middleware=[budget, WrittenToolCallMiddleware(max_corrections=0)], margin=0)
        corrected = recursion_limit_for(middleware=[budget, WrittenToolCallMiddleware(max_corrections=2)], margin=0)
        # three model calls (two tool rounds and the answer), each with its model node and the one
        # after_model hook, may each run twice more
        assert corrected - plain == 3 * 2 * 2

    @pytest.mark.asyncio
    async def test_a_capped_turn_ends_inside_it(self) -> None:
        replies = [AIMessage(content=_UNKNOWN) for _ in range(3)]
        model = _ScriptedModel(replies=replies)
        middleware: list[AgentMiddleware[Any, Any, Any]] = [
            ToolLoopBudgetMiddleware(max_tool_calls=1),
            WrittenToolCallMiddleware(),
        ]
        agent = create_agent(model=model, tools=[read_note], middleware=middleware, checkpointer=InMemorySaver())
        config: Any = {**_CONFIG, "recursion_limit": recursion_limit_for(middleware=middleware, margin=0)}
        state = await agent.ainvoke({"messages": [HumanMessage(content="go")]}, config)
        assert state["messages"][-1].content == _FALLBACK_TEXT


class TestAModelThatCutsWhatItCannotRun:
    """A model built with ``drop_unpromoted_written_calls`` cuts an unbound call out of its reply and names it; the
    turn still reaches the corrective rounds and then ``fallback_text``, after any prose the reply showed, so it never
    ends on nothing or on a "Sure." that promised an action."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("streaming", [False, True], ids=["finished", "streamed"])
    @pytest.mark.parametrize("corrections", [0, 2], ids=["no corrections", "two corrections"])
    @pytest.mark.parametrize(
        ("prose", "final"),
        [("", _FALLBACK_TEXT), ("Sure.", f"Sure.\n\n{_FALLBACK_TEXT}")],
        ids=["only the call", "prose then the call"],
    )
    async def test_the_turn_ends_on_the_middlewares_reply(
        self, prose: str, final: str, corrections: int, streaming: bool
    ) -> None:
        reply = f"{prose}\n\n{_UNKNOWN}" if prose else _UNKNOWN
        wire = ChatCompletionsWire(deltas=text_deltas(reply), message={"role": "assistant", "content": reply})
        model = openai_model(
            wire, recover_written_tool_calls=True, drop_unpromoted_written_calls=True, streaming=streaming
        )
        middleware = WrittenToolCallMiddleware(max_corrections=corrections)
        agent = create_agent(model=model, tools=[read_note], middleware=[middleware], checkpointer=InMemorySaver())

        state = await agent.ainvoke({"messages": [HumanMessage(content="go")]}, _CONFIG)

        kinds = [type(m).__name__ for m in state["messages"]]
        assert kinds == ["HumanMessage", *(["AIMessage", "HumanMessage"] * corrections), "AIMessage"]
        assert [m.content for m in state["messages"][2::2]] == [_CORRECTIVE_TEXT] * corrections
        # each earlier reply kept the prose it showed, once; the last says the fallback after it
        assert [m.content for m in state["messages"][1:-1:2]] == [prose] * corrections
        assert state["messages"][-1].content == final
        assert len(wire.bodies) == corrections + 1
        assert all("<invoke" not in m.text for m in state["messages"] if isinstance(m, AIMessage))
        assert ran == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize("streaming", [False, True], ids=["finished model", "streaming model"])
    @pytest.mark.parametrize("corrections", [0, 2], ids=["no corrections", "two corrections"])
    @pytest.mark.parametrize(
        ("reply", "prose", "final"),
        [
            (_UNKNOWN, "", _FALLBACK_TEXT),
            (f"Sure.\n\n{_UNKNOWN}", "Sure.", f"Sure.\n\n{_FALLBACK_TEXT}"),
            ('Reading.<tool_call>{"name": "read_sto', "Reading.", f"Reading.\n\n{_FALLBACK_TEXT}"),
        ],
        ids=["only the call", "prose then the call", "prose then a cut-off tool_call"],
    )
    async def test_a_live_stream_carries_the_capped_reply(
        self, reply: str, prose: str, final: str, corrections: int, streaming: bool
    ) -> None:
        """Flips if the capped reply lands only in the saved thread: someone watching live saw "Reading." alone.

        A stream's end content is its tokens summed, so tokens == saved is tokens == end content == saved. The
        "finished model" is built with ``streaming=False``, so it never streams, even under ``astream_events``.
        """
        wire = ChatCompletionsWire(deltas=text_deltas(reply), message={"role": "assistant", "content": reply})
        model = openai_model(
            wire, recover_written_tool_calls=True, drop_unpromoted_written_calls=True, streaming=streaming
        )
        middleware = WrittenToolCallMiddleware(max_corrections=corrections)
        agent = create_agent(model=model, tools=[read_note], middleware=[middleware], checkpointer=InMemorySaver())

        tokens: list[str] = []
        async for event in agent.astream_events({"messages": [HumanMessage(content="go")]}, _CONFIG, version="v2"):
            if event["event"] == "on_chat_model_stream":
                tokens.append(event["data"]["chunk"].text)
        saved = (await agent.aget_state(_CONFIG)).values["messages"]

        replies = [m for m in saved if isinstance(m, AIMessage)]
        assert [m.content for m in replies] == [*([prose] * corrections), final]
        # a streaming model's replies all streamed, and the cap added only the rest; a model that never streams
        # showed nothing live, so the capped reply streamed whole
        assert "".join(tokens) == ("".join(m.text for m in replies) if streaming else final)
        assert ran == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize("streaming", [False, True], ids=["finished model", "streaming model"])
    @pytest.mark.parametrize(
        ("reply", "final"),
        [
            (f"Sure.\n\n{_UNKNOWN}", f"Sure.\n\n{_FALLBACK_TEXT}"),
            (f"\nSure.\n\n{_UNKNOWN}", None),
            (f"A.\n\n\n\nB.\n\n{_UNKNOWN}", None),
        ],
        ids=["prose then the call", "a leading line break", "a run of blank lines"],
    )
    async def test_the_capped_reply_streams_once_whatever_the_model_streamed(
        self, reply: str, final: str | None, streaming: bool
    ) -> None:
        """Flips if the stand-in says again what streamed, or nothing, when the streamed text is not a plain prefix
        of the stripped reply. The saved reply is the prose as it streamed, then the fallback."""
        tokens, saved = await _live_turn(
            openai_model(
                ChatCompletionsWire(deltas=text_deltas(reply), message={"role": "assistant", "content": reply}),
                recover_written_tool_calls=True,
                drop_unpromoted_written_calls=True,
                streaming=streaming,
            )
        )
        assert saved.text.endswith(f"\n\n{_FALLBACK_TEXT}")
        if final is not None:
            assert saved.content == final
        assert tokens == saved.text

    @pytest.mark.asyncio
    @pytest.mark.parametrize("streaming", [False, True], ids=["finished model", "streaming model"])
    @pytest.mark.parametrize("corrections", [0, 2], ids=["no corrections", "two corrections"])
    async def test_anthropic_with_tools_streams_content_blocks_and_the_cap_still_streams_once(
        self, corrections: int, streaming: bool
    ) -> None:
        """Flips if a token that is a list of content blocks (ChatAnthropic with tools bound) is not heard, so the
        stand-in says the whole capped reply again after the model's own "Sure."."""
        wire = AnthropicMessagesWire(blocks=[TextBlock(["Sure.\n\n", _UNKNOWN])])
        with wire.serve() as url:
            model = anthropic_model(
                url, recover_written_tool_calls=True, drop_unpromoted_written_calls=True, streaming=streaming
            )
            tokens, replies = await _live_turn_replies(model, corrections=corrections)
        # a streamed Anthropic reply keeps its content blocks; its text is what a reader sees
        assert [m.text for m in replies] == [*(["Sure."] * corrections), f"Sure.\n\n{_FALLBACK_TEXT}"]
        assert len({m.id for m in replies}) == corrections + 1
        assert len(wire.bodies) == corrections + 1
        # a streaming model's replies all streamed and the cap added only the rest; one that never streams showed
        # nothing live, so only the capped reply streamed, whole
        assert tokens == ("".join(m.text for m in replies) if streaming else replies[-1].text)

    @pytest.mark.asyncio
    async def test_markup_that_streamed_is_read_as_the_stripper_reads_it(self) -> None:
        """Without ``drop_unpromoted_written_calls`` the markup streams as written; the stripper reads it as no
        prose, so the fallback is still owed and streams after it. Flips if the cap compares by raw prefix only."""
        model = openai_model(
            ChatCompletionsWire(deltas=text_deltas(_UNKNOWN)), recover_written_tool_calls=True, streaming=True
        )
        tokens, saved = await _live_turn(model)
        assert saved.content == _FALLBACK_TEXT
        assert tokens == _UNKNOWN + _FALLBACK_TEXT

    @pytest.mark.asyncio
    async def test_another_model_run_inside_the_step_is_not_taken_for_the_reply(self) -> None:
        """Flips if tokens of a model an inner middleware runs in the same step count as the reply's."""
        reply = f"Sure.\n\n{_UNKNOWN}"
        model = openai_model(
            ChatCompletionsWire(deltas=text_deltas(reply)),
            recover_written_tool_calls=True,
            drop_unpromoted_written_calls=True,
            streaming=True,
        )
        tokens, saved = await _live_turn(model, _AsksAnotherModelFirst())
        assert saved.content == f"Sure.\n\n{_FALLBACK_TEXT}"
        assert tokens == saved.text

    @pytest.mark.asyncio
    async def test_a_failing_stand_in_still_saves_the_capped_reply(self, caplog: pytest.LogCaptureFixture) -> None:
        """Flips if a failure of the call that streams the cap loses the capped reply with it."""
        reply = f"Sure.\n\n{_UNKNOWN}"
        model = openai_model(
            ChatCompletionsWire(deltas=text_deltas(reply)),
            recover_written_tool_calls=True,
            drop_unpromoted_written_calls=True,
            streaming=True,
        )
        with caplog.at_level(logging.WARNING, logger="threetears.langgraph.middleware_written_tool_calls"):
            tokens, saved = await _live_turn(model, _RefusesAnyOtherModel(model))

        assert saved.content == f"Sure.\n\n{_FALLBACK_TEXT}"
        assert tokens == "Sure."
        [failed] = [
            r for r in caplog.records if r.getMessage().startswith("the written-call cap's stand-in call failed")
        ]
        data = failed.__dict__["extra_data"]
        assert (data["call"], data["error_type"], data["status_code"]) == ("cap", "_ProviderError", 503)
        assert "SECRET" not in repr(data) and "SECRET" not in str(failed.exc_info)

    def test_a_failing_stand_in_still_saves_the_capped_reply_sync(self, caplog: pytest.LogCaptureFixture) -> None:
        """The sync seam's twin: flips if a failing stand-in call loses the capped reply there."""
        reply = f"Sure.\n\n{_UNKNOWN}"
        model = openai_model(
            ChatCompletionsWire(message={"role": "assistant", "content": reply}),
            recover_written_tool_calls=True,
            drop_unpromoted_written_calls=True,
        )
        middleware = [WrittenToolCallMiddleware(max_corrections=0), _RefusesAnyOtherModel(model)]
        agent = create_agent(model=model, tools=[read_note], middleware=middleware, checkpointer=InMemorySaver())
        with caplog.at_level(logging.WARNING, logger="threetears.langgraph.middleware_written_tool_calls"):
            state = agent.invoke({"messages": [HumanMessage(content="go")]}, _CONFIG)

        assert state["messages"][-1].content == f"Sure.\n\n{_FALLBACK_TEXT}"
        [failed] = [
            r for r in caplog.records if r.getMessage().startswith("the written-call cap's stand-in call failed")
        ]
        assert failed.levelno == logging.WARNING
        data = failed.__dict__["extra_data"]
        assert (data["call"], data["error_type"], data["status_code"]) == ("cap", "_ProviderError", 503)
        assert all("SECRET" not in logging.Formatter().format(r) + repr(r.__dict__) for r in caplog.records)

    @pytest.mark.asyncio
    async def test_a_reply_whose_id_changed_is_told_by_its_run_alone(self) -> None:
        """One model run in the step, its reply's id rewritten on the way back: that run's tokens are still the
        reply's, so the cap streams only the rest. Flips if the lone run is not taken for the reply."""
        reply = f"Sure.\n\n{_UNKNOWN}"
        model = openai_model(
            ChatCompletionsWire(deltas=text_deltas(reply)),
            recover_written_tool_calls=True,
            drop_unpromoted_written_calls=True,
            streaming=True,
        )
        tokens, saved = await _live_turn(model, _RenamesTheReply())
        assert saved.content == f"Sure.\n\n{_FALLBACK_TEXT}"
        assert tokens == saved.text

    @pytest.mark.asyncio
    async def test_when_the_replys_run_cannot_be_told_apart_nothing_more_streams(self) -> None:
        """Two model runs in the step and the reply's id matches neither: the cap cannot tell what was shown, so it
        streams nothing rather than say the reply again. The thread still saves the capped reply."""
        reply = f"Sure.\n\n{_UNKNOWN}"
        model = openai_model(
            ChatCompletionsWire(deltas=text_deltas(reply)),
            recover_written_tool_calls=True,
            drop_unpromoted_written_calls=True,
            streaming=True,
        )
        tokens, saved = await _live_turn(model, _RenamesTheReply(), _AsksAnotherModelFirst())
        assert saved.content == f"Sure.\n\n{_FALLBACK_TEXT}"
        assert tokens == "Sure."

    def test_a_sync_stream_carries_it_too(self) -> None:
        """The sync seam caps and streams the same way, in LangGraph's ``messages`` mode: every item it sends, a
        model's chunk or a whole message, sums to the saved reply."""
        cut = AIMessage(content="Sure.", response_metadata={WRITTEN_CALLS_DROPPED: ["delete_everything"]})
        agent = _agent(_StreamingScriptedModel(replies=[cut]), WrittenToolCallMiddleware(max_corrections=0))

        sent = [
            message.text
            for message, _meta in agent.stream(
                {"messages": [HumanMessage(content="go")]}, _CONFIG, stream_mode="messages"
            )
        ]
        saved = agent.get_state(_CONFIG).values["messages"]

        assert saved[-1].content == f"Sure.\n\n{_FALLBACK_TEXT}"
        assert "".join(sent) == saved[-1].content

    def test_messages_mode_on_a_model_that_never_streams_shows_the_prose_twice(self) -> None:
        """The documented limit: LangGraph's ``messages`` mode sends a run that did not stream as one whole
        message when it ends, and ``astream_events`` sends no token for it, so the cap, which streams for
        ``astream_events``, says the prose again here."""
        cut = AIMessage(content="Sure.", response_metadata={WRITTEN_CALLS_DROPPED: ["delete_everything"]})
        agent = _agent(_ScriptedModel(replies=[cut]), WrittenToolCallMiddleware(max_corrections=0))

        sent = [
            message.text
            for message, _meta in agent.stream(
                {"messages": [HumanMessage(content="go")]}, _CONFIG, stream_mode="messages"
            )
        ]
        saved = agent.get_state(_CONFIG).values["messages"]
        assert saved[-1].content == f"Sure.\n\n{_FALLBACK_TEXT}"
        # the run's whole message, then the stand-in's stream of the capped reply (and its closing empty chunk)
        assert [text for text in sent if text] == ["Sure.", saved[-1].content]
        assert "".join(sent) == "Sure." + saved[-1].content

    @pytest.mark.asyncio
    @pytest.mark.parametrize("streaming", [False, True], ids=["finished", "streamed"])
    async def test_an_echo_beside_a_call_the_model_made_runs_and_is_not_corrected(self, streaming: bool) -> None:
        echo = '<invoke name="read_note">\n<parameter name="topic">tides</parameter>\n</invoke>'
        call = {
            "id": "call_1",
            "type": "function",
            "function": {"name": "read_note", "arguments": '{"topic": "tides"}'},
        }
        wire = _ThenAnswers(
            deltas=[
                *text_deltas("Looking.\n\n", echo),
                tool_call_delta({"index": 0, "id": "call_1", "name": "read_note", "arguments": '{"topic": "tides"}'}),
            ],
            message={"role": "assistant", "content": "Looking.\n\n" + echo, "tool_calls": [call]},
            later_deltas=text_deltas("Six."),
            later_message={"role": "assistant", "content": "Six."},
        )
        model = openai_model(
            wire, recover_written_tool_calls=True, drop_unpromoted_written_calls=True, streaming=streaming
        )
        middleware = WrittenToolCallMiddleware(max_corrections=0)
        agent = create_agent(model=model, tools=[read_note], middleware=[middleware], checkpointer=InMemorySaver())

        state = await agent.ainvoke({"messages": [HumanMessage(content="tides?")]}, _CONFIG)

        assert ran == ["tides"]
        human, asked, result, answer = state["messages"]
        assert asked.content == "Looking."
        assert [c["id"] for c in asked.tool_calls] == ["call_1"]
        assert WRITTEN_CALLS_DROPPED not in asked.response_metadata
        assert answer.content == "Six."


async def _live_turn(model: Any, *inner: AgentMiddleware[Any, Any, Any]) -> tuple[str, AIMessage]:
    """One capped turn (``max_corrections=0``) streamed as ``astream_events``: the reply's tokens and the saved reply.

    Tokens tagged ``inner`` (another middleware's own model call) are left out: they are not the reply.
    """
    tokens, replies = await _live_turn_replies(model, *inner, corrections=0)
    return tokens, replies[-1]


async def _live_turn_replies(
    model: Any, *inner: AgentMiddleware[Any, Any, Any], corrections: int
) -> tuple[str, list[AIMessage]]:
    """One turn streamed as ``astream_events``, capped after ``corrections``: its tokens and its saved replies."""
    middleware: list[AgentMiddleware[Any, Any, Any]] = [WrittenToolCallMiddleware(max_corrections=corrections), *inner]
    agent = create_agent(model=model, tools=[read_note], middleware=middleware, checkpointer=InMemorySaver())
    tokens: list[str] = []
    async for event in agent.astream_events({"messages": [HumanMessage(content="go")]}, _CONFIG, version="v2"):
        if event["event"] == "on_chat_model_stream" and "inner" not in event.get("tags", []):
            tokens.append(event["data"]["chunk"].text)
    saved = (await agent.aget_state(_CONFIG)).values["messages"]
    return "".join(tokens), [m for m in saved if isinstance(m, AIMessage)]


class _StreamsAWord(BaseChatModel):
    """A model another middleware calls for itself, which streams one word."""

    @property
    def _llm_type(self) -> str:
        return "streams-a-word"

    def _generate(self, messages: list[BaseMessage], *args: Any, **kwargs: Any) -> ChatResult:
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content="summary"))])

    async def _astream(self, messages: list[BaseMessage], *args: Any, **kwargs: Any) -> Any:
        yield ChatGenerationChunk(message=AIMessageChunk(content="summary"))


class _AsksAnotherModelFirst(AgentMiddleware[Any, Any, Any]):
    """An inner middleware that runs a model of its own inside the step, before the agent's."""

    async def awrap_model_call(self, request: ModelRequest, handler: Any) -> Any:
        await _StreamsAWord().ainvoke("summarise", config={"tags": ["inner"]})
        return await handler(request)


class _ProviderError(Exception):
    """A provider's error: it types its HTTP status, and its message may echo the prompt."""

    status_code = 503


class _RefusesAnyOtherModel(AgentMiddleware[Any, Any, Any]):
    """An inner middleware that fails every model call but the agent's own: the cap's stand-in, here."""

    def __init__(self, model: Any) -> None:
        super().__init__()
        self.model = model

    def _refuse(self, request: ModelRequest) -> None:
        if request.model is not self.model:
            raise _ProviderError("SECRET-PROMPT-TEXT echoed by the provider")

    def wrap_model_call(self, request: ModelRequest, handler: Any) -> Any:
        self._refuse(request)
        return handler(request)

    async def awrap_model_call(self, request: ModelRequest, handler: Any) -> Any:
        self._refuse(request)
        return await handler(request)


class _RenamesTheReply(AgentMiddleware[Any, Any, Any]):
    """An inner middleware that hands the agent's reply back under a new message id."""

    async def awrap_model_call(self, request: ModelRequest, handler: Any) -> Any:
        response = await handler(request)
        result = [m.model_copy(update={"id": "renamed"}) if isinstance(m, AIMessage) else m for m in response.result]
        return ModelResponse(result=result, structured_response=response.structured_response)


class _StreamingScriptedModel(_ScriptedModel):
    """The scripted model, streaming each reply as one chunk."""

    def _stream(self, messages: list[BaseMessage], *args: Any, **kwargs: Any) -> Any:
        reply = self._respond(messages).generations[0].message
        yield ChatGenerationChunk(
            message=AIMessageChunk(content=reply.content, response_metadata=reply.response_metadata)
        )


@dataclass
class _ThenAnswers(ChatCompletionsWire):
    """The chat-completions wire, answering its first request as scripted and every later one with ``later_*``."""

    later_deltas: list[dict[str, Any]] = field(default_factory=list)
    later_message: dict[str, Any] = field(default_factory=dict)

    def handle(self, request: httpx.Request) -> httpx.Response:
        if self.bodies:
            self.deltas, self.message = self.later_deltas, self.later_message
        return super().handle(request)
