"""A session of tool turns: one model's conversation with one mounted tool, held to its budgets, stored and resumed.

The report writer's analyst and each of its editor rounds is a :class:`ToolSession`: a system text (a role of the
analyst skill, :class:`~threetears.evals.analysis.analyst.skill.SkillText`), one tool (a :class:`ToolMount`, the
``evals_analyst`` tool cut for the role and bound to its host and caller by whoever mounts it), and the messages so
far. :meth:`ToolSession.send` appends a user message and runs turns until the model answers without calling a tool,
or something stops it; each turn's tool calls are run on the mount and answered in the next user message.

**Every limit is checked before anything is sent.** Before each turn the session asks the client for its price
ceiling, bounds its tokens (:func:`~threetears.evals.kernel.capped_completion.turn_prompt_token_bound` and its output
cap), and asks the report's :class:`~threetears.evals.ops.report_writer.tally.ReportBudget` to admit it, on the price
for a dollar budget and on the tokens and turns for a token and turn budget; a refusal sends nothing and stops the
session ``over_budget``. A round has a call budget (:meth:`ToolSession.open_round`): a warning
rides on the tool results once ``warn_before`` calls are left, the results that spend the last call tell the model to
submit now, any call past the budget is answered as not run, and a reply that calls a tool after the model was told to
submit stops the session ``over_budget`` without another turn. A tool result's text is cut at ``result_chars``,
saying so (:meth:`ToolSession.capped`).

**Every turn is tallied**, whatever its reply (:class:`~threetears.evals.ops.report_writer.tally.Tally`), and a reply
the client refuses after it was paid for (:class:`~threetears.evals.schema.turns.TurnReplyRefused`) is tallied before
the refusal goes on to the caller.

**The history is append-only.** No message is changed once it is sent: each request's messages are the previous
request's, then what was added since. On the models that bind a thinking block to the conversation that produced it,
rewriting an earlier turn (eliding an old tool result's body, dropping an exchange) invalidates every later thinking
block, and the provider refuses a request replaying one; no client-side shape avoids it. So the context is kept in
bounds by the provider instead: every turn carries a :class:`~threetears.evals.schema.turns.ToolResultClearing`
(server-side context editing), which clears old tool results once the input passes ``clear_over_tokens``, keeping the
latest ``keep_tool_uses`` calls, and only when it can clear at least ``clear_at_least_tokens``, so the cached prompt is
rewritten in batches, never every turn.

**A session is a stored value, and a resumed one sends what the uninterrupted one would.** :meth:`ToolSession.to_json`
keeps the model it runs on, the system text's digest, the tool's, the limits, every message in order with each
thinking block exactly as its reply carried it, every tool call with its result, and where the round stands. A result
body the mount answered is dropped from storage only when the mount says its results are re-derivable (a read of a
frozen snapshot), and the record names each one dropped with the sha256 of the text the model was sent: the stored
record is shorter, and the history it rebuilds is the one sent. :meth:`ToolSession.from_json` refuses a model, system
text or tool other than the stored ones, re-derives each dropped body by calling the tool again with the call's own
arguments, and refuses one that no longer reads the same; so the resumed session's next request is the uninterrupted
session's, byte for byte.

**Each message is stored as its JSON text, not as a nested object.** A tool call's input and a thinking block are
sent back exactly as they were, and a store is free to hand an object's keys back in another order (a Postgres
``jsonb`` column returns them shortest first): a nested message read back from such a store would rebuild a request
whose bytes differ from the one sent, which misses the prompt cache. A string comes back as it was written, so the
history a resume rebuilds is the one sent, byte for byte, whatever order the store keeps keys in.

**A client's failure is told from a defect by where it was raised.** What escapes the client (the provider's
failure, after its retries; a transport's; a reply refused after it was paid for) is raised on as itself and marked,
so :meth:`ToolSession.defect` reads it as the client's. Anything else a round raises (a tool call's handler or its
parameters, the submission check, the review's reading) is the package's own defect (:class:`PackageDefect`), which
names where it was raised and the session's last tool call, by name alone (:attr:`ToolSession.last_call`).

**One broken tool does not end a paid report; the same one breaking twice does** (owner ruling 2026-12-22, #1635).
When a call the model made raises, that call is answered as an error saying the tool broke and to go on without it,
the defect is logged at error level with its traceback, and the report's tally keeps it
(:meth:`~threetears.evals.ops.report_writer.tally.Tally.record_tool_failure`), from which the write notes a gap and
the stored report names the tool. The tally counts an action's failures over the whole report, whichever session made
the call, and the second is raised on and ends the run, so a tool that always breaks can never be called for as long
as the budget lasts. That count is fair only to a model that was told, so the message a session is next sent names
every action that broke in another session, and a reply that calls one action several times has the calls after the
first failure answered as not run. What raises outside the model's tool calls (the brief's overview, the submission
check, the review's reading) still ends the run the first time: there is nothing to answer, and nothing to go on with.

A reply cut at its output cap (``max_tokens``) is tallied and not kept (its thinking may stop short of its
signature); it was never sent back, so leaving it out edits nothing, and the session's caller says what it needs as a
new user message. A model refusal or a reply cut for another cause stops the session ``failed``.
"""

