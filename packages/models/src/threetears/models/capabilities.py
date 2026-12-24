"""model capabilities registry for tracking AI model features and costs.

Defines :class:`ModelCapabilities` (the per-model metadata schema) plus a
module-level registry keyed by ``model_id`` (the public identifier used by
the provider). Each provider module registers its supported models at
import time via :func:`register_capabilities`; consumers query without
instantiating a provider via :func:`get_capabilities`.

Capability values registered by providers are the canonical, source-of-truth
shape every consumer sees by default. Deployment-scoped overrides
(:class:`CapabilityOverride`, :func:`register_capability_override`) layer on
top: when a consumer registers an override for a ``model_id``, every
subsequent :func:`get_capabilities` call for that id returns the registered
metadata with the override fields applied. Overrides exist for the cases
the canonical registry deliberately does not absorb -- testing budget
forcing, deployment-side cost throttling, A/B-testing capability shapes --
so consumers do not each invent parallel local mechanisms (e.g. a consumer's
``model_overrides`` table for behavioural quirks). Overrides are
process-local and in-memory; consumers that need cross-pod coherence wrap
this layer with their own persistence + epoch broadcast (the
:mod:`threetears.epoch` pattern is the recommended way to keep multiple
pods aligned).

Between the two sits a third layer, the facts a provider PUBLISHES about a
model (:func:`register_published_capabilities`). A loader that reads a
provider's own model catalogue -- Anthropic's Models API, see
:mod:`threetears.models.anthropic_capabilities` -- records them there. The
order, lowest to highest: the static registry entry, then the published
facts, then a deployment's explicit override. A published fact corrects a
static entry the provider has since changed; an override still corrects both,
because a deployment that sets one has a reason the provider does not know.
"""

from __future__ import annotations

import threading
from collections.abc import Mapping
from decimal import Decimal
from types import MappingProxyType
from typing import Any

from pydantic import BaseModel, ConfigDict

from threetears.models.enums import ModelStatus, ModelTier, ModelType
from threetears.observe import get_logger

__all__ = [
    "CapabilityOverride",
    "ModelCapabilities",
    "clear_capability_overrides",
    "get_capabilities",
    "get_capability_override",
    "get_published_capabilities",
    "get_registered_capabilities",
    "list_capabilities",
    "register_capabilities",
    "register_capabilities_batch",
    "register_capability_override",
    "register_published_capabilities",
    "unregister_capability_override",
    "unregister_published_capabilities",
]


