"""A completion client whose calls count in the run's cost cap, one call at a time, through one cell's sink.

A cell's paid calls are what a run's cost cap counts, once the cell's result is recorded; the cap is read
between cells and refuses no call made through this. (The engine's own judging is admitted against the cap before a
cell's judge phase, apart from this wrapper.) :class:`CappedCompletion` reports a cell's spend as it goes,
for a completion client, written once: when each call returns it adds what the call cost to the cell's sink
(:meth:`~threetears.evals.kernel.candidate_kind.CellSink.add_spend`).

The engine wraps its own cell-side clients in it — the simulated user's
(:func:`~threetears.evals.run.conversation.drive_conversation`) — and a host's kind wraps its candidate's client
the same way. :func:`call_ceiling` is the pricing a launch does before anything is spent, for a call made through
``generate`` or through something else (a judge request, whose service sends it).

**What a ceiling is comes from the client** (:meth:`~threetears.evals.schema.completion.PricedCompletion.price_ceiling`):
the engine knows neither a model's rates nor the output cap the client was built with. A client with no
``price_ceiling``, or one answering ``None``, is unpriced.

**A client may refresh its prices before they are read.** ``price_ceiling`` is synchronous, so a client whose rates
come from somewhere that goes stale (the shipped client's catalogue) offers ``async refresh_prices()``, and the engine
awaits it through :func:`refresh_prices` before it prices a call: a client idle for hours is priced from fresh rates,
not refused for old ones. A client without one is priced from what it holds.
"""

from __future__ import annotations

import json
import math
import unicodedata
from collections.abc import Mapping, Sequence
from typing import Any, Final, Protocol, runtime_checkable

from threetears.evals.kernel.candidate_kind import CellPending, CellSink
from threetears.evals.kernel.usage_capture import CallUsage
from threetears.evals.schema.completion import CompletionGenerator
from threetears.evals.schema.turns import TurnMessage, TurnToolSpec

__all__ = [
    "PROMPT_FRAMING_TOKENS",
    "CappedCompletion",
    "call_ceiling",
    "ceiling_is_estimate",
    "character_token_bound",
    "prompt_token_bound",
    "refresh_prices",
    "text_token_bound",
    "turn_prompt_token_bound",
    "unpriced_because",
]

#: The tokens :func:`prompt_token_bound` allows for a prompt's framing beyond its text (role markers, a schema's
#: re-encoding).
PROMPT_FRAMING_TOKENS: Final = 2048


def text_token_bound(text: str) -> int:
    """The most tokens a tokenizer can read ``text`` as: one per UTF-8 byte, as written or after NFKC normalisation,
    whichever is more (a normalising tokenizer can expand a compatibility character: ``U+FDFA`` is 3 bytes, 33 after).

    The one rule a prompt's text is counted by: :func:`prompt_token_bound` counts each text it sends by it, and a claim
    verify step's evidence bound counts the headings it prices by it, and its characters by
    :func:`character_token_bound`, which never counts less. The two bounds must count alike, or a priced prompt could
    hold less than the prompt it stands for; change one only with the other.

    :param text: The text.
    :return: The bound, in tokens.
    """
    return max(
        len(text.encode("utf-8", errors="surrogatepass")),
        len(unicodedata.normalize("NFKC", text).encode("utf-8", errors="surrogatepass")),
    )


def character_token_bound(character: str) -> int:
    """One character's share of :func:`text_token_bound`: its UTF-8 bytes as written or decomposed (NFKD), whichever is
    more.

    Summed over any of a text's characters it is at or above both the bytes those characters take and the bytes of
    their NFKC normal form, whatever surrounds them: NFKC decomposes each character on its own, reorders marks and
    composes, and composing never lengthens. A character's own NFKC form is not such a share: a mark that composes
    with its neighbour alone may be kept apart in a text, where another mark reorders between them. So a bound that
    prices characters it has not seen together (the widest a step can read) prices each at this.

    :param character: One character.
    :return: Its share, in tokens.
    """
    return max(
        len(character.encode("utf-8", errors="surrogatepass")),
        len(unicodedata.normalize("NFKD", character).encode("utf-8", errors="surrogatepass")),
    )