from __future__ import annotations

import json
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from types import MappingProxyType, TracebackType
from typing import Any, Final, Literal, Protocol

from threetears.evals.analysis.analyst.skill import SkillText
from threetears.evals.analysis.report.forms import PageForms
from threetears.evals.kernel.capped_completion import turn_prompt_token_bound
from threetears.evals.ops.report_writer.tally import ReportBudget, Tally, TurnCost, WriterRole
from threetears.evals.schema.hashing import canonical_digest
from threetears.evals.schema.logs import contain, get_logger
from threetears.evals.schema.turns import (
    ThinkingBinding,
    ToolResultClearing,
    ToolTurnClient,
    TurnBlock,
    TurnCeiling,
    TurnMessage,
    TurnReply,
    TurnReplyRefused,
    TurnText,
    TurnToolResult,
    TurnToolSpec,
    TurnToolUse,
    block_from_json,
)

#: The names the analyst's and the editor's sessions call, and ``ToolOutcome``, what the mount the report writer's
#: entry point builds answers.
__all__ = ["PackageDefect", "SessionLimits", "SessionStop", "ToolMount", "ToolOutcome", "ToolSession"]

log = get_logger(__name__)

#: The check every turn asks the provider to run on the thinking blocks it replays, wherever the turn thinks (see
#: :class:`ThinkingBinding`): the history is append-only, so a thinking block's conversation never changes under it,
#: and a turn whose did is refused rather than answered without the reasoning.
_APPEND_ONLY = ThinkingBinding(prefix_mismatch_behavior="error")

#: The storage format :meth:`ToolSession.to_json` writes and :meth:`ToolSession.from_json` reads.
_FORMAT: Final = 3


class ToolOutcome(Protocol):
    """What one call to a mounted tool answered: the text the model reads, and whether it was refused."""

    @property
    def text(self) -> str:
        """The text the model reads: the result, or the refusal that teaches."""
        ...

    @property
    def is_error(self) -> bool:
        """Whether the call was refused or failed, which the model reads as a failure to recover from."""
        ...


class ToolMount(Protocol):
    """The one tool a session's model may call, bound to the host and caller its calls run as.

    The report writer mounts the ``evals_analyst`` tool (``analyst_tools(writes=False)`` for the analyst, the editor's
    cut for the editor) over a snapshot it froze first, so no call writes.
    """

    @property
    def name(self) -> str:
        """The tool's name, which the model's calls name."""
        ...

    @property
    def description(self) -> str:
        """What the model reads about the tool: its description and the catalogue's primer."""
        ...

    @property
    def rederivable(self) -> bool:
        """Whether every result is a function of the call's arguments alone (a read of a frozen snapshot), so a
        stored session may drop a result's body and call the tool again for it."""
        ...

    def input_schema(self) -> dict[str, Any]:  # Any: a JSON schema
        """The JSON schema of the tool's arguments.

        :return: The schema.
        """
        ...

    async def call(self, arguments: Mapping[str, Any]) -> ToolOutcome:  # Any: the model's JSON arguments
        """Run one call.

        :param arguments: The call's arguments, as the model wrote them.
        :return: What it answered.
        """
        ...


