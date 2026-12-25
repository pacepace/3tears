"""Tests for ToolExecutor."""

from __future__ import annotations

import logging
from typing import Any, ClassVar
from unittest.mock import AsyncMock, MagicMock

import pytest
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.tools import StructuredTool
from pydantic import BaseModel, Field

from threetears.agent.tools.executor import ToolExecutor
from threetears.tool_contract import ArgumentRule, HoldsArgumentRules, at_least_one_of


def _make_text_response(text: str) -> MagicMock:
    """Create a mock LLM response with text content and no tool calls."""
    resp = MagicMock()
    resp.content = text
    resp.tool_calls = []
    return resp


def _make_tool_call_response(calls: list[dict[str, Any]]) -> MagicMock:
    """Create a mock LLM response with tool calls."""
    resp = MagicMock()
    resp.content = ""
    resp.tool_calls = calls
    return resp


def _make_mock_tool(name: str, return_value: str = "tool result") -> MagicMock:
    """Create a mock LangChain tool."""
    tool = MagicMock()
    tool.name = name
    tool.ainvoke = AsyncMock(return_value=return_value)
    return tool


async def test_invoke_text_response() -> None:
    model = AsyncMock()
    model.ainvoke = AsyncMock(return_value=_make_text_response("Hello!"))
    executor = ToolExecutor(max_rounds=3)
    result = await executor.invoke_with_tools(model, [], [])
    assert result.output == "Hello!"
    assert result.rounds_used == 1
    assert result.tool_calls_made == []
    assert result.error is None


async def test_a_thinking_models_answer_is_its_text_blocks_only() -> None:
    """a model that thinks first answers with a list of blocks: the output is the text, not the thinking."""
    reply = AIMessage(
        content=[
            {"type": "thinking", "thinking": "add them up", "signature": "abc"},
            {"type": "text", "text": "The sum is "},
            {"type": "text", "text": "4."},
        ]
    )
    model = AsyncMock()
    model.ainvoke = AsyncMock(return_value=reply)
    result = await ToolExecutor(max_rounds=3).invoke_with_tools(model, [], [])
    assert result.output == "The sum is 4."


async def test_invoke_with_tool_calls() -> None:
    tool = _make_mock_tool("calculator", "42")
    tc_response = _make_tool_call_response(
        [
            {"name": "calculator", "args": {"expr": "6*7"}, "id": "tc_1"},
        ]
    )
    text_response = _make_text_response("The answer is 42.")

    model = AsyncMock()
    model.ainvoke = AsyncMock(side_effect=[tc_response, text_response])

    executor = ToolExecutor(max_rounds=3)
    result = await executor.invoke_with_tools(model, [], [tool])

    assert result.output == "The answer is 42."
    assert result.rounds_used == 2
    assert len(result.tool_calls_made) == 1
    assert result.tool_calls_made[0]["name"] == "calculator"
    # The whole tool call, not just its args: that is what makes LangChain
    # build the ToolMessage and keep a content_and_artifact tool's artifact
    # (§4.7). This assertion previously pinned the args-only shape, which is
    # the defect -- a test can encode a bug as firmly as the code does.
    tool.ainvoke.assert_awaited_once_with(
        {"name": "calculator", "args": {"expr": "6*7"}, "id": "tc_1", "type": "tool_call"}
    )


