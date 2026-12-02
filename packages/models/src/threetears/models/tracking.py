"""LLM usage tracking with OpenTelemetry spans and Prometheus metrics.

`UsageTracker.record()` emits a single ``llm.usage`` OTel span with locked
attribute names that the platform's Grafana dashboards consume. The
companion ``make_callback()`` factory returns a LangChain
``BaseCallbackHandler`` that records both the OTel span AND a parallel set
of Prometheus instruments on every ``on_llm_end`` event.

The Prometheus side effect is required because Tempo's ``span_metrics``
processor cannot sum custom span attributes — task-08 dashboards depend on
the counters this callback emits. Both the span attribute names and the
Prometheus instrument names are LOCKED. Adding new attributes/labels is
fine; renaming existing ones breaks the dashboards.

task-07.5 unified the per-invocation audit and aggregated counter side
effects behind two Protocols (``UsageAuditSink``, ``UsageCounterSink``)
that consumers attach to ``UsageTracker``. Sinks are awaited via
``asyncio.create_task(...)`` so a slow database write never blocks the
LLM caller; each sink invocation is wrapped in its own try/except that
logs failures with ``exc_info=True`` and never re-raises.
"""

from __future__ import annotations

import asyncio
import threading
import time
from types import MappingProxyType, SimpleNamespace
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Literal, Protocol, runtime_checkable
from uuid import UUID

from langchain_core.callbacks import BaseCallbackHandler

from threetears.observe import BuildOnce, contain, get_logger

from threetears.models.enums import ModelTier
from threetears.models.pricing import TokenRates, cost_of_usage

try:
    from prometheus_client import Counter, Histogram

    _PROMETHEUS = True
except ImportError:  # NOSILENT: the prometheus extra is optional; the emitter logs it and stays a no-op
    _PROMETHEUS = False

try:
    from opentelemetry import trace

    _OPENTELEMETRY = True
except ImportError:  # NOSILENT: the tracing extra is optional; the tracker logs it and emits no spans
    _OPENTELEMETRY = False

__all__ = [
    "USAGE_METADATA_PREFIX",
    "LlmPurpose",
    "ExtractedUsage",
    "extract_usage",
    "served_provider",
    "TokenSource",
    "current_usage_scope",
    "default_usage_tracker",
    "set_default_usage_tracker",
    "usage_scope",
    "UsageAuditSink",
    "UsageCounterSink",
    "UsageRecord",
    "UsageTracker",
    "UsageTrackingCallback",
]

logger = get_logger(__name__)

if TYPE_CHECKING:
    from langchain_core.outputs import LLMResult
    from opentelemetry.trace import Tracer
    from prometheus_client import CollectorRegistry


class LlmPurpose(StrEnum):
    """classification of LLM invocation by intended use.

    :cvar CHAT: conversational interaction with user
    :cvar TOOL_SELECTION: selecting or routing tool calls
    :cvar EMBEDDING: generating text embeddings
    :cvar TRANSCRIPTION: audio-to-text conversion
    :cvar IMAGE_GENERATION: text-to-image synthesis
    :cvar SUMMARIZATION: condensing text content
    :cvar EXTRACTION: extracting structured data from text
    :cvar UTILITY: general-purpose or uncategorized usage
    """

    CHAT = "chat"
    TOOL_SELECTION = "tool_selection"
    EMBEDDING = "embedding"
    TRANSCRIPTION = "transcription"
    IMAGE_GENERATION = "image_generation"
    SUMMARIZATION = "summarization"
    EXTRACTION = "extraction"
    UTILITY = "utility"