@dataclass(frozen=True, slots=True, kw_only=True)
class SessionLimits:
    """What every turn of a session is held to, so no turn's reply or prompt grows past what its budget admitted.

    :ivar max_tokens: Each turn's output cap, thinking included.
    :ivar result_chars: The most characters of a tool result the model is sent; the rest is cut, saying so.
    :ivar clear_over_tokens: The input a turn may reach before the provider clears old tool results.
    :ivar keep_tool_uses: How many of the latest tool calls, with their results, a clearing always keeps.
    :ivar clear_at_least_tokens: The fewest input tokens a clearing must remove, or it is not applied: about twelve
        results at the ``result_chars`` cap, so the cached prompt is rewritten in batches.
    :ivar warn_before: How many calls before the round's budget runs out the model is warned.
    """

    max_tokens: int = 32_000
    result_chars: int = 12_000
    clear_over_tokens: int = 150_000
    keep_tool_uses: int = 12
    clear_at_least_tokens: int = 36_000
    warn_before: int = 10

    def __post_init__(self) -> None:
        """Refuse a limit that is not a whole number above 0 (``warn_before`` may be 0).

        :raises ValueError: The limit, named.
        """
        for name, value in self.to_json().items():
            floor = 0 if name == "warn_before" else 1
            if isinstance(value, bool) or not isinstance(value, int) or value < floor:
                raise ValueError(f"a session's {name} is a whole number of at least {floor}, not {value!r}")

    def to_json(self) -> dict[str, int]:
        """The limits as JSON.

        :return: Each limit by name.
        """
        return {
            "max_tokens": self.max_tokens,
            "result_chars": self.result_chars,
            "clear_over_tokens": self.clear_over_tokens,
            "keep_tool_uses": self.keep_tool_uses,
            "clear_at_least_tokens": self.clear_at_least_tokens,
            "warn_before": self.warn_before,
        }

    def clearing(self) -> ToolResultClearing:
        """The server-side clearing every turn carries.

        :return: The clearing, from these limits.
        """
        return ToolResultClearing(
            trigger_input_tokens=self.clear_over_tokens,
            keep_tool_uses=self.keep_tool_uses,
            clear_at_least_input_tokens=self.clear_at_least_tokens,
        )


@dataclass(frozen=True, slots=True)
class SessionStop:
    """Why :meth:`ToolSession.send` stopped running turns.

    :ivar kind: ``answered``, a reply that calls no tool (the submission); ``cut``, a reply stopped at the output cap
        and not kept; ``over_budget``, a turn the budget refused (nothing sent) or a tool call after the
        model was told to submit; ``failed``, the model refused, or its reply stopped short for another cause.
    :ivar reply: The last reply, or ``None`` when no turn was sent.
    :ivar reason: Why, in a sentence; empty for ``answered``.
    """

    kind: Literal["answered", "cut", "over_budget", "failed"]
    reply: TurnReply | None
    reason: str = ""


@dataclass(frozen=True, slots=True, kw_only=True)
class PackageDefect:
    """A failure a session's round ended on that the package's own code raised, not its client: an internal error.

    What a session's client raises (the provider's failure, after its retries; a transport's; a reply the client
    refused after it was paid for) is the client's failure, which a caller describes through the host's describer.
    Anything else raised while the session ran (a tool call's handler or its parameters, the submission check, the
    review's reading) is this package's defect, and :meth:`ToolSession.defect` says which an error is. A defect is
    never described as the provider's: it names where it was raised and the last tool call the session made, by the
    tool, the action it named and the arguments' names, never their values (which hold what the model wrote).

    :ivar error: The exception, for the caller's log; never stored.
    :ivar session: The session it was raised in, by name (``analyst``, ``editor-<round>``).
    :ivar round: The round the session was in.
    :ivar raised_in: Where it was raised, as ``module:qualified.function``: the innermost frame of its traceback.
    :ivar package_frame: The innermost of this package's frames it was raised through, where that is not
        ``raised_in`` (a library's frame raised it); ``None`` otherwise.
    :ivar last_call: The session's last tool call, as :meth:`ToolSession.last_call` spells it; ``None`` before any.
    """

    error: Exception = field(compare=False, repr=False)
    session: str
    round: int
    raised_in: str
    package_frame: str | None = None
    last_call: str | None = None

    def line(self) -> str:
        """The defect in a sentence, as an operator reads it on the job: the type, where, and the last tool call.

        :return: The sentence; it carries no exception text, since a defect's text may quote what the model sent.
        """
        through = f" (through {self.package_frame})" if self.package_frame is not None else ""
        call = f"the last tool call was {self.last_call}" if self.last_call is not None else "no tool had been called"
        return (
            f"an internal error, not the provider's: {type(self.error).__name__} raised in {self.raised_in}{through}, "
            f"in session {self.session} round {self.round}; {call}"
        )


#: The root of every module this package's code runs in, by which a traceback's package frames are told apart.
_PACKAGE: Final = "threetears."


def _frames(trace: TracebackType | None) -> list[str]:
    """Each frame of a traceback as ``module:qualified.function``, outermost first."""
    frames = []
    while trace is not None:
        frame = trace.tb_frame
        frames.append(f"{frame.f_globals.get('__name__', '<unknown>')}:{frame.f_code.co_qualname}")
        trace = trace.tb_next
    return frames


