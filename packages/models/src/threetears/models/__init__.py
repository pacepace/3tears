"""LangChain-native AI model factories with capability metadata, circuit
breakers, and usage tracking.

3tears v0.6.0+ exposes provider factory functions that return configured
LangChain ``BaseChatModel`` and ``Embeddings`` instances. The legacy
``ChatProvider`` / ``EmbeddingProvider`` / ``TranscriptionProvider`` /
``SpeechProvider`` / ``RerankingProvider`` runtime protocols have been
removed.

Importing this package eagerly loads the builtin provider modules so
their import-time :func:`register_capabilities` calls populate the
shared registry. This makes :func:`create_chat_model` /
:func:`create_embedding_model` work for every builtin model id without
the caller manually importing ``threetears.models.providers.<name>``.
The provider modules import their ``langchain_<provider>`` backends
at module scope too, so nothing is imported on a model's first build:
the base providers (anthropic, openai, openrouter) are base dependencies,
and an optional extra's backend (``voyageai``, ``claude-cli``) is imported
under a guard, so a package without it still imports and only building
that provider's model raises an ``ImportError`` naming the extra.

v0.9.0 adds chat-model utility modules used across every consumer:
:mod:`threetears.models.chunk_merging` (merge streamed AIMessageChunks
into a single AIMessage), :mod:`threetears.models.chunk_parsing`
(extract text + reasoning per chunk), and
:mod:`threetears.models.tool_name_validation` (defend against
malformed tool names emitted by misbehaving providers). The
OpenRouter and Anthropic wrappers invoke the validator on every
response so junk tool names never reach downstream dispatch.
"""

from __future__ import annotations

from threetears.models.cache import ModelCache
from threetears.models.claude_cli_isolation import ClaudeCliIsolation, claude_cli_isolation
from threetears.models.anthropic_capabilities import (
    PublishedCapabilityLoad,
    PublishedCapabilityShapeError,
    anthropic_models_api_headers,
    load_all_anthropic_capabilities,
    load_anthropic_capabilities,
)
from threetears.models.request_facts import (
    load_published_request_facts,
    published_facts,
    request_facts,
)
from threetears.models.capabilities import (
    CapabilityOverride,
    ModelCapabilities,
    clear_capability_overrides,
    get_capabilities,
    get_capability_override,
    get_published_capabilities,
    get_registered_capabilities,
    list_capabilities,
    register_capabilities,
    register_capabilities_batch,
    register_capability_override,
    register_published_capabilities,
    unregister_capability_override,
    unregister_published_capabilities,
)
from threetears.models.defaults import (
    CURRENT_ANTHROPIC_CHAT_MODELS,
    CURRENT_VOYAGEAI_EMBEDDING_MODELS,
    DEFAULT_CHAT_MODEL,
    DEFAULT_EMBEDDING_MODEL,
    DEFAULT_FAST_MODEL,
    DEFAULT_LARGE_MODEL,
    DEFAULT_MAX_TOKENS,
)
from threetears.models.chunk_merging import merge_chunks
from threetears.models.chunk_parsing import ChunkParsed, parse_chunk
from threetears.models.circuit_breaker import (
    CircuitBreaker,
    CircuitBreakerCallback,
    CircuitBreakerRegistry,
    CircuitOpenError,
    CircuitState,
)
from threetears.models.enums import ModelStatus, ModelTier, ModelType
from threetears.models.errors import (
    ModelCallTimeout,
    ModelProviderError,
    ModelRateLimitError,
    ModelRefusalError,
    friendly_api_error,
    identify_provider,
    is_provider_error,
)
from threetears.models.factory import create_chat_model, create_embedding_model
from threetears.models.key_pool import (
    InMemoryKeyPoolStore,
    KeyPool,
    KeyPoolLease,
    KeyPoolStore,
    KeyPoolStoreError,
    KeySpec,
    NoKeyAvailableError,
    NoOutputLimitError,
    Secret,
    reservation_estimate,
)
from threetears.models.preprocessing import (
    OBJECT_REFERENCE_BLOCK_TYPE,
    ObjectReference,
    enforce_alternating_roles,
    format_image_block,
    format_object_reference_block,
    format_vision_content,
    format_vision_reference_content,
    is_object_reference_block,
    object_reference_block,
    parse_object_reference_block,
    preprocess_messages,
)
from threetears.models.price_lookup import (
    OPENROUTER_MODELS_URL,
    VOYAGE_PRICING_URL,
    ModelOption,
    OpenRouterPriceSource,
    PricePageUnreadable,
    PriceLookup,
    PriceSource,
    VoyagePriceSource,
    default_price_sources,
    fetch_provider_models,
    list_provider_models,
    lookup_price,
    match_price,
    register_price_source,
)
from threetears.models.pricing import TokenRates, UnpricedModelError, cost_of_usage
from threetears.models.registry import BUILTIN_PROVIDERS, ProviderRegistry
from threetears.models.tool_name_validation import (
    ToolNameValidationError,
    filter_invalid_tool_calls,
    is_valid_tool_name,
    validate_tool_name,
)
from threetears.models.tracking import (
    USAGE_METADATA_PREFIX,
    ExtractedUsage,
    LlmPurpose,
    TokenSource,
    UsageAuditSink,
    UsageCounterSink,
    UsageRecord,
    UsageTracker,
    UsageTrackingCallback,
    current_usage_scope,
    default_usage_tracker,
    estimate_input_tokens,
    extract_usage,
    set_default_usage_tracker,
    usage_scope,
)
from threetears.models.usage import UsageAccumulator, attach_callbacks