class ModelCapabilities(BaseModel):
    """capabilities and metadata for registered AI model.

    tracks model features, constraints, and per-token costs for routing
    and billing decisions across chat, embedding, transcription, and
    image generation model types.

    :param model_name: unique identifier for model (e.g. claude-sonnet-4-6)
    :ptype model_name: str
    :param model_type: primary capability classification
    :ptype model_type: ModelType
    :param model_tier: relative size and cost tier
    :ptype model_tier: ModelTier
    :param model_status: lifecycle status
    :ptype model_status: ModelStatus
    :param provider_name: provider that serves this model (e.g. "anthropic")
    :ptype provider_name: str | None
    :param context_window: maximum input context length in tokens
    :ptype context_window: int | None
    :param max_output_tokens: maximum output length in tokens
    :ptype max_output_tokens: int | None
    :param supports_streaming: whether model supports streaming responses
    :ptype supports_streaming: bool | None
    :param supports_tools: whether model supports tool/function calling
    :ptype supports_tools: bool | None
    :param supports_vision: whether model supports image inputs
    :ptype supports_vision: bool | None
    :param requires_alternating_roles: whether model requires alternating user/assistant roles
    :ptype requires_alternating_roles: bool | None
    :param accepts_temperature: whether the provider accepts a ``temperature`` on a
        request for this model, as a reader of the registry records it.

        **The request-setting fields describe; they decide nothing a request sends.**
        On a static entry (:func:`register_capabilities`) this field, the
        ``reasoning_*`` fields, ``structured_output`` and ``max_output_tokens`` are
        metadata for whoever reads the registry: the request negotiation never reads
        a static entry (``threetears.models.request_facts``), and registering one
        that sets any of them but ``max_output_tokens`` logs a warning, once a model.
        A key pool reserves a call that names no cap at the static
        ``max_output_tokens`` only where its requests know no cap. Set on the published
        layer (:func:`register_published_capabilities`, what a provider's catalogue
        says) or on a deployment's override (:func:`register_capability_override`),
        the same fields do reach what a request carries. The meanings below are what
        the negotiation does with a field it reads there. ``False``: send none;
        ``True``: send it as asked; ``None``: not declared
    :ptype accepts_temperature: bool | None
    :param reasoning_efforts: the provider-native reasoning effort words a request
        for this model may carry in its effort parameter (Anthropic
        ``output_config.effort``, OpenAI ``reasoning_effort``), lowest first. A caller
        asked for a word not listed sends the closest listed word instead. ``[]``:
        the model takes no effort parameter at all, so send none. ``None``: not
        declared. ``"none"`` appears only where the provider spells "no reasoning"
        as an effort word (OpenAI); Anthropic's off switch is a thinking type, see
        ``reasoning_disable``
    :ptype reasoning_efforts: list[str] | None
    :param reasoning_budget: whether the model takes a reasoning token budget
        (Anthropic ``thinking={"type": "enabled", "budget_tokens": N}``). ``False``:
        a budget is refused, so a caller holding one maps it to an effort word;
        ``None``: not declared
    :ptype reasoning_budget: bool | None
    :param adaptive_reasoning: whether the model takes Anthropic-style adaptive
        thinking (``thinking={"type": "adaptive"}``), the switch an effort word
        rides on for Anthropic. ``False``: do not send it; ``None``: not declared
    :ptype adaptive_reasoning: bool | None
    :param reasoning_disable: whether a request may switch the model's reasoning
        off (Anthropic ``thinking={"type": "disabled"}``; for a provider whose off
        switch is the effort word ``"none"``, that word is also listed in
        ``reasoning_efforts``). ``False``: reasoning is always on, so a caller asked
        for none sends the lowest effort word instead. A model can accept the off
        switch only in some combinations (e.g. at effort ``high`` or below); this
        records the model-level fact the provider publishes. ``None``: not declared
    :ptype reasoning_disable: bool | None
    :param structured_output: whether the model takes a strict ``json_schema``
        reply format (Anthropic ``output_config.format``, OpenAI
        ``response_format``). ``False``: send no strict format and validate the
        reply yourself; ``None``: not declared
    :ptype structured_output: bool | None
    :param supports_anthropic_cache_control: whether model accepts
        ``cache_control={"type": "ephemeral"}`` on structured system content
        and honors it on the provider request (Anthropic-shape prompt caching)
    :ptype supports_anthropic_cache_control: bool | None
    :param supports_openai_auto_cache: whether model participates in OpenAI-shape
        automatic prompt caching (no opt-in markers; response surfaces
        ``prompt_tokens_details.cached_tokens``)
    :ptype supports_openai_auto_cache: bool | None
    :param min_cacheable_tokens: shortest prefix length at which the provider
        actually caches; prefixes shorter than this pay full price even when
        ``cache_control`` is attached. ``0`` means the provider has no minimum
        (auto-cache providers); ``None`` means the field has not been set for
        this model
    :ptype min_cacheable_tokens: int | None
    :param cache_ttl_seconds: provider-side ephemeral cache lifetime in seconds.
        ``0`` means the provider does not expose a TTL (auto-cache); ``None``
        means the field has not been set
    :ptype cache_ttl_seconds: int | None
    :param embedding_dimensions: dimensionality of embedding vectors
    :ptype embedding_dimensions: int | None
    :param max_embedding_tokens: maximum input length for embedding
    :ptype max_embedding_tokens: int | None
    :param supports_batch_embedding: whether model supports batch embedding
    :ptype supports_batch_embedding: bool | None
    :param supported_audio_formats: list of supported audio MIME types
    :ptype supported_audio_formats: list[str] | None
    :param max_audio_duration_seconds: maximum audio duration in seconds
    :ptype max_audio_duration_seconds: float | None
    :param supports_language_hint: whether transcription accepts language hint
    :ptype supports_language_hint: bool | None
    :param supports_img2img: whether model supports image-to-image generation
    :ptype supports_img2img: bool | None
    :param supported_sizes: list of supported output image sizes
    :ptype supported_sizes: list[str] | None
    :param supports_style_parameter: whether model accepts style parameter
    :ptype supports_style_parameter: bool | None
    :param supported_voices: available voice options for speech synthesis
    :ptype supported_voices: list[str] | None
    :param supported_output_formats: supported audio output formats (e.g. ["mp3", "wav", "opus"])
    :ptype supported_output_formats: list[str] | None
    :param max_speech_characters: maximum input text length for speech synthesis
    :ptype max_speech_characters: int | None
    :param supports_ssml: whether SSML markup is accepted
    :ptype supports_ssml: bool | None
    :param max_rerank_documents: maximum documents per reranking request
    :ptype max_rerank_documents: int | None
    :param max_rerank_tokens: maximum tokens per document for reranking
    :ptype max_rerank_tokens: int | None
    :param cost_per_input_token: cost per input token in USD
    :ptype cost_per_input_token: Decimal | None
    :param cost_per_output_token: cost per output token in USD
    :ptype cost_per_output_token: Decimal | None
    :param cost_per_request: flat cost per request in USD
    :ptype cost_per_request: Decimal | None
    """

    model_name: str
    model_type: ModelType
    model_tier: ModelTier
    model_status: ModelStatus = ModelStatus.ACTIVE
    provider_name: str | None = None

    # chat fields
    context_window: int | None = None
    max_output_tokens: int | None = None
    supports_streaming: bool | None = None
    supports_tools: bool | None = None
    supports_vision: bool | None = None
    requires_alternating_roles: bool | None = None

    # request settings a chat model accepts. tri-state: None = not declared,
    # and a caller that needs the fact learns it from the provider (a refusal,
    # or the provider's published catalogue). the per-field meaning, and what a
    # caller does with each value, is in the class docstring.
    accepts_temperature: bool | None = None
    reasoning_efforts: list[str] | None = None
    reasoning_budget: bool | None = None
    adaptive_reasoning: bool | None = None
    reasoning_disable: bool | None = None
    structured_output: bool | None = None

    # chat caching fields. tri-state ``bool | None`` for the support flags
    # so unset (None) is distinguishable from "explicitly does not support".
    # the two int fields use the same convention: ``0`` means
    # "no minimum / no TTL" (auto-cache provider shape); ``None`` means
    # "not declared by the provider entry".
    supports_anthropic_cache_control: bool | None = None
    supports_openai_auto_cache: bool | None = None
    min_cacheable_tokens: int | None = None
    cache_ttl_seconds: int | None = None

    # embedding fields
    embedding_dimensions: int | None = None
    max_embedding_tokens: int | None = None
    supports_batch_embedding: bool | None = None

    # transcription fields
    supported_audio_formats: list[str] | None = None
    max_audio_duration_seconds: float | None = None
    supports_language_hint: bool | None = None

    # image generation fields
    supports_img2img: bool | None = None
    supported_sizes: list[str] | None = None
    supports_style_parameter: bool | None = None

    # speech fields
    supported_voices: list[str] | None = None
    supported_output_formats: list[str] | None = None
    max_speech_characters: int | None = None
    supports_ssml: bool | None = None

    # reranking fields
    max_rerank_documents: int | None = None
    max_rerank_tokens: int | None = None

    # cost fields (always Decimal, never float)
    cost_per_input_token: Decimal | None = None
    cost_per_output_token: Decimal | None = None
    # per-token prompt-cache costs (Anthropic-shape caching): the discounted
    # rate for a cache READ (reusing a cached prefix) and the surcharged rate
    # for a cache WRITE (establishing a cached prefix). ``None`` when the model
    # does not expose cache pricing. carried here so the catalog is the single
    # source of truth for every model cost a consumer (gateway billing, hub
    # bootstrap seeding) needs -- no parallel per-model cost table.
    cost_per_cache_read_token: Decimal | None = None
    cost_per_cache_write_token: Decimal | None = None
    cost_per_request: Decimal | None = None


