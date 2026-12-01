"""
a real ``create_agent`` graph with the stock ``HumanInTheLoopMiddleware`` and an in-memory checkpointer.

the whole round trip a consumer runs: the turn pauses on a gated tool; the pause is recorded as a
request keyed by its interrupt id; a person answers through the broker; the consumer resumes its own
graph with ``Command(resume=result.resume)``; the tool runs; the history reloads from the
checkpointer. nothing in the library touches the graph: it reads the pause through the graph's own
``aget_state`` and hands back a resume value. a second graph pins yolo: an ``unless_yolo`` tool runs
without a pause while yolo is on, and the skip is recorded as auto-approved.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any
from uuid import uuid7

import pytest
from langchain.agents import create_agent
from langchain.agents.middleware import HumanInTheLoopMiddleware
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.runnables import RunnableConfig
from langchain_core.tools import StructuredTool
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command
from pydantic import Field

from threetears.conversations.requests import (
    Address,
    Answerer,
    AskMode,
    ConfirmationRule,
    MemoryRequestStore,
    RequestBroker,
    RequestKind,
    RequestStatus,
    SessionVerifier,
    StaticAddressResolver,
    YoloLedger,
    YoloSwitch,
    interrupt_on_for,
    record_pause,
)
from threetears.langgraph.streaming import detect_interrupts, render_interrupt_prompt

_CUSTOMER = uuid7()
_CONVERSATION = uuid7()
_AGENT = Address.agent(uuid7())
_OWNER = Address.user(uuid7())


class _ScriptedModel(BaseChatModel):
    """calls ``send_mail`` once, then answers with whatever the tool said."""

    calls: list[list[BaseMessage]] = Field(default_factory=list)

    @property
    def _llm_type(self) -> str:
        return "scripted"

    def bind_tools(self, tools: Sequence[Any], **kwargs: Any) -> Any:
        return self

    def _respond(self, messages: list[BaseMessage]) -> ChatResult:
        self.calls.append(list(messages))
        tool_results = [m for m in messages if isinstance(m, ToolMessage)]
        if tool_results:
            reply = AIMessage(content=f"done: {tool_results[-1].content}")
        else:
            reply = AIMessage(
                content="", tool_calls=[{"name": "send_mail", "args": {"to": "x@example.com"}, "id": "call-1"}]
            )
        return ChatResult(generations=[ChatGeneration(message=reply)])

    def _generate(self, messages: list[BaseMessage], *args: Any, **kwargs: Any) -> ChatResult:
        return self._respond(messages)

    async def _agenerate(self, messages: list[BaseMessage], *args: Any, **kwargs: Any) -> ChatResult:
        return self._respond(messages)


class _MailTool(StructuredTool):
    """a LangChain tool carrying the gate attributes a 3tears tool carries."""

    requires_confirmation: bool = True
    confirmation: Any = None


def _mail_tool(sent: list[str], rule: ConfirmationRule | None = None) -> _MailTool:
    def send_mail(to: str) -> str:
        """Send a mail."""
        sent.append(to)
        return f"sent to {to}"

    tool = _MailTool.from_function(func=send_mail, name="send_mail", description="Send a mail.")
    assert isinstance(tool, _MailTool)
    tool.confirmation = rule
    return tool


def _broker() -> RequestBroker:
    return RequestBroker(
        store=MemoryRequestStore(),
        resolver=StaticAddressResolver(),
        verifier=SessionVerifier(),
    )


@pytest.mark.asyncio
async def test_pause_record_resolve_resume_and_the_history_reloads() -> None:
    sent: list[str] = []
    tool = _mail_tool(sent)
    yolo = YoloSwitch()
    ledger = YoloLedger()
    graph = create_agent(
        model=_ScriptedModel(),
        tools=[tool],
        middleware=[HumanInTheLoopMiddleware(interrupt_on=interrupt_on_for([tool], yolo=yolo, ledger=ledger))],
        checkpointer=InMemorySaver(),
    )
    config: RunnableConfig = {"configurable": {"thread_id": str(_CONVERSATION)}}
    await graph.ainvoke({"messages": [{"role": "user", "content": "mail x"}]}, config)
    assert sent == []

    pending = await detect_interrupts(graph, config)
    assert len(pending) == 1 and pending[0].id
    assert "send_mail" in render_interrupt_prompt(pending[0].value)

    broker = _broker()
    recorded = await record_pause(
        broker,
        graph,
        config,
        customer_id=_CUSTOMER,
        asker=_AGENT,
        tools=[tool],
        default_to=lambda name: [_OWNER],
        conversation_id=_CONVERSATION,
    )
    assert len(recorded) == 1
    request = recorded[0]
    assert request.kind is RequestKind.APPROVAL and request.interrupt_id == pending[0].id
    again = await record_pause(
        broker,
        graph,
        config,
        customer_id=_CUSTOMER,
        asker=_AGENT,
        tools=[tool],
        default_to=lambda name: [_OWNER],
        conversation_id=_CONVERSATION,
    )
    assert again == []

    result = await broker.answer(
        _CUSTOMER, request.request_id, Answerer(address=_OWNER, proved_by="session"), text="yes, go"
    )
    assert result.request.status is RequestStatus.APPROVED
    final = await graph.ainvoke(Command(resume=result.resume), config)
    assert sent == ["x@example.com"]
    assert final["messages"][-1].content == "done: sent to x@example.com"
    assert await detect_interrupts(graph, config) == []

    reloaded = await graph.aget_state(config)
    kinds = [type(message).__name__ for message in reloaded.values["messages"]]
    assert kinds == ["HumanMessage", "AIMessage", "ToolMessage", "AIMessage"]


@pytest.mark.asyncio
async def test_a_rejection_resumes_without_running_the_tool() -> None:
    sent: list[str] = []
    tool = _mail_tool(sent)
    graph = create_agent(
        model=_ScriptedModel(),
        tools=[tool],
        middleware=[
            HumanInTheLoopMiddleware(interrupt_on=interrupt_on_for([tool], yolo=YoloSwitch(), ledger=YoloLedger()))
        ],
        checkpointer=InMemorySaver(),
    )
    config: RunnableConfig = {"configurable": {"thread_id": str(uuid7())}}
    await graph.ainvoke({"messages": [{"role": "user", "content": "mail x"}]}, config)
    broker = _broker()
    [request] = await record_pause(
        broker, graph, config, customer_id=_CUSTOMER, asker=_AGENT, tools=[tool], default_to=lambda name: [_OWNER]
    )
    result = await broker.answer(
        _CUSTOMER, request.request_id, Answerer(address=_OWNER, proved_by="session"), text="no"
    )
    await graph.ainvoke(Command(resume=result.resume), config)
    assert sent == []


@pytest.mark.asyncio
async def test_yolo_skips_an_unless_yolo_gate_and_the_skip_is_recorded() -> None:
    sent: list[str] = []
    tool = _mail_tool(sent, ConfirmationRule(ask=AskMode.UNLESS_YOLO))
    always = _mail_tool([], ConfirmationRule(ask=AskMode.UNLESS_YOLO, never_skippable=True))
    yolo = YoloSwitch(by=_OWNER)
    ledger = YoloLedger()
    gate = interrupt_on_for([always], yolo=yolo, ledger=ledger)["send_mail"]
    assert not isinstance(gate, bool) and "when" not in gate
    graph = create_agent(
        model=_ScriptedModel(),
        tools=[tool],
        middleware=[HumanInTheLoopMiddleware(interrupt_on=interrupt_on_for([tool], yolo=yolo, ledger=ledger))],
        checkpointer=InMemorySaver(),
    )
    config: RunnableConfig = {"configurable": {"thread_id": str(uuid7())}}
    await graph.ainvoke({"messages": [{"role": "user", "content": "mail x"}]}, config)
    assert sent == ["x@example.com"]
    assert await detect_interrupts(graph, config) == []
    assert len(ledger) == 1

    broker = _broker()
    [recorded] = await broker.record_auto_approved(
        ledger, customer_id=_CUSTOMER, asker=_AGENT, yolo=yolo, conversation_id=_CONVERSATION
    )
    assert recorded.auto_approved and recorded.yolo_by == _OWNER
    assert recorded.payload["action_requests"][0]["args"] == {"to": "x@example.com"}
