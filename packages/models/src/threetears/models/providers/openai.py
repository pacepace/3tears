"""OpenAI-compatible chat and embedding factories backed by ``langchain_openai``.

LangChain-native shape (3tears v0.6.0+): :func:`create_openai_chat` returns
a configured ``ChatOpenAI`` instance and :func:`create_openai_embedding`
returns a configured ``OpenAIEmbeddings`` instance. Capability metadata
for known OpenAI model ids is registered with the module-level
:func:`~threetears.models.capabilities.register_capabilities` registry at
import time.

Tool-name translation: the OpenAI tools API validates tool names against
``^[a-zA-Z0-9_-]{1,64}$`` and rejects the dot. Canonical 3tears tool names
use the dotted form, so :func:`create_openai_chat` returns a
:class:`_NameTranslatingChatOpenAI` subclass that translates
dot-to-underscore on outgoing tool specs / history and underscore-to-dot on
incoming ``tool_calls``. The wrapper is a thin binding of the shared
:class:`~threetears.models.providers._name_translation_mixin.NameTranslatingChatMixin`
(identical hooks across the OpenAI / OpenRouter / Anthropic wrappers).
Application code never sees the wire form.

Provider fields on a tool call: an OpenAI-compatible endpoint may attach fields the protocol does
not define to a tool call and require them back on that call next turn (Gemini 3's
``extra_content.google.thought_signature``). LangChain drops them both ways; the wrapper keeps them
on the answer under :data:`~threetears.models.providers.TOOL_CALL_PROVIDER_EXTRA_KEY` and writes them
back into the next request (:mod:`threetears.models.providers._tool_call_provider_extra`).

Structured output is the same class of wire quirk:
:func:`openai_structured_output_kwargs` builds the OpenAI-native
directive so no consumer has to know the provider's spelling of "return
json matching this schema". Dispatch across providers lives in
:mod:`threetears.models.providers.structured_output`.
"""

from __future__ import annotations

import os
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import TYPE_CHECKING, Any

import httpx
from langchain_core.messages import BaseMessage, convert_to_messages
from langchain_core.prompt_values import PromptValue
from langchain_openai import ChatOpenAI, OpenAIEmbeddings
from pydantic import PrivateAttr

from threetears.models.capabilities import ModelCapabilities, register_capabilities_batch
from threetears.models.enums import ModelStatus, ModelTier, ModelType
from threetears.models.providers._key_errors_unretried import BODY_READ_STATUS, UnretriedRule, mark_unretried
from threetears.models.providers._name_translation_mixin import NameTranslatingChatMixin
from threetears.models.providers._langchain_openai_internals import langchain_clients, langchain_socket_options
from threetears.models.providers._request_negotiation import (
    LegacyNegotiatingAuth,
    NegotiatingAuth,
    endpoint_provider,
)
from threetears.models.providers._structured_output_schema import ensure_valid_json_schema
from threetears.observe import BuildOnce
from threetears.models.providers._tool_call_provider_extra import (
    capture_result_extras,
    reinsert_payload_extras,
    stash_stream_extras,
)

if TYPE_CHECKING:
    from langchain_core.language_models import LanguageModelInput
    from langchain_core.outputs import ChatGenerationChunk, ChatResult


__all__ = [
    "OPENAI_PROVIDER_NAME",
    "create_openai_chat",
    "create_openai_embedding",
    "openai_structured_output_kwargs",
]


OPENAI_PROVIDER_NAME = "openai"