class CapabilityOverride(BaseModel):
    """deployment-scoped override that layers on top of registered ModelCapabilities.

    Holds the subset of capability fields a consumer has chosen to override
    for a specific ``model_id``. Every field is optional: when a field is
    unset (the default), :func:`get_capabilities` returns the underlying
    registry value for that field; when set, the override value is
    returned instead. Identity fields (``model_name``, ``model_type``,
    ``model_tier``, ``provider_name``) are deliberately not overridable --
    those describe what the model IS, not how a deployment chooses to
    use it.

    Fields are limited to those that have legitimate
    deployment-scoped variation: context budgets (testing, throttling,
    cost control), output limits, the streaming / tools / vision flags
    (rare but legitimate when a deployment disables a capability the
    provider supports), the request-settings facts (a deployment
    correcting a registry or provider-published fact that is wrong for
    it, the "behavioural quirks" case), and the cost fields, prompt-cache
    reads and writes included (deployments may negotiate custom pricing,
    and 3tears ships no prices for most models, so an override is how a
    consumer prices one). Embedding / transcription / image-gen /
    speech / reranking capability shapes are left to the canonical
    registry; if a real override case for those surfaces, extend this
    schema rather than letting consumers shadow the registry locally.

    :param context_window: override max input context length in tokens
    :ptype context_window: int | None
    :param max_output_tokens: override max output length in tokens
    :ptype max_output_tokens: int | None
    :param supports_streaming: override streaming-support flag
    :ptype supports_streaming: bool | None
    :param supports_tools: override tools/function-calling flag
    :ptype supports_tools: bool | None
    :param supports_vision: override image-input flag
    :ptype supports_vision: bool | None
    :param accepts_temperature: override whether a ``temperature`` is accepted
        (see :class:`ModelCapabilities` for what a caller does with each value)
    :ptype accepts_temperature: bool | None
    :param reasoning_efforts: override the provider-native effort words accepted;
        ``[]`` = no effort parameter
    :ptype reasoning_efforts: list[str] | None
    :param reasoning_budget: override whether a reasoning token budget is accepted
    :ptype reasoning_budget: bool | None
    :param adaptive_reasoning: override whether adaptive thinking is accepted
    :ptype adaptive_reasoning: bool | None
    :param reasoning_disable: override whether reasoning can be switched off
    :ptype reasoning_disable: bool | None
    :param structured_output: override whether a strict json_schema reply format
        is accepted
    :ptype structured_output: bool | None
    :param cost_per_input_token: override per-input-token USD cost
    :ptype cost_per_input_token: Decimal | None
    :param cost_per_output_token: override per-output-token USD cost
    :ptype cost_per_output_token: Decimal | None
    :param cost_per_cache_read_token: override per-token USD cost of a
        prompt-cache read
    :ptype cost_per_cache_read_token: Decimal | None
    :param cost_per_cache_write_token: override per-token USD cost of a
        prompt-cache write
    :ptype cost_per_cache_write_token: Decimal | None
    :param cost_per_request: override flat per-request USD cost
    :ptype cost_per_request: Decimal | None
    """

    # ``extra="forbid"`` so callers cannot stuff identity fields
    # (``model_name``, ``model_type``, ``model_tier``, ``provider_name``)
    # or unknown fields into an override; those describe what the model
    # IS, not how a deployment chooses to use it.
    model_config = ConfigDict(extra="forbid")

    context_window: int | None = None
    max_output_tokens: int | None = None
    supports_streaming: bool | None = None
    supports_tools: bool | None = None
    supports_vision: bool | None = None
    accepts_temperature: bool | None = None
    reasoning_efforts: list[str] | None = None
    reasoning_budget: bool | None = None
    adaptive_reasoning: bool | None = None
    reasoning_disable: bool | None = None
    structured_output: bool | None = None
    cost_per_input_token: Decimal | None = None
    cost_per_output_token: Decimal | None = None
    cost_per_cache_read_token: Decimal | None = None
    cost_per_cache_write_token: Decimal | None = None
    cost_per_request: Decimal | None = None