def prompt_token_bound(system: str, user: str, response_format: Mapping[str, Any] | None) -> int:  # Any: JSON
    """A bound on the prompt tokens a call sends, never below what the provider bills: one per UTF-8 byte.

    No token of a byte-level tokenizer is shorter than a byte, so one per byte of each text (and of the directive,
    written out as JSON either way), plus :data:`PROMPT_FRAMING_TOKENS` for the framing around them, is at or above
    any such tokenizer's count, however densely the text tokenizes. The shipped client prices a call's ceiling on it
    (:meth:`~threetears.evals.providers.Model.price_ceiling`). It is a bound, well above the bill (about 1.7 times it
    for a JSON-heavy request, 4 for prose), so the analysis generation does not log it as the request's size: its
    ``approx_input_tokens`` line is a separate characters-over-two ballpark of the same request.

    :param system: The system prompt the call sends.
    :param user: The user message the call sends.
    :param response_format: The provider directive the call sends, or ``None``.
    :return: The bound, in tokens.
    """
    bound = text_token_bound(system) + text_token_bound(user) + PROMPT_FRAMING_TOKENS
    if response_format is not None:
        written = json.dumps(response_format, ensure_ascii=False, default=str)
        bound += max(text_token_bound(written), len(json.dumps(response_format, default=str)))
    return bound


def turn_prompt_token_bound(system: str, messages: Sequence[TurnMessage], tools: Sequence[TurnToolSpec]) -> int:
    """A bound on the prompt tokens one tool turn sends: :func:`prompt_token_bound` over its system prompt and the
    JSON of every block and tool definition it carries.

    The one bound a turn's prompt is held to, for its price ceiling
    (:meth:`~threetears.evals.providers.Model.turn_price_ceiling`) and for a report budget counted in tokens, so the
    two never measure one turn differently.

    :param system: The system prompt the turn sends.
    :param messages: The conversation it sends.
    :param tools: The tools it sends.
    :return: The bound, in tokens.
    """
    sent = json.dumps(
        [message.to_json() for message in messages] + [tool.to_json() for tool in tools], ensure_ascii=False
    )
    return prompt_token_bound(system, sent, None)


@runtime_checkable
class _PricesItsCalls(Protocol):
    """A client that can bound what one call costs before it is made."""

    def price_ceiling(
        self, *, system: str, user: str, response_format: dict[str, Any] | None = None
    ) -> float | None: ...  # pragma: no cover — protocol


@runtime_checkable
class _SaysWhetherItEstimates(Protocol):
    """A client that says whether its ``price_ceiling`` is an estimate (the shipped ``Model``'s
    ``ceiling_is_estimate``)."""

    def ceiling_is_estimate(self) -> bool: ...  # pragma: no cover — protocol


def ceiling_is_estimate(client: object) -> bool:
    """Whether ``client``'s price ceilings are estimates: bounds on rates its host's pricer does not guarantee.

    Read beside :func:`call_ceiling`, which answers the dollars, by whoever builds a
    :class:`~threetears.evals.run.CallCeiling` from them, so a run's cap says when it was checked against estimates.
    A client with no ``ceiling_is_estimate()`` (a host's own client, which prices its own calls) is read as a true
    bound, as its ``price_ceiling`` says it is; a wrapper forwards the shipped client's.

    :param client: The client a call will be made on.
    :return: Whether its ceilings are estimates.
    """
    return isinstance(client, _SaysWhetherItEstimates) and client.ceiling_is_estimate() is True


async def refresh_prices(client: object) -> None:
    """Bring ``client``'s prices up to date before its calls are priced: await its ``refresh_prices()``, if it has one.

    :param client: The client whose calls are about to be priced.
    """
    refresh = getattr(client, "refresh_prices", None)
    if callable(refresh):
        await refresh()