class ToolSession:
    """One model's conversation with one mounted tool: its turns, its budgets, and its stored form.

    :ivar name: The session's name (``analyst``, ``editor-1``), which its tally entries carry.
    :ivar role: The role it writes as.
    :ivar model: The model id its turns go to, which every reply must name and a resumed session must keep.
    :ivar limits: What every turn is held to.
    :ivar tools: The one tool definition every turn sends.
    :ivar skill_digest: The digest of the system text it was started with.
    """

    def __init__(
        self,
        *,
        name: str,
        role: WriterRole,
        model: str,
        client: ToolTurnClient,
        mount: ToolMount,
        system: SkillText,
        tally: Tally,
        budget: ReportBudget,
        limits: SessionLimits | None = None,
    ) -> None:
        """Start an empty session.

        :param name: The session's name.
        :param role: The role it writes as.
        :param model: The model id the client sends to (``Model.model_name``).
        :param client: The client its turns go through (``Model.turn_session(name, snapshot=...)``).
        :param mount: The tool its model may call.
        :param system: The role's system text.
        :param tally: The report's tally, which every turn is counted in.
        :param budget: The report's budget, which admits every turn.
        :param limits: What every turn is held to; :class:`SessionLimits`' defaults when ``None``.
        :raises ValueError: An empty name or model id.
        """
        if not name:
            raise ValueError("a session needs a name, which its turns are tallied and recorded under")
        if not model:
            raise ValueError("a session names the model it runs on, which its thinking blocks are bound to")
        self.name = name
        self.role: WriterRole = role
        self.model = model
        self.limits = limits if limits is not None else SessionLimits()
        self.tools = (TurnToolSpec(mount.name, mount.description, mount.input_schema()),)
        self.skill_digest = system.digest
        self._system = system.text
        self._client = client
        self._mount = mount
        self._tally = tally
        self._budget = budget
        self._messages: list[TurnMessage] = []
        #: Each result the mount answered, by its call's id: the sha256 of the text the model was sent.
        # One entry per tool call the session's budget allows (tens), so a frozen map rebuilt whole on each answer.
        self._answered: Mapping[str, str] = MappingProxyType({})
        self._sent = 0
        self._round = 0
        self._calls = 0
        self._used = 0
        self._warned = False
        self._closing = False
        #: The last failure the client raised, by which :meth:`defect` tells the client's failure from a defect.
        self._client_failure: Exception | None = None
        #: The last tool call made, spelled with its arguments' names only (:meth:`last_call`).
        self._last_call: str | None = None
        #: The broken actions this session's model has been told of, by a failed call of its own or by a note.
        self._told: frozenset[str] = frozenset()

    @property
    def mount(self) -> ToolMount:
        """The tool the session's model calls."""
        return self._mount

    @property
    def tally(self) -> Tally:
        """The report's tally, which every turn of the session is counted in."""
        return self._tally

    @property
    def messages(self) -> tuple[TurnMessage, ...]:
        """The conversation so far, oldest first."""
        return tuple(self._messages)

    @property
    def round(self) -> int:
        """The round the session is in; 0 before its first."""
        return self._round

    @property
    def calls(self) -> int:
        """The most tool calls the current round may make."""
        return self._calls

    @property
    def calls_used(self) -> int:
        """The tool calls the current round has made."""
        return self._used

    @property
    def last_call(self) -> str | None:
        """The last tool call the session made, as an operator's record names it: the tool, the action it named where
        that is one the tool declares, and its arguments' names where the tool declares them (the rest counted),
        never their values; ``None`` before any."""
        return self._last_call

    def defect(self, error: Exception) -> PackageDefect | None:
        """Whether ``error``, raised while the session ran, is the package's defect rather than its client's failure.

        :param error: What the session's round raised.
        :return: ``None`` when it is the last failure the client raised (the provider's, a transport's, a reply
            refused after it was paid for, a reply from another model): the caller describes it as the client's.
            Otherwise the defect, naming where it was raised and the session's last tool call.
        """
        return None if error is self._client_failure else self._defect_of(error)

    def _defect_of(self, error: Exception) -> PackageDefect:
        """``error`` as the package's defect: where it was raised, and the call the session last made."""
        frames = _frames(error.__traceback__)
        raised_in = frames[-1] if frames else "<unknown>"
        package = [frame for frame in frames if frame.startswith(_PACKAGE)]
        return PackageDefect(
            error=error,
            session=self.name,
            round=self._round,
            raised_in=raised_in,
            package_frame=package[-1] if package and package[-1] != raised_in else None,
            last_call=self._last_call,
        )

    async def call_tool(self, arguments: Mapping[str, Any]) -> ToolOutcome:  # Any: the call's JSON arguments
        """Call the session's tool outside a turn (a brief's overview), recorded as its last call like any other.

        :param arguments: The call's arguments.
        :return: What the tool answered.
        """
        self._last_call = self._spelled(self._mount.name, arguments)
        return await self._mount.call(arguments)

    def _spelled(self, tool: str, arguments: Mapping[str, Any]) -> str:  # Any: the call's JSON arguments
        """A call as :attr:`last_call` names it, keeping no text the model wrote: the action only where it is one the
        tool's schema declares, each argument by name alone where the schema declares that name, and the rest
        counted, never named (a key is the model's text as much as a value is)."""
        (spec,) = self.tools
        properties = spec.input_schema.get("properties", {})
        action = self._action(arguments)
        named = f" action {action}" if action is not None else ""
        names = [name for name in arguments if isinstance(name, str) and name in properties]
        undeclared = len(arguments) - len(names)
        listed = [*names, *([f"{undeclared} undeclared"] if undeclared else [])]
        return f"{tool}{named}, with arguments {', '.join(listed) or 'none'}"

    def _action(self, arguments: Mapping[str, Any]) -> str | None:  # Any: the call's JSON arguments
        """The action a call names, where the tool's schema declares it; ``None`` for any other text."""
        (spec,) = self.tools
        action = arguments.get("action")
        declared = spec.input_schema.get("properties", {}).get("action", {}).get("enum", ())
        return action if isinstance(action, str) and action in declared else None

    def tools_digest(self) -> str:
        """The sha256 of the tool definitions every turn sends.

        :return: The digest.
        """
        return canonical_digest([tool.to_json() for tool in self.tools])

    def transcript_digest(self) -> str:
        """The sha256 of the messages as they now stand.

        :return: The digest.
        """
        return canonical_digest([message.to_json() for message in self._messages])

    def open_round(self, round: int, *, calls: int) -> None:
        """Start a round with its own call budget: the draft, a revision, an editor's review.

        :param round: The round's number, above the current one.
        :param calls: The most tool calls the round may make.
        :raises ValueError: A round not above the current one, or a call budget below 1.
        """
        if round <= self._round:
            raise ValueError(f"round {round} does not follow round {self._round}")
        if calls < 1:
            raise ValueError(f"a round's call budget is at least 1, not {calls}")
        self._round, self._calls, self._used, self._warned, self._closing = round, calls, 0, False, False

    def capped(self, text: str) -> str:
        """``text`` held to the session's result limit: cut at ``result_chars``, saying so.

        :param text: A tool's text, as it answered.
        :return: The text the model is sent.
        """
        cap = self.limits.result_chars
        if len(text) <= cap:
            return text
        forms = PageForms.off_page()
        return (
            f"{text[:cap]}\n[cut at {forms.count(cap).text} of {forms.count(len(text)).text} characters: narrow the "
            "call (a filter, a smaller limit, the next page) to read the rest]"
        )

    async def send(self, content: str | Sequence[TurnBlock]) -> SessionStop:
        """Append a user message and run turns until the model answers without a tool call, or is stopped.

        :param content: The message: a text, or its blocks.
        :return: Why it stopped.
        :raises ValueError: No round is open, or a reply came from another model than the session's.
        :raises TurnReplyRefused: The client refused a reply it was paid for; the turn is tallied first.
        """
        if self._round == 0:
            raise ValueError("open a round (open_round) before sending: a round's call budget holds every turn")
        self._append_user(list((TurnText(content),) if isinstance(content, str) else content))
        while True:
            try:
                # The port declares it, so no wrapper can drop it: a turn is never priced from prices never read.
                await self._client.refresh_prices()
                ceiling = self._client.turn_price_ceiling(
                    system=self._system, messages=self._messages, tools=self.tools, max_tokens=self.limits.max_tokens
                )
            except Exception as failed:
                # The client's failure, raised on as itself; marked so the caller never takes it for a defect.
                self._client_failure = failed
                raise
            tokens = turn_prompt_token_bound(self._system, self._messages, self.tools) + self.limits.max_tokens
            refused = self._budget.admit(ceiling, tokens=tokens)
            if refused is not None:
                return SessionStop("over_budget", None, f"the report's budget refused the next turn: {refused}")
            reply = await self._turn(ceiling, tokens)
            if reply.stop_reason == "max_tokens":
                return SessionStop(
                    "cut", reply, f"the reply reached the {self.limits.max_tokens}-token output cap before it ended"
                )
            if reply.stop_reason in ("content_filter", "truncated"):
                cause = reply.provider_stop_reason or reply.stop_reason
                return SessionStop("failed", reply, f"the reply stopped short ({cause}) and cannot be read")
            if reply.content:
                self._messages.append(reply.message())
            self._tally.record_transcript(self.name, self.transcript_digest())
            if not reply.tool_uses:
                return SessionStop("answered", reply)
            if self._closing:
                return SessionStop(
                    "over_budget",
                    reply,
                    f"the round's {self._calls} tool calls were used up, the model was told to submit, and it called "
                    "a tool again",
                )
            await self._answer(reply.tool_uses)

    async def _turn(self, ceiling: TurnCeiling | None, tokens: int) -> TurnReply:
        """Send one turn, tally it and charge it, a reply refused after it was paid for included; a reply from
        another model than the session's is refused, after it is counted."""
        started, turn = time.monotonic(), self._sent
        # Counted as sent before it is awaited: a turn whose reply never comes (the client fails, or the writing is
        # cancelled or runs out of time) is still a turn sent, which may have been billed.
        self._tally.record_sent()
        try:
            reply = await self._client.turn(
                system=self._system,
                messages=self._messages,
                tools=self.tools,
                max_tokens=self.limits.max_tokens,
                clearing=self.limits.clearing(),
                binding=_APPEND_ONLY,
            )
        except TurnReplyRefused as refused:
            self._client_failure = refused
            self._sent += 1
            self._count(refused.reply, turn, time.monotonic() - started, ceiling, tokens, refused=str(refused))
            raise
        except Exception as failed:
            # The client's failure (the provider's, after its retries; a transport's), raised on as itself and
            # marked, so the caller describes it as the client's and never as a defect (:meth:`defect`).
            self._client_failure = failed
            raise
        self._sent += 1
        self._count(reply, turn, time.monotonic() - started, ceiling, tokens)
        if reply.model != self.model:
            # The client's reply, from another model than it was handed for: the client's failure, not a defect.
            mismatch = ValueError(
                f"session {self.name!r} runs on {self.model!r}, and its client sent the turn to {reply.model!r}: "
                "hand it the client of the model it runs on"
            )
            self._client_failure = mismatch
            raise mismatch
        return reply

    def _count(
        self,
        reply: TurnReply,
        turn: int,
        wall_s: float,
        ceiling: TurnCeiling | None,
        tokens: int,
        *,
        refused: str | None = None,
    ) -> None:
        self._tally.record_turn(
            TurnCost.of(
                reply,
                session=self.name,
                role=self.role,
                round=self._round,
                turn=turn,
                wall_s=wall_s,
                refused=refused,
                admitted_on_estimate=self._budget.admitted_on_estimate(ceiling),
            )
        )
        self._budget.charge(reply, ceiling=ceiling, tokens=tokens)

    async def _answer(self, uses: Sequence[TurnToolUse]) -> None:
        """Run the reply's tool calls within the round's budget and answer each, with the round's notes after.

        A call the package's own code breaks on is answered as an error, the defect recorded; one of an action that
        broke before in this report raises what it raised (the module docstring)."""
        results: list[TurnBlock] = []
        ran = 0
        broken: set[str] = set()
        for use in uses:
            if self._used >= self._calls:
                results.append(TurnToolResult(use.id, self._not_run(), is_error=True))
                continue
            self._used += 1
            ran += 1
            if use.name != self._mount.name:
                refusal = f"refused: there is no tool {use.name!r}; the one tool is {self._mount.name!r}"
                results.append(TurnToolResult(use.id, refusal, is_error=True))
                continue
            action = self._action(use.input) or use.name
            if action in broken:
                results.append(TurnToolResult(use.id, _not_run_broken(action), is_error=True))
                continue
            self._last_call = self._spelled(use.name, use.input)
            try:
                outcome = await self._mount.call(use.input)
            except Exception as broke:
                defect = self._defect_of(broke)
                times = self._tally.record_tool_failure(
                    self.role,
                    self._round,
                    session=self.name,
                    call=use.id,
                    action=action,
                    error=type(broke).__name__,
                    raised_in=defect.raised_in,
                )
                if times > 1:
                    raise
                contain(
                    broke,
                    log=log,
                    what=f"a tool call broke and the report goes on without it: {defect.line()}",
                    level="error",
                )
                broken.add(action)
                self._told |= {action}
                results.append(TurnToolResult(use.id, _broke(action), is_error=True))
                continue
            text = self.capped(outcome.text)
            self._answered = MappingProxyType({**self._answered, use.id: canonical_digest(text)})
            results.append(TurnToolResult(use.id, text, is_error=outcome.is_error))
        self._tally.record_calls(self.role, self._round, ran)
        left = self._calls - self._used
        if left <= 0:
            self._closing = True
            results.append(TurnText(self._submit_now()))
        elif not self._warned and left <= self.limits.warn_before:
            self._warned = True
            results.append(
                TurnText(
                    f"[{self._used} of this round's {self._calls} tool calls used; {left} left. Finish reading and "
                    "write your answer.]"
                )
            )
        self._messages.append(TurnMessage("user", results))

    def _not_run(self) -> str:
        return f"not run: this round's {self._calls} tool calls are used up; answer now, without another call"

    def _submit_now(self) -> str:
        return (
            f"[This round's {self._calls} tool calls are used up. Answer now, in a message that calls no tool; "
            "another tool call ends the session with no answer.]"
        )

    def _append_user(self, blocks: list[TurnBlock]) -> None:
        """Append a user message, answering first any tool call the last reply left open. A user message the
        conversation already ends on (after a reply that was not kept, or a turn the budget refused) stays as it
        was, and the new one follows it, which the provider reads as one turn: nothing sent is ever changed.

        A call is left open only by the hard stop, after which the session is next sent to in a new round (whose
        :meth:`open_round` ends the stop), so its answer names the round that ran out and this one's fresh budget."""
        if self._messages and self._messages[-1].role == "assistant":
            open_calls = [block.id for block in self._messages[-1].content if isinstance(block, TurnToolUse)]
            answer = self._not_run() if self._closing else self._not_run_before()
            blocks = [*(TurnToolResult(call, answer, is_error=True) for call in open_calls), *blocks]
        if untold := [action for action in self._tally.broken_actions if action not in self._told]:
            self._told |= set(untold)
            blocks = [*blocks, TurnText(_broke_elsewhere(untold))]
        self._messages.append(TurnMessage("user", blocks))

    def _not_run_before(self) -> str:
        return (
            "not run: the previous round's tool calls were used up when this call was made; this round starts with a "
            f"fresh budget of {self._calls} tool calls"
        )

    def to_json(self) -> dict[str, Any]:  # Any: a JSON object
        """The session as a stored value, which :meth:`from_json` resumes (the module docstring says what it holds).

        :return: ``{"format", "name", "role", "model", "skill_digest", "tools_digest", "limits", "messages",
            "results", "state"}``; each of ``messages`` is that message's JSON text, so no store's key order reaches
            what a resume sends again.
        """
        dropped = set(self._answered) if self._mount.rederivable else set()
        messages = [
            _message_text(
                {
                    "role": message.role,
                    "content": [
                        {**block.to_json(), "content": ""} if _answers(block, dropped) else block.to_json()
                        for block in message.content
                    ],
                }
            )
            for message in self._messages
        ]
        return {
            "format": _FORMAT,
            "name": self.name,
            "role": self.role,
            "model": self.model,
            "skill_digest": self.skill_digest,
            "tools_digest": self.tools_digest(),
            "limits": self.limits.to_json(),
            "messages": messages,
            "results": [
                {"tool_use_id": call, "sha256": digest, "stored": "rederive" if call in dropped else "whole"}
                for call, digest in self._answered.items()
            ],
            "state": {
                "turns": self._sent,
                "round": self._round,
                "calls": self._calls,
                "calls_used": self._used,
                "warned": self._warned,
                "closing": self._closing,
            },
        }

    @classmethod
    async def from_json(
        cls,
        record: Mapping[str, Any],  # Any: a JSON object
        *,
        model: str,
        client: ToolTurnClient,
        mount: ToolMount,
        system: SkillText,
        tally: Tally,
        budget: ReportBudget,
    ) -> ToolSession:
        """Resume a stored session: the same model, system text and tool, its messages, and where its round stood.

        :param record: What :meth:`to_json` wrote.
        :param model: The model id the client sends to, which must be the one the session ran on.
        :param client: The client its next turns go through.
        :param mount: The tool, which re-derives each result body the record dropped.
        :param system: The role's system text, which must be the one the session started with.
        :param tally: The tally its next turns are counted in.
        :param budget: The budget that admits its next turns.
        :return: The session, ready for its next user message.
        :raises ValueError: A record of another format or out of shape; a model, system text or tool other than the
            stored one; a dropped result body the tool no longer answers the same.
        """
        if not isinstance(record, Mapping) or record.get("format") != _FORMAT:
            found = record.get("format") if isinstance(record, Mapping) else type(record).__name__
            raise ValueError(f"a stored session of format {found!r}; this build reads format {_FORMAT}")
        try:
            stored_model = record["model"]
            session = cls(
                name=record["name"],
                role=record["role"],
                model=model,
                client=client,
                mount=mount,
                system=system,
                tally=tally,
                budget=budget,
                limits=SessionLimits(**record["limits"]),
            )
            stored_skill, stored_tools = record["skill_digest"], record["tools_digest"]
            messages = [
                TurnMessage(message["role"], [block_from_json(block) for block in message["content"]])
                for message in (_message_of(text) for text in record["messages"])
            ]
            results = [(item["tool_use_id"], item["sha256"], item["stored"]) for item in record["results"]]
            state = record["state"]
            counters = (
                _count_of(state, "turns"),
                _count_of(state, "round"),
                _count_of(state, "calls"),
                _count_of(state, "calls_used"),
                _flag_of(state, "warned"),
                _flag_of(state, "closing"),
            )
        except (KeyError, TypeError, AttributeError) as missing:
            raise ValueError(f"a stored session out of shape: {missing!r} is missing or of the wrong type") from missing
        if stored_model != model:
            raise ValueError(
                f"session {session.name!r} ran on {stored_model!r}, and it is resumed on {model!r}: its thinking "
                "blocks are bound to the model that wrote them, so resume it on that model"
            )
        if stored_skill != session.skill_digest:
            raise ValueError(
                f"session {session.name!r} was started with system text {stored_skill[:12]}, and it is resumed with "
                f"{session.skill_digest[:12]}: resume it with the skill text it started from"
            )
        if stored_tools != session.tools_digest():
            raise ValueError(
                f"session {session.name!r} was started with another definition of tool {mount.name!r}: resume it "
                "with the tool it started with"
            )
        uses = {block.id: block for message in messages for block in message.content if isinstance(block, TurnToolUse)}
        bodies: dict[str, str] = {}
        for call, digest, stored in results:
            session._answered = MappingProxyType({**session._answered, call: digest})
            if stored != "rederive":
                continue
            if call not in uses:
                raise ValueError(f"a stored session drops the result of call {call!r}, which it holds no call for")
            outcome = await mount.call(uses[call].input)
            text = session.capped(outcome.text)
            if canonical_digest(text) != digest:
                raise ValueError(
                    f"call {call!r} ({uses[call].input!r}) no longer answers as it did when the session was stored, "
                    "so the session cannot be resumed as it was: the snapshot or the tool has changed"
                )
            bodies[call] = text
        session._messages = [
            TurnMessage(message.role, [_with_body(block, bodies) for block in message.content]) for message in messages
        ]
        (
            session._sent,
            session._round,
            session._calls,
            session._used,
            session._warned,
            session._closing,
        ) = counters
        return session


