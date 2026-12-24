"""LangChain-native factory entry points for chat and embedding models.

Single public entry point per model class:

- :func:`create_chat_model` returns a configured ``BaseChatModel``
- :func:`create_embedding_model` returns a configured ``Embeddings``

The factory wires the usage tracker callback and the circuit breaker
callback into the returned model by default so consumers do not have to
re-attach instrumentation per call site.

Provider resolution is driven by :func:`get_capabilities`: passing a
``model_id`` known to the capabilities registry tells the factory which
provider's factory function to invoke. Unknown ids require the caller to
pass an explicit ``provider`` kwarg (or to register capabilities first).

A chat model runs on one ``api_key``, or on a :class:`~threetears.models.key_pool.KeyPool`'s keys
(``key_pool=``): the pooled model reserves each call's estimate on the key serving it, fails over
between keys, and settles each call's cost (:class:`~threetears.models.pooled.PooledChatModel`).
"""

from __future__ import annotations

import functools
from typing import TYPE_CHECKING, Any, cast

from langchain_core.runnables import Runnable, RunnableBinding
from threetears.interfaces.negotiation import endpoint_provider
from threetears.observe import get_logger

from threetears.models.capabilities import ModelCapabilities, get_capabilities
from threetears.models.circuit_breaker import CircuitBreaker, CircuitBreakerRegistry
from threetears.models.enums import ModelType
from threetears.models.pooled import PooledChatModel
from threetears.models.pricing import UnpricedModelError
from threetears.models.providers.anthropic import create_anthropic_chat
from threetears.models.providers.openai import create_openai_chat, create_openai_embedding
from threetears.models.providers.openrouter import OPENROUTER_PROVIDER_NAME, create_openrouter_chat
from threetears.models.providers.voyageai import create_voyageai_embedding
from threetears.models.tracking import LlmPurpose, UsageTracker, default_usage_tracker
from threetears.models.usage import MODEL_ID_METADATA_KEY

if TYPE_CHECKING:
    from langchain_core.callbacks import BaseCallbackHandler
    from langchain_core.embeddings import Embeddings
    from langchain_core.language_models import BaseChatModel

    from threetears.models.key_pool import KeyPool, KeySpec

__all__ = [
    "create_chat_model",
    "create_embedding_model",
]

logger = get_logger(__name__)


# A single shared registry by default -- host apps can override by passing
# their own breaker. It is keyed by provider AND credential: a process calling
# one provider with several customers' keys must not let one key's failures
# fast-fail the others, and a process with one key sees one breaker per
# provider exactly as before.
_DEFAULT_BREAKER_REGISTRY = CircuitBreakerRegistry()


class _CallbacksKeptBinding(RunnableBinding[Any, Any]):
    """The model with the factory's callbacks bound, kept through every re-binding a caller does.

    A plain ``RunnableBinding`` reaches the chat model's own methods -- ``bind_tools``,
    ``with_structured_output`` -- through an attribute proxy, and what they return is built from
    the bare model: the binding's callbacks were left behind. Every tool-bound or structured call
    then ran with no usage tracker and no circuit breaker, which is every call an agent makes.

    Here a proxied method that returns a runnable returns it bound again, with this binding's
    config and arguments, so the callbacks run however the model is re-bound. The binding's own
    ``bind``, ``with_config``, ``with_retry`` and ``with_types`` already keep them, and return this
    class.
    """

    def __getattr__(self, name: str) -> Any:
        """the bound model's attribute; a method returning a runnable returns it re-bound.

        :param name: the attribute
        :ptype name: str
        :return: the attribute, wrapped when it is callable
        :rtype: Any
        """
        attr = super().__getattr__(name)
        if not callable(attr):
            return attr

        @functools.wraps(attr)
        def kept(*args: Any, **kwargs: Any) -> Any:
            result = attr(*args, **kwargs)
            if isinstance(result, Runnable):
                result = type(self)(
                    bound=result,
                    kwargs=self.kwargs,
                    config=self.config,
                    config_factories=self.config_factories,
                )
            return result

        return kept


