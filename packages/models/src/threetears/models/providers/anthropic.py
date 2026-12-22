"""anthropic chat factory returning a configured ``langchain_anthropic.ChatAnthropic``.

LangChain-native shape (3tears v0.6.0+): :func:`create_anthropic_chat`
returns a fully-configured ``ChatAnthropic`` instance. Capability metadata
for known Anthropic model ids is registered with the module-level
:func:`~threetears.models.capabilities.register_capabilities` registry at
import time so consumers can ``get_capabilities(model_id)`` without
instantiating the provider.

Tool-name translation: the Anthropic Messages API validates tool names
against ``^[a-zA-Z0-9_-]{1,128}$`` and rejects the dot. Canonical 3tears
tool names use the dotted form (``threetears.calculator``,
``3tears.admin.agent_management``), so :func:`create_anthropic_chat`
returns a :class:`_NameTranslatingChatAnthropic` subclass -- a thin binding
of the shared
:class:`~threetears.models.providers._name_translation_mixin.NameTranslatingChatMixin`
(identical hooks across the OpenAI / OpenRouter / Anthropic wrappers) --
that translates dot-to-underscore on outgoing tool specs / history and
underscore-to-dot on incoming ``tool_calls``. Application code never sees
the wire form.

Structured output is the same class of wire quirk:
:func:`anthropic_structured_output_kwargs` builds the Anthropic-native
directive so no consumer has to know the provider's spelling of "return
json matching this schema". Dispatch across providers lives in
:mod:`threetears.models.providers.structured_output`.
"""

from __future__ import annotations

from collections.abc import Sequence
from decimal import Decimal
from typing import TYPE_CHECKING, Any

import anthropic
from threetears.interfaces.negotiation import endpoint_provider
from anthropic import transform_schema
from pydantic import PrivateAttr

from threetears.models.capabilities import ModelCapabilities, register_capabilities_batch
from threetears.models.enums import ModelStatus, ModelTier, ModelType
from threetears.models.providers._key_errors_unretried import BODY_READ_STATUS, UnretriedRule, mark_unretried
from threetears.models.providers._langchain_anthropic_internals import SdkMiddlewareChatAnthropic
from threetears.models.providers._name_translation_mixin import NameTranslatingChatMixin
from threetears.models.providers._request_negotiation import NegotiatingMiddleware
from threetears.models.providers._structured_output_schema import StructuredOutputSchemaError
from threetears.models.providers.claude_cli import create_subscription_chat, is_subscription_token
from threetears.models.provider_facts import request_facts

if TYPE_CHECKING:
    from langchain_core.language_models import BaseChatModel, LanguageModelInput
    from langchain_core.messages import AIMessage
    from langchain_core.runnables import Runnable

__all__ = [
    "ANTHROPIC_PROVIDER_NAME",
    "anthropic_structured_output_kwargs",
    "create_anthropic_chat",
    "strip_v1_suffix",
]


ANTHROPIC_PROVIDER_NAME = "anthropic"


def strip_v1_suffix(url: str) -> str:
    """strips trailing ``/v1`` or ``/v1/`` from URL.

    Anthropic SDK auto-appends ``/v1``, so passing a URL ending with
    ``/v1`` would cause doubled path segments.

    :param url: base URL to clean
    :ptype url: str
    :return: URL with ``/v1`` suffix removed if present
    :rtype: str
    """
    if url.endswith("/v1"):
        return url[:-3]
    if url.endswith("/v1/"):
        return url[:-4]
    return url