def _broke(action: str) -> str:
    """What the model reads of a call the package's own code broke on: nothing it could mend, so what to do instead."""
    return (
        f"failed: {action} broke on this call. The fault is the tool's, not your call's. Go on without it: read what "
        f"you need another way, or leave it out. If {action} breaks again, the report ends with nothing stored."
    )


def _not_run_broken(action: str) -> str:
    return f"not run: {action} broke on another call of this message; go on without it"


def _broke_elsewhere(actions: Sequence[str]) -> str:
    """The note that names what broke in another session of the report, before this session calls it too."""
    return (
        f"[{', '.join(actions)} broke while this report was being written. The fault is the tool's. Go on without "
        "it: if it breaks again, the report ends with nothing stored.]"
    )


def _message_text(message: Mapping[str, Any]) -> str:  # Any: a JSON object
    """A message as the text it is stored as: its JSON, keys in the order they were sent (the module docstring)."""
    return json.dumps(message, ensure_ascii=False, separators=(",", ":"))


def _message_of(text: Any) -> dict[str, Any]:  # Any: a stored value, checked here; a JSON object
    """A stored message read back from its text, keys in the order it was written; refused unless it is one.

    :raises TypeError: The stored value is not the text of a JSON object.
    """
    if not isinstance(text, str):
        raise TypeError(f"a stored message is its JSON text, not {type(text).__name__}")
    try:
        message = json.loads(text)
    except json.JSONDecodeError as unread:
        raise TypeError(f"a stored message is not JSON ({unread.msg})") from unread
    if not isinstance(message, dict):
        raise TypeError(f"a stored message is the text of a JSON object, not of {type(message).__name__}")
    return message


def _count_of(state: Mapping[str, Any], member: str) -> int:  # Any: a JSON object
    """A stored count, refused as out of shape unless it is a whole number of at least 0."""
    value = state[member]
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise TypeError(f"state.{member} is {value!r}, not a count")
    return value


def _flag_of(state: Mapping[str, Any], member: str) -> bool:  # Any: a JSON object
    """A stored flag, refused as out of shape unless it is a boolean."""
    value = state[member]
    if not isinstance(value, bool):
        raise TypeError(f"state.{member} is {value!r}, not true or false")
    return value


def _answers(block: TurnBlock, calls: Mapping[str, object] | set[str]) -> bool:
    """Whether ``block`` is the result of one of ``calls``."""
    return isinstance(block, TurnToolResult) and block.tool_use_id in calls


def _with_body(block: TurnBlock, bodies: Mapping[str, str]) -> TurnBlock:
    """A tool result with its body re-derived, where ``bodies`` holds one for its call; any other block unchanged."""
    if not isinstance(block, TurnToolResult) or block.tool_use_id not in bodies:
        return block
    return TurnToolResult(block.tool_use_id, bodies[block.tool_use_id], is_error=block.is_error)
