"""The negotiation loop: send the closest settings, and on a refusal learn it and send again, never failing for a lack.

:func:`negotiate` is the one implementation of "a model that lacks a request feature never fails the request" (owner
ruling, 2026-10-13), for the shipped client and for a host's own client alike, and lives in
:mod:`threetears.interfaces.negotiation`, where every chat model the family builds uses it too. This module keeps the
evals-shaped part: :class:`Negotiated` reports the served request's settings as a completion's ``sent_settings``,
and :class:`LearnedSettings` logs its lessons under this package's logger.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from threetears.evals.negotiation.settings import ProviderFamily, SettingFacts, WireSettings
from threetears.evals.schema import ClientRequestSettings
from threetears.evals.schema.logs import get_logger
from threetears.interfaces.negotiation import MAX_RESENDS, SettingRefusal
from threetears.interfaces.negotiation import LearnedSettings as SharedLearnedSettings
from threetears.interfaces.negotiation import Negotiated as SharedNegotiated
from threetears.interfaces.negotiation import WireSettings as SharedWireSettings
from threetears.interfaces.negotiation import negotiate as shared_negotiate

__all__ = ["MAX_RESENDS", "LearnedSettings", "Negotiated", "negotiate"]

log = get_logger(__name__)


class LearnedSettings(SharedLearnedSettings):
    """What providers refused, per provider and model, kept for as long as the callers that share it live.

    The shared store (:class:`threetears.interfaces.negotiation.LearnedSettings`), logging under
    ``threetears.evals.negotiation.loop``. The shipped client keeps one per
    :class:`~threetears.evals.providers.Catalogue`, every model sharing it.
    """

    def __init__(
        self,
        *,
        client: str = "eval.negotiation",
        declared_by: str = "declared",
        contradiction: str = "a declared fact the provider contradicts; correct where it was declared",
    ) -> None:
        """Know nothing yet; name the client and what declared its facts, for the log.

        :param client: The event name a learned fact's WARNING begins with, naming the client that learned it (the
            shipped client's is ``eval.providers``).
        :ptype client: str
        :param declared_by: What the declared facts are called in the log (``registry=unknown``, ``declared=refuses``).
        :ptype declared_by: str
        :param contradiction: What the log says when a refusal contradicts a declared fact: where to correct it.
        :ptype contradiction: str
        """
        super().__init__(client=client, declared_by=declared_by, contradiction=contradiction, logger=log)


@dataclass(frozen=True, slots=True, kw_only=True)
class Negotiated[R](SharedNegotiated[R]):
    """A served request: the caller's reply, what the request that produced it carried, and that as a completion
    reports it.

    :ivar reply: What the caller's ``send`` returned for the served request.
    :ivar wire: The settings the served request was built from.
    :ivar notes: Why each setting of ``wire`` moved from what was asked, one sentence each, for a log.
    :ivar refusals: The refusals the served request answered, in the order met.
    """

    wire: WireSettings

    @property
    def sent_settings(self) -> ClientRequestSettings | None:
        """What the served request carried, as the completion's ``sent_settings``: ``None`` when it named no cap."""
        return self.wire.reported()


def _reportable(wire: SharedWireSettings) -> WireSettings:
    """``wire`` as these settings: itself when it already is (asked as these, it is), else a copy."""
    if isinstance(wire, WireSettings):
        return wire
    return WireSettings(
        max_tokens=wire.max_tokens,
        temperature=wire.temperature,
        reasoning_effort=wire.reasoning_effort,
        reasoning_max_tokens=wire.reasoning_max_tokens,
        strict_output=wire.strict_output,
        unsent_reasoning_max_tokens=wire.unsent_reasoning_max_tokens,
    )


async def negotiate[R](
    asked: WireSettings,
    *,
    provider_family: ProviderFamily,
    model: str,
    provider: str | None = None,
    send: Callable[[WireSettings, SettingFacts], Awaitable[R]],
    read_refusal: Callable[[Exception], SettingRefusal | None],
    learned: LearnedSettings,
    declared: SettingFacts | None = None,
) -> Negotiated[R]:
    """Send the closest settings the model is known to take; on a recognised refusal, learn it and send again.

    :func:`threetears.interfaces.negotiation.negotiate`, whose rules this is, answering as :class:`Negotiated` so the
    served settings read as a completion's ``sent_settings``. Settings asked as :class:`WireSettings` reach ``send``
    as :class:`WireSettings`.

    :param asked: What the client was asked for, ``strict_output`` being this call's own enforcement.
    :ptype asked: WireSettings
    :param provider_family: The request shape the client speaks.
    :ptype provider_family: ProviderFamily
    :param model: The model id, as ``learned`` keys it.
    :ptype model: str
    :param provider: The provider as the caller names it; ``None`` for the family itself.
    :ptype provider: str | None
    :param send: The caller's request: given the settings to send and the facts they were chosen under, it sends one
        request and returns its reply, or raises what its transport raised.
    :ptype send: Callable[[WireSettings, SettingFacts], Awaitable[R]]
    :param read_refusal: The caller's reading of what ``send`` raised: a :class:`SettingRefusal`, or ``None``.
    :ptype read_refusal: Callable[[Exception], SettingRefusal | None]
    :param learned: The store of learned facts, shared as the caller chooses.
    :ptype learned: LearnedSettings
    :param declared: What the caller knows of the model before any request; ``None`` for nothing.
    :ptype declared: SettingFacts | None
    :return: The reply, with the settings the served request carried.
    :rtype: Negotiated[R]
    :raises Exception: What ``send`` raised, unchanged, for a failure the loop does not answer.
    """
    served = await shared_negotiate(
        asked,
        provider_family=provider_family,
        model=model,
        provider=provider,
        send=send,
        read_refusal=read_refusal,
        learned=learned,
        declared=declared,
    )
    return Negotiated(reply=served.reply, wire=_reportable(served.wire), notes=served.notes, refusals=served.refusals)