def unpriced_because(client: object) -> str:
    """Why ``client`` gives no price ceiling for a call: its own words when it offers them, else what the engine saw.

    Read beside :func:`call_ceiling` when it answers ``None``, by whoever refuses or discloses the unpriced call. A
    client that says why offers ``price_ceiling_refusal()`` (the shipped ``Model`` does: a catalogue that could not be
    read, a model no row prices); one that does not is named, with what it did.

    :param client: The client a call will be made on, whose ceiling was ``None``.
    :return: Why there is no ceiling, in a clause a refusal quotes.
    """
    name = getattr(client, "model_name", None)
    model = f"{name!r}" if isinstance(name, str) else "the model"
    if not isinstance(client, _PricesItsCalls):
        return f"the host's client for {model} has no price_ceiling, so it bounds no call"
    explain = getattr(client, "price_ceiling_refusal", None)
    if callable(explain):
        why = explain()
        if isinstance(why, str) and why.strip():
            return why
    return f"the host's client for {model} answered no price ceiling and gave no reason"


def call_ceiling(
    client: object,
    *,
    system: str,
    user: str,
    response_format: dict[str, Any] | None = None,
    attempts: int = 1,
) -> float | None:
    """The most ``attempts`` requests of one prompt pair on ``client`` can cost, or ``None`` when it cannot say.

    :param client: The client the call will be made on.
    :param system: The system prompt the call sends.
    :param user: The user message the call sends.
    :param response_format: The provider directive the call sends, or ``None``.
    :param attempts: How many requests the call can become in the engine's own hands — a judge's parse retry
        (:data:`~threetears.evals.run.judge.JUDGE_CALL_ATTEMPTS`) re-sends the same pair. The client's
        own re-sends are already inside its ceiling.
    :return: The ceiling in dollars; ``None`` for a client with no ``price_ceiling``, or one that answered ``None``.
    :raises ValueError: ``attempts`` is below 1, or the client answered an amount that is negative or not finite.
    """
    if attempts < 1:
        raise ValueError(f"a call is at least one request; got attempts={attempts}")
    if not isinstance(client, _PricesItsCalls):
        return None
    ceiling = client.price_ceiling(system=system, user=user, response_format=response_format)
    if ceiling is None:
        return None
    if isinstance(ceiling, bool) or not isinstance(ceiling, int | float) or not math.isfinite(ceiling) or ceiling < 0:
        raise ValueError(
            f"{type(client).__name__} priced a call at {ceiling!r}; a ceiling is a finite amount, 0 or more"
        )
    return float(ceiling) * attempts


class CappedCompletion:
    """One cell's view of a completion client: every call's cost counted in the cell's spend as it returns.

    Per cell, since the sink is. It owns nothing — the client it forwards to is whoever built it — so it has no
    lifecycle of its own. What a call returns is handed back unchanged, so a caller reading its usage reads it
    as it would off the client.
    """

    def __init__(self, inner: CompletionGenerator, *, sink: CellSink, source: CellPending) -> None:
        """Bind the client, the cell's sink, and whose spend its calls are.

        :param inner: The client every call is forwarded to.
        :param sink: The cell's sink, which counts each call's cost.
        :param source: Whose spend the calls are — ``simulator`` for the simulated user's, ``candidate`` for a
            candidate's own.
        """
        self._inner = inner
        self._sink = sink
        self._source: CellPending = source

    async def generate(self, *, system: str, user: str, response_format: dict[str, Any] | None = None) -> Any:
        """Make the call, and count what it cost in the cell's spend.

        :param system: The system prompt.
        :param user: The user message.
        :param response_format: The provider directive, or ``None``.
        :return: The client's completion, unchanged.
        """
        await refresh_prices(self._inner)
        # A call that raises — or is cancelled — returns no cost to count; whatever it was billed is unknown here, and
        # the cell's own record reports what its caller learned of it.
        result = await self._inner.generate(system=system, user=user, response_format=response_format)
        # The spend alone: what the call cost is counted whatever else the completion holds, and a cap reads nothing a
        # candidate's call was sent with. The simulator's sent settings are read by its own caller, after this has
        # counted the call, so a refused ``sent_settings`` never leaves a paid call uncounted.
        self._sink.add_spend(self._source, CallUsage.billed(result).cost_usd)
        return result