async def test_a_tool_message_answer_is_kept_whole_with_its_artifact() -> None:
    """§4.7: the structured artifact survives the executor.

    ``page_finder`` runs through this executor and returns its structure as
    an artifact. Stringifying the invocation result dropped it, so the
    structure never reached the caller -- check 4 fails without this.
    """
    artifact = {"pages": [{"url": "https://example.org/a", "score": 0.9}]}
    tool = _make_mock_tool("page_finder")
    tool.ainvoke = AsyncMock(return_value=ToolMessage(content="found 1 page", tool_call_id="tc_1", artifact=artifact))
    tc_response = _make_tool_call_response([{"name": "page_finder", "args": {"q": "a"}, "id": "tc_1"}])

    model = AsyncMock()
    model.ainvoke = AsyncMock(side_effect=[tc_response, _make_text_response("done")])

    executor = ToolExecutor(max_rounds=3)
    await executor.invoke_with_tools(model, [], [tool])

    appended = model.ainvoke.await_args_list[1].args[0]
    tool_messages = [m for m in appended if isinstance(m, ToolMessage)]
    assert len(tool_messages) == 1
    assert tool_messages[0].artifact == artifact
    assert tool_messages[0].content == "found 1 page"


async def test_a_plain_value_answer_still_becomes_content() -> None:
    """A tool that is not artifact-aware behaves exactly as it did before."""
    tool = _make_mock_tool("calculator", "42")
    tc_response = _make_tool_call_response([{"name": "calculator", "args": {"expr": "6*7"}, "id": "tc_1"}])

    model = AsyncMock()
    model.ainvoke = AsyncMock(side_effect=[tc_response, _make_text_response("done")])

    executor = ToolExecutor(max_rounds=3)
    await executor.invoke_with_tools(model, [], [tool])

    appended = model.ainvoke.await_args_list[1].args[0]
    tool_messages = [m for m in appended if isinstance(m, ToolMessage)]
    assert tool_messages[0].content == "42"
    assert tool_messages[0].artifact is None


async def test_a_raising_tool_still_answers_with_error_text() -> None:
    """The failure path keeps its shape: one ToolMessage, naming the tool."""
    tool = _make_mock_tool("calculator")
    tool.ainvoke = AsyncMock(side_effect=RuntimeError("boom"))
    tc_response = _make_tool_call_response([{"name": "calculator", "args": {}, "id": "tc_1"}])

    model = AsyncMock()
    model.ainvoke = AsyncMock(side_effect=[tc_response, _make_text_response("done")])

    executor = ToolExecutor(max_rounds=3)
    await executor.invoke_with_tools(model, [], [tool])

    appended = model.ainvoke.await_args_list[1].args[0]
    tool_messages = [m for m in appended if isinstance(m, ToolMessage)]
    assert len(tool_messages) == 1
    assert "Error executing calculator" in str(tool_messages[0].content)
    assert "boom" in str(tool_messages[0].content)


async def test_max_rounds_exhausted() -> None:
    tool = _make_mock_tool("search", "result")
    tc_response = _make_tool_call_response(
        [
            {"name": "search", "args": {"q": "test"}, "id": "tc_1"},
        ]
    )
    final_response = _make_text_response("Done after exhaustion.")

    model = AsyncMock()
    # 2 rounds of tool calls, then the final invocation after exhaustion
    model.ainvoke = AsyncMock(side_effect=[tc_response, tc_response, final_response])

    executor = ToolExecutor(max_rounds=2)
    result = await executor.invoke_with_tools(model, [], [tool])

    assert result.output == "Done after exhaustion."
    assert result.rounds_used == 2
    assert len(result.tool_calls_made) == 2
    assert result.error == "max rounds exhausted"


async def test_tool_not_found() -> None:
    tc_response = _make_tool_call_response(
        [
            {"name": "nonexistent", "args": {}, "id": "tc_1"},
        ]
    )
    text_response = _make_text_response("Handled.")

    model = AsyncMock()
    model.ainvoke = AsyncMock(side_effect=[tc_response, text_response])

    executor = ToolExecutor(max_rounds=3)
    result = await executor.invoke_with_tools(model, [], [])

    assert result.rounds_used == 2
    assert result.tool_calls_made[0]["name"] == "nonexistent"


