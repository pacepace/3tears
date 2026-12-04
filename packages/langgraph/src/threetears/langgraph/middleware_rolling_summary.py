"""Fold older messages into a rolling summary without deleting the conversation's history.

:class:`~threetears.langgraph.SummarizationMiddleware` rewrites the checkpointed ``messages``
channel (``RemoveMessage``) once a message COUNT is crossed. Two consumers each hand-rolled the
other shape, and their persisted cursors disagreed, so this is that shape, once:

- **Non-destructive.** It overrides the model REQUEST for one call and returns no state update: the
  checkpointer keeps every message; only what the model sees is trimmed.
- **Token budget.** When the messages since the last fold exceed ``token_budget``, the newest suffix
  that fits is kept and the rest is folded into the rolling summary (the prior summary included).
- **Folds only at a turn's start.** It folds only on a turn's first model call -- when the window ends
  with the user's ``HumanMessage``; a tool loop's later calls only trim.
- **Every summary call fits.** A backlog bigger than ``fold_budget`` (one that built up while summary
  calls kept failing, say) is folded in consecutive chunks, each one call within the budget, each
  call carrying the summary so far. A chunk may end inside a run of tool results (one call can make
  thousands), so the summary is stored only where the next message is not a tool result: a failure
  part way keeps what was stored, and the next turn carries on from there. One message bigger than
  the budget is clipped in the transcript the summarizer reads (only there: the history keeps it
  whole).
- **Never an orphaned tool result.** Neither the kept tail nor a stored cursor ever opens on a
  ``ToolMessage`` whose requesting ``AIMessage`` was folded away (providers reject that).
- **A durable cursor.** The summary and a cursor -- the id of the last folded message, with a count
  as the fallback for id-less messages -- live behind a :class:`SummaryStore`. Its ``save`` is a
  compare-and-swap, so two pods folding one conversation at once cannot interleave; the loser uses
  the winner's summary. ``threetears.conversations.ConversationSummaryStore`` is the store over a
  conversations row.
- **Billed and silent.** The summary call carries ``NOSTREAM_TAG`` (so it never streams into the
  user's reply) and ``metadata[USAGE_PURPOSE_METADATA_KEY] = "summarization"`` (so usage tracking
  can attribute it) -- run metadata, so this package needs no dependency on the models package.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Any, Protocol, cast

from langchain.agents.middleware import AgentMiddleware, ModelRequest, ModelResponse
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import BaseMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.messages.utils import count_tokens_approximately

from threetears.langgraph.streaming import NOSTREAM_TAG
from threetears.langgraph.summarize import SummarizationFailedError, summarize_older_messages
from threetears.observe import contain, get_logger

__all__ = [
    "DEFAULT_ROLLING_SUMMARY_PREFIX",
    "RollingSummaryMiddleware",
    "SummaryState",
    "SummaryStore",
    "USAGE_PURPOSE_METADATA_KEY",
]

log = get_logger(__name__)

#: Run-metadata key carrying an LLM call's usage purpose. ``threetears.models``' usage tracking reads
#: it, so a call made here is attributed without this package importing that one.
USAGE_PURPOSE_METADATA_KEY = "threetears.usage.purpose"

#: Heads the summary message the model sees in place of the folded messages.
DEFAULT_ROLLING_SUMMARY_PREFIX = "Summary of the conversation so far:\n\n"

#: Heads the prior summary when it is folded into the next one.
_PRIOR_SUMMARY_PREFIX = "Prior rolling summary:\n"

#: ``fold_budget``'s default, as a multiple of ``token_budget``: what one summary call may carry.
_FOLD_BUDGET_FACTOR = 4

#: Marks where a message too big for one summary call was cut, in the transcript the summarizer reads.
_CLIPPED = "\n[... clipped: too long to summarize whole ...]"


@dataclass(frozen=True)
class SummaryState:
    """A conversation's rolling summary and how far into its history the summary reaches.

    :ivar text: the rolling summary
    :ivar through_id: id of the last message folded into it; ``None`` when that message had no id
    :ivar through_count: how many history messages it covers -- the cursor when ids are absent
    """

    text: str
    through_id: str | None
    through_count: int


class SummaryStore(Protocol):
    """Where one conversation's :class:`SummaryState` lives."""

    async def load(self) -> SummaryState | None:
        """The current state, or ``None`` before the first fold.

        :return: the stored state
        :rtype: SummaryState | None
        """
        ...

    async def save(self, state: SummaryState, *, expected: SummaryState | None) -> bool:
        """Store ``state`` only if the stored state still equals ``expected``.

        :param state: the new state
        :ptype state: SummaryState
        :param expected: the state this fold started from
        :ptype expected: SummaryState | None
        :return: ``True`` when stored; ``False`` when another writer got there first
        :rtype: bool
        """
        ...