@dataclass
class UsageRecord:
    """single LLM usage event with token counts, cost, and latency.

    The tenant fields (``agent_id``, ``customer_id``, ``user_id``,
    ``conversation_id``, ``invocation_ref``, ``category``) are optional
    so that pure in-memory callers (no audit / counter sinks attached)
    continue to work unchanged. They flow only to OTel spans (as
    ``llm.tenant.*`` attributes) and to attached sinks; they MUST NOT
    be added as Prometheus labels (cardinality discipline -- ``user_id``
    alone would explode the time-series database).

    :param model_name: identifier of model used
    :ptype model_name: str
    :param provider_name: name of provider serving model
    :ptype provider_name: str
    :param purpose: classification of invocation purpose
    :ptype purpose: LlmPurpose
    :param input_tokens: number of input tokens consumed
    :ptype input_tokens: int
    :param output_tokens: number of output tokens generated
    :ptype output_tokens: int
    :param total_tokens: total tokens consumed (input + output)
    :ptype total_tokens: int
    :param latency_ms: request latency in milliseconds
    :ptype latency_ms: int
    :param tier: model size/cost tier
    :ptype tier: ModelTier | None
    :param cost_usd: estimated cost in USD
    :ptype cost_usd: Decimal | None
    :param date_created: timestamp when usage was recorded
    :ptype date_created: datetime
    :param agent_id: optional agent UUID (consumer tenant context)
    :ptype agent_id: UUID | None
    :param customer_id: optional customer UUID (consumer tenant context)
    :ptype customer_id: UUID | None
    :param user_id: optional user UUID (consumer tenant context)
    :ptype user_id: UUID | None
    :param conversation_id: optional conversation UUID (consumer tenant context)
    :ptype conversation_id: UUID | None
    :param invocation_ref: optional free-form reference to the underlying
        invocation. NOT the correlation carrier -- use ``correlation_id`` for
        the request correlation id and ``origin_invocation_ref`` for the
        tool-LLM back-link. this field is a human-readable label only; most
        callers pass ``None``.
    :ptype invocation_ref: str | None
    :param category: optional consumer-defined usage category (for example:
        ``chat`` / ``sycophancy`` / ``tool`` / ``embedding`` /
        ``image_generation`` / ``naming`` / ``reasoning`` /
        ``tool_llm_dispatch``)
    :ptype category: str | None
    :param model_id: optional consumer-side model UUID. A consumer may
        populate this from its ``models`` table primary key so
        :class:`TokenAuditSink` can write the FK column;
        other consumers leave it ``None``.
    :ptype model_id: UUID | None
    :param bytes_in: bytes received by a non-LLM (HTTP / tool) call this
        record meters; ``0`` for pure-LLM records. flows to OTel + sinks;
        never to Prometheus labels.
    :ptype bytes_in: int
    :param bytes_out: bytes sent by a non-LLM (HTTP / tool) call this
        record meters; ``0`` for pure-LLM records. flows to OTel + sinks;
        never to Prometheus labels.
    :ptype bytes_out: int
    :param api_calls: count of downstream api calls a tool dispatch made
        this record meters; ``0`` for pure-LLM records. flows to OTel +
        sinks; never to Prometheus labels.
    :ptype api_calls: int
    :param correlation_id: dedicated request correlation id (the structured
        field the gateway previously smuggled through ``invocation_ref``).
        flows to OTel + sinks; never to Prometheus labels (unbounded
        cardinality).
    :ptype correlation_id: UUID | None
    :param origin_invocation_ref: back-link to the ORIGINATING tool call's
        id, set when an LLM call is made from inside a tool dispatch (the
        join key tying a ``tool_llm`` row to its tool row). flows to OTel +
        sinks; never to Prometheus labels.
    :ptype origin_invocation_ref: UUID | None
    :param credential_label: the label of the key-pool key the call ran on, ``None`` for a model
        built with one ``api_key``. flows to OTel spans (``llm.credential_label``) and sinks, so an
        audit sink can attribute spend per key; never to Prometheus labels.
    :ptype credential_label: str | None
    """

    model_name: str
    provider_name: str
    purpose: LlmPurpose
    input_tokens: int
    output_tokens: int
    total_tokens: int
    latency_ms: int
    tier: ModelTier | None = None
    cost_usd: Decimal | None = None
    date_created: datetime = field(default_factory=lambda: datetime.now(UTC))
    # task-07.5: optional tenant + consumer context. flows to OTel spans
    # (as ``llm.tenant.*``) and to attached sinks; never to Prometheus
    # labels (cardinality discipline).
    agent_id: UUID | None = None
    customer_id: UUID | None = None
    user_id: UUID | None = None
    conversation_id: UUID | None = None
    invocation_ref: str | None = None
    category: str | None = None
    model_id: UUID | None = None
    # prompt-cache token detail (anthropic / openai). cache_read_tokens are
    # input tokens served FROM cache (billed at the provider's discounted cache
    # rate); cache_creation_tokens are input tokens written TO cache this call
    # (billed at a write premium on anthropic). both are SUBSETS of
    # input_tokens, recorded separately so consumers can attribute cache savings
    # and compute the discounted cost. default 0 keeps non-caching callers
    # unchanged. flow to OTel + sinks; never to Prometheus labels.
    cache_read_tokens: int = 0
    cache_creation_tokens: int = 0
    # gu-task-05: non-LLM metering dimensions. bytes_in / bytes_out / api_calls
    # are what an HTTP / tool call meters; default 0 keeps pure-LLM callers
    # unchanged. correlation_id is the dedicated request correlation id
    # (previously smuggled through invocation_ref); origin_invocation_ref is the
    # back-link to the originating tool call. all flow to OTel spans (as
    # ``llm.*``) and to attached sinks; never to Prometheus labels
    # (cardinality discipline).
    bytes_in: int = 0
    bytes_out: int = 0
    api_calls: int = 0
    correlation_id: UUID | None = None
    origin_invocation_ref: UUID | None = None
    #: where the token counts came from: the provider (``"reported"``), an estimate from the text
    #: (``"estimated"``), or nowhere (``"unavailable"``). ``None`` when a record was built by hand
    #: without saying.
    token_source: TokenSource | None = None
    #: the key-pool key the call ran on, by label; ``None`` off a pool. flows to OTel + sinks; never
    #: to Prometheus labels (the locked instruments' label set is fixed).
    credential_label: str | None = None


#: where a record's token counts came from.
TokenSource = Literal["reported", "estimated", "unavailable"]

#: run-metadata prefix for attribution: ``metadata["threetears.usage.user_id"] = ...`` attributes one
#: call; ``metadata["threetears.usage.purpose"] = "summarization"`` classifies it.
USAGE_METADATA_PREFIX = "threetears.usage."

#: the attribution fields a usage scope (or run metadata) may carry, and whether each is a UUID.
_SCOPE_FIELDS: dict[str, bool] = {
    "agent_id": True,
    "customer_id": True,
    "user_id": True,
    "conversation_id": True,
    "model_id": True,
    "correlation_id": True,
    "origin_invocation_ref": True,
    "invocation_ref": False,
    "category": False,
}

_USAGE_SCOPE: ContextVar[Mapping[str, Any]] = ContextVar("threetears_usage_scope", default={})


@contextmanager
def usage_scope(**fields: Any) -> Iterator[None]:  # noqa: ANN401 -- UUID or str per field, coerced below
    """attribute every usage record made inside the block (tenant, user, conversation, ...).

    scopes nest: an inner scope overrides only the fields it names, and the outer one returns on
    exit. a ``None`` value leaves the field as the enclosing scope set it. the scope rides a
    ``ContextVar``, so it reaches the usage callback wherever LangChain runs it, and each task sees
    its own. run metadata (``threetears.usage.<field>``) attributes a single call and wins over it.

    :param fields: any of ``agent_id``, ``customer_id``, ``user_id``, ``conversation_id``,
        ``model_id``, ``correlation_id``, ``origin_invocation_ref`` (UUIDs) and ``invocation_ref``,
        ``category`` (str)
    :ptype fields: Any
    :return: a context manager
    :rtype: Iterator[None]
    :raises TypeError: a field name ``UsageRecord`` does not carry
    :raises ValueError: a value that is not the field's type (a UUID field takes a UUID or its string)
    """
    unknown = sorted(set(fields) - set(_SCOPE_FIELDS))
    if unknown:
        raise TypeError(f"usage_scope got unknown field(s) {unknown}; known: {sorted(_SCOPE_FIELDS)}")
    coerced: dict[str, Any] = {}
    for name, value in fields.items():
        if value is None:
            continue
        parsed = _parse_field(name, value)
        if parsed is None:
            kind = "a UUID" if _SCOPE_FIELDS[name] else "a string"
            raise ValueError(f"usage_scope field {name} must be {kind}, got {value!r}")
        coerced[name] = parsed
    merged = {**_USAGE_SCOPE.get(), **coerced}
    token = _USAGE_SCOPE.set(merged)
    try:
        yield
    finally:
        _USAGE_SCOPE.reset(token)


def current_usage_scope() -> dict[str, Any]:
    """the attribution in force here: every field the enclosing usage scopes set.

    :return: field name to value
    :rtype: dict[str, Any]
    """
    return dict(_USAGE_SCOPE.get())


