"""What is known of a chat model's request settings, per (provider, model): declared, or learned from refusals.

Every chat model this package builds sends its request bodies through the family's negotiation
(:mod:`threetears.interfaces.negotiation`): before each request, what is known of the model is applied to the body,
and a refusal the provider answers is learned, the body rewritten and sent again. Nothing here names a model.

:func:`request_facts` is the one read of it for a host and for every chat model built here. The evals client reads
the same layers in the same order, for its completions, tool turns and pre-send check alike, with its catalogue's own
lessons beside the process's. Highest first:

* **A deployment's override** (:func:`~threetears.models.register_capability_override`), which a host sets for a
  reason the provider does not know.
* **What the provider refused**, learned once per process (:func:`threetears.interfaces.negotiation.shared_learned_settings`);
  ``shared_learned_settings().forget(provider, model)`` clears it.
* **What the provider publishes.** :func:`load_published_request_facts` reads Anthropic's Models API (thinking
  types, effort words, structured outputs, and the output cap its ``max_tokens`` field states) into the capability
  registry's published layer, and OpenRouter's model list (``supported_parameters``,
  ``top_provider.max_completion_tokens``) as what no endpoint takes. A host calls it at startup and daily.

A static registry row decides nothing a request carries, its ``max_output_tokens`` included: it describes a model
for whoever reads the registry (prices, windows), and a cap typed into it by hand would clamp real requests.

This module registers itself as the interfaces store's declared source on import
(:func:`threetears.interfaces.negotiation.set_declared_facts_source`), over the source registered before it, which
still answers where this one declares nothing. The registry layers answer only for the provider a row names, under
its plain key: an endpoint of the same shape elsewhere (``anthropic@<host>``, ``openai@<host>``) is told only what its
own refusals taught.
"""

from __future__ import annotations

import threading
from collections.abc import Mapping
from types import MappingProxyType
from typing import Any, Final

import httpx

from threetears.interfaces.negotiation import (
    DeclaredFacts,
    PreparedBody,
    SettingFacts,
    facts_from_router_catalogue,
    request_facts,
    set_declared_facts_source,
)
from threetears.models.anthropic_capabilities import (
    DEFAULT_PUBLISHED_CAPABILITY_MAX_AGE_SECONDS,
    PublishedCapabilityLoad,
    anthropic_models_api_headers,
    load_all_anthropic_capabilities,
)
from threetears.models.capabilities import (
    CapabilityOverride,
    get_capability_override,
    get_published_capabilities,
    get_registered_capabilities,
)
from threetears.models.price_lookup import OPENROUTER_MODELS_URL, HttpClient
from threetears.observe import contain, get_logger

__all__ = [
    "load_published_request_facts",
    "log_prepared_body",
    "request_facts",
]

log = get_logger(__name__)

#: The ``source`` a :class:`~threetears.models.PublishedCapabilityLoad` of OpenRouter's catalogue carries.
_OPENROUTER_SOURCE: Final = "openrouter-models"

#: The timeout of a read this module opens its own client for, in seconds.
_DEFAULT_TIMEOUT_SECONDS: Final = 10.0

_ROUTER_LOCK = threading.Lock()
#: model id -> what OpenRouter's model list says of it (a read-only map replaced whole under the lock): facts no
#: capability field carries (a parameter no endpoint takes), so they are kept here rather than in the registry.
_ROUTER_PUBLISHED: Mapping[str, SettingFacts] = MappingProxyType({})


def _facts_of(capabilities: CapabilityOverride) -> SettingFacts:
    """The request-settings facts of the fields an override or a published layer set.

    The one conversion of capability fields into request facts.
    """
    fields = capabilities.model_dump(exclude_unset=True)
    efforts = fields.get("reasoning_efforts")
    return SettingFacts(
        accepts_temperature=fields.get("accepts_temperature"),
        reasoning_efforts=tuple(efforts) if efforts is not None else None,
        reasoning_budget=fields.get("reasoning_budget"),
        adaptive_reasoning=fields.get("adaptive_reasoning"),
        reasoning_disable=fields.get("reasoning_disable"),
        structured_output=fields.get("structured_output"),
        max_output_tokens=fields.get("max_output_tokens"),
    )