def openai_structured_output_kwargs(
    json_schema: dict[str, Any],
    *,
    name: str = "response",
    strict: bool = True,
) -> dict[str, Any]:
    """builds the OpenAI-native structured-output bind kwargs.

    The directive rides ``extra_body`` rather than a top-level
    ``response_format``, and that choice is load-bearing. ``ChatOpenAI``
    branches on ``"response_format" in payload``: ``_generate`` then
    routes to ``client.chat.completions.parse()`` and ``_stream`` POPS
    ``stream`` from the payload and switches to
    ``beta.chat.completions.stream()``. Both break callers that need a raw
    ``AIMessage`` and a working token stream. ``extra_body`` is a
    first-class ``ChatOpenAI`` pass-through param: its contents are merged
    into the request JSON body by the OpenAI SDK, so the wire request is
    identical while the payload key langchain branches on is absent and
    the plain ``.create()`` path is preserved.

    OpenRouter's ``provider`` routing block is deliberately NOT emitted
    here -- it is an OpenRouter extension with no OpenAI equivalent.

    The schema is embedded verbatim, with no traversal that could reject
    it, so it is checked locally first by
    :func:`~threetears.models.providers.structured_output.ensure_valid_json_schema`.
    Sending an incoherent schema to an OpenAI-compatible endpoint gets
    either a 400 (an outcome a consumer's classifier can misread as a
    provider fault) or -- as observed live on the sibling OpenRouter
    path -- a SUCCESSFUL completion carrying a degenerate shape, which is
    worse: a caller typo becomes indistinguishable from a real answer.

    Returns bind KWARGS rather than a bound model on purpose: the caller
    may be applying this to a model that is already a ``bind_tools``
    ``RunnableBinding``, which exposes ``.bind(**kwargs)`` but none of the
    wrapper class's own methods.

    :param json_schema: json-schema the response must satisfy
    :ptype json_schema: dict[str, Any]
    :param name: schema name reported to the provider
    :ptype name: str
    :param strict: whether the provider must enforce the schema exactly
    :ptype strict: bool
    :return: kwargs to pass to ``model.bind(**kwargs)``
    :rtype: dict[str, Any]
    :raises StructuredOutputSchemaError: when json_schema is not a valid
        json-schema
    """
    ensure_valid_json_schema(json_schema, provider_type=OPENAI_PROVIDER_NAME)

    return {
        "extra_body": {
            "response_format": {
                "type": "json_schema",
                "json_schema": {
                    "name": name,
                    "schema": json_schema,
                    "strict": strict,
                },
            },
        },
    }