def _resolve_provider(
    model_id: str,
    *,
    explicit_provider: str | None,
    capabilities: ModelCapabilities | None,
) -> str:
    """resolves the provider name for ``model_id``.

    explicit ``provider`` kwarg wins. otherwise consults the capabilities
    registry. raises a clear ``ValueError`` when neither is available.

    :param model_id: model identifier
    :ptype model_id: str
    :param explicit_provider: provider name passed by the caller (overrides registry)
    :ptype explicit_provider: str | None
    :param capabilities: capability metadata for ``model_id`` if registered
    :ptype capabilities: ModelCapabilities | None
    :return: provider name
    :rtype: str
    :raises ValueError: when no provider can be resolved
    """
    if explicit_provider:
        return explicit_provider
    if capabilities is not None and capabilities.provider_name:
        return capabilities.provider_name
    raise ValueError(
        f"Cannot resolve provider for model_id '{model_id}'. "
        "Pass `provider=...` explicitly or register capabilities for the model first.",
    )


def _build_callbacks(
    *,
    model_id: str,
    provider_name: str,
    capabilities: ModelCapabilities | None,
    purpose: LlmPurpose,
    tracker: UsageTracker | None,
    breaker: CircuitBreaker | None,
    breaker_registry: CircuitBreakerRegistry | None,
    api_key: str,
    extra_callbacks: list[BaseCallbackHandler] | None,
    credential_label: str | None = None,
) -> list[BaseCallbackHandler]:
    """builds the default callback list (tracker + breaker + extras).

    :param model_id: model identifier (used as the tracker's ``model_name``)
    :ptype model_id: str
    :param provider_name: provider name (used as the tracker's ``provider_name``)
    :ptype provider_name: str
    :param capabilities: capability metadata or ``None``
    :ptype capabilities: ModelCapabilities | None
    :param purpose: classification of invocation purpose
    :ptype purpose: LlmPurpose
    :param tracker: usage tracker (defaults to a fresh instance)
    :ptype tracker: UsageTracker | None
    :param breaker: circuit breaker (defaults to the shared registry's breaker
        for this provider and credential)
    :ptype breaker: CircuitBreaker | None
    :param breaker_registry: registry the credential breaker and the per-model rate-limit
        breaker come from (defaults to the module's own); not allowed with ``breaker``
    :ptype breaker_registry: CircuitBreakerRegistry | None
    :param api_key: the credential the model calls with; scopes the default
        breaker, and is never stored or logged
    :ptype api_key: str
    :param extra_callbacks: additional callbacks the caller wants attached
    :ptype extra_callbacks: list[BaseCallbackHandler] | None
    :param credential_label: the key-pool key's label, carried on every usage record; ``None``
        off a pool
    :ptype credential_label: str | None
    :return: ordered list of callbacks to wire into the model
    :rtype: list[BaseCallbackHandler]
    """
    callbacks: list[BaseCallbackHandler] = []

    effective_tracker = tracker if tracker is not None else default_usage_tracker()
    tier = capabilities.model_tier if capabilities is not None else None
    callbacks.append(
        effective_tracker.make_callback(
            model_name=model_id,
            provider_name=provider_name,
            purpose=purpose,
            tier=tier,
            cost_per_input_token=capabilities.cost_per_input_token if capabilities is not None else None,
            cost_per_output_token=capabilities.cost_per_output_token if capabilities is not None else None,
            # every price the capabilities carry, so the tracker's cost_usd prices cache reads and
            # writes at their own rates rather than at the input rate
            cost_per_cache_read_token=capabilities.cost_per_cache_read_token if capabilities is not None else None,
            cost_per_cache_write_token=capabilities.cost_per_cache_write_token if capabilities is not None else None,
            cost_per_request=capabilities.cost_per_request if capabilities is not None else None,
            credential_label=credential_label,
        ),
    )

    registry = breaker_registry if breaker_registry is not None else _DEFAULT_BREAKER_REGISTRY
    effective_breaker = breaker if breaker is not None else registry.get(provider_name, credential=api_key)
    # a rate limit is one model's: it counts against this model's own breaker, not its provider's
    rate_limit = None if breaker is not None else registry.get(provider_name, credential=api_key, model=model_id)
    callbacks.append(effective_breaker.make_callback(rate_limit=rate_limit))

    if extra_callbacks:
        callbacks.extend(extra_callbacks)

    return callbacks


