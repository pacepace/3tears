"""Tool calls a model wrote as text, run or asked for again, for ``langchain.agents.create_agent``.

A model sometimes writes a tool call out as markup in its reply (``<invoke name="look_up">...``,
``<function=look_up>``, ``<tool_call>{...}``) instead of making it. The reply has no ``tool_calls``,
so ``create_agent`` ends the turn on it, the person reads the markup, and nothing ran.
:class:`WrittenToolCallMiddleware` handles it with the agent's own hooks, after each model step:

- **Promotion** (``after_model``). When the reply made no call of its own and every call written
  in it names a tool the model was offered on that step, the reply is replaced (same message id,
  so the ``messages`` reducer swaps it) by one whose ``tool_calls`` are those calls and whose text
  is the prose around the markup. The agent then routes to its tools as for any call. The parsing
  and name matching are :mod:`threetears.models.written_tool_calls`'.
- **A corrective round** (``after_model``, jumping back to the model). When markup is there but
  does not resolve to offered tools (a tool that was not offered, a block too broken to read), a
  ``HumanMessage`` saying so (``corrective_text``) is appended and the hook jumps to ``model``, at
  most ``max_corrections`` times in a row. The written reply has no tool calls, so the history it
  leaves is valid for the checkpointer and for any later turn. With ``last_try_tool_choice`` set,
  the last allowed retry is made with that ``tool_choice`` (``"any"`` on Anthropic, ``"required"``
  on OpenAI-style providers; the Claude subscription route ignores it).
- **The cap.** A reply still written after the last correction keeps only its prose, so markup is
  never the answer; with no prose left it says ``fallback_text``. Logged at WARNING.

A reply whose unrunnable markup the model already cut (``drop_unpromoted_written_calls``) says so
in ``response_metadata`` (:data:`~threetears.models.written_tool_calls.WRITTEN_CALLS_DROPPED`, the
names of the cut calls), with or without prose left. It is handled as a written call that cannot
run: corrective rounds, then at the cap its prose followed by ``fallback_text`` (``fallback_text``
alone when no prose is left), because prose such as "Sure." promises an action that never came.

``wrap_model_call`` only records which tools the step offered (and sets the last try's tool
choice); it calls the model once, as the step would. The record and the count of corrections in a
row live in a private agent-state field (``written_tool_calls``), reset when an invocation
starts, so one instance serves every thread and a checkpoint carries it.

**Order.** ``after_model`` hooks run last-listed first. List this middleware after any middleware
whose ``after_model`` reads the reply's tool calls -- ``HumanInTheLoopMiddleware`` above all -- so
they see a promoted call as the call it is.

**Streaming.** The markup of the reply this hook replaces has already streamed by the time
``after_model`` runs. For a model from :func:`threetears.models.create_chat_model`, also pass
``recover_written_tool_calls=True`` there: the model then holds markup off the stream and promotes
in its own output, and this middleware handles what is left (a call to a tool that was not offered,
or a model from elsewhere).

Needs the ``models`` extra (``3tears-langgraph[models]``); ``threetears.langgraph`` does not import it.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Annotated, Any, Final, NotRequired, cast

from langchain.agents.middleware import AgentMiddleware, ModelRequest, ModelResponse, hook_config
from langchain.agents.middleware.types import AgentState, ExtendedModelResponse, PrivateStateAttr
from langchain_core.messages import AIMessage, HumanMessage
from langgraph.runtime import Runtime
from langgraph.types import Command

from threetears.models.written_tool_calls import (
    WRITTEN_CALLS_DROPPED,
    bound_tool_names,
    has_written_tool_call,
    match_bound_tool_name,
    parse_written_tool_calls,
    promote_written_tool_calls,
    strip_written_tool_calls,
)
from threetears.observe import get_logger

__all__ = ["WrittenToolCallMiddleware"]

log = get_logger(__name__)

#: Corrective rounds in a row before the reply is kept as prose.
_DEFAULT_CORRECTIONS = 2

#: What the model is told when it wrote a call that did not run.
_DEFAULT_CORRECTIVE_TEXT = (
    "No tool ran, though your last reply said one did. Call the tool now, or answer without saying you used one."
)

#: The reply when the last one was nothing but a written call that never ran.
_DEFAULT_FALLBACK_TEXT = "I tried to use a tool and it didn't run, so I have no answer from it. Please ask again."

#: The agent-state key the middleware keeps its record under.
_STATE_KEY: Final = "written_tool_calls"


class _WrittenToolCallState(AgentState[Any]):
    """Agent state with the middleware's private record.

    ``written_tool_calls`` holds ``{"offered": [tool names the last model step was offered],
    "corrections": corrective rounds in a row}``. Private: it is in no input or output schema.
    """

    written_tool_calls: NotRequired[Annotated[dict[str, Any], PrivateStateAttr]]


class WrittenToolCallMiddleware(AgentMiddleware[_WrittenToolCallState, Any, Any]):
    """Runs a tool call the model wrote as text, or asks the model to make it.

    The module docstring has the rules.

    :param max_corrections: corrective rounds in a row before the reply is kept as prose; ``0``
        promotes only
    :ptype max_corrections: int
    :param corrective_text: what the model is told when its written call did not run
    :ptype corrective_text: str
    :param last_try_tool_choice: the ``tool_choice`` for the last allowed retry, or ``None`` to
        leave it as the request has it
    :ptype last_try_tool_choice: str | dict[str, Any] | None
    :param fallback_text: the reply when a capped reply has no prose left; after the prose of a capped
        reply whose cut calls never ran (``WRITTEN_CALLS_DROPPED``)
    :ptype fallback_text: str
    :raises ValueError: when ``max_corrections`` is negative
    """

    state_schema = _WrittenToolCallState

    def __init__(
        self,
        *,
        max_corrections: int = _DEFAULT_CORRECTIONS,
        corrective_text: str = _DEFAULT_CORRECTIVE_TEXT,
        last_try_tool_choice: str | dict[str, Any] | None = None,
        fallback_text: str = _DEFAULT_FALLBACK_TEXT,
    ) -> None:
        """keep the settings."""
        super().__init__()
        if max_corrections < 0:
            raise ValueError(f"max_corrections must be 0 or more, not {max_corrections}")
        self.max_corrections = max_corrections
        self.corrective_text = corrective_text
        self.last_try_tool_choice = last_try_tool_choice
        self.fallback_text = fallback_text

    @property
    def extra_model_calls_per_step(self) -> int:
        """How many more times one model step may run the model: once per correction.

        :func:`~threetears.langgraph.recursion_limit_for` reads it, so a turn's corrective rounds
        stay inside the ``recursion_limit`` it gives.

        :return: ``max_corrections``
        :rtype: int
        """
        return self.max_corrections

    def before_agent(self, state: _WrittenToolCallState, runtime: Runtime[Any]) -> dict[str, Any]:
        """Start an invocation with no corrections counted.

        :param state: the agent state
        :ptype state: _WrittenToolCallState
        :param runtime: the run's runtime
        :ptype runtime: Runtime[Any]
        :return: the reset record
        :rtype: dict[str, Any]
        """
        del state, runtime
        return {_STATE_KEY: {"offered": [], "corrections": 0}}

    def _prepared(self, request: ModelRequest) -> tuple[ModelRequest, int]:
        """The request with the last try's tool choice, when this is the last try; and the count.

        :param request: the model request
        :ptype request: ModelRequest
        :return: ``(request to run, corrections so far)``
        :rtype: tuple[ModelRequest, int]
        """
        record = cast("dict[str, Any]", request.state.get(_STATE_KEY) or {})
        corrections = int(record.get("corrections", 0))
        last_try = corrections > 0 and corrections >= self.max_corrections
        if last_try and self.last_try_tool_choice is not None and request.tools:
            request = request.override(tool_choice=self.last_try_tool_choice)
        return request, corrections

    @staticmethod
    def _recorded(response: ModelResponse, request: ModelRequest, corrections: int) -> ExtendedModelResponse:
        """``response`` with the tools this step offered recorded for ``after_model``.

        :param response: the model step's response
        :ptype response: ModelResponse
        :param request: the request the step ran
        :ptype request: ModelRequest
        :param corrections: the corrections so far, carried unchanged
        :ptype corrections: int
        :return: the response with the record as its command
        :rtype: ExtendedModelResponse
        """
        record = {"offered": bound_tool_names(request.tools), "corrections": corrections}
        return ExtendedModelResponse(model_response=response, command=Command(update={_STATE_KEY: record}))

    def wrap_model_call(
        self, request: ModelRequest, handler: Callable[[ModelRequest], ModelResponse]
    ) -> ExtendedModelResponse:
        """Run the model step once, recording which tools it offered.

        :param request: the model request
        :ptype request: ModelRequest
        :param handler: runs a request through the rest of the chain and the model
        :ptype handler: Callable[[ModelRequest], ModelResponse]
        :return: the step's response, with the record as its command
        :rtype: ExtendedModelResponse
        """
        to_run, corrections = self._prepared(request)
        return self._recorded(handler(to_run), to_run, corrections)

    async def awrap_model_call(
        self, request: ModelRequest, handler: Callable[[ModelRequest], Awaitable[ModelResponse]]
    ) -> ExtendedModelResponse:
        """Run the model step once, recording which tools it offered.

        :param request: the model request
        :ptype request: ModelRequest
        :param handler: runs a request through the rest of the chain and the model
        :ptype handler: Callable[[ModelRequest], Awaitable[ModelResponse]]
        :return: the step's response, with the record as its command
        :rtype: ExtendedModelResponse
        """
        to_run, corrections = self._prepared(request)
        return self._recorded(await handler(to_run), to_run, corrections)

    @hook_config(can_jump_to=["model"])
    def after_model(self, state: _WrittenToolCallState, runtime: Runtime[Any]) -> dict[str, Any] | None:
        """Promote a written call, or ask the model to make it, or keep only the reply's prose.

        :param state: the agent state, the model's reply last
        :ptype state: _WrittenToolCallState
        :param runtime: the run's runtime
        :ptype runtime: Runtime[Any]
        :return: the state update, or ``None`` when the reply needs nothing
        :rtype: dict[str, Any] | None
        """
        del runtime
        messages = state.get("messages") or []
        reply = messages[-1] if messages else None
        record = state.get(_STATE_KEY) or {}
        offered: list[str] = list(record.get("offered") or [])
        corrections = int(record.get("corrections", 0))
        settled = {_STATE_KEY: {"offered": offered, "corrections": 0}}
        if not isinstance(reply, AIMessage) or reply.tool_calls or not offered:
            return settled if corrections else None
        # a reply whose unrunnable calls the model cut names them; it was a call that did not run
        dropped = reply.response_metadata.get(WRITTEN_CALLS_DROPPED)
        if dropped is None and not has_written_tool_call(reply.text):
            return settled if corrections else None

        promoted = reply.model_copy()
        if promote_written_tool_calls(promoted, offered):
            return {"messages": [promoted], **settled}

        written = [call["name"] for call in parse_written_tool_calls(reply.text)] or [str(n) for n in dropped or []]
        not_offered = [name for name in written if match_bound_tool_name(name, offered) is None]
        if corrections < self.max_corrections:
            log.info(
                "the model wrote a tool call that cannot run; asking it again",
                extra={
                    "extra_data": {
                        "correction": corrections + 1,
                        "of": self.max_corrections,
                        "written": written,
                        "not_offered": not_offered,
                    }
                },
            )
            return {
                "messages": [HumanMessage(content=self.corrective_text)],
                "jump_to": "model",
                _STATE_KEY: {"offered": offered, "corrections": corrections + 1},
            }

        prose = strip_written_tool_calls(reply.text)
        # the reply was shown as its prose; a cut call promised an action, so the fallback follows it
        answer = f"{prose}\n\n{self.fallback_text}" if prose and dropped is not None else prose or self.fallback_text
        log.warning(
            "the model still wrote a tool call that cannot run after %d corrections; its reply keeps only its prose",
            self.max_corrections,
            extra={"extra_data": {"prose_left": bool(prose), "written": written, "not_offered": not_offered}},
        )
        return {"messages": [reply.model_copy(update={"content": answer})], **settled}