def _attribution_from_metadata(metadata: Mapping[str, Any] | None) -> tuple[dict[str, Any], LlmPurpose | None]:
    """the attribution fields and purpose a call's run metadata names; malformed values are ignored.

    :param metadata: the run's metadata
    :ptype metadata: Mapping[str, Any] | None
    :return: the fields, and the purpose when one is named
    :rtype: tuple[dict[str, Any], LlmPurpose | None]
    """
    fields: dict[str, Any] = {}
    purpose: LlmPurpose | None = None
    for key, value in (metadata or {}).items():
        if not isinstance(key, str) or not key.startswith(USAGE_METADATA_PREFIX):
            continue
        name = key[len(USAGE_METADATA_PREFIX) :]
        if name == "purpose":
            try:
                purpose = LlmPurpose(str(value))
            except ValueError:
                logger.debug("usage metadata names an unknown purpose %r; ignored", value)
        elif name in _SCOPE_FIELDS:
            parsed = _parse_field(name, value)
            if parsed is not None:
                fields[name] = parsed
    return fields, purpose


def _attribution_at_start(metadata: Mapping[str, Any] | None) -> tuple[dict[str, Any], LlmPurpose | None]:
    """a call's attribution as it starts: the scope in force, with the run's metadata over it.

    :param metadata: the run's metadata
    :ptype metadata: Mapping[str, Any] | None
    :return: the attribution fields, and the purpose when the metadata names one
    :rtype: tuple[dict[str, Any], LlmPurpose | None]
    """
    named, purpose = _attribution_from_metadata(metadata)
    return {**current_usage_scope(), **named}, purpose


def _parse_field(name: str, value: Any) -> Any:  # noqa: ANN401 -- UUID or str per field
    """coerce one attribution value to its field's type; ``None`` when it cannot be.

    :param name: the field
    :ptype name: str
    :param value: the value from metadata
    :ptype value: Any
    :return: the coerced value, or ``None``
    :rtype: Any
    """
    result: Any = None
    if not _SCOPE_FIELDS[name]:
        result = value if isinstance(value, str) else None
    elif isinstance(value, UUID):
        result = value
    else:
        try:
            result = UUID(str(value))
        except ValueError:
            logger.debug("usage metadata field %s is not a UUID; ignored", name)
    return result


@dataclass
class ExtractedUsage:
    """the token counts of one LLM result (:func:`extract_usage`), and where they came from."""

    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_creation_tokens: int = 0
    source: TokenSource = "unavailable"


def _message_text(message: Any) -> str:  # noqa: ANN401 -- any LangChain message
    """the plain text of a message's content, however it is shaped.

    :param message: a message
    :ptype message: Any
    :return: its text
    :rtype: str
    """
    content = getattr(message, "content", "")
    if isinstance(content, str):
        return content
    parts = [p.get("text", "") if isinstance(p, dict) else str(p) for p in content or []]
    return "".join(str(p) for p in parts)


def _estimate_text_tokens(text: str) -> int:
    """a rough token count for ``text`` (about four characters a token); local, no network.

    :param text: the text
    :ptype text: str
    :return: at least one token for non-empty text, else zero
    :rtype: int
    """
    return max(1, round(len(text) / 4)) if text else 0


def estimate_input_tokens(messages: Sequence[Any]) -> int:
    """a rough token count for a prompt: its messages' text, about four characters a token each.

    local and network-free, so a caller can reserve budget before the call. an estimate, never the
    provider's count.

    :param messages: the prompt's LangChain messages
    :ptype messages: Sequence[Any]
    :return: the estimated input tokens
    :rtype: int
    """
    return sum(_estimate_text_tokens(_message_text(m)) for m in messages)


def _reply_text(message: Any) -> str:  # noqa: ANN401 -- any LangChain message
    """what a reply emitted: its text plus any tool-call arguments.

    :param message: the reply
    :ptype message: Any
    :return: text to estimate from
    :rtype: str
    """
    calls = getattr(message, "tool_calls", None) or []
    args = " ".join(f"{c.get('name', '')} {c.get('args', '')}" for c in calls if isinstance(c, dict))
    return f"{_message_text(message)} {args}".strip()


def served_provider(response: LLMResult) -> str | None:
    """the upstream that actually served one LLM result, as the router reported it.

    OpenRouter names it on every response (``response_metadata["provider"]``) and on the final
    stream chunk (``generation_info["provider"]``, which a streamed result carries on its
    generation). A direct provider reports none, and the answer is ``None``.

    :param response: the LLM result
    :ptype response: LLMResult
    :return: the serving upstream's name, or ``None`` when the result names none
    :rtype: str | None
    """
    found: str | None = None
    for batch in getattr(response, "generations", None) or []:
        for generation in batch:
            info = getattr(generation, "generation_info", None) or {}
            metadata = getattr(getattr(generation, "message", None), "response_metadata", None) or {}
            named = info.get("provider") or metadata.get("provider")
            if isinstance(named, str) and named:
                found = named
                break
        if found is not None:
            break
    return found


