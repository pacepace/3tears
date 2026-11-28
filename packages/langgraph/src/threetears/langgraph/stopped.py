"""
A turn stopped part way through: close the tool calls it left unanswered.

Cancelling a graph's run (a person pressing Stop) can land after the model asked for tools and before
their results were written. The thread's saved state then ends on an ``AIMessage`` whose tool calls have
no ``ToolMessage``, and the next model call on that thread is refused by providers that require every
tool call to be answered (Anthropic: a ``tool_use`` with no ``tool_result``). :func:`close_unanswered`
writes a result for each of them, saying the turn was stopped, so the thread carries on with the next
message as if those tools had failed.

    await close_unanswered(graph, config)            # after the cancelled run has unwound
"""

from __future__ import annotations

from typing import Any, Final

from langchain_core.messages import AIMessage, BaseMessage, ToolMessage

from threetears.observe import get_logger

__all__ = ["STOPPED_TEXT", "close_unanswered", "unanswered_calls"]

log = get_logger(__name__)

#: what a stopped tool call is answered with, unless the caller says otherwise
STOPPED_TEXT: Final = "Not run: the turn was stopped before this tool call finished."


def unanswered_calls(messages: list[BaseMessage]) -> list[dict[str, Any]]:
    """
    the tool calls of the last ``AIMessage`` that no later ``ToolMessage`` answers, in the order asked.

    :param messages: a thread's messages, oldest first
    :ptype messages: list[BaseMessage]
    :return: the unanswered calls (each ``{"id", "name", "args"}``), or none
    :rtype: list[dict[str, Any]]
    """
    last = next((i for i in range(len(messages) - 1, -1, -1) if isinstance(messages[i], AIMessage)), None)
    if last is None:
        return []
    ai = messages[last]
    assert isinstance(ai, AIMessage)
    answered = {m.tool_call_id for m in messages[last + 1 :] if isinstance(m, ToolMessage)}
    return [dict(call) for call in ai.tool_calls or [] if call.get("id") and call["id"] not in answered]


async def close_unanswered(graph: Any, config: dict[str, Any], *, text: str = STOPPED_TEXT) -> int:
    """
    answer every tool call the thread's last model message left unanswered, with ``text`` as an error.

    the results are written as an update to the thread's state (``aupdate_state``), so the next run on the
    thread sees a complete exchange. a thread paused on an interrupt is left as it is: it waits for an
    answer, not a stop.

    :param graph: the compiled graph the thread runs on
    :ptype graph: Any
    :param config: the thread's config (its ``thread_id``)
    :ptype config: dict[str, Any]
    :param text: what each closed call is answered with
    :ptype text: str
    :return: how many calls were closed
    :rtype: int
    """
    state = await graph.aget_state(config)
    if getattr(state, "interrupts", None):
        return 0
    values = getattr(state, "values", None) or {}
    calls = unanswered_calls(list(values.get("messages", []) or []))
    if not calls:
        return 0
    results = [
        ToolMessage(content=text, tool_call_id=call["id"], name=call.get("name"), status="error") for call in calls
    ]
    await graph.aupdate_state(config, {"messages": results})
    log.info(
        "a stopped turn's unanswered tool calls were closed",
        extra={"extra_data": {"calls": [c.get("name") for c in calls]}},
    )
    return len(results)