log = get_logger(__name__)

#: The request-setting fields a static entry records as metadata only: no request reads them there.
_REQUEST_FIELDS = (
    "accepts_temperature",
    "reasoning_efforts",
    "reasoning_budget",
    "adaptive_reasoning",
    "reasoning_disable",
    "structured_output",
)


#: the model ids already warned of, so a catalogue a host reloads warns once a model in the process. a frozenset
#: rebound whole under its lock, never changed in place
_WARNED_LOCK = threading.Lock()
_WARNED: frozenset[str] = frozenset()


def _warn_request_fields(entries: Mapping[str, ModelCapabilities]) -> None:
    """Warn, once a model, where a static entry sets a request-setting field no request reads.

    :param entries: model id to the entry being registered
    :ptype entries: Mapping[str, ModelCapabilities]
    """
    global _WARNED
    for model_id, capabilities in entries.items():
        stated = [name for name in _REQUEST_FIELDS if getattr(capabilities, name) is not None]
        if not stated:
            continue
        with _WARNED_LOCK:
            first = model_id not in _WARNED
            _WARNED = _WARNED | {model_id}
        if first:
            log.warning(
                "model %s registers request-setting fields as a static entry, where no request reads them: %s; "
                "register them with register_capability_override (a CapabilityOverride) to change what a request "
                "sends",
                model_id,
                ", ".join(stated),
            )