def extract_usage(response: LLMResult, *, prompt_messages: list[Any] | None = None) -> ExtractedUsage:
    """the token counts of one LLM result, and where they came from.

    the provider's own counts win. ``llm_output["token_usage"]`` (OpenAI style, with cache reads from
    ``prompt_tokens_details.cached_tokens``) first; else the generations' ``usage_metadata`` (cache
    reads and writes from ``input_token_details``) -- summed across generations, except that one
    call's usage repeated on every choice (ChatOpenAI with ``n > 1``) is counted once. a generation
    with no reported usage is estimated from what it emitted (text and tool-call arguments), and the
    whole result is then ``"estimated"``, with the input estimated from ``prompt_messages`` when
    nothing was reported. with nothing to count it is ``"unavailable"`` and zero -- never a silent zero
    passed off as reported.

    :param response: the LLM result
    :ptype response: LLMResult
    :param prompt_messages: the messages sent, for an input estimate
    :ptype prompt_messages: list[Any] | None
    :return: the counts and their source
    :rtype: ExtractedUsage
    """
    out = ExtractedUsage()
    llm_output = getattr(response, "llm_output", None) or {}
    token_usage = llm_output.get("token_usage") if isinstance(llm_output, dict) else None
    if isinstance(token_usage, dict) and any(
        token_usage.get(k) for k in ("prompt_tokens", "completion_tokens", "input_tokens", "output_tokens")
    ):
        out.input_tokens = int(token_usage.get("prompt_tokens") or token_usage.get("input_tokens") or 0)
        out.output_tokens = int(token_usage.get("completion_tokens") or token_usage.get("output_tokens") or 0)
        details = token_usage.get("prompt_tokens_details") or {}
        out.cache_read_tokens = int(details.get("cached_tokens", 0) or 0) if isinstance(details, dict) else 0
        out.source = "reported"
        return out
    usages: list[dict[str, Any]] = []
    estimated_output = 0
    for batch in getattr(response, "generations", None) or []:
        batch_usages: list[dict[str, Any]] = []
        for generation in batch:
            message = getattr(generation, "message", None)
            usage = getattr(message, "usage_metadata", None) if message is not None else None
            if isinstance(usage, dict):
                batch_usages.append(usage)
            else:
                emitted = _reply_text(message) if message is not None else str(getattr(generation, "text", ""))
                estimated_output += _estimate_text_tokens(emitted)
        # within ONE prompt's choices, one call's usage repeated on every choice (ChatOpenAI, n > 1) is
        # counted once; separate prompts are separate calls, however alike their counts
        if len(batch_usages) > 1 and all(u == batch_usages[0] for u in batch_usages[1:]):
            batch_usages = batch_usages[:1]
        usages.extend(batch_usages)
    for usage in usages:
        out.input_tokens += int(usage.get("input_tokens", 0) or 0)
        out.output_tokens += int(usage.get("output_tokens", 0) or 0)
        details = usage.get("input_token_details") or {}
        out.cache_read_tokens += int(details.get("cache_read", 0) or 0)
        out.cache_creation_tokens += int(details.get("cache_creation", 0) or 0)
    out.output_tokens += estimated_output
    if estimated_output:
        out.source = "estimated"
        if not usages and prompt_messages:
            out.input_tokens = estimate_input_tokens(prompt_messages)
    elif usages:
        out.source = "reported"
    return out


@runtime_checkable
class UsageAuditSink(Protocol):
    """Protocol for per-invocation audit sinks.

    An audit sink writes one row per LLM invocation to a durable store
    suitable for cost reconciliation and per-conversation cost
    attribution. The :class:`TokenAuditSink` (writes the
    ``token_usage_logs`` table) is the canonical implementation.

    Implementations MUST be coroutine-safe and MUST NOT raise into the
    caller -- ``UsageTracker`` already wraps each sink call in a
    try/except, but defense in depth keeps the contract clear.
    """

    async def record(self, record: UsageRecord) -> None:
        """persists one usage record as a per-invocation audit row.

        :param record: usage record to persist
        :ptype record: UsageRecord
        """
        ...


@runtime_checkable
class UsageCounterSink(Protocol):
    """Protocol for aggregated counter sinks.

    A counter sink increments rolling-window counters (e.g. daily /
    monthly tokens-per-customer) suitable for quota enforcement and
    billing rollups. 14-eng-ai-bot's :class:`AggregateUsageCounterSink`
    (increments the hub's ``usage_records`` table) is the canonical
    implementation.

    Implementations MUST be coroutine-safe and MUST NOT raise into the
    caller -- ``UsageTracker`` already wraps each sink call in a
    try/except, but defense in depth keeps the contract clear.
    """

    async def record(self, record: UsageRecord) -> None:
        """increments aggregated usage counters for one event.

        :param record: usage record carrying the counter increments
        :ptype record: UsageRecord
        """
        ...


# Locked Prometheus instrument names (do not rename — task-08 dashboards
# read these). Counters track tokens, calls, and cost; the histogram
# tracks per-call latency. All carry bounded labels: model, provider,
# purpose. Do not add high-cardinality labels (conversation_id, etc.).
_PROM_LABELS = ("model", "provider", "purpose")
_PROM_COUNTER_INPUT_TOKENS_NAME = "threetears_llm_input_tokens_total"
_PROM_COUNTER_OUTPUT_TOKENS_NAME = "threetears_llm_output_tokens_total"
_PROM_COUNTER_CALLS_NAME = "threetears_llm_calls_total"
_PROM_COUNTER_COST_USD_NAME = "threetears_llm_cost_usd_total"
_PROM_HISTOGRAM_LATENCY_NAME = "threetears_llm_latency_seconds"


class _PrometheusEmitter:
    """lazily-initialised holder for the locked Prometheus instruments.

    ``prometheus_client`` is an optional dependency. when not installed
    this emitter no-ops every call gracefully — matching the OTel side
    effect's behaviour when OTel is not available.

    Optionally targets a non-default ``CollectorRegistry`` so consumers
    that scrape from their own registry (e.g. the 14-eng-ai-bot gateway,
    which exposes a dedicated ``GATEWAY_METRICS_REGISTRY`` on its
    ``:8001/metrics`` endpoint) can still surface ``threetears_llm_*``
    instruments. When ``registry`` is ``None`` the default global
    registry is used as before.

    :param registry: optional Prometheus collector registry to register
        the locked instruments against; ``None`` uses the default
        global registry
    :ptype registry: CollectorRegistry | None
    """

    def __init__(self, registry: "CollectorRegistry | None" = None) -> None:
        self._registry = registry
        self._available = False
        self._counter_input: Any = None
        self._counter_output: Any = None
        self._counter_calls: Any = None
        self._counter_cost: Any = None
        self._histogram_latency: Any = None
        self._initialise()

    def _initialise(self) -> None:
        """registers the locked instruments, when prometheus_client is installed.

        when it is not (the extra did not import with this module) leaves
        ``_available`` as False so subsequent calls become no-ops. when ``self._registry``
        is ``None`` the instruments register against the default global
        registry; otherwise they register against the supplied one.
        """
        if not _PROMETHEUS:
            logger.debug(
                "prometheus_client not installed -- LLM Prometheus emission disabled",
            )
            return

        # prometheus_client treats ``registry=None`` as "use the default
        # registry"; pass through verbatim so the default-registry path
        # behaves identically to before this knob existed.
        kwargs: dict[str, Any] = {"labelnames": _PROM_LABELS}
        if self._registry is not None:
            kwargs["registry"] = self._registry

        self._counter_input = Counter(
            _PROM_COUNTER_INPUT_TOKENS_NAME,
            "Total LLM input tokens consumed",
            **kwargs,
        )
        self._counter_output = Counter(
            _PROM_COUNTER_OUTPUT_TOKENS_NAME,
            "Total LLM output tokens generated",
            **kwargs,
        )
        self._counter_calls = Counter(
            _PROM_COUNTER_CALLS_NAME,
            "Total LLM calls observed",
            **kwargs,
        )
        self._counter_cost = Counter(
            _PROM_COUNTER_COST_USD_NAME,
            "Total LLM cost in USD",
            **kwargs,
        )
        self._histogram_latency = Histogram(
            _PROM_HISTOGRAM_LATENCY_NAME,
            "LLM call latency in seconds",
            **kwargs,
        )
        self._available = True

    @property
    def available(self) -> bool:
        """whether the prometheus instruments were registered.

        :return: True when prometheus_client is installed and instruments are live
        :rtype: bool
        """
        return self._available

    def emit(self, usage: UsageRecord) -> None:
        """emits the locked counters and histogram for one usage record.

        :param usage: usage record to emit as Prometheus samples
        :ptype usage: UsageRecord
        """
        if not self._available:
            return

        labels = {
            "model": usage.model_name,
            "provider": usage.provider_name,
            "purpose": str(usage.purpose),
        }
        self._counter_input.labels(**labels).inc(usage.input_tokens)
        self._counter_output.labels(**labels).inc(usage.output_tokens)
        self._counter_calls.labels(**labels).inc()
        if usage.cost_usd is not None:
            self._counter_cost.labels(**labels).inc(float(usage.cost_usd))
        self._histogram_latency.labels(**labels).observe(usage.latency_ms / 1000.0)