def anthropic_structured_output_kwargs(
    json_schema: dict[str, Any],
    *,
    name: str = "response",
    strict: bool = True,
) -> dict[str, Any]:
    """builds the Anthropic-native structured-output bind kwargs.

    Anthropic spells the directive ``output_config={"format": {"type":
    "json_schema", "schema": ...}}``. A directly-bound ``output_config``
    is forwarded verbatim to the Anthropic SDK ``messages.create``, so
    the schema is pre-transformed through :func:`anthropic.transform_schema`
    -- that is what enforces the API's json-schema limits (e.g. injecting
    ``additionalProperties: false``) instead of failing at request time.

    Returns bind KWARGS rather than a bound model on purpose: the caller
    may be applying this to a model that is already a ``bind_tools``
    ``RunnableBinding``, which exposes ``.bind(**kwargs)`` but none of the
    wrapper class's own methods.

    ``name`` and ``strict`` are accepted for signature parity across the
    per-provider builders and are unused here: Anthropic's format block
    has no name field, and the schema constraint is always strict (the
    ``additionalProperties: false`` that ``transform_schema`` injects).

    ``transform_schema`` validates LOCALLY, before any API call, and
    signals rejection with bare builtin exceptions rather than a typed
    SDK error, so a malformed schema is translated here into
    :class:`~threetears.models.providers.structured_output.StructuredOutputSchemaError`.
    Left bare, the raise is unclassifiable by callers -- an
    ``AssertionError`` in particular reads as an internal invariant
    failure, so a consumer's error classifier routes it to its
    provider-unavailable branch and a circuit breaker keyed on that
    verdict takes the provider out of service for every caller over one
    caller's bad schema.

    Note on ``python -O``: the ``AssertionError`` here is NOT stripped
    under ``-O``. It comes from :func:`typing.assert_never`, which ends in
    an explicit ``raise AssertionError(...)`` statement rather than an
    ``assert`` statement, and only the latter is elided by ``-O``; the
    transform module contains no ``assert`` statement at all. This wrap is
    therefore load-bearing under every interpreter flag. Were that ever to
    change, the degradation is still safe: the untranslated schema would
    reach the provider, the provider would answer with its own 400, and a
    consumer's error classifier maps that to a bad-request verdict rather
    than an outage -- so the schema is rejected either way and the circuit
    breaker stays untouched either way.

    :param json_schema: json-schema the response must satisfy
    :ptype json_schema: dict[str, Any]
    :param name: schema name (unused by Anthropic; present for parity)
    :ptype name: str
    :param strict: strict-schema flag (unused by Anthropic; present for parity)
    :ptype strict: bool
    :return: kwargs to pass to ``model.bind(**kwargs)``
    :rtype: dict[str, Any]
    :raises StructuredOutputSchemaError: when json_schema cannot be
        translated into Anthropic's structured-output schema form
    """
    try:
        transformed = transform_schema(json_schema)
    except (AssertionError, ValueError, AttributeError, TypeError, RecursionError) as exc:
        # the exact tuple anthropic.lib._parse._transform.transform_schema
        # raises on caller-supplied schema data, each verified against a
        # malformed schema: AssertionError from the assert_never on an
        # unrecognized "type"; ValueError when no type/anyOf/oneOf/allOf
        # is present; AttributeError from .items() when "properties" or
        # "$defs" is not a mapping; TypeError from the {**schema} unpack
        # when a nested property/item value is not a mapping or when the
        # schema itself is not a mapping; RecursionError because the
        # transform recurses once per nesting level with no depth guard,
        # so caller json nested past the interpreter frame limit exhausts
        # the stack (reachable well inside what json.loads accepts).
        # Deliberately explicit rather than a broad catch so a genuine
        # defect in this module still surfaces as itself.
        raise StructuredOutputSchemaError(
            "supplied json schema was rejected by anthropic structured-output "
            f"translation: {type(exc).__name__}: {exc}",
        ) from exc

    return {
        "output_config": {
            "format": {
                "type": "json_schema",
                "schema": transformed,
            },
        },
    }


