"""A run cancelled while its tool runs leaves the thread answerable: close_unanswered writes the missing results."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.tools import tool
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, MessagesState, StateGraph
from langgraph.prebuilt import ToolNode
from langgraph.types import interrupt

from threetears.langgraph.stopped import close_unanswered

#: what a closed call's result says: the text close_unanswered is handed
_CLOSED = "closed by the test"

started = asyncio.Event()


@tool
async def slow(n: int) -> str:
    """a tool that takes a while"""
    started.set()
    await asyncio.sleep(30)
    return f"done {n}"


@tool
def ask(question: str) -> str:
    """a tool that pauses for a person"""
    return str(interrupt({"question": question}))


def _graph(calls: list[dict[str, Any]]) -> Any:
    def model(state: MessagesState) -> dict[str, Any]:
        last = state["messages"][-1]
        if isinstance(last, HumanMessage) and last.content == "go":
            return {"messages": [AIMessage(content="", tool_calls=calls)]}
        return {"messages": [AIMessage(content=f"answered after {len(state['messages'])} messages")]}

    def route(state: MessagesState) -> str:
        last = state["messages"][-1]
        return "tools" if isinstance(last, AIMessage) and last.tool_calls else END

    g = StateGraph(MessagesState)
    g.add_node("model", model)
    g.add_node("tools", ToolNode([slow, ask]))
    g.add_edge(START, "model")
    g.add_conditional_edges("model", route, ["tools", END])
    g.add_edge("tools", "model")
    return g.compile(checkpointer=InMemorySaver())


def _check_complete(messages: list[Any]) -> None:
    """every tool call answered before the next model message: what a provider requires"""
    for i, m in enumerate(messages):
        if isinstance(m, AIMessage) and m.tool_calls:
            after = {x.tool_call_id for x in messages[i + 1 :] if isinstance(x, ToolMessage)}
            assert {c["id"] for c in m.tool_calls} <= after


async def test_a_run_cancelled_mid_tool_is_closed_and_the_thread_carries_on() -> None:
    started.clear()
    calls = [{"id": "c1", "name": "slow", "args": {"n": 1}}, {"id": "c2", "name": "slow", "args": {"n": 2}}]
    graph, config = _graph(calls), {"configurable": {"thread_id": "t1"}}
    run = asyncio.create_task(graph.ainvoke({"messages": [HumanMessage("go")]}, config))
    await asyncio.wait_for(started.wait(), 5)
    run.cancel()
    with pytest.raises(asyncio.CancelledError):
        await run
    assert await close_unanswered(graph, config, text=_CLOSED) == 2
    closed = (await graph.aget_state(config)).values["messages"]
    assert [(m.tool_call_id, m.content) for m in closed if isinstance(m, ToolMessage)] == [
        ("c1", _CLOSED),
        ("c2", _CLOSED),
    ]
    assert all(m.status == "error" for m in closed if isinstance(m, ToolMessage))

    out = await graph.ainvoke({"messages": [HumanMessage("and now?")]}, config)
    _check_complete(out["messages"])
    assert out["messages"][-1].content.startswith("answered after")
    assert await close_unanswered(graph, config) == 0  # nothing left to close


async def test_a_thread_paused_for_a_person_is_left_as_it_is() -> None:
    graph, config = (
        _graph([{"id": "q1", "name": "ask", "args": {"question": "which?"}}]),
        {"configurable": {"thread_id": "t2"}},
    )
    await graph.ainvoke({"messages": [HumanMessage("go")]}, config)
    assert (await graph.aget_state(config)).interrupts
    assert await close_unanswered(graph, config) == 0
    assert (await graph.aget_state(config)).interrupts


async def test_a_finished_thread_has_nothing_to_close() -> None:
    graph, config = _graph([]), {"configurable": {"thread_id": "t3"}}
    await graph.ainvoke({"messages": [HumanMessage("hello")]}, config)
    assert await close_unanswered(graph, config) == 0


async def test_only_the_last_model_message_counts() -> None:
    graph, config = _graph([]), {"configurable": {"thread_id": "t4"}}
    await graph.aupdate_state(
        config,
        {
            "messages": [
                HumanMessage("a"),
                AIMessage(content="", tool_calls=[{"id": "x", "name": "slow", "args": {}}]),
                ToolMessage(content="ok", tool_call_id="x"),
                AIMessage(
                    content="",
                    tool_calls=[{"id": "y", "name": "slow", "args": {}}, {"id": "z", "name": "slow", "args": {}}],
                ),
                ToolMessage(content="ok", tool_call_id="y"),
            ]
        },
    )
    assert await close_unanswered(graph, config, text=_CLOSED) == 1
    closed = (await graph.aget_state(config)).values["messages"]
    assert [(m.tool_call_id, m.content) for m in closed if isinstance(m, ToolMessage)][-1] == ("z", _CLOSED)


async def test_a_thread_of_one_person_message_has_nothing_to_close() -> None:
    graph, config = _graph([]), {"configurable": {"thread_id": "t5"}}
    await graph.aupdate_state(config, {"messages": [HumanMessage("only")]})
    assert await close_unanswered(graph, config) == 0