def _cursor(window: Sequence[BaseMessage], state: SummaryState | None) -> int:
    """Index of the first message the summary does not yet cover.

    :param window: the history the model would see
    :ptype window: Sequence[BaseMessage]
    :param state: the stored summary state
    :ptype state: SummaryState | None
    :return: the start of the unsummarized window
    :rtype: int
    """
    start = 0
    if state is not None and state.through_id is not None:
        # The id is authoritative. Not found means the history was trimmed underneath the summary, so
        # everything still present is newer than it.
        ids = [m.id for m in window]
        start = ids.index(state.through_id) + 1 if state.through_id in ids else 0
    elif state is not None:
        # A count at or past the window's end means the history was trimmed underneath it, the same as
        # a missing id: everything present is newer. (Clamping instead would hide the newest message.)
        start = state.through_count if state.through_count < len(window) else 0
    return start


def _partition(
    messages: list[BaseMessage], *, budget: int, count_tokens: Callable[[Sequence[BaseMessage]], int]
) -> tuple[list[BaseMessage], list[BaseMessage]]:
    """Split ``messages`` into (to fold, to keep): the newest suffix within ``budget`` is kept.

    At least the last message is always kept. The kept tail never opens on a ``ToolMessage``: the
    cutoff moves past any, folding each tool result with the call that requested it.

    :param messages: the unsummarized window
    :ptype messages: list[BaseMessage]
    :param budget: the token budget for the kept tail
    :ptype budget: int
    :param count_tokens: token counter over a message list
    :ptype count_tokens: Callable[[Sequence[BaseMessage]], int]
    :return: the messages to fold and the messages to keep
    :rtype: tuple[list[BaseMessage], list[BaseMessage]]
    """
    if count_tokens(messages) <= budget:
        return [], list(messages)
    cutoff = len(messages) - 1
    while cutoff > 0 and count_tokens(messages[cutoff - 1 :]) <= budget:
        cutoff -= 1
    while cutoff < len(messages) - 1 and isinstance(messages[cutoff], ToolMessage):
        cutoff += 1
    return list(messages[:cutoff]), list(messages[cutoff:])


def _chunks(
    messages: list[BaseMessage], *, budget: int, count_tokens: Callable[[Sequence[BaseMessage]], int]
) -> list[list[BaseMessage]]:
    """Split ``messages``, in order, into consecutive runs that each fit ``budget`` tokens.

    Every run holds at least one message; a message over the budget alone is its own run (the caller
    clips it). A run may end anywhere, a run of tool results included: the caller stores the summary
    only where the next message is not a tool result. Counting is incremental per message, so a long
    backlog costs one pass.

    :param messages: the messages to fold, oldest first
    :ptype messages: list[BaseMessage]
    :param budget: the token budget for one run
    :ptype budget: int
    :param count_tokens: token counter over a message list
    :ptype count_tokens: Callable[[Sequence[BaseMessage]], int]
    :return: the runs, oldest first
    :rtype: list[list[BaseMessage]]
    """
    runs: list[list[BaseMessage]] = []
    run: list[BaseMessage] = []
    used = 0
    for message in messages:
        size = count_tokens([message])
        if run and used + size > budget:
            runs.append(run)
            run, used = [], 0
        run.append(message)
        used += size
    if run:
        runs.append(run)
    return runs