class _NameTranslatingChatOpenAI(NameTranslatingChatMixin, ChatOpenAI):
    """``ChatOpenAI`` with dot<->underscore tool-name translation at the
    wire boundary (OpenAI validates names against ``^[a-zA-Z0-9_-]{1,64}$``
    and rejects the dot).

    All translation hooks live in :class:`NameTranslatingChatMixin`
    (mixed in ahead of ``ChatOpenAI`` so ``super()`` resolves to it); this
    subclass only supplies the per-instance reverse-map slot.

    :ivar _name_reverse_map: underscored-wire -> canonical-dotted map,
        populated at ``bind_tools`` time.
    :ptype _name_reverse_map: dict[str, str]
    """

    _name_reverse_map: dict[str, str] = PrivateAttr(default_factory=dict)

    #: Make tool calls the model wrote out as text into real ones (see
    #: :mod:`threetears.models.written_tool_calls`). Off unless the caller turns it on.
    recover_written_tool_calls: bool = False
    #: With ``recover_written_tool_calls``, cut written-call markup that is not promoted (a call to a tool that
    #: was not bound, markup beside a made call) rather than release it as written. A reply that made no call of
    #: its own names the cut calls in ``response_metadata["written_calls_dropped"]``
    #: (:data:`~threetears.models.written_tool_calls.WRITTEN_CALLS_DROPPED`), prose left or not. Off by default.
    drop_unpromoted_written_calls: bool = False

    def _create_chat_result(
        self,
        response: Any,
        generation_info: dict[str, Any] | None = None,
    ) -> ChatResult:
        """LangChain's result for a non-streamed answer, with each tool call's provider fields kept.

        :param response: the answer, as the SDK returned it: a dict or the SDK's pydantic model (the
            parent refuses anything else before this reads it)
        :ptype response: Any
        :param generation_info: passthrough to the parent
        :ptype generation_info: dict[str, Any] | None
        :return: the result, its messages carrying the fields LangChain would have dropped
        :rtype: ChatResult
        """
        result: ChatResult = super()._create_chat_result(response, generation_info)
        # ``parsed`` may hold an arbitrary structured-output model; the parent leaves it out of its dump too.
        response_dict = (
            response
            if isinstance(response, dict)
            else response.model_dump(exclude={"choices": {"__all__": {"message": {"parsed"}}}}, warnings=False)
        )
        capture_result_extras(result, response_dict)
        return result

    def _convert_chunk_to_generation_chunk(
        self,
        chunk: dict[str, Any],
        default_chunk_class: type,
        base_generation_info: dict[str, Any] | None,
    ) -> ChatGenerationChunk | None:
        """LangChain's conversion of one streamed chunk, with its fragments' provider fields stashed.

        The stream's resolver in the shared mixin turns the stash into the public key by call id.

        :param chunk: the raw streamed chunk, as a dict
        :ptype chunk: dict[str, Any]
        :param default_chunk_class: passthrough to the parent
        :ptype default_chunk_class: type
        :param base_generation_info: passthrough to the parent
        :ptype base_generation_info: dict[str, Any] | None
        :return: the converted chunk, or ``None`` when the parent skips it
        :rtype: ChatGenerationChunk | None
        """
        converted: ChatGenerationChunk | None = super()._convert_chunk_to_generation_chunk(
            chunk, default_chunk_class, base_generation_info
        )
        stash_stream_extras(converted, chunk)
        return converted

    def _get_request_payload(
        self,
        input_: LanguageModelInput,
        *,
        stop: list[str] | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """LangChain's request body, with each replayed tool call's provider fields written back.

        :param input_: the request's input
        :ptype input_: LanguageModelInput
        :param stop: passthrough to the parent
        :ptype stop: list[str] | None
        :param kwargs: passthrough to the parent
        :ptype kwargs: Any
        :return: the request body
        :rtype: dict[str, Any]
        """
        payload: dict[str, Any] = super()._get_request_payload(input_, stop=stop, **kwargs)
        reinsert_payload_extras(payload, _input_messages(input_))
        return payload


def _input_messages(input_: Any) -> list[BaseMessage]:
    """the messages a request's input stands for; a bare string carries no tool calls.

    :param input_: what was passed to the model
    :ptype input_: Any
    :return: the messages
    :rtype: list[BaseMessage]
    """
    if isinstance(input_, PromptValue):
        return input_.to_messages()
    if isinstance(input_, Sequence) and not isinstance(input_, str):
        return convert_to_messages(input_)
    return []


@dataclass(frozen=True)
class _MarkUnretried:
    """the sync HTTP client's response hook for :func:`create_openai_chat`'s ``unretried_key_errors``.

    Reads a 429's body for the rule, and no other response's: a 2xx may be a stream still to be read.
    Equal for one rule, so a client shared by models on one rule carries the hook once.

    :ivar rule: which responses to mark
    """

    rule: UnretriedRule

    def __call__(self, response: Any) -> None:  # noqa: ANN401 -- an httpx or httpx2 response, per the SDK
        body = response.read() if response.status_code == BODY_READ_STATUS else None
        mark_unretried(self.rule, response.status_code, response.headers, body)


@dataclass(frozen=True)
class _AMarkUnretried:
    """the async HTTP client's response hook for :func:`create_openai_chat`'s ``unretried_key_errors``.

    As :class:`_MarkUnretried`, reading a 429's body asynchronously.

    :ivar rule: which responses to mark
    """

    rule: UnretriedRule

    async def __call__(self, response: Any) -> None:  # noqa: ANN401 -- an httpx or httpx2 response, per the SDK
        body = await response.aread() if response.status_code == BODY_READ_STATUS else None
        mark_unretried(self.rule, response.status_code, response.headers, body)


def _hooked(client: Any, hook: Any) -> Any:  # noqa: ANN401 -- an httpx or httpx2 client, per the SDK
    """``client`` with ``hook`` among its response event hooks, once.

    The SDK runs its retry loop over this client's responses, and an ``httpx`` client runs its
    response hooks before it hands a response back, so the hook's mark is what the SDK reads.

    :param client: the caller's HTTP client
    :ptype client: Any
    :param hook: the response hook
    :ptype hook: Any
    :return: the same client
    :rtype: Any
    """
    hooks = client.event_hooks
    if hook not in hooks["response"]:
        client.event_hooks = {**hooks, "response": [*hooks["response"], hook]}
    return client


def negotiation_provider(base_url: str | None) -> str:
    """The key a chat model's request facts are kept under: ``openai`` for OpenAI itself, else ``openai@<host>``, so
    two OpenAI-compatible endpoints serving one model id never share what one refused.

    :param base_url: the model's API base URL, or ``None`` for OpenAI's
    :ptype base_url: str | None
    :return: the provider key
    :rtype: str
    """
    return endpoint_provider(OPENAI_PROVIDER_NAME, base_url)


def _negotiating(client: Any) -> Any:  # noqa: ANN401 -- an httpx or httpx2 client, per the SDK
    """``client`` with the request negotiation as its auth flow; a client with an auth of its own keeps it.

    :param client: the HTTP client the model's SDK client sends through
    :ptype client: Any
    :return: the same client
    :rtype: Any
    """
    if client.auth is not None:
        return client
    if isinstance(client, httpx.Client | httpx.AsyncClient):
        client.auth = LegacyNegotiatingAuth()
    else:
        client.auth = NegotiatingAuth()
    return client


#: One TCP socket option: ``(level, option, value)``.
type SocketOption = tuple[int, int, int]

#: What a model's own default clients are built from: its base URL, its timeout and the socket options LangChain
#: resolved for it (an environment's tuning moves the key, as it moves LangChain's own cache).
type ClientKey = tuple[str | None, Any, tuple[SocketOption, ...]]

#: The clients LangChain's builders made for a key, with the negotiation's flow, shared by every model built for
#: that key as LangChain shares its own default clients: the flow reads the endpoint and model off each request.
_DEFAULT_CLIENTS: BuildOnce[ClientKey, tuple[Any, Any]] = BuildOnce()


def _clients(
    base_url: str | None,
    timeout: Any,  # noqa: ANN401 -- ChatOpenAI's request_timeout
    socket_options: Sequence[SocketOption] | None,
    proxy: str | None,
    *,
    shared: bool,
) -> tuple[Any, Any]:
    """The sync and async clients LangChain would build, with the negotiation's flow.

    A proxied pair, or one built for a model whose clients gain hooks of its own (``shared`` false), is the model's
    alone, as LangChain builds them; any other is shared per base URL, timeout and socket options.

    :param base_url: the model's base URL
    :ptype base_url: str | None
    :param timeout: the model's request timeout
    :ptype timeout: Any
    :param socket_options: the caller's ``http_socket_options``
    :ptype socket_options: Sequence[SocketOption] | None
    :param proxy: the model's proxy, or ``None``
    :ptype proxy: str | None
    :param shared: whether the pair may be shared
    :ptype shared: bool
    :return: the sync and the async client
    :rtype: tuple[Any, Any]
    """

    resolved = langchain_socket_options(socket_options, proxy)

    def build() -> tuple[Any, Any]:
        sync, async_ = langchain_clients(base_url=base_url, timeout=timeout, resolved=resolved, proxy=proxy)
        return _negotiating(sync), _negotiating(async_)

    key: ClientKey = (base_url, timeout, resolved)
    try:
        hash(key)
    except TypeError:
        # NOSILENT: an unhashable timeout (an httpx Timeout) is built per model, as LangChain builds it uncached.
        shared = False
    if proxy or not shared:
        return build()
    return _DEFAULT_CLIENTS.get(key, build)


def create_openai_chat(
    model_name: str,
    api_key: str,
    *,
    base_url: str | None = None,
    timeout: int = 120,
    max_retries: int = 2,
    stream_usage: bool = True,
    unretried_key_errors: UnretriedRule | None = None,
    **extra_kwargs: Any,
) -> ChatOpenAI:
    """creates a configured ``ChatOpenAI`` for OpenAI-compatible providers.

    Returns the :class:`_NameTranslatingChatOpenAI` subclass so dotted
    canonical tool names round-trip through OpenAI's strict tool-name
    validator. Application code interacts with it exactly the same way
    as a vanilla ``ChatOpenAI``.

    :param model_name: OpenAI model identifier (e.g. ``gpt-4o``)
    :ptype model_name: str
    :param api_key: API key
    :ptype api_key: str
    :param base_url: optional custom API base URL (passed through unchanged)
    :ptype base_url: str | None
    :param timeout: request timeout in seconds
    :ptype timeout: int
    :param max_retries: maximum retry attempts for failed requests
    :ptype max_retries: int
    :param stream_usage: enable streaming usage metadata (token counts)
    :ptype stream_usage: bool
    :param unretried_key_errors: a rule naming the responses that belong to the key -- revoked, out of
        credit, forbidden, a quota a 429 reports, a rate limit whose wait is too long -- which then
        reach the caller on their first occurrence instead of being retried on the same key (a key
        pool's mode, KP-H4; the pool's ``KeyPool.refuses_retry``). A rate limit the rule leaves, 5xx
        and connection failures keep ``max_retries``. It works through
        the HTTP clients' response hooks: a caller's own ``http_client`` / ``http_async_client``
        gains the hook (so share one only among models in this mode), and where the caller passes
        none the model gets the SDK's default client with the hook, in place of LangChain's -- which
        drops LangChain's TCP keepalive socket options for that model. ``None``, the default, leaves
        the SDK's own retry policy
    :ptype unretried_key_errors: UnretriedRule | None
    :param extra_kwargs: additional keyword arguments forwarded to ``ChatOpenAI``
    :ptype extra_kwargs: Any
    :return: configured ``ChatOpenAI`` (the name-translating subclass)
    :rtype: ChatOpenAI

    **Request negotiation.** Every chat completions request is sent as the model takes it, through
    the HTTP clients' auth flow (:mod:`threetears.models.request_facts`): a refused parameter
    dropped, a forced ``tool_choice`` sent as ``auto``, an effort word moved to one the model
    takes, the output cap lowered to the model's, and a refusal the family's reader recognises
    answered with one resend per setting. A caller's own ``http_client`` / ``http_async_client``
    gains the flow unless it carries an auth of its own, which is then sent unnegotiated. Where the
    caller passes none, the model gets the clients LangChain itself would build (its socket
    options, its proxy-environment rule, a proxied pair for ``openai_proxy`` or ``OPENAI_PROXY``),
    built by LangChain's own builders, with the flow.
    """
    kwargs: dict[str, Any] = {
        "model": model_name,
        "api_key": api_key,
        "timeout": timeout,
        "max_retries": max_retries,
        "stream_usage": stream_usage,
    }
    if base_url is not None:
        kwargs["base_url"] = base_url
    kwargs.update(extra_kwargs)
    sync_client = kwargs.get("http_client")
    async_client = kwargs.get("http_async_client")
    # ChatOpenAI reads OPENAI_PROXY when no openai_proxy is passed, and refuses a proxy beside a caller's client: a
    # caller's client with a proxy is refused as LangChain refuses it, and the clients built here carry the proxy.
    proxy = kwargs.get("openai_proxy", os.environ.get("OPENAI_PROXY"))
    if sync_client is None and async_client is None:
        sync_client, async_client = _clients(
            base_url,
            timeout,
            kwargs.get("http_socket_options"),
            proxy,
            shared=unretried_key_errors is None,
        )
        kwargs["openai_proxy"] = None
    elif not proxy:
        if sync_client is None or async_client is None:
            built_sync, built_async = _clients(
                base_url, timeout, kwargs.get("http_socket_options"), None, shared=unretried_key_errors is None
            )
            sync_client = built_sync if sync_client is None else sync_client
            async_client = built_async if async_client is None else async_client
        sync_client, async_client = _negotiating(sync_client), _negotiating(async_client)
    if unretried_key_errors is not None and sync_client is not None and async_client is not None:
        sync_client = _hooked(sync_client, _MarkUnretried(unretried_key_errors))
        async_client = _hooked(async_client, _AMarkUnretried(unretried_key_errors))
    kwargs["http_client"] = sync_client
    kwargs["http_async_client"] = async_client

    model: ChatOpenAI = _NameTranslatingChatOpenAI(**kwargs)
    return model


def create_openai_embedding(
    model_name: str,
    api_key: str,
    *,
    base_url: str | None = None,
    embedding_dimensions: int | None = None,
    **extra_kwargs: Any,
) -> OpenAIEmbeddings:
    """creates a configured ``OpenAIEmbeddings`` for OpenAI-compatible providers.

    :param model_name: OpenAI embedding model identifier (e.g. ``text-embedding-3-small``)
    :ptype model_name: str
    :param api_key: API key
    :ptype api_key: str
    :param base_url: optional custom API base URL (passed through unchanged)
    :ptype base_url: str | None
    :param embedding_dimensions: optional output vector dimensionality (only honoured by models that support it)
    :ptype embedding_dimensions: int | None
    :param extra_kwargs: additional keyword arguments forwarded to ``OpenAIEmbeddings``
    :ptype extra_kwargs: Any
    :return: configured ``OpenAIEmbeddings`` instance
    :rtype: OpenAIEmbeddings
    """
    kwargs: dict[str, Any] = {
        "model": model_name,
        "api_key": api_key,
    }
    if base_url is not None:
        kwargs["base_url"] = base_url
    if embedding_dimensions is not None:
        kwargs["dimensions"] = embedding_dimensions
    kwargs.update(extra_kwargs)

    model: OpenAIEmbeddings = OpenAIEmbeddings(**kwargs)
    return model


# -- capability registration -------------------------------------------------

# canonical OpenAI models. extend by calling register_capabilities() at
# host-app boot time for additional ids.
#
# no row states what a request may carry (temperature, reasoning, structured
# outputs): those come from the provider's refusals, learned per model
# (threetears.models.request_facts), never from a table kept here.
#: a price per 1M tokens over this is the price per token
_PER_MILLION = Decimal(1_000_000)
_OPENAI_CAPABILITIES: dict[str, ModelCapabilities] = {
    "gpt-4o": ModelCapabilities(
        model_name="gpt-4o",
        provider_name=OPENAI_PROVIDER_NAME,
        model_type=ModelType.CHAT,
        model_tier=ModelTier.LARGE,
        model_status=ModelStatus.ACTIVE,
        context_window=128_000,
        max_output_tokens=16_384,
        supports_streaming=True,
        supports_tools=True,
        supports_vision=True,
        requires_alternating_roles=False,
        supports_anthropic_cache_control=False,
        supports_openai_auto_cache=True,
        min_cacheable_tokens=0,
        cache_ttl_seconds=0,
    ),
    "gpt-4o-mini": ModelCapabilities(
        model_name="gpt-4o-mini",
        provider_name=OPENAI_PROVIDER_NAME,
        model_type=ModelType.CHAT,
        model_tier=ModelTier.SMALL,
        model_status=ModelStatus.ACTIVE,
        context_window=128_000,
        max_output_tokens=16_384,
        supports_streaming=True,
        supports_tools=True,
        supports_vision=True,
        requires_alternating_roles=False,
        supports_anthropic_cache_control=False,
        supports_openai_auto_cache=True,
        min_cacheable_tokens=0,
        cache_ttl_seconds=0,
    ),
    "text-embedding-3-small": ModelCapabilities(
        model_name="text-embedding-3-small",
        provider_name=OPENAI_PROVIDER_NAME,
        model_type=ModelType.EMBEDDING,
        model_tier=ModelTier.SMALL,
        model_status=ModelStatus.ACTIVE,
        embedding_dimensions=1536,
        max_embedding_tokens=8_191,
        supports_batch_embedding=True,
    ),
    "text-embedding-3-large": ModelCapabilities(
        model_name="text-embedding-3-large",
        provider_name=OPENAI_PROVIDER_NAME,
        model_type=ModelType.EMBEDDING,
        model_tier=ModelTier.LARGE,
        model_status=ModelStatus.ACTIVE,
        embedding_dimensions=3072,
        max_embedding_tokens=8_191,
        supports_batch_embedding=True,
    ),
    # the gpt-6 family. prices: OpenRouter's catalogue, 2026-11-20 (https://openrouter.ai/api/v1/models),
    # USD per 1M tokens (input/output), stored per token.
    "gpt-6.2-sol": ModelCapabilities(
        model_name="gpt-6.2-sol",
        provider_name=OPENAI_PROVIDER_NAME,
        model_type=ModelType.CHAT,
        model_tier=ModelTier.LARGE,
        model_status=ModelStatus.ACTIVE,
        supports_streaming=True,
        supports_tools=True,
        requires_alternating_roles=False,
        supports_anthropic_cache_control=False,
        supports_openai_auto_cache=True,
        min_cacheable_tokens=0,
        cache_ttl_seconds=0,
        # context window, output cap and vision not verified for this id, so None
        cost_per_input_token=Decimal("2") / _PER_MILLION,
        cost_per_output_token=Decimal("10") / _PER_MILLION,
    ),
    "gpt-6.2-astra": ModelCapabilities(
        model_name="gpt-6.2-astra",
        provider_name=OPENAI_PROVIDER_NAME,
        model_type=ModelType.CHAT,
        model_tier=ModelTier.LARGE,
        model_status=ModelStatus.ACTIVE,
        supports_streaming=True,
        supports_tools=True,
        requires_alternating_roles=False,
        supports_anthropic_cache_control=False,
        supports_openai_auto_cache=True,
        min_cacheable_tokens=0,
        cache_ttl_seconds=0,
        # context window, output cap and vision not verified for this id, so None
        cost_per_input_token=Decimal("8") / _PER_MILLION,
        cost_per_output_token=Decimal("40") / _PER_MILLION,
    ),
    "gpt-6.1-terra": ModelCapabilities(
        model_name="gpt-6.1-terra",
        provider_name=OPENAI_PROVIDER_NAME,
        model_type=ModelType.CHAT,
        model_tier=ModelTier.MEDIUM,
        model_status=ModelStatus.ACTIVE,
        supports_streaming=True,
        supports_tools=True,
        requires_alternating_roles=False,
        supports_anthropic_cache_control=False,
        supports_openai_auto_cache=True,
        min_cacheable_tokens=0,
        cache_ttl_seconds=0,
        # context window, output cap and vision not verified for this id, so None
        cost_per_input_token=Decimal("1") / _PER_MILLION,
        cost_per_output_token=Decimal("5") / _PER_MILLION,
    ),
    "gpt-6-luna": ModelCapabilities(
        model_name="gpt-6-luna",
        provider_name=OPENAI_PROVIDER_NAME,
        model_type=ModelType.CHAT,
        model_tier=ModelTier.SMALL,
        model_status=ModelStatus.ACTIVE,
        supports_streaming=True,
        supports_tools=True,
        requires_alternating_roles=False,
        supports_anthropic_cache_control=False,
        supports_openai_auto_cache=True,
        min_cacheable_tokens=0,
        cache_ttl_seconds=0,
        # context window, output cap and vision not verified for this id, so None
        cost_per_input_token=Decimal("0.10") / _PER_MILLION,
        cost_per_output_token=Decimal("0.50") / _PER_MILLION,
    ),
}


register_capabilities_batch(_OPENAI_CAPABILITIES)