# per-registry emitter cache so the prometheus instruments are registered
# exactly once per (process, registry) pair (registering the same metric
# twice on the same registry raises in prometheus_client). The key is
# ``id(registry)``; the sentinel ``0`` denotes "default global registry".
# Multiple consumers in the same process can each pass their own
# ``CollectorRegistry`` and get independent emitters back.
#: a ``UsageTracker`` is built wherever a model is, and consumers build models from several
#: threads at once; a second emitter's registration on one registry raises ``Duplicated
#: timeseries in CollectorRegistry`` out of ``create_chat_model``, so each is built through
#: :class:`~threetears.observe.build_once.BuildOnce`.
_PROM_EMITTERS: BuildOnce[int, _PrometheusEmitter] = BuildOnce()


def _get_prom_emitter(registry: "CollectorRegistry | None" = None) -> _PrometheusEmitter:
    """returns the cached Prometheus emitter for the given registry.

    when ``registry`` is ``None`` the default global registry is used and
    the sentinel key ``0`` indexes the cache. The emitter is instantiated
    on first use per (process, registry) pair, through the
    :class:`~threetears.observe.build_once.BuildOnce` in :data:`_PROM_EMITTERS`,
    so concurrent first callers build and register exactly one.

    :param registry: optional collector registry; ``None`` uses the
        default global registry
    :ptype registry: CollectorRegistry | None
    :return: shared emitter for that registry (no-op when
        prometheus_client is missing)
    :rtype: _PrometheusEmitter
    """
    key = 0 if registry is None else id(registry)
    return _PROM_EMITTERS.get(key, lambda: _PrometheusEmitter(registry=registry))


