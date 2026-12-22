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
import socket
import sys
import urllib.request
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

import httpx
from langchain_core.messages import BaseMessage, convert_to_messages
from langchain_core.prompt_values import PromptValue
from langchain_openai import ChatOpenAI, OpenAIEmbeddings
from pydantic import PrivateAttr

from threetears.models.capabilities import ModelCapabilities, register_capabilities_batch
from threetears.models.enums import ModelStatus, ModelTier, ModelType
from threetears.models.providers._key_errors_unretried import BODY_READ_STATUS, UnretriedRule, mark_unretried
from threetears.models.providers._name_translation_mixin import NameTranslatingChatMixin
from threetears.models.providers._request_negotiation import NegotiatingAuth
from threetears.models.providers._structured_output_schema import ensure_valid_json_schema
from threetears.observe import BuildOnce, get_logger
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


#: The host whose models the request-facts store keys under plain ``openai``.
_OPENAI_HOST = "api.openai.com"


def negotiation_provider(base_url: str | None) -> str:
    """The provider a chat model's request facts are kept under: ``openai`` for OpenAI itself, else
    ``openai@<host>``, so two OpenAI-compatible endpoints serving one model id never share what one refused.

    :param base_url: the model's API base URL, or ``None`` for OpenAI's
    :ptype base_url: str | None
    :return: the provider key
    :rtype: str
    """
    host = urlsplit(base_url).hostname if base_url else None
    return OPENAI_PROVIDER_NAME if host in (None, _OPENAI_HOST) else f"{OPENAI_PROVIDER_NAME}@{host}"


log = get_logger(__name__)

#: The OpenAI SDK's own defaults for its HTTP clients (``openai._constants``), and LangChain's keepalive expiry
#: (``langchain_openai.chat_models._client_utils``), for the ``httpx`` clients the negotiation builds in place of
#: LangChain's own.
_DEFAULT_TIMEOUT = httpx.Timeout(timeout=600, connect=5.0)
_DEFAULT_LIMITS = httpx.Limits(max_connections=1000, max_keepalive_connections=100, keepalive_expiry=5.0)

#: One TCP socket option: ``(level, option, value)``, as ``httpx``'s transports take them.
type SocketOption = tuple[int, int, int]

#: LangChain's TCP keepalive profile for its default OpenAI clients (langchain-openai 1.6), read from the same
#: environment variables so a host's tuning reaches these clients too: ``LANGCHAIN_OPENAI_TCP_KEEPALIVE=0`` turns it
#: off, and ``_KEEPIDLE`` (60 s), ``_KEEPINTVL`` (10 s), ``_KEEPCNT`` (3) and ``_USER_TIMEOUT_MS`` (120,000) tune it.
#: A silent peer is then found in about two minutes instead of never.
_KEEPALIVE_SWITCH = "LANGCHAIN_OPENAI_TCP_KEEPALIVE"
_KEEPALIVE_SETTINGS = {
    "LANGCHAIN_OPENAI_TCP_KEEPIDLE": 60,
    "LANGCHAIN_OPENAI_TCP_KEEPINTVL": 10,
    "LANGCHAIN_OPENAI_TCP_KEEPCNT": 3,
    "LANGCHAIN_OPENAI_TCP_USER_TIMEOUT_MS": 120_000,
}

#: The kernel's option numbers, which ``socket`` does not name on every platform: Linux's, then macOS's.
_LINUX_TCP_OPTIONS = (4, 5, 6, 18)  # TCP_KEEPIDLE, TCP_KEEPINTVL, TCP_KEEPCNT, TCP_USER_TIMEOUT
_DARWIN_TCP_OPTIONS = (0x10, 0x101, 0x102)  # TCP_KEEPALIVE (idle seconds), TCP_KEEPINTVL, TCP_KEEPCNT

#: The environment variables ``httpx`` reads a proxy from. A custom transport turns that reading off, so where one is
#: set and the caller asked for no socket options, the clients are built without them, as LangChain's are.
_PROXY_VARIABLES = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy")


