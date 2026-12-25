"""Tool execution: service tool loop for LLM-driven tool invocations."""

from __future__ import annotations


from dataclasses import dataclass, field
from typing import Any

from langchain_core.messages import ToolMessage
from pydantic import ValidationError

from threetears.interfaces.message_text import message_text
from threetears.observe import contain, get_logger, traced

__all__ = [
    "ToolExecutionResult",
    "ToolExecutor",
]

log = get_logger(__name__)


def _refused_by_its_input_schema(tool: Any, exc: ValidationError) -> bool:
    """whether ``exc`` is the tool's input model refusing the call's arguments, before the tool's body ran.

    LangChain validates a call against the tool's ``args_schema`` before the body runs and raises the
    ``ValidationError`` as it is; one the body raises comes through the same ``except``. The input model's refusal
    is titled with the model's name, so a ``ValidationError`` of the tool's own ``args_schema`` is the refusal.

    :param tool: the LangChain tool that was called
    :ptype tool: Any
    :param exc: what the call raised
    :ptype exc: ValidationError
    :return: whether the call was refused by the tool's input model
    :rtype: bool
    """
    schema = getattr(tool, "args_schema", None)
    return isinstance(schema, type) and exc.title == schema.__name__


@dataclass
class ToolExecutionResult:
    """Result of a tool execution loop."""

    output: str
    rounds_used: int
    tool_calls_made: list[dict[str, Any]] = field(default_factory=list)
    error: str | None = None


class ToolExecutor:
    """Reusable service tool loop for tool-LLM invocations.

    Repeatedly invokes a chat model, executing any tool calls it returns,
    until the model produces a text response or ``max_rounds`` is exhausted.
    """

    def __init__(self, max_rounds: int = 3) -> None:
        self._max_rounds = max_rounds

    @traced()
    async def invoke_with_tools(
        self,
        chat_model: Any,
        messages: list[Any],
        service_tools: list[Any],
    ) -> ToolExecutionResult:
        """Invoke a chat model with service tool support.

        Parameters
        ----------
        chat_model:
            A LangChain-compatible chat model (must support ``ainvoke``).
        messages:
            The message list to send (will be mutated in-place with tool
            messages as the loop progresses).
        service_tools:
            LangChain ``BaseTool`` instances available for the model to call.
        """
        tool_map = {t.name: t for t in service_tools}
        all_tool_calls: list[dict[str, Any]] = []

        for round_num in range(1, self._max_rounds + 1):
            response = await chat_model.ainvoke(messages)
            tool_calls = getattr(response, "tool_calls", []) or []

            if not tool_calls:
                return ToolExecutionResult(
                    output=message_text(response),
                    rounds_used=round_num,
                    tool_calls_made=all_tool_calls,
                )

            # Append the AI message (with tool_calls) to the conversation
            messages.append(response)

            for tc in tool_calls:
                tc_name = tc.get("name", "")
                tc_args = tc.get("args", {})
                tc_id = tc.get("id", "")

                all_tool_calls.append({"name": tc_name, "args": tc_args})

                tool = tool_map.get(tc_name)
                if tool is None:
                    log.warning(
                        "Tool not found during execution",
                        extra={"extra_data": {"tool_name": tc_name}},
                    )
                    messages.append(
                        ToolMessage(
                            content=f"Error: tool not found: {tc_name}",
                            tool_call_id=tc_id,
                        )
                    )
                    continue

                # Invoke with the whole tool call rather than just its args, so
                # LangChain builds the ToolMessage itself and a tool registered
                # ``response_format="content_and_artifact"`` keeps its artifact.
                # Passing ``tc_args`` returned the raw ``(content, artifact)``
                # tuple, and ``str()`` of that flattened the structure into
                # prose -- which is this executor's actual path for
                # ``page_finder``, so the structure never reached its caller
                # (§4.7). The in-process ``langchain_adapter`` already invokes
                # this way; this matches it.
                try:
                    invoked = await tool.ainvoke({"name": tc_name, "args": tc_args, "id": tc_id, "type": "tool_call"})
                except ValidationError as exc:
                    if not _refused_by_its_input_schema(tool, exc):
                        contain(
                            exc,
                            log=log,
                            what="Tool execution failed",
                            extra={"tool_name": tc_name, "error": str(exc)},
                            level="error",
                        )
                    else:
                        # a model's call its tool's schema refuses is the model's mistake, answered to the model;
                        # nothing failed for an operator to act on, so it stays off the error level
                        log.info(
                            "Tool call refused by its input schema",
                            extra={"extra_data": {"tool_name": tc_name, "error": str(exc)}},
                        )
                    messages.append(ToolMessage(content=f"Error executing {tc_name}: {exc}", tool_call_id=tc_id))
                    continue
                except Exception as exc:
                    contain(
                        exc,
                        log=log,
                        what="Tool execution failed",
                        extra={"tool_name": tc_name, "error": str(exc)},
                        level="error",
                    )
                    messages.append(ToolMessage(content=f"Error executing {tc_name}: {exc}", tool_call_id=tc_id))
                    continue

                # A tool that answers with a ToolMessage is appended as it is,
                # artifact included. Anything else is a plain value and becomes
                # the content, exactly as before.
                if isinstance(invoked, ToolMessage):
                    messages.append(invoked)
                else:
                    messages.append(ToolMessage(content=str(invoked), tool_call_id=tc_id))

        # Max rounds exhausted — do one final invocation to get text
        response = await chat_model.ainvoke(messages)
        return ToolExecutionResult(
            output=message_text(response),
            rounds_used=self._max_rounds,
            tool_calls_made=all_tool_calls,
            error="max rounds exhausted" if all_tool_calls else None,
        )