# Eager-import builtin provider modules so their import-time
# `register_capabilities()` calls populate the shared registry. Each
# imports its backend at module scope (an optional extra's under a guard),
# so building a model later imports nothing.
from threetears.models.providers import (  # noqa: E402, F401
    anthropic as _anthropic_caps,
    openai as _openai_caps,
    openrouter as _openrouter_caps,
    voyageai as _voyageai_caps,
    whisper as _whisper_caps,
)

__all__ = [
    "USAGE_METADATA_PREFIX",
    "InMemoryKeyPoolStore",
    "KeyPool",
    "KeyPoolLease",
    "KeyPoolStore",
    "KeyPoolStoreError",
    "KeySpec",
    "NoKeyAvailableError",
    "NoOutputLimitError",
    "Secret",
    "reservation_estimate",
    "TokenRates",
    "UnpricedModelError",
    "cost_of_usage",
    "estimate_input_tokens",
    "ExtractedUsage",
    "TokenSource",
    "UsageAccumulator",
    "attach_callbacks",
    "current_usage_scope",
    "default_usage_tracker",
    "extract_usage",
    "set_default_usage_tracker",
    "usage_scope",
    "BUILTIN_PROVIDERS",
    "CURRENT_ANTHROPIC_CHAT_MODELS",
    "CURRENT_VOYAGEAI_EMBEDDING_MODELS",
    "DEFAULT_CHAT_MODEL",
    "DEFAULT_EMBEDDING_MODEL",
    "DEFAULT_FAST_MODEL",
    "DEFAULT_LARGE_MODEL",
    "DEFAULT_MAX_TOKENS",
    "CapabilityOverride",
    "ClaudeCliIsolation",
    "ChunkParsed",
    "CircuitBreaker",
    "CircuitBreakerCallback",
    "CircuitBreakerRegistry",
    "CircuitOpenError",
    "CircuitState",
    "LlmPurpose",
    "ModelCache",
    "ModelCapabilities",
    "ModelOption",
    "ModelStatus",
    "ModelTier",
    "ModelType",
    "OBJECT_REFERENCE_BLOCK_TYPE",
    "OPENROUTER_MODELS_URL",
    "ObjectReference",
    "OpenRouterPriceSource",
    "PriceLookup",
    "PricePageUnreadable",
    "PriceSource",
    "PublishedCapabilityLoad",
    "PublishedCapabilityShapeError",
    "ProviderRegistry",
    "VOYAGE_PRICING_URL",
    "VoyagePriceSource",
    "ToolNameValidationError",
    "UsageAuditSink",
    "UsageCounterSink",
    "UsageRecord",
    "UsageTracker",
    "UsageTrackingCallback",
    "anthropic_models_api_headers",
    "clear_capability_overrides",
    "claude_cli_isolation",
    "create_chat_model",
    "create_embedding_model",
    "default_price_sources",
    "enforce_alternating_roles",
    "fetch_provider_models",
    "filter_invalid_tool_calls",
    "format_image_block",
    "format_object_reference_block",
    "format_vision_content",
    "format_vision_reference_content",
    "friendly_api_error",
    "is_provider_error",
    "ModelCallTimeout",
    "ModelProviderError",
    "ModelRateLimitError",
    "ModelRefusalError",
    "get_capabilities",
    "get_capability_override",
    "get_published_capabilities",
    "get_registered_capabilities",
    "identify_provider",
    "is_object_reference_block",
    "is_valid_tool_name",
    "list_capabilities",
    "list_provider_models",
    "load_all_anthropic_capabilities",
    "load_anthropic_capabilities",
    "load_published_request_facts",
    "published_facts",
    "request_facts",
    "lookup_price",
    "match_price",
    "merge_chunks",
    "object_reference_block",
    "parse_chunk",
    "parse_object_reference_block",
    "preprocess_messages",
    "register_capabilities",
    "register_capabilities_batch",
    "register_capability_override",
    "register_published_capabilities",
    "register_price_source",
    "unregister_capability_override",
    "unregister_published_capabilities",
    "validate_tool_name",
]