def _clipped(message: BaseMessage, *, budget: int, count_tokens: Callable[[Sequence[BaseMessage]], int]) -> BaseMessage:
    """``message`` cut to about ``budget`` tokens of text, for the summarizer's transcript only.

    :param message: one message
    :ptype message: BaseMessage
    :param budget: the token budget it must fit
    :ptype budget: int
    :param count_tokens: token counter over a message list
    :ptype count_tokens: Callable[[Sequence[BaseMessage]], int]
    :return: the message itself when it fits; otherwise a copy holding the head of its text
    :rtype: BaseMessage
    """
    size = count_tokens([message])
    if size <= budget:
        return message
    text = message.content if isinstance(message.content, str) else message.text
    keep = max(0, len(text) * budget // size - len(_CLIPPED))
    return message.model_copy(update={"content": text[:keep] + _CLIPPED})


class RollingSummaryMiddleware(AgentMiddleware):
    """Keep the model's context within a token budget by folding older messages into a rolling summary.

    Give it EITHER ``store`` (build one per turn, bound to that conversation) OR ``store_for`` (compile
    the agent once; the store is resolved per model call, from the request's state or runtime). Async
    only (``awrap_model_call``): its store is async. See the module docstring for the guarantees.

    :param model: the model that writes summaries
    :ptype model: BaseChatModel
    :param store: this conversation's summary store
    :ptype store: SummaryStore | None
    :param store_for: resolves the store for one model call; ``None`` from it skips summarization
    :ptype store_for: Callable[[ModelRequest], SummaryStore | None] | None
    :param token_budget: tokens the kept (unsummarized) messages may use; must be positive
    :ptype token_budget: int
    :param fold_budget: tokens of messages one summary call may carry (default: four times
        ``token_budget``); a bigger backlog is folded in chunks. Keep it well inside the summary
        model's context window; must be positive
    :ptype fold_budget: int | None
    :param count_tokens: token counter over a message list (default: an approximation)
    :ptype count_tokens: Callable[[Sequence[BaseMessage]], int]
    :param prompt: summarization prompt (default: ``summarize``'s)
    :ptype prompt: str | None
    :param summary_prefix: heads the summary message the model sees
    :ptype summary_prefix: str
    :param on_summarized: awaited after each stored fold with (messages folded, summary text);
        best-effort -- a failure is logged, never the turn's
    :ptype on_summarized: Callable[[int, str], Awaitable[None]] | None
    """

    name = "RollingSummaryMiddleware"

    def __init__(
        self,
        model: BaseChatModel,
        *,
        store: SummaryStore | None = None,
        store_for: Callable[[ModelRequest], SummaryStore | None] | None = None,
        token_budget: int,
        fold_budget: int | None = None,
        count_tokens: Callable[[Sequence[BaseMessage]], int] = count_tokens_approximately,
        prompt: str | None = None,
        summary_prefix: str = DEFAULT_ROLLING_SUMMARY_PREFIX,
        on_summarized: Callable[[int, str], Awaitable[None]] | None = None,
    ) -> None:
        super().__init__()
        if token_budget <= 0:
            raise ValueError(f"token_budget must be positive, got {token_budget}")
        if fold_budget is not None and fold_budget <= 0:
            raise ValueError(f"fold_budget must be positive, got {fold_budget}")
        if (store is None) == (store_for is None):
            raise ValueError("give exactly one of store (per-turn) and store_for (per-call)")
        self._model = model
        self._store = store
        self._store_for = store_for
        self._budget = token_budget
        self._fold_budget = fold_budget if fold_budget is not None else token_budget * _FOLD_BUDGET_FACTOR
        self._count_tokens = count_tokens
        self._prompt = prompt
        self._prefix = summary_prefix
        self._on_summarized = on_summarized

    async def awrap_model_call(
        self, request: ModelRequest, handler: Callable[[ModelRequest], Awaitable[ModelResponse]]
    ) -> ModelResponse:
        """Trim this call's messages to ``[summary, recent]`` when needed, then run it.

        :param request: the model request
        :ptype request: ModelRequest
        :param handler: the next handler
        :ptype handler: Callable[[ModelRequest], Awaitable[ModelResponse]]
        :return: the model response
        :rtype: ModelResponse
        """
        store = self._store if self._store is not None else self._store_for(request)  # type: ignore[misc]
        if store is None:
            return await handler(request)
        messages: list[BaseMessage] = list(request.messages)
        system = messages[0] if messages and isinstance(messages[0], SystemMessage) else None
        window = messages[1:] if system is not None else messages
        state = await store.load()
        start = _cursor(window, state)
        turn_start = bool(window) and isinstance(window[-1], HumanMessage)
        to_fold, recent = (
            _partition(window[start:], budget=self._budget, count_tokens=self._count_tokens)
            if turn_start
            else ([], list(window[start:]))
        )
        if to_fold:
            state, folded_all = await self._fold(store, state, to_fold, start)
            if not folded_all:
                # A summary call failed, or another writer folded first: the model reads from wherever
                # the stored summary now reaches, so no message is lost to it.
                recent = list(window[_cursor(window, state) :])
        result: ModelResponse
        if state is None:
            result = await handler(request)
        else:
            summary = HumanMessage(content=f"{self._prefix}{state.text}")
            assembled = [*([system] if system is not None else []), summary, *recent]
            result = await handler(request.override(messages=cast("list[Any]", assembled)))
        return result

    async def _fold(
        self, store: SummaryStore, state: SummaryState | None, to_fold: list[BaseMessage], start: int
    ) -> tuple[SummaryState | None, bool]:
        """Fold ``to_fold`` into the stored summary, a chunk per summary call, each carrying the summary so far.

        The summary is stored after a chunk only where the next message is not a tool result (or nothing
        follows), so a stored cursor never leaves a tool result orphaned from its call. A failed call
        keeps what was stored and drops the chunks summarized since: the next turn folds them again.

        :param store: this conversation's summary store
        :ptype store: SummaryStore
        :param state: the stored state the fold starts from
        :ptype state: SummaryState | None
        :param to_fold: the messages to fold, oldest first
        :ptype to_fold: list[BaseMessage]
        :param start: the index in the window of ``to_fold``'s first message
        :ptype start: int
        :return: the state the model should read, and whether every message was folded
        :rtype: tuple[SummaryState | None, bool]
        """
        runs = _chunks(to_fold, budget=self._fold_budget, count_tokens=self._count_tokens)
        stored, working = state, state
        through, unsaved = start, 0
        for i, run in enumerate(runs):
            text = await self._summarize(working, run, remaining=sum(len(r) for r in runs[i:]))
            if text is None:
                return stored, False
            through += len(run)
            unsaved += len(run)
            working = SummaryState(text=text, through_id=run[-1].id, through_count=through)
            following = runs[i + 1][0] if i + 1 < len(runs) else None
            if isinstance(following, ToolMessage):
                # the cut falls inside a run of tool results: carry on, store at the next safe cut
                continue
            if not await store.save(working, expected=stored):
                # Another writer folded this conversation first: use theirs, fold no further this turn.
                return await store.load(), False
            stored = working
            log.info(
                "conversation summarized",
                extra={
                    "extra_data": {
                        "messages_folded": unsaved,
                        "chunk": i + 1,
                        "chunks": len(runs),
                        "token_budget": self._budget,
                    }
                },
            )
            await self._notify(unsaved, text)
            unsaved = 0
        return stored, True

    async def _summarize(self, state: SummaryState | None, to_fold: list[BaseMessage], *, remaining: int) -> str | None:
        """Write the next rolling summary (the prior one plus the messages being folded), or ``None``.

        ``None`` when the summary call failed (:class:`SummarizationFailedError` -- raised, timed out,
        or answered with no text). Nothing is stored and no cursor moves, so the prior summary stands
        and the next turn folds the same messages again. The failure was logged, with its cause, where
        it happened.

        :param state: the stored state (its text is the prior summary)
        :ptype state: SummaryState | None
        :param to_fold: the messages being folded: one chunk, within ``fold_budget``
        :ptype to_fold: list[BaseMessage]
        :param remaining: messages still unfolded, this chunk's included (for the log)
        :ptype remaining: int
        :return: the new summary, or ``None``
        :rtype: str | None
        """
        older = [_clipped(m, budget=self._fold_budget, count_tokens=self._count_tokens) for m in to_fold]
        if state is not None:
            older.insert(0, SystemMessage(content=f"{_PRIOR_SUMMARY_PREFIX}{state.text}"))
        text: str | None = None
        try:
            text = await summarize_older_messages(
                older,
                self._model,
                custom_prompt=self._prompt,
                config={"tags": [NOSTREAM_TAG], "metadata": {USAGE_PURPOSE_METADATA_KEY: "summarization"}},
            )
        except SummarizationFailedError:
            log.info(
                "rolling summary not written; the prior summary stands and the next turn retries",
                extra={"extra_data": {"messages_unfolded": remaining}},
            )
        return text

    async def _notify(self, folded: int, text: str) -> None:
        """Tell ``on_summarized`` about a stored fold; its failure is logged, never the turn's.

        :param folded: messages folded
        :ptype folded: int
        :param text: the new summary
        :ptype text: str
        :return: None
        :rtype: None
        """
        if self._on_summarized is None:
            return
        try:
            await self._on_summarized(folded, text)
        except Exception as exc:  # prawduct:allow prawduct/broad-except -- the summary is stored; a listener's failure is not the turn's
            contain(exc, log=log, what="on_summarized failed; the summary is stored")