async def test_execution_result_fields() -> None:
    tool = _make_mock_tool("t1", "r1")
    tc_response = _make_tool_call_response(
        [
            {"name": "t1", "args": {"a": 1}, "id": "tc_1"},
            {"name": "t1", "args": {"a": 2}, "id": "tc_2"},
        ]
    )
    text_response = _make_text_response("Final.")

    model = AsyncMock()
    model.ainvoke = AsyncMock(side_effect=[tc_response, text_response])

    executor = ToolExecutor(max_rounds=5)
    result = await executor.invoke_with_tools(model, [], [tool])

    assert result.output == "Final."
    assert result.rounds_used == 2
    assert len(result.tool_calls_made) == 2
    assert result.tool_calls_made[0] == {"name": "t1", "args": {"a": 1}}
    assert result.tool_calls_made[1] == {"name": "t1", "args": {"a": 2}}
    assert result.error is None


class _RenameInput(HoldsArgumentRules, BaseModel):
    """a rename that gives a title or a list, at least one."""

    argument_rules: ClassVar[tuple[ArgumentRule, ...]] = (at_least_one_of("title", "list_name"),)

    title: str | None = Field(default=None, description="A new title.")
    list_name: str | None = Field(default=None, description="A list to move it to.")


class _Stored(BaseModel):
    """a row the tool's body reads back, which may not validate."""

    count: int


def _rename_tool(body: Any) -> StructuredTool:
    """a real LangChain tool over :class:`_RenameInput`, running ``body``."""
    return StructuredTool.from_function(
        coroutine=body, name="rename", description="rename a thing", args_schema=_RenameInput
    )


async def _run_one_call(tool: StructuredTool, args: dict[str, Any]) -> list[ToolMessage]:
    """the tool messages one round of ``args`` leaves for the model."""
    model = AsyncMock()
    model.ainvoke = AsyncMock(
        side_effect=[
            _make_tool_call_response([{"name": tool.name, "args": args, "id": "tc_1"}]),
            _make_text_response("done"),
        ]
    )
    await ToolExecutor(max_rounds=2).invoke_with_tools(model, [], [tool])
    return [m for m in model.ainvoke.await_args_list[1].args[0] if isinstance(m, ToolMessage)]


def _records(caplog: pytest.LogCaptureFixture, message: str) -> list[logging.LogRecord]:
    return [record for record in caplog.records if record.getMessage() == message]


async def test_a_call_its_input_schema_refuses_is_answered_and_logged_below_error(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Flips if a model's call the tool's own input model refuses is logged at ERROR as a failed execution, or is
    not answered to the model with the refusal naming what to give."""
    ran: list[dict[str, Any]] = []

    async def rename(**kwargs: Any) -> str:
        ran.append(kwargs)
        return "renamed"

    with caplog.at_level(logging.DEBUG, logger="threetears"):
        (answer,) = await _run_one_call(_rename_tool(rename), {})
    assert ran == []
    assert "Error executing rename" in str(answer.content)
    assert "Give at least one of title and list_name." in str(answer.content)
    assert not [record for record in caplog.records if record.levelno >= logging.ERROR]
    (refused,) = _records(caplog, "Tool call refused by its input schema")
    assert refused.levelno == logging.INFO


@pytest.mark.parametrize("raised", [RuntimeError("boom"), "validation"])
async def test_a_failure_inside_the_tool_is_logged_at_error(caplog: pytest.LogCaptureFixture, raised: Any) -> None:
    """Flips if a failure in the tool's body, a ValidationError of another model among them, stops being logged at
    ERROR: only the input model's refusal of the call is the model's mistake."""

    async def rename(**kwargs: Any) -> str:
        if raised == "validation":
            _Stored.model_validate({"count": "many"})
        raise raised

    with caplog.at_level(logging.DEBUG, logger="threetears"):
        (answer,) = await _run_one_call(_rename_tool(rename), {"title": "new"})
    assert "Error executing rename" in str(answer.content)
    (failed,) = _records(caplog, "Tool execution failed")
    assert failed.levelno == logging.ERROR
    assert not _records(caplog, "Tool call refused by its input schema")