def create_chat_model(
    model_id: str,
    *,
    api_key: str | None = None,
    key_pool: KeyPool | None = None,
    provider: str | None = None,
    purpose: LlmPurpose = LlmPurpose.CHAT,
    tracker: UsageTracker | None = None,
    breaker: CircuitBreaker | None = None,
    breaker_registry: CircuitBreakerRegistry | None = None,
    extra_callbacks: list[BaseCallbackHandler] | None = None,
    recover_written_tool_calls: bool = False,
    drop_unpromoted_written_calls: bool = False,
    **provider_kwargs: Any,
) -> BaseChatModel:
    """builds a configured ``BaseChatModel`` with instrumentation pre-wired.

    resolves the provider name from the capabilities registry (or the
    explicit ``provider`` kwarg), invokes the appropriate provider factory
    function, and binds the usage tracker + circuit breaker callbacks to it in
    a ``RunnableBinding`` that keeps them through ``bind_tools``,
    ``with_structured_output`` and every other re-binding a caller does.

    :param model_id: model identifier
    :ptype model_id: str
    :param api_key: provider API key. pass exactly one of ``api_key`` and ``key_pool``
    :ptype api_key: str | None
    :param key_pool: run the model on this pool's keys instead of one key (KP-J1): every call
        reserves its estimate on the key that serves it, fails over to the next key when the
        provider refuses that key, and settles the cost it reported. the pool's provider must be
        the model's. each key's model takes its breakers from ``key_pool.breaker_registry``, so
        ``breaker`` and ``breaker_registry`` are refused with it, and reaches the pool on a
        key's refusal unretried (``unretried_key_errors``, the pool's rule), which the factory
        sets; a rate limit is still retried as on an ``api_key=`` model. the model
        must have an input and an output price registered
    :ptype key_pool: KeyPool | None
    :param provider: optional explicit provider name (overrides registry)
    :ptype provider: str | None
    :param purpose: classification of invocation purpose for tracking
    :ptype purpose: LlmPurpose
    :param tracker: optional shared usage tracker (defaults to a fresh instance)
    :ptype tracker: UsageTracker | None
    :param breaker: optional explicit circuit breaker. the default is the
        shared registry's breaker for this provider AND ``api_key``, so calls
        made with one credential never trip the breaker for another credential
        on the same provider; a process with one key has one breaker per
        provider, as before
    :ptype breaker: CircuitBreaker | None
    :param breaker_registry: optional registry to take the credential breaker AND the per-model
        rate-limit breaker from, in place of the module's own. unlike ``breaker``, it keeps the
        per-model rate-limit breaker. passing both raises ``ValueError``
    :ptype breaker_registry: CircuitBreakerRegistry | None
    :param extra_callbacks: optional extra callbacks to attach
    :ptype extra_callbacks: list[BaseCallbackHandler] | None
    :param recover_written_tool_calls: make tool calls the model wrote into its reply as text
        (``<invoke name="...">``, ``<function=...>``, ``<tool_call>``...) into real tool calls, when
        the reply made no call of its own and every written call names a tool the call bound. The
        markup is held off the stream until the reply is decided. Every provider here takes it, the
        Claude subscription route included. Off by default: it turns text into an action, which a
        caller opts into (see :mod:`threetears.models.written_tool_calls`)
    :ptype recover_written_tool_calls: bool
    :param drop_unpromoted_written_calls: with ``recover_written_tool_calls``, cut written-call markup that is
        not promoted (a call to a tool that was not bound, markup beside a call the model made) from the stream
        and the finished reply, rather than release it as written. For a host whose reader must never see call
        syntax. A reply that made no call of its own names the cut calls in
        ``response_metadata["written_calls_dropped"]``
        (:data:`~threetears.models.written_tool_calls.WRITTEN_CALLS_DROPPED`), prose left or not, which
        ``WrittenToolCallMiddleware`` reads. Off by default
    :ptype drop_unpromoted_written_calls: bool
    :param provider_kwargs: additional keyword arguments forwarded to the provider factory. On the
        anthropic provider with a Claude subscription token (``sk-ant-oat…``, the Claude CLI route)
        only these are kept, and the rest are dropped (see
        :func:`~threetears.models.providers.claude_cli.create_subscription_chat`):
        ``system_prompt``, ``permission_mode``, ``allowed_tools``, ``disallowed_tools``, ``tools``,
        ``cwd``, ``fallback_model``, ``max_budget_usd``, ``thinking``, ``effort``, and
        ``max_retries`` (the CLI's own retries of a failed API call, ``CLAUDE_CODE_MAX_RETRIES``;
        ``0`` turns them off, unset leaves the CLI's default of ten) and ``max_output_tokens`` (the
        most output tokens one reply may have, ``CLAUDE_CODE_MAX_OUTPUT_TOKENS``; unset leaves the
        model's own default). ``max_tokens``, ``timeout`` and ``base_url`` are HTTP-route settings
        the CLI route does not take
    :ptype provider_kwargs: Any
    :return: configured ``BaseChatModel`` instance with callbacks attached
    :rtype: BaseChatModel
    :raises ValueError: when the provider cannot be resolved, model_type is wrong, both
        ``breaker`` and ``breaker_registry`` are given, both or neither of ``api_key`` and
        ``key_pool`` are given, or ``key_pool`` is for another provider or is given with a breaker
        setting or ``unretried_key_errors``
    :raises UnpricedModelError: when ``key_pool`` is given for a model with no input or no output
        price registered (KP-A4)
    """
    if api_key is not None and key_pool is not None:
        raise ValueError("pass exactly one of api_key or key_pool, not both")
    if api_key is None and key_pool is None:
        raise ValueError("pass exactly one of api_key or key_pool")
    if breaker is not None and breaker_registry is not None:
        raise ValueError("pass breaker or breaker_registry, not both")

    capabilities = get_capabilities(model_id)
    provider_name = _resolve_provider(
        model_id,
        explicit_provider=provider,
        capabilities=capabilities,
    )

    if capabilities is not None and capabilities.model_type != ModelType.CHAT:
        raise ValueError(
            f"Model '{model_id}' is registered as {capabilities.model_type}; "
            f"use create_embedding_model() or another factory.",
        )

    if key_pool is not None:
        return _pooled_chat_model(
            model_id,
            key_pool=key_pool,
            provider_name=provider_name,
            capabilities=capabilities,
            purpose=purpose,
            tracker=tracker,
            breaker=breaker,
            breaker_registry=breaker_registry,
            extra_callbacks=extra_callbacks,
            provider_kwargs={
                **provider_kwargs,
                "recover_written_tool_calls": recover_written_tool_calls,
                "drop_unpromoted_written_calls": drop_unpromoted_written_calls,
            },
        )
    # exactly one of the two was given, so with no pool there is a key
    api_key = cast("str", api_key)

    model = _invoke_chat_factory(
        provider_name=provider_name,
        model_name=model_id,
        api_key=api_key,
        provider_kwargs={
            **provider_kwargs,
            "recover_written_tool_calls": recover_written_tool_calls,
            "drop_unpromoted_written_calls": drop_unpromoted_written_calls,
        },
    )

    callbacks = _build_callbacks(
        model_id=model_id,
        provider_name=provider_name,
        capabilities=capabilities,
        purpose=purpose,
        tracker=tracker,
        breaker=breaker,
        breaker_registry=breaker_registry,
        api_key=api_key,
        extra_callbacks=extra_callbacks,
    )

    # The binding wraps the model, not the model itself, so the concrete chat-model type is
    # erased even though every chat-model method callers use (`with_structured_output`,
    # `invoke`, `ainvoke`, `bind_tools`) is proxied straight through. Widening this function's
    # return type to `Runnable` instead would be the wrong trade: `with_structured_output` is
    # not on `Runnable`, so it would break every caller in the workspace to describe an object
    # that does in fact have it.
    configured = cast(
        "BaseChatModel",
        _CallbacksKeptBinding(
            bound=model, config={"callbacks": callbacks, "metadata": {MODEL_ID_METADATA_KEY: model_id}}
        ),
    )
    return configured