def _declared(provider: str, model: str) -> DeclaredFacts:
    """What was declared of ``model`` on ``provider``: the registry's published layer and a deployment's override
    where they answer for it, OpenRouter's model list for ``openrouter``, and below them what the source registered
    before this one declares. Never the static row.

    :param provider: The provider key.
    :ptype provider: str
    :param model: The model id.
    :ptype model: str
    :return: The override and the published facts.
    :rtype: DeclaredFacts
    """
    published = SettingFacts()
    override = SettingFacts()
    static = get_registered_capabilities(model)
    # The registry answers only for the provider a row names, under that provider's plain key; a model no row names is
    # answered for any plain key (an id names its provider's model), never for another endpoint (`<provider>@<host>`).
    # The row itself only says whose model it is: its facts decide nothing a request carries.
    answers = "@" not in provider and (static is None or static.provider_name in (None, provider))
    if answers:
        registry_published = get_published_capabilities(model)
        if registry_published is not None:
            published = _facts_of(registry_published).over(published)
        registered_override = get_capability_override(model)
        if registered_override is not None:
            override = _facts_of(registered_override)
    if provider == "openrouter":
        with _ROUTER_LOCK:
            listed = _ROUTER_PUBLISHED.get(model)
        if listed is not None:
            published = listed.over(published)
    before = _BEFORE(provider, model)
    return DeclaredFacts(override=override.over(before.override), published=published.over(before.published))


#: The source registered before this module's, which still answers where this one declares nothing.
_BEFORE: Final = set_declared_facts_source(_declared)


def log_prepared_body(provider: str, model: str, prepared: PreparedBody, *, resent: bool) -> None:
    """Log what a request body was sent without, or moved to: at DEBUG on a first send, which repeats for every
    request to the model, and at INFO on a resend after a refusal. What a refusal taught is logged once, where it is
    learned.

    :param provider: The provider.
    :ptype provider: str
    :param model: The model id.
    :ptype model: str
    :param prepared: The body as it is sent.
    :ptype prepared: PreparedBody
    :param resent: Whether it is a resend after a refusal.
    :ptype resent: bool
    """
    if not prepared.notes:
        return
    (log.info if resent else log.debug)(
        "%s %s provider=%s model=%s: %s",
        "resending a refused request" if resent else "sending the closest request the model takes",
        "as the provider's refusal taught" if resent else "as is known of it",
        provider,
        model,
        "; ".join(prepared.notes),
    )


def _openrouter_facts(entry: Mapping[str, Any]) -> SettingFacts:  # Any: a catalogue row
    """One OpenRouter catalogue row's facts: what no endpoint takes, and the top endpoint's output cap."""
    listed = entry.get("supported_parameters")
    facts = facts_from_router_catalogue(listed if isinstance(listed, list) else None)
    top = entry.get("top_provider")
    cap = top.get("max_completion_tokens") if isinstance(top, Mapping) else None
    if isinstance(cap, int) and not isinstance(cap, bool) and cap > 0:
        return SettingFacts(max_output_tokens=cap).over(facts)
    return facts