def _setting(name: str, default: int) -> int:
    """the keepalive setting ``name`` from the environment, or ``default`` when unset, unreadable or negative.

    :param name: the environment variable
    :ptype name: str
    :param default: LangChain's default for it
    :ptype default: int
    :return: the setting
    :rtype: int
    """
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        value = int(raw)
    except ValueError:
        log.warning("%s=%r is no whole number; the keepalive default %d is used", name, raw, default)
        return default
    if value < 0:
        log.warning("%s=%r is negative; the keepalive default %d is used", name, raw, default)
        return default
    return value


def _supported(options: list[SocketOption]) -> tuple[SocketOption, ...]:
    """the options the running kernel takes, probed on a throwaway socket; all of them when no socket can be made.

    :param options: the options wanted
    :ptype options: list[SocketOption]
    :return: those the kernel accepted
    :rtype: tuple[SocketOption, ...]
    """
    try:
        probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    except OSError:
        # NOSILENT: no probe socket (a sandbox): the options go unfiltered and an unsupported one fails the first
        # connect loudly, as LangChain's do.
        return tuple(options)
    kept: list[SocketOption] = []
    with probe:
        for option in options:
            try:
                probe.setsockopt(*option)
            except OSError:
                # NOSILENT: the kernel does not take this option (TCP_USER_TIMEOUT off Linux); the rest still apply.
                log.debug("socket option %r is not supported on %s; left out", option, sys.platform)
                continue
            kept.append(option)
    return tuple(kept)


def _keepalive_options() -> tuple[SocketOption, ...]:
    """LangChain's default TCP keepalive options, as the environment tunes them; ``()`` when turned off.

    :return: the options
    :rtype: tuple[SocketOption, ...]
    """
    if os.environ.get(_KEEPALIVE_SWITCH, "1") == "0":
        return ()
    idle, interval, count, user_timeout = (_setting(name, default) for name, default in _KEEPALIVE_SETTINGS.items())
    options: list[SocketOption] = [(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)]
    if sys.platform == "linux":
        options += [
            (socket.IPPROTO_TCP, number, value)
            for number, value in zip(_LINUX_TCP_OPTIONS, (idle, interval, count, user_timeout), strict=True)
        ]
    elif sys.platform == "darwin":
        options += [
            (socket.IPPROTO_TCP, number, value)
            for number, value in zip(_DARWIN_TCP_OPTIONS, (idle, interval, count), strict=True)
        ]
    return _supported(options)


def _proxy_configured() -> bool:
    """whether ``httpx`` would read a proxy from the environment or the system.

    :return: whether one is configured
    :rtype: bool
    """
    return any(os.environ.get(name) for name in _PROXY_VARIABLES) or bool(urllib.request.getproxies())


def _socket_options(asked: Sequence[SocketOption] | None) -> tuple[SocketOption, ...]:
    """the socket options the negotiation's clients are built with, by LangChain's rule.

    ``asked`` is the caller's ``http_socket_options``: a sequence goes verbatim (``()`` for none). With none asked,
    LangChain's keepalive defaults, except where a proxy is configured, which a custom transport would hide.

    :param asked: the caller's ``http_socket_options``, or ``None``
    :ptype asked: Sequence[SocketOption] | None
    :return: the options
    :rtype: tuple[SocketOption, ...]
    """
    if asked is not None:
        return tuple(asked)
    if os.environ.get(_KEEPALIVE_SWITCH, "1") != "0" and _proxy_configured():
        return ()
    return _keepalive_options()


def _negotiating(client: Any, provider: str) -> Any:  # noqa: ANN401 -- an httpx or httpx2 client, per the SDK
    """``client`` with the request negotiation as its auth flow. An ``httpx`` client with no auth of its own
    gains it; any other (an ``httpx2`` client, or one with an auth) is sent as built.

    :param client: the HTTP client the model's SDK client sends through
    :ptype client: Any
    :param provider: the provider the request facts are kept under
    :ptype provider: str
    :return: the same client
    :rtype: Any
    """
    if isinstance(client, httpx.Client | httpx.AsyncClient) and client.auth is None:
        client.auth = NegotiatingAuth(provider)
    return client


