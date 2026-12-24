"""The negotiation loop: send the closest settings, and on a refusal learn it and send again, never failing for a lack.

:func:`negotiate` is the one implementation of "a model that lacks a request feature never fails the request" (owner
ruling, 2026-10-13), for any client of a model's request settings. The caller brings the sending
(``send``, its own HTTP or SDK call) and the reading of a failure (``read_refusal``, usually one of the shipped
readers over the status and body it saw); the loop chooses what to send (:func:`closest_settings`), decides whether a
refusal is one to answer, in what order, and how often, keeps what a served request proved
(:class:`LearnedSettings`, for the store's life: the process, or the factory that keeps it) and says what the served
request carried (:class:`Negotiated`), which is what the caller's completion reports.

This package depends on nothing, so it takes its one logger from the standard library, under
``threetears.interfaces``; a store hands its lessons to the logger its owner gives it (:class:`LearnedSettings`).
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType
from typing import assert_never

from threetears.interfaces.negotiation.answers import MAX_RESENDS, Answering, Carried
from threetears.interfaces.negotiation.refusals import SettingRefusal
from threetears.interfaces.negotiation.settings import (
    ProviderFamily,
    SettingFacts,
    WireSettings,
    closest_settings,
    reasons,
)

__all__ = ["MAX_RESENDS", "LearnedSettings", "Negotiated", "negotiate"]

#: The package's logger root. A library prints nothing unless its host says so, so it carries one null handler.
_PACKAGE_LOGGER = "threetears.interfaces"
logging.getLogger(_PACKAGE_LOGGER).addHandler(logging.NullHandler())

log = logging.getLogger(__name__)


class LearnedSettings:
    """What providers refused, per provider and model, kept for as long as the callers that share it live.

    One store is shared by every client that should not meet a refusal another already met: the process keeps one
    for every model the family builds (:func:`~threetears.interfaces.negotiation.shared_learned_settings`), and a
    client of its own keeps one per process or per client factory, as it chooses. **A
    learned fact lasts for the store's life**, which is the process, or the factory that keeps it: nothing expires
    it, except :meth:`forget`. Not persisted: a provider may start accepting
    a setting, and each completion already records what its request carried. A refusal wins over what the provider
    published of the model; a deployment's override wins over both. A lesson nothing declared is logged at INFO, and
    one that contradicts a declaration (the override or the published facts) at WARNING, as the declaration's error.

    Only what a served request proved is kept (:func:`negotiate` decides which refusals those are), and never a
    router's refusal to place an enforced request (``enforcement``): a 404 can be an outage, so each call starts
    enforced and drops enforcement for that call alone. A temperature refused while the request reasoned is kept as
    a refusal beside reasoning (:attr:`SettingFacts.temperature_beside_reasoning`), so a call that does not reason
    still sends one.

    Safe under concurrent calls, on one event loop or across threads: each fact is read and added under a lock, and
    calls refused together each resend; the first to be served records the fact, and it is logged once.
    """

    def __init__(
        self,
        *,
        client: str = "threetears.negotiation",
        declared_by: str = "declared",
        contradiction: str = "a declared fact the provider contradicts; correct where it was declared",
        logger: logging.Logger | None = None,
    ) -> None:
        """Know nothing yet; name the client and what declared its facts, for the log.

        :param client: The event name a learned fact's log line begins with, naming the client that learned it.
        :ptype client: str
        :param declared_by: What the declared facts are called in the log (``registry=unknown``, ``declared=refuses``).
        :ptype declared_by: str
        :param contradiction: What the log says when a refusal contradicts a declared fact: where to correct it.
        :ptype contradiction: str
        :param logger: Where a learned fact's log line goes; ``None`` for this module's own logger.
        :ptype logger: logging.Logger | None
        """
        self._client = client
        self._declared_by = declared_by
        self._contradiction = contradiction
        self._log = logger if logger is not None else log
        # One entry per (provider, model) a refusal taught (a handful), so a frozen map rebuilt whole on a lesson.
        self._facts: Mapping[tuple[str, str], SettingFacts] = MappingProxyType({})
        self._lock = threading.Lock()

    def facts(self, provider: str, model: str) -> SettingFacts:
        """What has been learned of ``model`` on ``provider``; every fact unknown until a refusal.

        :param provider: The provider as the caller names it (:func:`negotiate`'s ``provider``).
        :ptype provider: str
        :param model: The model id.
        :ptype model: str
        :return: The learned facts.
        :rtype: SettingFacts
        """
        with self._lock:
            return self._facts.get((provider, model), SettingFacts())

    def forget(self, provider: str, model: str) -> None:
        """Drop what was learned of ``model`` on ``provider``, so its next request is sent as asked again.

        For an operator who knows the provider changed the model: nothing else expires a learned fact.

        :param provider: The provider as the caller names it.
        :ptype provider: str
        :param model: The model id.
        :ptype model: str
        """
        with self._lock:
            self._facts = MappingProxyType({key: held for key, held in self._facts.items() if key != (provider, model)})

    def learn(
        self,
        provider: str,
        model: str,
        refusals: Sequence[SettingRefusal],
        *,
        declared: SettingFacts,
        sent: WireSettings | str,
    ) -> None:
        """Keep what each refusal of a call says, now that the request without those settings was served.

        Logs each fact not already known once, with the provider's message (at most 500 characters; never
        a whole body), what the declared facts said of it, and what the served request carried in its place. An
        ``enforcement`` refusal is never kept, whoever hands it here: enforcement is dropped per call.

        :param provider: The provider as the caller names it.
        :ptype provider: str
        :param model: The model id.
        :ptype model: str
        :param refusals: The call's refusals the served request proved, in the order met.
        :ptype refusals: Sequence[SettingRefusal]
        :param declared: What the caller declared of the model, for the log.
        :ptype declared: SettingFacts
        :param sent: What the served request carried: its settings, or a line saying what its body carried.
        :ptype sent: WireSettings | str
        """
        served = sent if isinstance(sent, str) else _settings_text(sent)
        for refusal in refusals:
            if refusal.setting == "enforcement":
                continue
            with self._lock:
                known = self._facts.get((provider, model), SettingFacts())
                taught = refusal.teach(known)
                if taught == known:
                    continue
                self._facts = MappingProxyType({**self._facts, (provider, model): taught})
            said = self._said(refusal, declared)
            # A fact nothing declared is routine to learn (every process learns it once); one a declaration said the
            # model accepts is a declaration to correct.
            self._log.log(
                logging.WARNING if said.startswith("accepts") else logging.INFO,
                "%s model refuses %s provider=%s model=%s %s=%s; the request was resent as %s and is sent so for the "
                "rest of this store's life: %s",
                self._client,
                refusal.label,
                provider,
                model,
                self._declared_by,
                said,
                served,
                refusal.message[:500],
            )

    def _said(self, refusal: SettingRefusal, declared: SettingFacts) -> str:
        """What the declared facts said of the refused setting: ``unknown``, ``refuses``, or a contradiction."""
        temperature = declared.accepts_temperature
        if refusal.beside_reasoning and declared.temperature_beside_reasoning is not None:
            temperature = declared.temperature_beside_reasoning
        cap = declared.max_output_tokens
        said = {
            "temperature": temperature,
            "budget": declared.reasoning_budget,
            "adaptive": declared.adaptive_reasoning,
            "disable": declared.reasoning_disable,
            "format": declared.structured_output,
            "effort": None if declared.reasoning_efforts is None else bool(declared.reasoning_efforts),
            "effort_word": None if declared.reasoning_efforts is None else refusal.word in declared.reasoning_efforts,
            "max_tokens": None if cap is None or refusal.limit is None else cap > refusal.limit,
            "tool_choice": declared.forced_tool_choice,
            "parameter": False if refusal.parameter in declared.refused_parameters else None,
            "thinking_binding": None,
            "enforcement": declared.enforcement,
        }[refusal.setting]
        if said is None:
            return "unknown"
        return f"accepts ({self._contradiction})" if said else "refuses"


def _settings_text(sent: WireSettings) -> str:
    """``sent`` as one line for the log."""
    reasoning = (
        f"budget {sent.reasoning_max_tokens}"
        if sent.reasoning_max_tokens is not None
        else f"effort {sent.reasoning_effort!r}"
        if sent.reasoning_effort is not None
        else "no reasoning parameter"
    )
    temperature = "no temperature" if sent.temperature is None else f"temperature {sent.temperature}"
    strict = "enforced" if sent.strict_output else "unenforced"
    return f"max_tokens={sent.max_tokens}, {reasoning}, {temperature}, {strict}"


@dataclass(frozen=True, slots=True, kw_only=True)
class Negotiated[R]:
    """A served request: the caller's reply, and what the request that produced it carried.

    A host whose completion reports the sent settings in a shape of its own subclasses this and adds the property
    (a completion's ``sent_settings``).

    :ivar reply: What the caller's ``send`` returned for the served request.
    :ivar wire: The settings the served request was built from.
    :ivar notes: Why each setting of ``wire`` moved from what was asked, one sentence each, for a log.
    :ivar refusals: The refusals the served request answered, in the order met: what it was sent without, or moved
        for. A temperature dropped for a router's 404 and then put back, since dropping it alone did not place
        the request, is not among them. Each but ``enforcement`` is learned, except a temperature dropped for a
        404 when a later refusal was answered before the request was served (it proved nothing).
    """

    reply: R
    wire: WireSettings
    notes: tuple[str, ...]
    refusals: tuple[SettingRefusal, ...]

    @property
    def temperature(self) -> float | None:
        """The temperature the served request carried, as the completion's ``temperature``: ``None`` for none."""
        return self.wire.temperature


async def negotiate[R, W: WireSettings](
    asked: W,
    *,
    provider_family: ProviderFamily,
    model: str,
    provider: str | None = None,
    send: Callable[[W, SettingFacts], Awaitable[R]],
    read_refusal: Callable[[Exception], SettingRefusal | None],
    learned: LearnedSettings,
    declared: SettingFacts | None = None,
    override: SettingFacts | None = None,
) -> Negotiated[R]:
    """Send the closest settings the model is known to take; on a recognised refusal, learn it and send again.

    **What is sent.** :func:`closest_settings` over what is known of the model: what ``learned`` holds, over what the
    caller ``declared``, re-read at every attempt (another client sharing ``learned`` may have learned since).
    ``send`` builds its request from the settings it is handed (and, where its request shape depends on more than
    the settings, from the facts it is handed beside them: Anthropic's thinking, :func:`anthropic_thinking`).

    **What is answered.** When ``send`` raises, ``read_refusal`` reads the exception. A refusal is answered only
    when it is of a setting the refused request carried, and not one this call already answered, with a resend at
    the closest settings the model then takes, at most once per setting and :data:`MAX_RESENDS` times per call. A
    request the provider refused generated nothing, so a resend is not a hidden retry, and the call's price is one
    request's; its time is not: each refused send takes what one ``send`` takes, so a wall-clock ceiling around this
    call allows ``MAX_RESENDS`` more of them past the served request's. One ``send`` may itself send its request
    more than once: a client may resend a call the provider declined, within one request's timeout. In particular:

    * **A router's 404 under enforcement** (``enforcement``, naming nothing) is answered in a fixed order, whatever
      the facts say: a temperature the request carried goes first, keeping enforcement (a catalogue listing
      ``temperature`` says only that SOME endpoint takes one, never that one endpoint takes it beside the request's
      other parameters). If the resend without it is refused the same way, the temperature is put back and
      enforcement goes, for this call alone.
    * **An effort word refused** with the list of words the model takes is learned with that list, and the request
      resent once at the closest of them. Refused with no list, it is resent once at the closest word left. A second
      effort refusal in the call, of any word or of the parameter, is read as the parameter: the model is learned to
      take no effort word, and the request goes with none (on an Anthropic model that takes a budget, as a budget),
      so a call never walks the ladder into a failure.
    * **A temperature refused while the request reasoned** (an effort word other than ``none``, or a budget) is
      answered and learned as a refusal beside reasoning only: a call that does not reason still sends one.

    **What is learned.** Once a request is served, what it proved is kept in ``learned`` for the store's life (the
    process, or the factory that keeps it) and logged once (at INFO, or at WARNING where it contradicts what was
    declared): every refusal it answered, except
    enforcement, which is never kept (a 404 can be an outage, and a client must not stay unenforced for life), and
    except a temperature dropped for a 404, which is kept only when the request that dropped it alone was the one
    served.

    **What propagates.** Anything ``read_refusal`` does not read as a refusal, a refusal of a setting the request
    did not carry or the call already answered, one that would teach nothing new, and the one after the
    :data:`MAX_RESENDS`-th resend, is raised as ``send`` raised it. When what is raised is a refusal the reader
    recognised, what the call's earlier resends proved is kept first (the provider refused something else once each
    was gone), so a model refusing more settings than one call answers is sent right within a few calls.

    :param asked: What the client was asked for, ``strict_output`` being this call's own enforcement.
    :ptype asked: W
    :param provider_family: The request shape the client speaks.
    :ptype provider_family: ProviderFamily
    :param model: The model id, as ``learned`` keys it.
    :ptype model: str
    :param provider: The provider as the caller names it, which ``learned`` keys the model under and the log names;
        ``None`` for the family itself.
    :ptype provider: str | None
    :param send: The caller's request: given the settings to send and the facts they were chosen under, it sends one
        request and returns its reply, or raises what its transport raised.
    :ptype send: Callable[[W, SettingFacts], Awaitable[R]]
    :param read_refusal: The caller's reading of what ``send`` raised: a :class:`SettingRefusal`, or ``None`` for
        anything else. Usually one of the shipped readers over the status and body the exception carries.
    :ptype read_refusal: Callable[[Exception], SettingRefusal | None]
    :param learned: The store of learned facts, shared as the caller chooses.
    :ptype learned: LearnedSettings
    :param declared: What the caller knows of the model before any request (a registry's capabilities, a router's
        catalogue through :func:`~threetears.interfaces.negotiation.facts_from_router_catalogue`), below what was
        learned; ``None`` for nothing.
    :ptype declared: SettingFacts | None
    :param override: A deployment's override of the model, above what was learned (the order
        :func:`~threetears.interfaces.negotiation.request_facts` reads in); ``None`` for none.
    :ptype override: SettingFacts | None
    :return: The reply, with the settings the served request carried.
    :rtype: Negotiated[R]
    :raises Exception: What ``send`` raised, unchanged, for a failure the loop does not answer.
    """
    known = declared if declared is not None else SettingFacts()
    above = override if override is not None else SettingFacts()
    key = provider if provider is not None else provider_family
    answering = Answering()
    while True:
        facts = above.over(learned.facts(key, model)).over(known)
        for refusal in answering.refusals:
            facts = refusal.teach(facts)
        wire, notes = closest_settings(asked, facts, provider_family)
        try:
            reply = await send(wire, facts)
        except Exception as exc:
            carried = Carried(
                enforced=wire.strict_output,
                temperature=wire.temperature is not None,
                reasons=reasons(wire.reasoning_effort, wire.reasoning_max_tokens),
                effort_word=wire.reasoning_effort,
            )
            read = read_refusal(exc)
            step = answering.answer(read, carried)
            if step is None or not _carried(step[0], wire, facts, provider_family) or step[0].teach(facts) == facts:
                if proved := answering.proved_before(read):
                    learned.learn(key, model, proved, declared=above.over(known), sent=wire)
                raise
            answering = step[1]
            continue
        if proved := answering.proved():
            learned.learn(key, model, proved, declared=above.over(known), sent=wire)
        return Negotiated(reply=reply, wire=wire, notes=notes, refusals=answering.refusals)


def _carried(refusal: SettingRefusal, wire: WireSettings, facts: SettingFacts, family: ProviderFamily) -> bool:
    """Whether the request built from ``wire`` under ``facts`` carried the setting ``refusal`` is of."""
    effort = wire.reasoning_effort
    # Anthropic's `none` is thinking disabled, not an effort parameter.
    reasoning = effort is not None and not (family == "anthropic" and effort == "none")
    match refusal.setting:
        case "temperature":
            return wire.temperature is not None
        case "effort_word":
            return reasoning and refusal.word == effort
        case "effort":
            return reasoning
        case "budget":
            return wire.reasoning_max_tokens is not None
        case "adaptive":
            return family == "anthropic" and effort not in (None, "none") and facts.adaptive_reasoning is not False
        case "disable":
            return effort == "none"
        case "max_tokens":
            return wire.max_tokens is not None and refusal.limit is not None and refusal.limit < wire.max_tokens
        case "format" | "enforcement":
            return wire.strict_output
        case "tool_choice" | "parameter" | "thinking_binding":
            # Settings a body carries and these settings never do: a request built from them did not carry one.
            return False
        case _:
            assert_never(refusal.setting)