_REGISTRY_LOCK = threading.Lock()
#: the three layers are read-only maps, each replaced whole under the lock, never changed in place: a reader holding
#: one never sees it change under it
_REGISTRY: Mapping[str, ModelCapabilities] = MappingProxyType({})
_OVERRIDES: Mapping[str, CapabilityOverride] = MappingProxyType({})
#: provider-published facts, keyed like the registry. typed as a
#: CapabilityOverride because it is the same shape -- a subset of fields, only
#: the explicitly-set ones applied -- layered BELOW the deployment override.
_PUBLISHED: Mapping[str, CapabilityOverride] = MappingProxyType({})


def register_capabilities(model_id: str, capabilities: ModelCapabilities) -> None:
    """registers capability metadata for ``model_id`` in the module-level registry.

    overwrites any existing entry for the same id. providers call this at
    import time so consumers can query without instantiating a provider.

    :param model_id: public identifier for the model (matches what consumers pass to the factory)
    :ptype model_id: str
    :param capabilities: capability metadata
    :ptype capabilities: ModelCapabilities
    """
    _warn_request_fields({model_id: capabilities})
    global _REGISTRY
    with _REGISTRY_LOCK:
        _REGISTRY = MappingProxyType({**_REGISTRY, model_id: capabilities})


def register_capability_override(model_id: str, override: CapabilityOverride) -> None:
    """register a deployment-scoped override that layers on top of ``model_id``'s capabilities.

    every field set on ``override`` (i.e. fields the caller passed
    explicitly to the :class:`CapabilityOverride` constructor) wins
    over the canonical registry value at :func:`get_capabilities`
    time; unset fields fall through to the registry. registering a new
    override for an existing id replaces the previous one wholesale --
    callers that want to mutate one field on top of an existing
    override should read it via :func:`get_capability_override`,
    construct the new override, and re-register.

    overrides are process-local and in-memory. consumers that need
    multi-pod coherence (e.g. an admin UI patching a deployment-wide
    cost cap) should persist the override in their own store and use
    :mod:`threetears.epoch` to broadcast invalidation; sibling pods
    re-fetch and call this function to update their local registry.

    :param model_id: public identifier for the model the override applies to
    :ptype model_id: str
    :param override: the override values; only fields explicitly set
        are applied. fields left at their default (``None`` via the
        :class:`CapabilityOverride` constructor without specifying
        them) fall through to the canonical registry value
    :ptype override: CapabilityOverride
    """
    global _OVERRIDES
    with _REGISTRY_LOCK:
        _OVERRIDES = MappingProxyType({**_OVERRIDES, model_id: override})


