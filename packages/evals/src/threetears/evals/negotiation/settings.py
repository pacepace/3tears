"""What to send a model for what a client was asked: the closest settings it is known to accept.

The rules live in :mod:`threetears.interfaces.negotiation`, which every chat model the family builds applies too; this
module keeps the evals-shaped part: :class:`WireSettings` with :meth:`WireSettings.reported`, the sent settings as a
completion's ``sent_settings``, and :func:`wire_settings_for`, the engine's request settings as asked ones.
"""

from __future__ import annotations

from dataclasses import dataclass

from threetears.evals.schema import ClientRequestSettings
from threetears.interfaces.negotiation import (
    ANTHROPIC_MIN_THINKING_BUDGET,
    BUDGET_SHARES,
    EFFORT_LADDER,
    ProviderFamily,
    SettingFacts,
    anthropic_thinking,
    reasons,
)
from threetears.interfaces.negotiation import WireSettings as SharedWireSettings
from threetears.interfaces.negotiation import closest_settings as shared_closest_settings

__all__ = [
    "ANTHROPIC_MIN_THINKING_BUDGET",
    "BUDGET_SHARES",
    "EFFORT_LADDER",
    "ProviderFamily",
    "SettingFacts",
    "WireSettings",
    "anthropic_thinking",
    "closest_settings",
    "reasons",
    "wire_settings_for",
]


@dataclass(frozen=True, slots=True, kw_only=True)
class WireSettings(SharedWireSettings):
    """Request settings as a client is asked for them, or as one request carries them, reported as a completion's.

    The shared shape (:class:`threetears.interfaces.negotiation.WireSettings`), with the report the engine reads.
    :func:`closest_settings` returns the sent settings of the asked one's class, so settings asked as these come back
    as these. A client can be built with no output cap and with a temperature, which
    :class:`~threetears.evals.schema.ClientRequestSettings` does not hold, which is why this shape sits beside it.
    """

    def reported(self) -> ClientRequestSettings | None:
        """These settings as a completion's ``sent_settings``, or ``None`` when they name no output cap.

        :return: The settings value; the temperature is not part of it (a completion reports it as ``temperature``).
        :rtype: ClientRequestSettings | None
        """
        if self.max_tokens is None:
            return None
        return ClientRequestSettings(
            max_tokens=self.max_tokens,
            reasoning_max_tokens=self.reasoning_max_tokens,
            reasoning_effort=self.reasoning_effort,
            strict_output=self.strict_output,
            unsent_reasoning_max_tokens=self.unsent_reasoning_max_tokens,
        )


def closest_settings(
    asked: WireSettings, facts: SettingFacts, provider_family: ProviderFamily
) -> tuple[WireSettings, tuple[str, ...]]:
    """What to send for ``asked``: the closest settings ``facts`` say the model accepts, and why each one moved.

    :func:`threetears.interfaces.negotiation.closest_settings`, whose rules these are, for settings asked as these.

    :param asked: What the client was asked for, ``strict_output`` being the call's own.
    :ptype asked: WireSettings
    :param facts: What is known of the model.
    :ptype facts: SettingFacts
    :param provider_family: The request shape the client speaks.
    :ptype provider_family: ProviderFamily
    :return: The settings the request carries, and one sentence per setting that moved, for a log.
    :rtype: tuple[WireSettings, tuple[str, ...]]
    :raises ValueError: ``asked`` carries a reasoning budget not below its ``max_tokens``, naming both.
    """
    return shared_closest_settings(asked, facts, provider_family)


def wire_settings_for(settings: ClientRequestSettings, temperature: float | None) -> WireSettings:
    """What a client asks for when it is asked for ``settings`` at ``temperature``: the engine's values, as wire ones.

    A host's own client is built from the request settings the engine stamps on a run for a role
    (:data:`~threetears.evals.run.JUDGE_REQUEST_SETTINGS`, :data:`~threetears.evals.run.SIMULATOR_REQUEST_SETTINGS`)
    and the temperature the engine names on each request for a client; this builds what
    :func:`~threetears.evals.negotiation.negotiate` takes as ``asked`` from them, so a host never hand-copies the
    engine's constants and never drifts from what the run records as asked. ``strict_output`` is the role's asked
    enforcement; a client whose calls differ (one without a reply format) replaces it per call.

    :param settings: The request settings the client is asked for.
    :ptype settings: ClientRequestSettings
    :param temperature: The temperature it is asked for, or ``None`` for none.
    :ptype temperature: float | None
    :return: The asked settings, every field as ``settings`` holds it.
    :rtype: WireSettings
    """
    return WireSettings(
        max_tokens=settings.max_tokens,
        temperature=temperature,
        reasoning_effort=settings.reasoning_effort,
        reasoning_max_tokens=settings.reasoning_max_tokens,
        strict_output=settings.strict_output,
    )
