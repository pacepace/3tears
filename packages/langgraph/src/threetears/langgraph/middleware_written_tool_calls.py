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
  leaves is valid for the checkpointer and for any later turn. The rejected reply and the request
  are both marked (:func:`~threetears.langgraph.mark_correction`), so a host rendering the thread
  to the person leaves them out (:func:`~threetears.langgraph.without_corrections`) while the
  model still reads them. With ``last_try_tool_choice`` set,
  the last allowed retry is made with that ``tool_choice`` (``"any"`` on Anthropic, ``"required"``
  on OpenAI-style providers; the Claude subscription route ignores it).
- **The cap** (``wrap_model_call``). A reply still written on the last allowed try keeps only its
  prose, so markup is never the answer; with no prose left it says ``fallback_text``. Logged at
  WARNING. Whatever the capped reply adds to what already streamed runs through the model chain as
  a one-message stand-in model (the tool-loop budget's mechanism), so it streams and the streamed
  text, a stream's end content and the saved reply agree.

A reply whose unrunnable markup the model already cut (``drop_unpromoted_written_calls``) says so
in ``response_metadata`` (:data:`~threetears.models.written_tool_calls.WRITTEN_CALLS_DROPPED`, the
names of the cut calls), with or without prose left. It is handled as a written call that cannot
run: corrective rounds, then at the cap its prose followed by ``fallback_text`` (``fallback_text``
alone when no prose is left), because prose such as "Sure." promises an action that never came.

``wrap_model_call`` records which tools the step offered (and sets the last try's tool choice),
calls the model once, as the step would, and on the last try caps a reply that still cannot run.
The record and the count of corrections in a row live in a private agent-state field
(``written_tool_calls``), reset when an invocation starts, so one instance serves every thread and
a checkpoint carries it.

**Order.** ``after_model`` hooks run last-listed first. List this middleware after any middleware
whose ``after_model`` reads the reply's tool calls -- ``HumanInTheLoopMiddleware`` above all -- so
they see a promoted call as the call it is.

**Streaming.** The markup of the reply this hook replaces has already streamed by the time
``after_model`` runs. What the cap adds streams after it, measured against what the step's own model
run streamed, so with ``astream_events`` (``on_chat_model_stream``) the tokens sum to the saved reply. One
limit: LangGraph's ``stream_mode="messages"`` sends a model run that did not stream as one whole message
when it ends, which ``astream_events`` carries as no token; on a model that never streams, the cap then
streams the whole capped reply there too, so ``messages`` mode shows its prose twice. A model that streams
shows it once in both modes. For a model from :func:`threetears.models.create_chat_model`, also pass
``recover_written_tool_calls=True`` there: the model then holds markup off the stream and promotes
in its own output, and this middleware handles what is left (a call to a tool that was not offered,
or a model from elsewhere).

Needs the ``models`` extra (``3tears-langgraph[models]``); ``threetears.langgraph`` does not import it.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from contextvars import ContextVar
from types import MappingProxyType
from typing import Annotated, Any, Final, NotRequired, cast
from uuid import UUID

from langchain.agents.middleware import AgentMiddleware, ModelRequest, ModelResponse, hook_config
from langchain.agents.middleware.types import AgentState, ExtendedModelResponse, PrivateStateAttr
from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, GenerationChunk, LLMResult
from langchain_core.tracers.context import register_configure_hook
from langgraph.errors import GraphBubbleUp
from langgraph.runtime import Runtime
from langgraph.types import Command

from threetears.langgraph._said_text import SaidTextChatModel, model_call_failure
from threetears.langgraph.corrections import mark_correction
from threetears.models.written_tool_calls import (
    WRITTEN_CALLS_DROPPED,
    bound_tool_names,
    has_written_tool_call,
    match_bound_tool_name,
    parse_written_tool_calls,
    promote_written_tool_calls,
    resolved_written_calls,
    strip_written_tool_calls,
)
from threetears.observe import contain, get_logger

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

#: What the log says when the stand-in that streams the capped reply fails.
_STAND_IN_FAILED: Final = "the written-call cap's stand-in call failed; the capped reply is saved unstreamed"


class _Heard(BaseCallbackHandler):
    """What each model run inside one model step streamed, and the message each ended on. One per model call.

    Another middleware's own model call inside the step (a summary, say) streams too, so the text is kept per
    run, and :meth:`said` answers for the run that wrote the step's reply.
    """

    run_inline = True

    def __init__(self) -> None:
        """start with nothing heard."""
        super().__init__()
        self.texts: Mapping[UUID, str] = MappingProxyType({})
        self.ended: Mapping[UUID, str | None] = MappingProxyType({})

    def on_llm_new_token(
        self,
        token: str | list[str | dict[str, Any]],
        *,
        chunk: GenerationChunk | ChatGenerationChunk | None = None,
        run_id: UUID,
        **kwargs: Any,
    ) -> None:
        """record one streamed token's text against its run.

        :param token: the token: text, or content blocks (Anthropic with tools, the Responses API)
        :ptype token: str | list[str | dict[str, Any]]
        :param chunk: the chunk the token came in, whose message's ``.text`` reads text from either form
        :ptype chunk: GenerationChunk | ChatGenerationChunk | None
        :param run_id: the model run
        :ptype run_id: UUID
        :param kwargs: the callback's other arguments
        :ptype kwargs: Any
        """
        text: str = ""
        if isinstance(chunk, ChatGenerationChunk):
            text = str(chunk.message.text)
        elif isinstance(token, str):
            text = token
        if text:
            self.texts = MappingProxyType({**self.texts, run_id: self.texts.get(run_id, "") + text})

    def on_llm_end(self, response: LLMResult, *, run_id: UUID, **kwargs: Any) -> None:
        """record the message a run ended on.

        :param response: the run's result
        :ptype response: LLMResult
        :param run_id: the model run
        :ptype run_id: UUID
        :param kwargs: the callback's other arguments
        :ptype kwargs: Any
        """
        ids = [g.message.id for gens in response.generations for g in gens if isinstance(g, ChatGeneration)]
        self.ended = MappingProxyType({**self.ended, run_id: ids[0] if ids else None})

    def said(self, reply: AIMessage) -> str | None:
        """What streamed of the run that wrote ``reply``; ``None`` when that run cannot be told apart.

        :param reply: the step's reply
        :ptype reply: AIMessage
        :return: the streamed text (empty when the run did not stream), or ``None``
        :rtype: str | None
        """
        runs = [run for run, ended_on in self.ended.items() if reply.id is not None and ended_on == reply.id]
        if not runs and len(self.ended) == 1:
            runs = list(self.ended)
        return self.texts.get(runs[0], "") if len(runs) == 1 else None


#: while set, every run started in this context reports its tokens to the handler it holds
_HEARD: ContextVar[_Heard | None] = ContextVar("threetears_written_tool_calls_heard", default=None)
register_configure_hook(_HEARD, inheritable=True)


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
    def _recorded(
        response: ModelResponse, request: ModelRequest, corrections: int, *, capped: bool
    ) -> ExtendedModelResponse:
        """``response`` with the tools this step offered recorded for ``after_model``.

        :param response: the model step's response
        :ptype response: ModelResponse
        :param request: the request the step ran
        :ptype request: ModelRequest
        :param corrections: the corrections so far, carried unchanged
        :ptype corrections: int
        :param capped: whether this step capped its reply, which ``after_model`` then leaves alone
        :ptype capped: bool
        :return: the response with the record as its command
        :rtype: ExtendedModelResponse
        """
        record = {"offered": bound_tool_names(request.tools), "corrections": corrections, "capped": capped}
        return ExtendedModelResponse(model_response=response, command=Command(update={_STATE_KEY: record}))

    def _capped_text(self, reply: AIMessage, written: list[str], not_offered: list[str]) -> str:
        """The text a reply still written after the last correction ends the turn with; logged at WARNING.

        :param reply: the reply
        :ptype reply: AIMessage
        :param written: the names its calls were written under
        :ptype written: list[str]
        :param not_offered: those that name no offered tool
        :ptype not_offered: list[str]
        :return: its prose, then ``fallback_text`` when its cut calls promised an action; ``fallback_text``
            alone when no prose is left
        :rtype: str
        """
        # a reply the model cut is already its prose, exactly as it streamed; any other is cut here
        cut = WRITTEN_CALLS_DROPPED in reply.response_metadata
        prose = reply.text.rstrip() if cut else strip_written_tool_calls(reply.text)
        log.warning(
            "the model still wrote a tool call that cannot run after %d corrections; its reply keeps only its prose",
            self.max_corrections,
            extra={"extra_data": {"prose_left": bool(prose.strip()), "written": written, "not_offered": not_offered}},
        )
        if not prose.strip():
            return self.fallback_text
        # a cut call promised an action, so the fallback follows the prose that was shown
        return f"{prose}\n\n{self.fallback_text}" if cut else prose

    def _cap(
        self, response: ModelResponse, request: ModelRequest, corrections: int, heard: _Heard
    ) -> tuple[ModelResponse, ModelRequest | None]:
        """On the last try, ``response`` with a reply that still cannot run capped; and the stand-in to stream.

        :param response: the model step's response
        :ptype response: ModelResponse
        :param request: the request the step ran
        :ptype request: ModelRequest
        :param corrections: the corrections so far
        :ptype corrections: int
        :param heard: what the step streamed
        :ptype heard: _Heard
        :return: the response (capped, or as it was) and the stand-in request that streams what the capped
            reply adds to what already streamed, or ``None`` when nothing is capped or nothing is added
        :rtype: tuple[ModelResponse, ModelRequest | None]
        """
        if corrections < self.max_corrections:
            return response, None
        reply = next((m for m in reversed(response.result) if isinstance(m, AIMessage)), None)
        unrunnable = _unrunnable(reply, bound_tool_names(request.tools)) if reply is not None else None
        if reply is None or unrunnable is None:
            return response, None
        text = self._capped_text(reply, *unrunnable)
        capped = reply.model_copy(update={"content": text})
        result = [capped if m is reply else m for m in response.result]
        response = ModelResponse(result=result, structured_response=response.structured_response)
        added = _unsaid(text, heard.said(reply))
        stand_in = request.override(model=SaidTextChatModel(text=added), tool_choice=None) if added else None
        return response, stand_in

    def wrap_model_call(
        self, request: ModelRequest, handler: Callable[[ModelRequest], ModelResponse]
    ) -> ExtendedModelResponse:
        """Run the model step once, recording which tools it offered; on the last try, cap a reply that cannot run.

        :param request: the model request
        :ptype request: ModelRequest
        :param handler: runs a request through the rest of the chain and the model
        :ptype handler: Callable[[ModelRequest], ModelResponse]
        :return: the step's response, with the record as its command
        :rtype: ExtendedModelResponse
        """
        to_run, corrections = self._prepared(request)
        heard = _Heard()
        listening = _HEARD.set(heard)
        try:
            response = handler(to_run)
        finally:
            _HEARD.reset(listening)
        capped, stand_in = self._cap(response, to_run, corrections, heard)
        if stand_in is not None:
            try:
                handler(stand_in)
            except GraphBubbleUp:
                raise
            except Exception as exc:
                # the capped reply is already built; it is saved, unstreamed
                failure, fields = model_call_failure(exc)
                contain(failure, log=log, what=_STAND_IN_FAILED, extra={"call": "cap", **fields})
        return self._recorded(capped, to_run, corrections, capped=capped is not response)

    async def awrap_model_call(
        self, request: ModelRequest, handler: Callable[[ModelRequest], Awaitable[ModelResponse]]
    ) -> ExtendedModelResponse:
        """Run the model step once, recording which tools it offered; on the last try, cap a reply that cannot run.

        :param request: the model request
        :ptype request: ModelRequest
        :param handler: runs a request through the rest of the chain and the model
        :ptype handler: Callable[[ModelRequest], Awaitable[ModelResponse]]
        :return: the step's response, with the record as its command
        :rtype: ExtendedModelResponse
        """
        to_run, corrections = self._prepared(request)
        heard = _Heard()
        listening = _HEARD.set(heard)
        try:
            response = await handler(to_run)
        finally:
            _HEARD.reset(listening)
        capped, stand_in = self._cap(response, to_run, corrections, heard)
        if stand_in is not None:
            try:
                await handler(stand_in)
            except GraphBubbleUp:
                raise
            except Exception as exc:
                # the capped reply is already built; it is saved, unstreamed
                failure, fields = model_call_failure(exc)
                contain(failure, log=log, what=_STAND_IN_FAILED, extra={"call": "cap", **fields})
        return self._recorded(capped, to_run, corrections, capped=capped is not response)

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
        if record.get("capped") or not isinstance(reply, AIMessage) or not _written(reply, offered):
            return settled if corrections else None

        promoted = reply.model_copy()
        if promote_written_tool_calls(promoted, offered):
            return {"messages": [promoted], **settled}

        written, not_offered = _names(reply, offered)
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
            # both marked, so a host rendering the thread can leave out the rejected reply and the request that
            # answers it (threetears.langgraph.without_corrections); the reply keeps its id, so it is swapped in place
            return {
                "messages": [mark_correction(reply), mark_correction(HumanMessage(content=self.corrective_text))],
                "jump_to": "model",
                _STATE_KEY: {"offered": offered, "corrections": corrections + 1},
            }

        # the step was capped in wrap_model_call unless another middleware changed the reply since
        text = self._capped_text(reply, written, not_offered)
        return {"messages": [reply.model_copy(update={"content": text})], **settled}


def _unsaid(text: str, said: str | None) -> str:
    """What of the capped ``text`` the live stream has not shown, given what the step's own run streamed.

    Compared as the stripper reads the stream, not only by raw prefix: the stream's markup, a leading line
    break or a run of blank lines it kept are no reason to say the capped text again or to say nothing.

    :param text: the capped reply's text
    :ptype text: str
    :param said: what the run that wrote the reply streamed, or ``None`` when that run cannot be told apart
    :ptype said: str | None
    :return: the rest to stream; empty when nothing is owed or it cannot be told what was shown
    :rtype: str
    """
    if said is None:
        return ""
    if text.startswith(said):
        return text[len(said) :]
    shown = strip_written_tool_calls(said)
    return text[len(shown) :] if text.startswith(shown) else ""


def _written(reply: AIMessage, offered: list[str]) -> bool:
    """Whether ``reply`` wrote a call instead of making one, with tools offered to make it with.

    :param reply: the model's reply
    :ptype reply: AIMessage
    :param offered: the tools the step offered
    :ptype offered: list[str]
    :return: whether it did
    :rtype: bool
    """
    if reply.tool_calls or not offered:
        return False
    # a reply whose unrunnable calls the model cut names them; it was a call that did not run
    return WRITTEN_CALLS_DROPPED in reply.response_metadata or has_written_tool_call(reply.text)


def _names(reply: AIMessage, offered: list[str]) -> tuple[list[str], list[str]]:
    """The names ``reply``'s calls were written under, and those naming no offered tool.

    :param reply: the model's reply
    :ptype reply: AIMessage
    :param offered: the tools the step offered
    :ptype offered: list[str]
    :return: ``(written, not offered)``
    :rtype: tuple[list[str], list[str]]
    """
    dropped = reply.response_metadata.get(WRITTEN_CALLS_DROPPED) or []
    written = [call["name"] for call in parse_written_tool_calls(reply.text)] or [str(name) for name in dropped]
    return written, [name for name in written if match_bound_tool_name(name, offered) is None]


def _unrunnable(reply: AIMessage, offered: list[str]) -> tuple[list[str], list[str]] | None:
    """``reply``'s written and not-offered names when it wrote calls that cannot run; ``None`` otherwise.

    :param reply: the model's reply
    :ptype reply: AIMessage
    :param offered: the tools the step offered
    :ptype offered: list[str]
    :return: the names, or ``None`` when it wrote no call or its calls are promoted
    :rtype: tuple[list[str], list[str]] | None
    """
    if not _written(reply, offered) or resolved_written_calls(reply.text, offered) is not None:
        return None
    return _names(reply, offered)