def _pooled_chat_model(
    model_id: str,
    *,
    key_pool: KeyPool,
    provider_name: str,
    capabilities: ModelCapabilities | None,
    purpose: LlmPurpose,
    tracker: UsageTracker | None,
    breaker: CircuitBreaker | None,
    breaker_registry: CircuitBreakerRegistry | None,
    extra_callbacks: list[BaseCallbackHandler] | None,
    provider_kwargs: dict[str, Any],
) -> BaseChatModel:
    """builds the pooled model :func:`create_chat_model` returns for ``key_pool=``.

    one model per key, each built as an ``api_key=`` model is -- the same provider settings,
    tracker and extra callbacks -- with that key's breakers from the pool's registry, its label on
    every usage record, and the pool's rule (``KeyPool.refuses_retry``) telling its SDK which
    responses are the key's, so the pool sees each on its first occurrence while the SDK still
    retries a rate limit (KP-H4).

    :param model_id: model identifier
    :ptype model_id: str
    :param key_pool: the pool whose keys serve the calls
    :ptype key_pool: KeyPool
    :param provider_name: the provider resolved for ``model_id``
    :ptype provider_name: str
    :param capabilities: the model's capabilities, carrying its prices
    :ptype capabilities: ModelCapabilities | None
    :param purpose: classification of invocation purpose for tracking
    :ptype purpose: LlmPurpose
    :param tracker: the usage tracker every key's model records to
    :ptype tracker: UsageTracker | None
    :param breaker: refused: a pooled model's breakers are the pool's
    :ptype breaker: CircuitBreaker | None
    :param breaker_registry: refused: a pooled model's breakers are the pool's
    :ptype breaker_registry: CircuitBreakerRegistry | None
    :param extra_callbacks: callbacks every key's model runs
    :ptype extra_callbacks: list[BaseCallbackHandler] | None
    :param provider_kwargs: provider settings every key's model is built with,
        ``recover_written_tool_calls`` included, so each key's model recovers a written tool call as
        an ``api_key=`` model does
    :ptype provider_kwargs: dict[str, Any]
    :return: the pooled model
    :rtype: BaseChatModel
    :raises ValueError: for a pool of another provider, a breaker setting, or ``unretried_key_errors``
    :raises UnpricedModelError: when the model has no input or no output price
    """
    if key_pool.provider != provider_name:
        raise ValueError(
            f"key pool {key_pool.name!r} holds {key_pool.provider} keys, but model {model_id!r} is served by "
            f"{provider_name}"
        )
    if breaker is not None or breaker_registry is not None:
        raise ValueError(
            "a pooled model's breakers come from its key pool's breaker_registry, which the pool reads key "
            "health from; pass neither breaker nor breaker_registry with key_pool"
        )
    if "unretried_key_errors" in provider_kwargs:
        raise ValueError("a pooled model always runs with unretried_key_errors, so the pool sees a key's refusal")
    if capabilities is None or capabilities.cost_per_input_token is None or capabilities.cost_per_output_token is None:
        raise UnpricedModelError(
            f"model {model_id!r} has no input and output price registered, so key pool {key_pool.name!r} can't "
            "budget its calls; register its prices first"
        )
    # one tracker for every key's model, as one api_key= model has one
    effective_tracker = tracker if tracker is not None else default_usage_tracker()

    def key_model(spec: KeySpec) -> Runnable[Any, Any]:
        secret = spec.secret.reveal()
        model = _invoke_chat_factory(
            provider_name=provider_name,
            model_name=model_id,
            api_key=secret,
            provider_kwargs={**provider_kwargs, "unretried_key_errors": key_pool.refuses_retry},
        )
        callbacks = _build_callbacks(
            model_id=model_id,
            provider_name=provider_name,
            capabilities=capabilities,
            purpose=purpose,
            tracker=effective_tracker,
            breaker=None,
            breaker_registry=key_pool.breaker_registry,
            api_key=secret,
            extra_callbacks=extra_callbacks,
            credential_label=spec.label,
        )
        return _CallbacksKeptBinding(
            bound=model, config={"callbacks": callbacks, "metadata": {MODEL_ID_METADATA_KEY: model_id}}
        )

    pooled = PooledChatModel(
        key_pool,
        model_id,
        capabilities,
        {spec.label: key_model(spec) for spec in key_pool.keys},
        max_tokens=provider_kwargs.get("max_tokens"),
        facts_key=_request_facts_key(provider_name, provider_kwargs.get("base_url")),
    )
    # erased to BaseChatModel for the reason the api_key= model is: every chat-model method a
    # caller uses is reached through the pooled model, re-bound on each key's model
    return cast("BaseChatModel", pooled)