class _NameTranslatingChatAnthropic(NameTranslatingChatMixin, SdkMiddlewareChatAnthropic):
    """``ChatAnthropic`` with dot<->underscore tool-name translation at the
    wire boundary (Anthropic validates names against
    ``^[a-zA-Z0-9_-]{1,128}$`` and rejects the dot).

    All translation hooks live in :class:`NameTranslatingChatMixin`
    (mixed in ahead of ``ChatAnthropic`` so ``super()`` resolves to it);
    this subclass only supplies the per-instance reverse-map slot.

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

    def bind_tools(
        self,
        tools: Sequence[Any],
        **kwargs: Any,
    ) -> Runnable[LanguageModelInput, AIMessage]:
        """Bind tools, spelling "must call a tool" the way Anthropic does.

        ``tool_choice="required"`` is the OpenAI spelling, and callers use
        it across providers. ``ChatAnthropic.bind_tools`` passes ``any`` and
        ``auto`` through and treats every other string as a tool's name, so
        ``required`` reached the API as "call the tool named required" and
        was refused with a 400. Anthropic's word for it is ``any``.

        :param tools: the tools to bind
        :ptype tools: Sequence[Any]
        :param kwargs: passthrough, ``tool_choice`` included
        :ptype kwargs: Any
        :return: runnable bound to the tools
        :rtype: Runnable[LanguageModelInput, AIMessage]
        """
        if kwargs.get("tool_choice") == "required":
            kwargs["tool_choice"] = "any"
        return super().bind_tools(tools, **kwargs)


#: Retries of a failed request on the HTTP route when a caller sets none: the Anthropic SDK's own default.
_DEFAULT_MAX_RETRIES = 2


class _KeyErrorsUnretried(anthropic.Middleware):
    """Marks a response the key pool's rule says is the key's, so the SDK raises it on its first occurrence.

    Runs inside the SDK's retry loop, once per HTTP attempt, and sees every response, error statuses
    included; the SDK then reads the ``x-should-retry`` it set. A 429's body is read for the rule, and
    no other response's: the SDK raises from the cached body. Both hooks, because one instance reaches
    the model's sync and async clients alike.

    :param rule: which responses to mark
    :ptype rule: UnretriedRule
    """

    def __init__(self, rule: UnretriedRule) -> None:
        self._rule = rule

    def handle(self, request: anthropic.APIRequest, call_next: anthropic.CallNext) -> anthropic.APIResponse[Any]:
        """send the attempt, and mark its response when it belongs to the key.

        :param request: the attempt
        :ptype request: anthropic.APIRequest
        :param call_next: the rest of the chain
        :ptype call_next: anthropic.CallNext
        :return: the attempt's response
        :rtype: anthropic.APIResponse[Any]
        """
        response = call_next(request)
        http_response = response.http_response
        body = http_response.read() if http_response.status_code == BODY_READ_STATUS else None
        mark_unretried(self._rule, http_response.status_code, http_response.headers, body)
        return response

    async def handle_async(
        self, request: anthropic.APIRequest, call_next: anthropic.AsyncCallNext
    ) -> anthropic.AsyncAPIResponse[Any]:
        """send the attempt, and mark its response when it belongs to the key.

        :param request: the attempt
        :ptype request: anthropic.APIRequest
        :param call_next: the rest of the chain
        :ptype call_next: anthropic.AsyncCallNext
        :return: the attempt's response
        :rtype: anthropic.AsyncAPIResponse[Any]
        """
        response = await call_next(request)
        http_response = response.http_response
        body = await http_response.aread() if http_response.status_code == BODY_READ_STATUS else None
        mark_unretried(self._rule, http_response.status_code, http_response.headers, body)
        return response


def create_anthropic_chat(
    model_name: str,
    api_key: str,
    *,
    base_url: str | None = None,
    timeout: int = 120,
    max_retries: int | None = None,
    unretried_key_errors: UnretriedRule | None = None,
    **extra_kwargs: Any,
) -> BaseChatModel:
    """creates a configured ``ChatAnthropic`` for Anthropic models.

    Returns the :class:`_NameTranslatingChatAnthropic` subclass, not
    a vanilla ``ChatAnthropic``. Application code interacts with it
    exactly the same way (it IS a ``ChatAnthropic``); the
    differences are the wire-side tool-name translation that hides
    Anthropic's strict tool-name regex from the rest of the
    codebase, and the request-settings negotiation: every Messages
    API request goes through an SDK middleware that sends the body as
    the model takes it (what Anthropic published of the model, and
    what its refusals taught this process: a refused parameter
    dropped, a forced tool choice sent as ``auto``, thinking disabled
    sent as adaptive, the output cap lowered to the model's, a thinking
    block binding added under its beta), and answers a refusal it
    recognises with one resend per setting
    (:mod:`threetears.models.provider_facts`).

    **Output cap.** With no ``max_tokens`` from the caller,
    ``ChatAnthropic`` falls back to 4,096 for a model it has no
    profile of, which thinking can use up whole. A model built here
    takes the model's published or learned cap instead
    (:func:`~threetears.models.request_facts`), at build time when it
    is known then and at each request once it becomes known.

    :param model_name: Anthropic model identifier (e.g. ``claude-sonnet-4-20250514``)
    :ptype model_name: str
    :param api_key: Anthropic API key
    :ptype api_key: str
    :param base_url: optional custom API base URL; trailing ``/v1`` is stripped
    :ptype base_url: str | None
    :param timeout: request timeout in seconds
    :ptype timeout: int
    :param max_retries: maximum retry attempts for failed requests; ``None`` is the SDK's default of
        :data:`_DEFAULT_MAX_RETRIES`. On a subscription token it is forwarded only when set, as the
        Claude CLI's own retry count, so the CLI's default stands otherwise
    :ptype max_retries: int | None
    :param unretried_key_errors: a rule naming the responses that belong to the key -- revoked, out of
        credit, forbidden, a quota a 429 reports, a rate limit whose wait is too long -- which then
        reach the caller on their first occurrence instead of being retried on the same key (a key
        pool's mode, KP-H4; the pool's ``KeyPool.refuses_retry``). A rate limit the rule leaves, 5xx
        and connection failures keep ``max_retries``. ``None``, the default, leaves the SDK's own retry
        policy. Not available on a subscription token
    :ptype unretried_key_errors: UnretriedRule | None
    :param extra_kwargs: additional keyword arguments forwarded to ``ChatAnthropic``
    :ptype extra_kwargs: Any
    :return: configured ``ChatAnthropic`` (the name-translating subclass), or a Claude
        **subscription**-backed model when ``api_key`` is an OAuth token (``sk-ant-oat…``). The
        subscription route runs the Claude CLI, which builds its own requests: nothing here
        negotiates them.
    :rtype: BaseChatModel
    :raises ValueError: when ``unretried_key_errors`` is asked of a subscription token, whose retries
        the Claude CLI makes
    """
    # A Claude subscription OAuth token (``claude setup-token``) routes to the CLI/Agent-SDK backend
    # instead of the HTTP API — the SAME Anthropic model ids, no separate provider. An API key
    # (``sk-ant-api…``) takes the ChatAnthropic path below. The subscription path needs the optional
    # ``claude-cli`` extra, and building that model without it raises an ImportError naming the extra.
    if is_subscription_token(api_key):
        if unretried_key_errors is not None:
            raise ValueError("unretried_key_errors needs an API key; a subscription token's retries are the CLI's")
        if max_retries is not None:
            extra_kwargs["max_retries"] = max_retries
        return create_subscription_chat(model_name, api_key, **extra_kwargs)

    cleaned_base_url = strip_v1_suffix(base_url) if base_url else None

    kwargs: dict[str, Any] = {
        "model_name": model_name,
        "api_key": api_key,
        "timeout": timeout,
        "max_retries": _DEFAULT_MAX_RETRIES if max_retries is None else max_retries,
    }
    if cleaned_base_url is not None:
        kwargs["base_url"] = cleaned_base_url
    negotiation = NegotiatingMiddleware(ANTHROPIC_PROVIDER_NAME)
    kwargs["sdk_middleware"] = [negotiation]
    if unretried_key_errors is not None:
        kwargs["sdk_middleware"].append(_KeyErrorsUnretried(unretried_key_errors))
    capped = extra_kwargs.get("max_tokens") is not None or extra_kwargs.get("max_tokens_to_sample") is not None
    # A caller's own middleware runs inside the negotiation, so it sees each body as it is sent.
    callers = list(extra_kwargs.pop("sdk_middleware", None) or [])
    kwargs["sdk_middleware"] = [*kwargs["sdk_middleware"], *callers]
    kwargs.update({key: value for key, value in extra_kwargs.items() if not (key == "max_tokens" and value is None)})

    model = _NameTranslatingChatAnthropic(**kwargs)
    # The endpoint ChatAnthropic resolved (base_url, else ANTHROPIC_API_URL / ANTHROPIC_BASE_URL, else Anthropic's):
    # its facts are its own. The SDK clients are built at the first request, so the middleware is keyed before any.
    provider = endpoint_provider(ANTHROPIC_PROVIDER_NAME, model.anthropic_api_url)
    negotiation.provider = provider
    if not capped:
        known_cap = request_facts(provider, model_name).max_output_tokens
        if known_cap is not None:
            model.max_tokens = known_cap
        model.output_cap = lambda: request_facts(provider, model_name).max_output_tokens
    return model


# -- capability registration -------------------------------------------------

# canonical Anthropic chat models. extend with additional ids by calling
# register_capabilities() externally at host-app boot time.
#
# no row states what a request may carry (temperature, thinking types, effort
# words, structured outputs): those facts come from Anthropic itself, as the
# Models API publishes them (threetears.models.load_published_request_facts)
# or as a refusal it answers (threetears.models.request_facts), never from a
# table kept here.
#
# each row's max_output_tokens is the model's own cap as langchain-anthropic 1.7.5's model profile states it
# (ChatAnthropic(model=...).profile["max_output_tokens"]); test_request_negotiation.py's
# test_every_anthropic_row_s_cap_is_the_one_langchain_s_profile_states holds every row with a profile to it.
#: a price per 1M tokens over this is the price per token
_PER_MILLION = Decimal(1_000_000)
_ANTHROPIC_CAPABILITIES: dict[str, ModelCapabilities] = {
    "claude-opus-4-8": ModelCapabilities(
        model_name="claude-opus-4-8",
        provider_name=ANTHROPIC_PROVIDER_NAME,
        model_type=ModelType.CHAT,
        model_tier=ModelTier.LARGE,
        model_status=ModelStatus.ACTIVE,
        context_window=200_000,
        max_output_tokens=128_000,
        supports_streaming=True,
        supports_tools=True,
        supports_vision=True,
        requires_alternating_roles=False,
        supports_anthropic_cache_control=True,
        supports_openai_auto_cache=False,
        min_cacheable_tokens=1024,
        cache_ttl_seconds=300,
    ),
    "claude-sonnet-5": ModelCapabilities(
        model_name="claude-sonnet-5",
        provider_name=ANTHROPIC_PROVIDER_NAME,
        model_type=ModelType.CHAT,
        model_tier=ModelTier.LARGE,
        model_status=ModelStatus.ACTIVE,
        context_window=200_000,
        max_output_tokens=128_000,
        supports_streaming=True,
        supports_tools=True,
        supports_vision=True,
        requires_alternating_roles=False,
        supports_anthropic_cache_control=True,
        supports_openai_auto_cache=False,
        min_cacheable_tokens=1024,
        cache_ttl_seconds=300,
    ),
    "claude-sonnet-4-6": ModelCapabilities(
        model_name="claude-sonnet-4-6",
        provider_name=ANTHROPIC_PROVIDER_NAME,
        model_type=ModelType.CHAT,
        model_tier=ModelTier.LARGE,
        model_status=ModelStatus.ACTIVE,
        context_window=200_000,
        max_output_tokens=128_000,
        supports_streaming=True,
        supports_tools=True,
        supports_vision=True,
        requires_alternating_roles=False,
        supports_anthropic_cache_control=True,
        supports_openai_auto_cache=False,
        min_cacheable_tokens=1024,
        cache_ttl_seconds=300,
    ),
    "claude-haiku-4-5-20251001": ModelCapabilities(
        model_name="claude-haiku-4-5-20251001",
        provider_name=ANTHROPIC_PROVIDER_NAME,
        model_type=ModelType.CHAT,
        model_tier=ModelTier.SMALL,
        model_status=ModelStatus.ACTIVE,
        context_window=200_000,
        max_output_tokens=64_000,
        supports_streaming=True,
        supports_tools=True,
        supports_vision=True,
        requires_alternating_roles=False,
        supports_anthropic_cache_control=True,
        supports_openai_auto_cache=False,
        min_cacheable_tokens=1024,
        cache_ttl_seconds=300,
    ),
    # the 5-5 family. prices: OpenRouter's catalogue, 2026-11-20 (https://openrouter.ai/api/v1/models),
    # USD per 1M tokens (input/output), stored per token. context window, output cap and vision are not verified
    # for these ids, so None: the Models API publishes the cap.
    "claude-opus-5-5": ModelCapabilities(
        model_name="claude-opus-5-5",
        provider_name=ANTHROPIC_PROVIDER_NAME,
        model_type=ModelType.CHAT,
        model_tier=ModelTier.LARGE,
        model_status=ModelStatus.ACTIVE,
        supports_streaming=True,
        supports_tools=True,
        requires_alternating_roles=False,
        supports_anthropic_cache_control=True,
        supports_openai_auto_cache=False,
        min_cacheable_tokens=1024,
        cache_ttl_seconds=300,
        cost_per_input_token=Decimal("4") / _PER_MILLION,
        cost_per_output_token=Decimal("20") / _PER_MILLION,
    ),
    "claude-sonnet-5-5": ModelCapabilities(
        model_name="claude-sonnet-5-5",
        provider_name=ANTHROPIC_PROVIDER_NAME,
        model_type=ModelType.CHAT,
        model_tier=ModelTier.LARGE,
        model_status=ModelStatus.ACTIVE,
        supports_streaming=True,
        supports_tools=True,
        requires_alternating_roles=False,
        supports_anthropic_cache_control=True,
        supports_openai_auto_cache=False,
        min_cacheable_tokens=1024,
        cache_ttl_seconds=300,
        cost_per_input_token=Decimal("2") / _PER_MILLION,
        cost_per_output_token=Decimal("10") / _PER_MILLION,
    ),
    "claude-haiku-5-5": ModelCapabilities(
        model_name="claude-haiku-5-5",
        provider_name=ANTHROPIC_PROVIDER_NAME,
        model_type=ModelType.CHAT,
        model_tier=ModelTier.SMALL,
        model_status=ModelStatus.ACTIVE,
        supports_streaming=True,
        supports_tools=True,
        requires_alternating_roles=False,
        supports_anthropic_cache_control=True,
        supports_openai_auto_cache=False,
        min_cacheable_tokens=1024,
        cache_ttl_seconds=300,
        cost_per_input_token=Decimal("0.10") / _PER_MILLION,
        cost_per_output_token=Decimal("0.50") / _PER_MILLION,
    ),
}


register_capabilities_batch(_ANTHROPIC_CAPABILITIES)