def _sync_client(options: tuple[SocketOption, ...]) -> httpx.Client:
    """A sync client with the SDK's timeout and limits, and ``options`` on its sockets.

    :param options: the socket options; ``()`` for the transport's defaults
    :ptype options: tuple[SocketOption, ...]
    :return: the client
    :rtype: httpx.Client
    """
    transport = httpx.HTTPTransport(socket_options=list(options), limits=_DEFAULT_LIMITS) if options else None
    return httpx.Client(timeout=_DEFAULT_TIMEOUT, limits=_DEFAULT_LIMITS, transport=transport, follow_redirects=True)


def _async_client(options: tuple[SocketOption, ...]) -> httpx.AsyncClient:
    """An async client with the SDK's timeout and limits, and ``options`` on its sockets.

    :param options: the socket options; ``()`` for the transport's defaults
    :ptype options: tuple[SocketOption, ...]
    :return: the client
    :rtype: httpx.AsyncClient
    """
    transport = httpx.AsyncHTTPTransport(socket_options=list(options), limits=_DEFAULT_LIMITS) if options else None
    return httpx.AsyncClient(
        timeout=_DEFAULT_TIMEOUT, limits=_DEFAULT_LIMITS, transport=transport, follow_redirects=True
    )


#: The negotiation's default HTTP clients, one pair per provider key and socket options, shared by every model built
#: for them as LangChain shares its own default clients: the flow reads the model off each request.
_DEFAULT_CLIENTS: BuildOnce[tuple[str, tuple[SocketOption, ...]], tuple[Any, Any]] = BuildOnce()


def _default_clients(provider: str, options: tuple[SocketOption, ...]) -> tuple[Any, Any]:
    """The shared sync and async default clients for ``provider`` with ``options``, built once.

    :param provider: the provider the request facts are kept under
    :ptype provider: str
    :param options: the socket options
    :ptype options: tuple[SocketOption, ...]
    :return: the sync and the async client
    :rtype: tuple[Any, Any]
    """
    return _DEFAULT_CLIENTS.get(
        (provider, options),
        lambda: (
            _negotiating(_sync_client(options), provider),
            _negotiating(_async_client(options), provider),
        ),
    )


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
    answered with one resend per setting. A caller's own ``httpx`` client gains the flow unless it
    carries an auth of its own; an ``httpx2`` client (the OpenAI SDK's own kind) is sent as built,
    unnegotiated. Where the caller passes none, the model gets an ``httpx`` client with the flow
    in place of LangChain's, shared by every model for the same endpoint and socket options: the
    SDK's timeout and connection limits, and LangChain's TCP keepalive socket options by
    LangChain's own rule (its ``LANGCHAIN_OPENAI_TCP_*`` environment variables, the caller's
    ``http_socket_options`` verbatim, none where a proxy is configured in the environment).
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
    provider = negotiation_provider(base_url)
    options = _socket_options(kwargs.get("http_socket_options"))
    sync_client = kwargs.get("http_client")
    async_client = kwargs.get("http_async_client")
    if unretried_key_errors is not None:
        # The rule's hook goes on the client, so a model in this mode gets clients of its own.
        sync_client = _negotiating(_sync_client(options) if sync_client is None else sync_client, provider)
        async_client = _negotiating(_async_client(options) if async_client is None else async_client, provider)
        sync_client = _hooked(sync_client, _MarkUnretried(unretried_key_errors))
        async_client = _hooked(async_client, _AMarkUnretried(unretried_key_errors))
    else:
        shared_sync, shared_async = _default_clients(provider, options)
        sync_client = shared_sync if sync_client is None else _negotiating(sync_client, provider)
        async_client = shared_async if async_client is None else _negotiating(async_client, provider)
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
