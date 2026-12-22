"""What is known of a chat model's request settings, per (provider, model): published by the provider, or learned.

Every chat model this package builds sends its request bodies through the family's negotiation
(:mod:`threetears.interfaces.negotiation`): before each request, what is known of the model is applied to the body,
and a refusal the provider answers is learned, the body rewritten and sent again. Nothing here names a model. The
facts come from two places only:

* **What the provider publishes.** :func:`load_published_request_facts` reads a provider's own catalogue and
  records it: Anthropic's Models API (thinking types, effort words, structured outputs, and the output cap its
  ``max_tokens`` field states) into the capability registry's published layer, and OpenRouter's model list
  (``supported_parameters``, ``top_provider.max_completion_tokens``) as what no endpoint takes. A host calls it at
  startup and daily; a read that fails changes nothing and says why.
* **What the provider refused.** The process's one learned store
  (:func:`threetears.interfaces.negotiation.shared_learned_settings`), which every model built here teaches.

:func:`request_facts` reads them together, so a caller can ask before it builds a request whether, say, a forced tool
call is possible (``request_facts(provider, model).forced_tool_choice is not False``). The order, lowest first: the
static registry entry, what the provider published, a deployment's capability override, what was learned.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Final

import httpx

from threetears.interfaces.negotiation import (
    PreparedBody,
    SettingFacts,
    facts_from_router_catalogue,
    publish_request_facts,
    published_request_facts,
    shared_learned_settings,
)
from threetears.models.anthropic_capabilities import (
    DEFAULT_PUBLISHED_CAPABILITY_MAX_AGE_SECONDS,
    PublishedCapabilityLoad,
    anthropic_models_api_headers,
    load_all_anthropic_capabilities,
)
from threetears.models.capabilities import (
    CapabilityOverride,
    ModelCapabilities,
    get_capability_override,
    get_published_capabilities,
    get_registered_capabilities,
)
from threetears.models.price_lookup import OPENROUTER_MODELS_URL, HttpClient
from threetears.observe import contain, get_logger

__all__ = [
    "load_published_request_facts",
    "log_prepared_body",
    "published_facts",
    "request_facts",
]

log = get_logger(__name__)

#: The ``source`` a :class:`~threetears.models.PublishedCapabilityLoad` of OpenRouter's catalogue carries.
_OPENROUTER_SOURCE: Final = "openrouter-models"

#: The timeout of a read this module opens its own client for, in seconds.
_DEFAULT_TIMEOUT_SECONDS: Final = 10.0


def _facts_of(capabilities: ModelCapabilities | CapabilityOverride, *, set_only: bool) -> SettingFacts:
    """The request-settings facts of a registry entry, or of the fields an override set (``set_only``)."""
    fields = capabilities.model_dump(exclude_unset=set_only)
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


def published_facts(provider: str, model: str) -> SettingFacts:
    """What is known of ``model`` on ``provider`` before any request: published, with a deployment's override on top.

    A registry entry another provider registered (its ``provider_name`` names another) says nothing of this one.

    :param provider: The provider (``anthropic``, ``openai``, ``openrouter``).
    :ptype provider: str
    :param model: The model id, as the provider names it.
    :ptype model: str
    :return: The facts; every one unknown that nothing states.
    :rtype: SettingFacts
    """
    static = get_registered_capabilities(model)
    own = static is not None and static.provider_name in (None, provider)
    base = _facts_of(static, set_only=False) if own and static is not None else SettingFacts()
    registry_published = get_published_capabilities(model) if own or static is None else None
    if registry_published is not None:
        base = _facts_of(registry_published, set_only=True).over(base)
    facts = published_request_facts(provider, model).over(base)
    override = get_capability_override(model)
    if override is not None and (own or static is None):
        facts = _facts_of(override, set_only=True).over(facts)
    return facts


def request_facts(provider: str, model: str) -> SettingFacts:
    """What is known of ``model`` on ``provider``: what its refusals taught this process, over what was published.

    :param provider: The provider (``anthropic``, ``openai``, ``openrouter``).
    :ptype provider: str
    :param model: The model id, as the provider names it.
    :ptype model: str
    :return: The facts. ``forced_tool_choice`` ``False`` says a forced tool call is sent as ``auto``.
    :rtype: SettingFacts
    """
    return shared_learned_settings().facts(provider, model).over(published_facts(provider, model))


def log_prepared_body(provider: str, model: str, prepared: PreparedBody, *, resent: bool) -> None:
    """Log what a request body was sent without, or moved to: at INFO on a first send, at WARNING on a resend.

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
    (log.warning if resent else log.info)(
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
    read = 0
    for row in rows:
        if isinstance(row, Mapping) and isinstance(row.get("id"), str) and row["id"]:
            publish_request_facts("openrouter", row["id"], _openrouter_facts(row))
            read += 1
    log.info("OpenRouter model list read: request facts recorded for %d models", read)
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