def _request_facts_key(provider_name: str, base_url: object) -> str:  # object: a caller's provider setting
    """The key a model's requests read their facts under, as its route keys them: OpenRouter's calls under its name
    wherever they go, any other provider's under the endpoint (``base_url``, else the provider's own API).

    A base URL set only in the SDK's environment is not seen here: a pooled call to it reserves at what the
    provider's own API is known to take.
    """
    if provider_name == OPENROUTER_PROVIDER_NAME:
        return provider_name
    return endpoint_provider(provider_name, base_url if isinstance(base_url, str) else None)


def create_embedding_model(
    model_id: str,
    *,
    api_key: str,
    provider: str | None = None,
    **provider_kwargs: Any,
) -> Embeddings:
    """builds a configured ``Embeddings`` instance.

    embedding models do not get the LangChain ``BaseCallbackHandler`` wiring
    because LangChain's ``Embeddings`` interface predates the callback
    manager. callers that need to track embedding usage should wrap the
    returned instance.

    :param model_id: model identifier
    :ptype model_id: str
    :param api_key: provider API key
    :ptype api_key: str
    :param provider: optional explicit provider name (overrides registry)
    :ptype provider: str | None
    :param provider_kwargs: additional keyword arguments forwarded to the provider factory
    :ptype provider_kwargs: Any
    :return: configured ``Embeddings`` instance
    :rtype: Embeddings
    :raises ValueError: when the provider cannot be resolved or model_type is wrong
    """
    capabilities = get_capabilities(model_id)
    provider_name = _resolve_provider(
        model_id,
        explicit_provider=provider,
        capabilities=capabilities,
    )

    if capabilities is not None and capabilities.model_type != ModelType.EMBEDDING:
        raise ValueError(
            f"Model '{model_id}' is registered as {capabilities.model_type}; "
            f"use create_chat_model() or another factory.",
        )

    model = _invoke_embedding_factory(
        provider_name=provider_name,
        model_name=model_id,
        api_key=api_key,
        provider_kwargs=provider_kwargs,
    )
    return model