def register_capabilities_batch(
    capabilities: Mapping[str, ModelCapabilities],
    overrides: Mapping[str, CapabilityOverride | None] | None = None,
) -> None:
    """register many models' capabilities -- and, optionally, their overrides -- in one step.

    the same as calling :func:`register_capabilities` for each entry of ``capabilities`` and then,
    for each entry of ``overrides``, :func:`register_capability_override` (or, for ``None``,
    :func:`unregister_capability_override`); but each layer is copied and replaced once for the
    whole batch, not once a model. the per-model calls copy the whole layer each time, so
    registering a catalogue through them is quadratic in its size: 0.19 s of CPU for 1,504 models
    (the hub gateway's configured catalogue, measured 2026-11-25 by the loop-stall guard), where
    one batch is one copy. both layers are replaced under one hold of the registry lock, so a
    reader never sees a model's new entry beside the override the batch replaces.

    :param capabilities: model id to its capability metadata; each overwrites any existing entry
    :ptype capabilities: Mapping[str, ModelCapabilities]
    :param overrides: model id to the override that replaces its current one, or to ``None`` to
        drop its override (a no-op when it has none); ``None`` (the default) leaves every override
        as it is
    :ptype overrides: Mapping[str, CapabilityOverride | None] | None
    """
    _warn_request_fields(capabilities)
    global _REGISTRY, _OVERRIDES
    with _REGISTRY_LOCK:
        if capabilities:
            _REGISTRY = MappingProxyType({**_REGISTRY, **capabilities})
        if overrides:
            # function-local: built whole here, then published read-only
            merged: dict[str, CapabilityOverride] = {**_OVERRIDES}
            for model_id, override in overrides.items():
                if override is None:
                    merged.pop(model_id, None)
                else:
                    merged[model_id] = override
            _OVERRIDES = MappingProxyType(merged)


def unregister_capability_override(model_id: str) -> None:
    """drop the override for ``model_id``; subsequent :func:`get_capabilities`
    calls return the canonical registry value unchanged.

    no-op when no override is registered for the id, so callers can
    safely use this in unconditional teardown paths.

    :param model_id: public identifier for the model whose override should be cleared
    :ptype model_id: str
    """
    global _OVERRIDES
    with _REGISTRY_LOCK:
        _OVERRIDES = MappingProxyType({held: was for held, was in _OVERRIDES.items() if held != model_id})


def clear_capability_overrides() -> None:
    """drop every registered capability override.

    intended for test-suite cleanup; production code should use
    :func:`unregister_capability_override` for the specific id it
    owns. process-wide and irreversible -- callers that share the
    process with other consumers should NOT use this in production.
    """
    global _OVERRIDES
    with _REGISTRY_LOCK:
        _OVERRIDES = MappingProxyType({})


def get_capability_override(model_id: str) -> CapabilityOverride | None:
    """return the registered override for ``model_id`` (read-only) or ``None``.

    inspects the override layer without consulting the canonical
    registry. returns ``None`` when no override is registered, which
    is distinct from "an override is registered with all fields
    unset" (that returns a :class:`CapabilityOverride` instance with
    every field ``None``, semantically equivalent to no override but
    structurally present).

    :param model_id: public identifier for the model
    :ptype model_id: str
    :return: override or ``None`` when not registered
    :rtype: CapabilityOverride | None
    """
    with _REGISTRY_LOCK:
        result = _OVERRIDES.get(model_id)
    return result


def register_published_capabilities(model_id: str, facts: CapabilityOverride) -> None:
    """record the facts a provider publishes about ``model_id``.

    the layer sits between the static registry entry and a deployment's
    override: a field set on ``facts`` replaces the static value, and a field
    a deployment override sets replaces both. only fields explicitly set on
    ``facts`` apply, exactly as for :func:`register_capability_override`, so a
    loader leaves a fact the provider did not publish unset and the static
    value stands. registering again for the same id replaces the previous
    facts wholesale (a fresh fetch is the whole current answer).

    a model with no static entry keeps its published facts here too; it is
    not visible through :func:`get_capabilities` (which needs a registry entry
    to layer onto, and will not invent a model's type or tier), so read it
    with :func:`get_published_capabilities`.

    :param model_id: public identifier for the model
    :ptype model_id: str
    :param facts: the published facts; only explicitly-set fields apply
    :ptype facts: CapabilityOverride
    """
    global _PUBLISHED
    with _REGISTRY_LOCK:
        _PUBLISHED = MappingProxyType({**_PUBLISHED, model_id: facts})


