"""Request negotiation: a client that never fails a request because a model lacks a setting.

A client is asked for request settings (an output cap, a temperature or other sampling parameter, a reasoning word or
budget, a forced tool call, an enforced reply format), and the model it calls may not take all of them. None of that
may fail the request. Nothing here tracks a model: every fact comes from the provider, as what it publishes of the
model or as a refusal it answered, kept per (provider, model).

* :class:`SettingFacts` is what is known of one model; :func:`closest_settings` and :func:`closest_effort` choose
  the settings to send for what was asked (:class:`WireSettings`), and :class:`BodyNegotiation` applies the same facts
  to a whole JSON request body (:class:`PreparedBody`).
* :func:`read_anthropic_refusal`, :func:`read_openai_refusal` and :func:`read_router_refusal` read a refusal
  (:class:`SettingRefusal`, of a :data:`RefusedSetting`) off the status and body each wire answers with, structured
  fields first; :meth:`SettingRefusal.teach` adds what it says to the facts.
* :func:`negotiate` sends a client's settings and answers refusals with resends, at most :data:`MAX_RESENDS` per
  call; :class:`BodyNegotiation` does the same for one request body, at the client's own seam (an SDK middleware, an
  HTTP client's auth flow). Both keep what a served request proved in a :class:`LearnedSettings`.
* :func:`request_facts` is the one read of what is known of a model: a deployment's override, over the process's
  learned layer (:func:`shared_learned_settings`), over what the provider published, the declared layers coming from
  the source a package registers (:func:`set_declared_facts_source`, :class:`DeclaredFacts`), and the read a
  caller makes before building a request (whether a forced tool call is possible, say).
* :func:`facts_from_router_catalogue` reads a router's ``supported_parameters`` into what no endpoint takes.

Stdlib only, like the rest of this package: no SDK, no HTTP client. **This module is the public root**: import from
here, and only the names in ``__all__``.
"""

from __future__ import annotations

from threetears.interfaces.negotiation.body import BodyNegotiation, PreparedBody
from threetears.interfaces.negotiation.catalogue import facts_from_router_catalogue
from threetears.interfaces.negotiation.loop import MAX_RESENDS, LearnedSettings, Negotiated, negotiate
from threetears.interfaces.negotiation.readers import read_anthropic_refusal, read_openai_refusal, read_router_refusal
from threetears.interfaces.negotiation.refusals import RefusedSetting, SettingRefusal
from threetears.interfaces.negotiation.settings import (
    ANTHROPIC_MIN_THINKING_BUDGET,
    BUDGET_SHARES,
    EFFORT_LADDER,
    ProviderFamily,
    SettingFacts,
    WireSettings,
    anthropic_thinking,
    closest_effort,
    closest_settings,
    reasons,
)
from threetears.interfaces.negotiation.store import (
    DeclaredFacts,
    declared_facts,
    endpoint_provider,
    request_facts,
    set_declared_facts_source,
    shared_learned_settings,
)

__all__ = [
    "ANTHROPIC_MIN_THINKING_BUDGET",
    "BUDGET_SHARES",
    "EFFORT_LADDER",
    "MAX_RESENDS",
    "BodyNegotiation",
    "DeclaredFacts",
    "LearnedSettings",
    "Negotiated",
    "PreparedBody",
    "ProviderFamily",
    "RefusedSetting",
    "SettingFacts",
    "SettingRefusal",
    "WireSettings",
    "anthropic_thinking",
    "closest_effort",
    "closest_settings",
    "declared_facts",
    "endpoint_provider",
    "facts_from_router_catalogue",
    "negotiate",
    "read_anthropic_refusal",
    "read_openai_refusal",
    "read_router_refusal",
    "reasons",
    "request_facts",
    "set_declared_facts_source",
    "shared_learned_settings",
]