def _invoke_chat_factory(
    *,
    provider_name: str,
    model_name: str,
    api_key: str,
    provider_kwargs: dict[str, Any],
) -> BaseChatModel:
    """dispatches to the per-provider chat factory function.

    :param provider_name: provider name
    :ptype provider_name: str
    :param model_name: model identifier
    :ptype model_name: str
    :param api_key: provider API key
    :ptype api_key: str
    :param provider_kwargs: additional keyword arguments forwarded to the factory
    :ptype provider_kwargs: dict[str, Any]
    :return: ``BaseChatModel`` instance from the provider factory
    :rtype: BaseChatModel
    :raises ValueError: when the provider does not expose a chat factory
    """
    if provider_name == "anthropic":
        return create_anthropic_chat(model_name, api_key, **provider_kwargs)
    if provider_name == "openai":
        return create_openai_chat(model_name, api_key, **provider_kwargs)
    if provider_name == "openrouter":
        return create_openrouter_chat(model_name, api_key, **provider_kwargs)

    raise ValueError(f"Provider '{provider_name}' has no chat factory")


def _invoke_embedding_factory(
    *,
    provider_name: str,
    model_name: str,
    api_key: str,
    provider_kwargs: dict[str, Any],
) -> Embeddings:
    """dispatches to the per-provider embedding factory function.

    :param provider_name: provider name
    :ptype provider_name: str
    :param model_name: model identifier
    :ptype model_name: str
    :param api_key: provider API key
    :ptype api_key: str
    :param provider_kwargs: additional keyword arguments forwarded to the factory
    :ptype provider_kwargs: dict[str, Any]
    :return: ``Embeddings`` instance from the provider factory
    :rtype: Embeddings
    :raises ValueError: when the provider does not expose an embedding factory
    """
    if provider_name == "openai":
        return create_openai_embedding(model_name, api_key, **provider_kwargs)
    if provider_name == "voyageai":
        return create_voyageai_embedding(api_key, model_name=model_name, **provider_kwargs)

    raise ValueError(f"Provider '{provider_name}' has no embedding factory")