class UsageTracker:
    """records LLM usage metrics as OpenTelemetry spans and Prometheus samples.

    degrades gracefully to no-op when OpenTelemetry is not configured. the
    ``make_callback()`` method returns a LangChain ``BaseCallbackHandler``
    that fires both side effects on every ``on_llm_end`` event.

    task-07.5: ``record()`` additionally fans out to optional audit and
    counter sinks. The fanout order is OTel span → Prometheus → audit
    sink → counter sink. Sink invocations are awaited via
    ``asyncio.create_task(...)`` when a running event loop is available
    so a slow sink never blocks the LLM caller; each sink invocation is
    wrapped in a try/except that logs failures with ``exc_info=True``
    and never re-raises.

    :param audit_sink: optional sink that persists per-invocation rows
        (e.g. a consumer's ``TokenAuditSink``)
    :ptype audit_sink: UsageAuditSink | None
    :param counter_sink: optional sink that increments rolling-window
        counters (e.g. a consumer's ``AggregateUsageCounterSink``)
    :ptype counter_sink: UsageCounterSink | None
    :param prom_registry: optional Prometheus ``CollectorRegistry`` to
        register the locked ``threetears_llm_*`` instruments against.
        Consumers that scrape from a non-default registry (e.g. the
        14-eng-ai-bot gateway's ``GATEWAY_METRICS_REGISTRY``) pass their
        registry here so cross-product Grafana panels can sum traffic
        across both products. ``None`` uses the default global registry.
    :ptype prom_registry: CollectorRegistry | None
    """

    def __init__(
        self,
        *,
        audit_sink: UsageAuditSink | None = None,
        counter_sink: UsageCounterSink | None = None,
        prom_registry: "CollectorRegistry | None" = None,
    ) -> None:
        self._tracer: Tracer | None = None
        self._otel_available = False
        self._prom = _get_prom_emitter(prom_registry)
        # the sink writes in flight: a read-only snapshot replaced whole, each write dropping itself when done
        self._pending_sinks: frozenset[asyncio.Task[None]] = frozenset()
        self._audit_sink = audit_sink
        self._counter_sink = counter_sink
        if _OPENTELEMETRY:
            self._tracer = trace.get_tracer("threetears.models.tracking")
            self._otel_available = True
        else:
            logger.debug(
                "opentelemetry not installed -- LLM span emission disabled",
            )

    def record(self, usage: UsageRecord) -> None:
        """records usage as an OTel span, Prometheus samples, and (optional) sinks.

        creates span named ``llm.usage`` with the 9 locked attributes
        (``llm.{model,provider,purpose,input_tokens,output_tokens,total_tokens,latency_ms,tier,cost_usd}``)
        plus optional ``llm.tenant.*`` attributes for tenant context, and
        increments the locked Prometheus counters/histogram. either side
        effect no-ops gracefully when its backing library is missing.

        Audit and counter sinks (when attached) are awaited via
        ``asyncio.create_task(...)`` so slow sinks do not block the
        caller. Sink failures are logged via ``exc_info=True`` and
        swallowed; a billing-audit failure must never surface to the
        LLM caller.

        :param usage: usage record to emit
        :ptype usage: UsageRecord
        """
        self._emit_otel_span(usage)
        self._prom.emit(usage)
        self._dispatch_sink("audit", self._audit_sink, usage)
        self._dispatch_sink("counter", self._counter_sink, usage)

    async def drain(self) -> None:
        """wait for every sink write already scheduled -- call at shutdown so none is lost.

        :return: None
        :rtype: None
        """
        pending = list(self._pending_sinks)
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

    def _sink_done(self, task: asyncio.Task[None]) -> None:
        """drop a finished sink write from the writes in flight.

        :param task: the finished write
        :ptype task: asyncio.Task[None]
        """
        self._pending_sinks = self._pending_sinks - {task}

    def _dispatch_sink(
        self,
        kind: str,
        sink: UsageAuditSink | UsageCounterSink | None,
        usage: UsageRecord,
    ) -> None:
        """schedules a fire-and-forget sink invocation on the running loop.

        when no event loop is running (sync callsite without a loop),
        the sink is invoked synchronously via ``asyncio.run()`` -- this
        path is intended for tests and one-off scripts; production
        callers all run inside an asyncio loop already.

        :param kind: human-readable sink kind for log context (``audit`` or ``counter``)
        :ptype kind: str
        :param sink: sink instance or ``None`` (no-op)
        :ptype sink: UsageAuditSink | UsageCounterSink | None
        :param usage: usage record to forward to the sink
        :ptype usage: UsageRecord
        """
        if sink is None:
            return

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None

        if loop is not None:
            # held until done: the loop keeps only a weak reference to a task, so an unreferenced sink
            # write can be garbage-collected mid-flight.
            task = loop.create_task(self._invoke_sink(kind, sink, usage))
            self._pending_sinks = self._pending_sinks | {task}
            task.add_done_callback(self._sink_done)
            return

        # no running loop -- synchronous fallback for tests and scripts.
        # we still wrap in try/except to honour the "never re-raise"
        # contract; ``asyncio.run()`` may itself raise if a previous loop
        # was left in an inconsistent state.
        try:
            asyncio.run(self._invoke_sink(kind, sink, usage))
        except Exception as exc:  # noqa: BLE001 -- intentional swallow per task-07.5
            contain(exc, log=logger, what=f"{kind} usage sink failed (sync fallback)")

    @staticmethod
    async def _invoke_sink(
        kind: str,
        sink: UsageAuditSink | UsageCounterSink,
        usage: UsageRecord,
    ) -> None:
        """awaits one sink invocation, swallowing any exception.

        :param kind: human-readable sink kind for log context
        :ptype kind: str
        :param sink: sink to invoke
        :ptype sink: UsageAuditSink | UsageCounterSink
        :param usage: usage record to forward
        :ptype usage: UsageRecord
        """
        try:
            await sink.record(usage)
        except Exception as exc:  # noqa: BLE001 -- intentional swallow per task-07.5
            contain(exc, log=logger, what=f"{kind} usage sink failed")

    def _emit_otel_span(self, usage: UsageRecord) -> None:
        """creates the locked ``llm.usage`` OTel span.

        Existing ``llm.{model,provider,purpose,input_tokens,output_tokens,total_tokens,latency_ms,tier,cost_usd}``
        attributes are NEVER renamed or removed (task-08 dashboards
        reference them). Tenant context is added under the ``llm.tenant.*``
        namespace when populated; absent attributes when fields are
        ``None``.

        :param usage: usage record to emit as span
        :ptype usage: UsageRecord
        """
        if not self._otel_available or self._tracer is None:
            return

        with self._tracer.start_as_current_span("llm.usage") as span:
            span.set_attribute("llm.model", usage.model_name)
            span.set_attribute("llm.provider", usage.provider_name)
            span.set_attribute("llm.purpose", str(usage.purpose))
            span.set_attribute("llm.input_tokens", usage.input_tokens)
            span.set_attribute("llm.output_tokens", usage.output_tokens)
            span.set_attribute("llm.total_tokens", usage.total_tokens)
            span.set_attribute("llm.latency_ms", usage.latency_ms)
            # prompt-cache detail (subsets of input_tokens). emitted only when
            # non-zero so a clean span carries no cache noise; the dashboards
            # read these to chart cache-read share + write premium.
            if usage.cache_read_tokens:
                span.set_attribute("llm.cache_read_tokens", usage.cache_read_tokens)
            if usage.cache_creation_tokens:
                span.set_attribute("llm.cache_creation_tokens", usage.cache_creation_tokens)
            # an estimated count is not a provider's count; say which this is
            if usage.token_source is not None:
                span.set_attribute("llm.token_source", usage.token_source)

            if usage.tier is not None:
                span.set_attribute("llm.tier", str(usage.tier))
            if usage.cost_usd is not None:
                span.set_attribute("llm.cost_usd", str(usage.cost_usd))

            # task-07.5: tenant attributes under the locked llm.tenant.*
            # namespace. Names here are part of the public dashboard
            # contract -- do not rename. Absent attributes when fields
            # are None so consumers can detect "no tenant context".
            if usage.agent_id is not None:
                span.set_attribute("llm.tenant.agent_id", str(usage.agent_id))
            if usage.customer_id is not None:
                span.set_attribute("llm.tenant.customer_id", str(usage.customer_id))
            if usage.user_id is not None:
                span.set_attribute("llm.tenant.user_id", str(usage.user_id))
            if usage.conversation_id is not None:
                span.set_attribute("llm.tenant.conversation_id", str(usage.conversation_id))
            if usage.invocation_ref is not None:
                span.set_attribute("llm.tenant.invocation_ref", usage.invocation_ref)
            if usage.category is not None:
                span.set_attribute("llm.tenant.category", usage.category)

            # gu-task-05: metering dimensions under the llm.* namespace (call
            # dimensions, NOT tenant context -- kept out of llm.tenant.*).
            # additive attribute names; emitted only when populated so a
            # pure-LLM record's span is byte-identical to pre-shard. UUIDs
            # stringified at the span border; ints gated on non-zero, mirroring
            # the cache-token precedent. never Prometheus labels.
            if usage.correlation_id is not None:
                span.set_attribute("llm.correlation_id", str(usage.correlation_id))
            if usage.origin_invocation_ref is not None:
                span.set_attribute("llm.origin_invocation_ref", str(usage.origin_invocation_ref))
            if usage.bytes_in:
                span.set_attribute("llm.bytes_in", usage.bytes_in)
            if usage.bytes_out:
                span.set_attribute("llm.bytes_out", usage.bytes_out)
            if usage.api_calls:
                span.set_attribute("llm.api_calls", usage.api_calls)
            if usage.credential_label is not None:
                span.set_attribute("llm.credential_label", usage.credential_label)

    def make_callback(
        self,
        *,
        model_name: str,
        provider_name: str,
        purpose: LlmPurpose = LlmPurpose.CHAT,
        tier: ModelTier | None = None,
        cost_per_input_token: Decimal | None = None,
        cost_per_output_token: Decimal | None = None,
        cost_per_cache_read_token: Decimal | None = None,
        cost_per_cache_write_token: Decimal | None = None,
        cost_per_request: Decimal | None = None,
        credential_label: str | None = None,
    ) -> UsageTrackingCallback:
        """builds a LangChain callback that records usage on every ``on_llm_end``.

        :param model_name: identifier of model used
        :ptype model_name: str
        :param provider_name: name of provider serving model
        :ptype provider_name: str
        :param purpose: classification of invocation purpose
        :ptype purpose: LlmPurpose
        :param tier: model size/cost tier
        :ptype tier: ModelTier | None
        :param cost_per_input_token: USD per input token (used to derive cost_usd)
        :ptype cost_per_input_token: Decimal | None
        :param cost_per_output_token: USD per output token (used to derive cost_usd)
        :ptype cost_per_output_token: Decimal | None
        :param cost_per_cache_read_token: USD per cache-read token; unset prices it at the input rate
        :ptype cost_per_cache_read_token: Decimal | None
        :param cost_per_cache_write_token: USD per cache-write token; unset prices it at the input rate
        :ptype cost_per_cache_write_token: Decimal | None
        :param cost_per_request: flat USD per call
        :ptype cost_per_request: Decimal | None
        :param credential_label: the key-pool key the model calls with, carried on every record
        :ptype credential_label: str | None
        :return: callback handler suitable for ``model.with_config(callbacks=[...])``
        :rtype: UsageTrackingCallback
        """
        return UsageTrackingCallback(
            tracker=self,
            model_name=model_name,
            provider_name=provider_name,
            purpose=purpose,
            tier=tier,
            cost_per_input_token=cost_per_input_token,
            cost_per_output_token=cost_per_output_token,
            cost_per_cache_read_token=cost_per_cache_read_token,
            cost_per_cache_write_token=cost_per_cache_write_token,
            cost_per_request=cost_per_request,
            credential_label=credential_label,
        )