async def _load_openrouter_request_facts(
    client: HttpClient, *, models_url: str = OPENROUTER_MODELS_URL
) -> PublishedCapabilityLoad:
    """Read OpenRouter's model list and record each model's request facts as published.

    Per model: every parameter its ``supported_parameters`` does not list, as one no endpoint takes
    (:func:`~threetears.interfaces.negotiation.facts_from_router_catalogue`), and ``top_provider.max_completion_tokens``
    as its output cap. A read that fails is logged and changes nothing.

    :param client: A client with one ``get(url)``; the list needs no key.
    :ptype client: HttpClient
    :param models_url: The list's URL (a proxy or test endpoint).
    :ptype models_url: str
    :return: The model ids read (``facts`` empty: these facts are not capability fields), or the failure.
    :rtype: PublishedCapabilityLoad
    """
    try:
        response = await client.get(models_url)
        response.raise_for_status()
        payload = response.json()
    except Exception as exc:  # the client is caller-supplied, so its error types are not ours to name
        contain(
            exc,
            log=log,
            what="OpenRouter model list read failed; the request facts stand",
            extra={"url": models_url, "failure": f"{type(exc).__name__}: {exc}"[:512]},
        )
        return PublishedCapabilityLoad(source=_OPENROUTER_SOURCE, failure=f"{type(exc).__name__}: {exc}")
    rows = payload.get("data") if isinstance(payload, Mapping) else None
    if not isinstance(rows, list):
        failure = "ValueError: the model list carried no data list"
        log.warning("OpenRouter model list unread: %s", failure)
        return PublishedCapabilityLoad(source=_OPENROUTER_SOURCE, failure=failure)
    published = {
        row["id"]: _openrouter_facts(row)
        for row in rows
        if isinstance(row, Mapping) and isinstance(row.get("id"), str) and row["id"]
    }
    global _ROUTER_PUBLISHED
    with _ROUTER_LOCK:
        # A read of the list is the whole current answer: a model it no longer lists keeps no listing.
        _ROUTER_PUBLISHED = MappingProxyType(published)
    log.info("OpenRouter model list read: request facts recorded for %d models", len(published))
    return PublishedCapabilityLoad(source=_OPENROUTER_SOURCE)


async def load_published_request_facts(
    provider: str,
    *,
    api_key: str | None = None,
    client: HttpClient | None = None,
    max_age_seconds: float = DEFAULT_PUBLISHED_CAPABILITY_MAX_AGE_SECONDS,
) -> PublishedCapabilityLoad:
    """Read what ``provider`` publishes of its models' request settings, and record it for every model built here.

    ``anthropic`` reads the Models API (:func:`~threetears.models.load_all_anthropic_capabilities`, which needs an API
    key); ``openrouter`` reads its model list (``/api/v1/models``, no key). Any other provider
    publishes no catalogue this package reads: the answer is a failed load naming it, and the provider's refusals
    are learned as they come. Call it at startup and daily; it never raises for a failed read.

    :param provider: ``anthropic`` or ``openrouter``.
    :ptype provider: str
    :param api_key: The provider's API key, for ``anthropic``; ignored when ``client`` is given.
    :ptype api_key: str | None
    :param client: A client to read with (it carries the auth headers); ``None`` opens one for the read.
    :ptype client: HttpClient | None
    :param max_age_seconds: For ``anthropic``, a load younger than this answers from the cache.
    :ptype max_age_seconds: float
    :return: What was recorded, or why nothing was.
    :rtype: PublishedCapabilityLoad
    :raises ValueError: ``anthropic`` with neither a client nor a key.
    """
    if provider == "anthropic":
        if client is not None:
            return await load_all_anthropic_capabilities(client, max_age_seconds=max_age_seconds)
        if not api_key:
            raise ValueError("reading Anthropic's Models API needs api_key= or a client= carrying the key")
        headers = anthropic_models_api_headers(api_key)
        async with httpx.AsyncClient(headers=headers, timeout=_DEFAULT_TIMEOUT_SECONDS) as owned:
            return await load_all_anthropic_capabilities(owned, max_age_seconds=max_age_seconds)
    if provider == "openrouter":
        if client is not None:
            return await _load_openrouter_request_facts(client)
        async with httpx.AsyncClient(timeout=_DEFAULT_TIMEOUT_SECONDS) as owned:
            return await _load_openrouter_request_facts(owned)
    return PublishedCapabilityLoad(
        source=f"{provider}-unpublished",
        failure=f"LookupError: {provider} publishes no request-settings catalogue this package reads; "
        "its refusals are learned as they come",
    )
