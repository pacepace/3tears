"""A stand-in chat model that says one fixed text, for a middleware's own reply, and what a failed call logs.

A middleware that ends a turn with text of its own (the tool-loop budget's fallback, the written-call
middleware's capped reply) runs that text through the model chain as this model, in place of the agent's:
the text then streams to a token stream and lands in the history like any answer, rather than appearing
only in the saved thread. When such a call (or the budget's retry) fails, :func:`model_call_failure` gives
what the containing middleware logs in place of the provider's own exception.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator, Sequence
from typing import Any

from langchain_core.callbacks import AsyncCallbackManagerForLLMRun, CallbackManagerForLLMRun
from langchain_core.language_models import BaseChatModel, LanguageModelInput
from langchain_core.messages import AIMessage, AIMessageChunk, BaseMessage
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult
from langchain_core.runnables import Runnable

__all__ = ["ModelCallFailedError", "SaidTextChatModel", "model_call_failure"]


class ModelCallFailedError(Exception):
    """What the log records in place of a failed stand-in or retry call's own exception.

    A provider's error message and traceback can echo the prompt, so neither is logged: this
    carries only the original exception's class name (and its HTTP status, when the provider
    types one), has no traceback and no cause, and is what :func:`threetears.observe.contain`
    logs and counts.
    """


def model_call_failure(exc: Exception) -> tuple[ModelCallFailedError, dict[str, object]]:
    """What a middleware logs for a model call it survives: a text-free stand-in for ``exc``, and its fields.

    :param exc: the provider call's exception
    :ptype exc: Exception
    :return: the stand-in (never raised; hand it to ``contain``) and ``error_type`` / ``status_code`` fields
    :rtype: tuple[ModelCallFailedError, dict[str, object]]
    """
    status = getattr(exc, "status_code", None)
    status = status if isinstance(status, int) and not isinstance(status, bool) else None
    fields: dict[str, object] = {"error_type": type(exc).__name__}
    if status is None:
        return ModelCallFailedError(type(exc).__name__), fields
    fields["status_code"] = status
    return ModelCallFailedError(f"{type(exc).__name__} (status {status})"), fields


class SaidTextChatModel(BaseChatModel):
    """A stand-in model that says one fixed text, so a middleware's reply runs the model chain and streams.

    :ivar text: what it says, whatever it is asked
    """

    text: str

    @property
    def _llm_type(self) -> str:
        return "said-text"

    def bind_tools(self, tools: Sequence[Any], **kwargs: Any) -> Runnable[LanguageModelInput, AIMessage]:
        """Accept the agent's tools and ignore them: this model only ever says its text.

        :param tools: the tools
        :ptype tools: Sequence[Any]
        :return: this model
        :rtype: Runnable[LanguageModelInput, AIMessage]
        """
        return self

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: CallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content=self.text))])

    def _stream(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: CallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> Iterator[ChatGenerationChunk]:
        yield ChatGenerationChunk(message=AIMessageChunk(content=self.text))

    async def _astream(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: AsyncCallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> AsyncIterator[ChatGenerationChunk]:
        yield ChatGenerationChunk(message=AIMessageChunk(content=self.text))