#: what a call's start leaves for its end: (monotonic start, (attribution fields, purpose), prompt messages)
type _Run = tuple[float, tuple[dict[str, Any], LlmPurpose | None], list[Any]]


class UsageTrackingCallback(BaseCallbackHandler):
    """LangChain callback that records ``UsageRecord`` on every ``on_llm_end``.

    runs INLINE: LangChain would otherwise run this sync handler on an executor thread during an async
    call, where the tracker's sinks -- a consumer's database pool, bound to the event loop -- would be
    driven on a throwaway loop of their own and fail.

    captures wall-clock latency between ``on_llm_start`` (or
    ``on_chat_model_start``) and ``on_llm_end``, extracts token counts from
    the standard LangChain ``LLMResult.llm_output`` or per-generation
    ``usage_metadata``, and forwards a fully-populated :class:`UsageRecord`
    to :meth:`UsageTracker.record`.
    """

    def __init__(
        self,
        *,
        tracker: UsageTracker,
        model_name: str,
        provider_name: str,
        purpose: LlmPurpose = LlmPurpose.CHAT,
        tier: ModelTier | None = None,
        cost_per_input_token: Decimal | None = None,
        cost_per_output_token: Decimal | None = None,
        cost_per_cache_read_token: Decimal | None = None,
        cost_per_cache_write_token: Decimal | None = None,
        cost_per_request: Decimal | None = None,
        credential_label: str | None = None,
    ) -> None:
        """initialises the callback with the metadata needed for each record.

        :param tracker: backing tracker that emits OTel + Prometheus
        :ptype tracker: UsageTracker
        :param model_name: identifier of model used
        :ptype model_name: str
        :param provider_name: name of provider serving model
        :ptype provider_name: str
        :param purpose: classification of invocation purpose
        :ptype purpose: LlmPurpose
        :param tier: model size/cost tier
        :ptype tier: ModelTier | None
        :param cost_per_input_token: USD per input token
        :ptype cost_per_input_token: Decimal | None
        :param cost_per_output_token: USD per output token
        :ptype cost_per_output_token: Decimal | None
        :param cost_per_cache_read_token: USD per cache-read token; unset prices it at the input rate
        :ptype cost_per_cache_read_token: Decimal | None
        :param cost_per_cache_write_token: USD per cache-write token; unset prices it at the input rate
        :ptype cost_per_cache_write_token: Decimal | None
        :param cost_per_request: flat USD per call
        :ptype cost_per_request: Decimal | None
        :param credential_label: the key-pool key the model calls with, carried on every record
        :ptype credential_label: str | None
        """
        super().__init__()
        self.run_inline = True
        self._credential_label = credential_label
        self._tracker = tracker
        self._model_name = model_name
        self._provider_name = provider_name
        self._purpose = purpose
        self._tier = tier
        self._rates = TokenRates(
            cost_per_input_token=cost_per_input_token,
            cost_per_output_token=cost_per_output_token,
            cost_per_cache_read_token=cost_per_cache_read_token,
            cost_per_cache_write_token=cost_per_cache_write_token,
            cost_per_request=cost_per_request,
        )
        # run_id -> (monotonic start for latency, (attribution fields, purpose) named by the run's metadata,
        # the prompt messages for an input estimate when the provider reports no usage). One entry per call
        # in flight on this model: a read-only snapshot replaced whole under the lock, because a sync
        # invoke runs these callbacks on its caller's thread and two threads may start calls at once.
        self._runs: Mapping[Any, _Run] = MappingProxyType({})
        self._runs_lock = threading.Lock()

    def _started(self, key: Any, run: _Run) -> None:
        """note a call that started.

        :param key: the run's key
        :ptype key: Any
        :param run: what the call's end needs
        :ptype run: _Run
        """
        with self._runs_lock:
            self._runs = MappingProxyType({**self._runs, key: run})

    def _finished(self, key: Any) -> _Run | None:
        """take a call's start out of the books.

        :param key: the run's key
        :ptype key: Any
        :return: what its start noted, ``None`` when this callback never saw it start
        :rtype: _Run | None
        """
        with self._runs_lock:
            run = self._runs.get(key)
            if run is not None:
                self._runs = MappingProxyType({held: was for held, was in self._runs.items() if held != key})
        return run

    def on_llm_start(
        self,
        serialized: dict[str, Any],
        prompts: list[str],
        *,
        run_id: UUID | None = None,
        **kwargs: Any,
    ) -> None:
        """records start timestamp so ``on_llm_end`` can compute latency.

        :param serialized: serialized LLM definition (unused)
        :ptype serialized: dict[str, Any]
        :param prompts: prompt strings (unused)
        :ptype prompts: list[str]
        :param run_id: optional run identifier supplied by LangChain
        :ptype run_id: UUID | None
        :param kwargs: additional LangChain context (ignored)
        :ptype kwargs: Any
        """
        _ = serialized
        key = run_id if run_id is not None else id(self)
        self._started(
            key,
            (
                time.monotonic(),
                _attribution_at_start(kwargs.get("metadata")),
                [SimpleNamespace(content=p) for p in prompts],
            ),
        )

    def on_chat_model_start(
        self,
        serialized: dict[str, Any],
        messages: list[list[Any]],
        *,
        run_id: UUID | None = None,
        **kwargs: Any,
    ) -> None:
        """records start timestamp for chat-model invocations.

        LangChain emits ``on_chat_model_start`` (not ``on_llm_start``) for
        chat models, so we mirror the same bookkeeping there.

        :param serialized: serialized model definition (unused)
        :ptype serialized: dict[str, Any]
        :param messages: input messages (unused)
        :ptype messages: list[list[Any]]
        :param run_id: optional run identifier supplied by LangChain
        :ptype run_id: UUID | None
        :param kwargs: additional LangChain context (ignored)
        :ptype kwargs: Any
        """
        _ = serialized
        key = run_id if run_id is not None else id(self)
        self._started(
            key,
            (time.monotonic(), _attribution_at_start(kwargs.get("metadata")), [m for batch in messages for m in batch]),
        )

    def on_llm_end(
        self,
        response: LLMResult,
        *,
        run_id: UUID | None = None,
        **kwargs: Any,
    ) -> None:
        """builds a ``UsageRecord`` and forwards it to the tracker.

        :param response: LangChain ``LLMResult`` carrying token usage
        :ptype response: LLMResult
        :param run_id: optional run identifier supplied by LangChain
        :ptype run_id: UUID | None
        :param kwargs: additional LangChain context (ignored)
        :ptype kwargs: Any
        """
        _ = kwargs
        key = run_id if run_id is not None else id(self)
        run = self._finished(key)
        latency_ms = int((time.monotonic() - run[0]) * 1000) if run is not None else 0
        # taken when the call started (scope, then the run's metadata over it); a call whose start this
        # callback never saw is attributed by the scope in force now
        attribution, purpose = run[1] if run is not None else (current_usage_scope(), None)
        extracted = extract_usage(response, prompt_messages=run[2] if run is not None else None)
        input_tokens, output_tokens = extracted.input_tokens, extracted.output_tokens
        total_tokens = input_tokens + output_tokens

        cost_usd: Decimal | None = None
        if self._rates.cost_per_input_token is not None and self._rates.cost_per_output_token is not None:
            cost_usd = cost_of_usage(
                self._rates,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                cache_read_tokens=extracted.cache_read_tokens,
                cache_write_tokens=extracted.cache_creation_tokens,
            )

        usage = UsageRecord(
            model_name=self._model_name,
            provider_name=self._provider_name,
            purpose=purpose if purpose is not None else self._purpose,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            total_tokens=total_tokens,
            latency_ms=latency_ms,
            tier=self._tier,
            cost_usd=cost_usd,
            cache_read_tokens=extracted.cache_read_tokens,
            cache_creation_tokens=extracted.cache_creation_tokens,
            token_source=extracted.source,
            credential_label=self._credential_label,
            **attribution,
        )
        logger.info(
            "LLM call completed",
            extra={
                "extra_data": {
                    "model": self._model_name,
                    "provider": self._provider_name,
                    # the upstream a router (OpenRouter) actually sent the call to; None when direct
                    "served_provider": served_provider(response),
                    "input_tokens": input_tokens,
                    "output_tokens": output_tokens,
                    "latency_ms": latency_ms,
                }
            },
        )
        self._tracker.record(usage)

    def on_llm_error(
        self,
        error: BaseException,
        *,
        run_id: UUID | None = None,
        **kwargs: Any,
    ) -> None:
        """drops any pending start timestamp on error.

        the failure path is intentionally untracked here — the circuit
        breaker callback is the right place for failure observability.

        :param error: raised exception (logged at debug level)
        :ptype error: BaseException
        :param run_id: optional run identifier supplied by LangChain
        :ptype run_id: UUID | None
        :param kwargs: additional LangChain context (ignored)
        :ptype kwargs: Any
        """
        _ = kwargs
        key = run_id if run_id is not None else id(self)
        self._finished(key)
        logger.debug(
            "LLM call errored, usage record skipped: %s",
            error,
        )


_DEFAULT_TRACKER: UsageTracker | None = None


def set_default_usage_tracker(tracker: UsageTracker | None) -> None:
    """point every factory-built model without an explicit ``tracker=`` at ``tracker``.

    without it each model gets a fresh tracker with no sinks, so its records reach OTel and
    Prometheus but never a consumer's audit store. set it once at startup with the consumer's sinks;
    ``None`` restores the fresh-tracker default.

    :param tracker: the process-wide default, or ``None``
    :ptype tracker: UsageTracker | None
    :return: None
    :rtype: None
    """
    global _DEFAULT_TRACKER  # noqa: PLW0603 -- the process-wide default IS module state
    _DEFAULT_TRACKER = tracker


def default_usage_tracker() -> UsageTracker:
    """the tracker a factory-built model uses when none is passed.

    :return: the process-wide default, else a fresh tracker with no sinks
    :rtype: UsageTracker
    """
    return _DEFAULT_TRACKER if _DEFAULT_TRACKER is not None else UsageTracker()