def unregister_published_capabilities(model_id: str) -> None:
    """drop the published facts for ``model_id``; no-op when none are recorded.

    the static entry (and any override) then answer alone, and the next
    provider load for the id fetches rather than answering from its cache.

    :param model_id: public identifier for the model
    :ptype model_id: str
    """
    global _PUBLISHED
    with _REGISTRY_LOCK:
        _PUBLISHED = MappingProxyType({held: was for held, was in _PUBLISHED.items() if held != model_id})


def get_published_capabilities(model_id: str) -> CapabilityOverride | None:
    """return the provider-published facts recorded for ``model_id``, or ``None``.

    reads the published layer alone, without the static entry or any
    override, and works for a model the static registry does not know.

    :param model_id: public identifier for the model
    :ptype model_id: str
    :return: the recorded facts, or ``None`` when nothing was published for the id
    :rtype: CapabilityOverride | None
    """
    with _REGISTRY_LOCK:
        result = _PUBLISHED.get(model_id)
    return result


def get_registered_capabilities(model_id: str) -> ModelCapabilities | None:
    """return the static registry entry for ``model_id``, with no published facts or override applied.

    reads the bottom layer alone, under the registry lock, so a caller that needs the bare entry
    never lifts the other layers off to reach it (which a concurrent reader would see).

    :param model_id: public identifier for the model
    :ptype model_id: str
    :return: the entry a provider registered, or ``None`` when none registered the id
    :rtype: ModelCapabilities | None
    """
    with _REGISTRY_LOCK:
        result = _REGISTRY.get(model_id)
    return result


def _layered(
    base: ModelCapabilities,
    published: CapabilityOverride | None,
    override: CapabilityOverride | None,
) -> ModelCapabilities:
    """apply the published facts, then the override, onto ``base``.

    ``exclude_unset`` -> only fields a layer explicitly set are applied; the
    rest fall through to the layer below via ``model_copy(update=...)``. the
    later ``dict.update`` is what makes the override win over a published fact.

    :param base: the static registry entry
    :ptype base: ModelCapabilities
    :param published: provider-published facts, or ``None``
    :ptype published: CapabilityOverride | None
    :param override: the deployment override, or ``None``
    :ptype override: CapabilityOverride | None
    :return: ``base`` itself when no layer sets anything, else a layered copy
    :rtype: ModelCapabilities
    """
    update: dict[str, Any] = {}
    if published is not None:
        update.update(published.model_dump(exclude_unset=True))
    if override is not None:
        update.update(override.model_dump(exclude_unset=True))
    if not update:
        return base
    return base.model_copy(update=update)


def get_capabilities(model_id: str) -> ModelCapabilities | None:
    """returns capability metadata for ``model_id`` with the published facts
    and any registered override applied.

    three layers, lowest first: the static registry entry, the facts a
    provider published (:func:`register_published_capabilities`), and a
    deployment override (:func:`register_capability_override`). each layer
    applies only the fields it explicitly set; unset fields fall through.

    :param model_id: public identifier for the model
    :ptype model_id: str
    :return: capability metadata with the layers applied, or ``None`` if no
        provider registered the id
    :rtype: ModelCapabilities | None
    """
    with _REGISTRY_LOCK:
        base = _REGISTRY.get(model_id)
        published = _PUBLISHED.get(model_id)
        override = _OVERRIDES.get(model_id)
    if base is None:
        return None
    return _layered(base, published, override)


def list_capabilities() -> dict[str, ModelCapabilities]:
    """returns a snapshot of all registered model capabilities with the
    published facts and any registered overrides applied.

    iterates the registry under the same lock as
    :func:`get_capabilities` so the resulting snapshot is internally
    consistent (no half-applied layer on one id, registry value on
    another, mid-loop). the returned dict is a copy; mutating it does
    not affect the underlying registry.

    :return: mapping of ``model_id`` to capability metadata with the
        layers applied
    :rtype: dict[str, ModelCapabilities]
    """
    with _REGISTRY_LOCK:
        snapshot_base = dict(_REGISTRY)
        snapshot_published = dict(_PUBLISHED)
        snapshot_overrides = dict(_OVERRIDES)
    result: dict[str, ModelCapabilities] = {}
    for model_id, base in snapshot_base.items():
        result[model_id] = _layered(base, snapshot_published.get(model_id), snapshot_overrides.get(model_id))
    return result
