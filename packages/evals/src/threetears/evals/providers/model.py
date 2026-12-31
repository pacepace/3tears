"""The completion client: :class:`Model` for one model, :class:`Clients` for a host's roles, and :class:`Completion`.

A :class:`Model` is built from a model id and speaks to its provider over HTTP. Each call sends the closest request
settings the model takes and answers a refusal of one with a resend (:func:`~threetears.evals.negotiation.negotiate`),
reads the reply into a :class:`Completion`, and prices it. Given ``recording=``, it records its calls into a JSONL
file and replays them offline through :class:`~threetears.evals.testing.RecordedCompletions`. On Anthropic it also sends
tool turns (:meth:`Model.turn`, the :class:`~threetears.evals.schema.ToolTurnClient` port), recorded and replayed
per session through :class:`~threetears.evals.testing.RecordedTurns` given ``turn_recording=``.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import ssl
import string
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from datetime import datetime
from functools import cache
from types import MappingProxyType
from typing import Any, Final, Self, get_args
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel

from threetears.evals.kernel import (
    beside_eval_file,
    note_spend,
    prompt_token_bound,
    strict_response_format,
    turn_prompt_token_bound,
)
from threetears.evals.kernel.host import CompletionRole
from threetears.evals.negotiation import (
    ANTHROPIC_MIN_THINKING_BUDGET,
    EFFORT_LADDER,
    SettingFacts,
    WireSettings,
    facts_from_router_catalogue,
    negotiate,
)
from threetears.evals.providers.catalogue import Catalogue, PriceRefresh
from threetears.evals.providers.failures import Provider, ProviderError, error_from_response
from threetears.evals.providers.pricing import NOTHING_TO_PRICE, AnthropicPublishedRates, CallPrice, HostRates, Pricer
from threetears.evals.providers.retry import DeclinedRetry
from threetears.evals.providers.wire import (
    BASE_URLS,
    FAMILIES,
    KEY_VARIABLES,
    PriceSource,
    Reply,
    TurnRead,
    directive_of,
    fallback_key_variables,
    fallback_list_variable,
    in_body_error,
    read_reply,
    read_turn,
    reported_cost,
    request_body,
    turn_body,
    turn_settings_refusal,
)
from threetears.evals.run import JUDGE_REQUEST_SETTINGS, SIMULATOR_REQUEST_SETTINGS
from threetears.interfaces.negotiation import declared_facts, endpoint_provider, shared_learned_settings
from threetears.evals.schema import (
    BoundCompletionClient,
    ClientRequestSettings,
    CompletionResult,
    ModelListing,
    StopReason,
    ToolResultClearing,
    TurnCeiling,
    ThinkingBinding,
    TurnToolSpec,
    ToolTurnClient,
    TurnMessage,
    TurnReply,
)
from threetears.evals.schema.logs import contain, get_logger
from threetears.evals.testing import RecordedCompletions, RecordedTurns, RecordingRefused
from threetears.evals.kernel import recording_missing
from threetears.evals.kernel import rerecording as rerecording_asked

__all__ = ["DEFAULT_MAX_TOKENS", "Clients", "Completion", "Model"]

log = get_logger(__name__)

#: The output cap a :class:`Model` sends when given none: Anthropic requires one, and a price ceiling needs one.
DEFAULT_MAX_TOKENS: Final = 8192

#: The statuses by which a gateway says it gave up waiting on the provider (504, and Cloudflare's 524): the provider
#: may still have served the request and billed it, so a tool turn answered with one is never sent again, as a turn cut
#: in flight is not.
_GATEWAY_TIMEOUTS: Final = frozenset({504, 524})

#: How long one request may take, in seconds, on a client the model opens itself, unless ``timeout=`` says
#: otherwise. A call the provider declined is sent again within it (:class:`DeclinedRetry`); nothing else is.
_REQUEST_TIMEOUT: Final = httpx.Timeout(600.0, connect=20.0)

#: What a catalogue-priced cost's source gains when a cache read or write was priced at a rate the catalogue row does
#: not list for it: the plain prompt rate, or the dearer of two write rates the reply does not split between.
_CACHE_APPROXIMATE: Final = ";cache-approximate"


_FILE_CLOCK_SLACK_SECONDS: Final = 1.0

#: The keys whose credit a provider has said is spent, in this process, each as its variable and the SHA-256 digest
#: of its value (:func:`_spent_id`): no model sends on one again, whichever model, or host, met the refusal, since a
#: spent key is spent for every holder. The digest is part of the identity, so a key is spent, not a variable's name;
#: it is one-way, so nothing that reads the set reads a key, and nothing in it is ever logged or stored.
_SPENT_KEYS: Final[set[tuple[str, str]]] = set()


def _spent_id(key: tuple[str, str]) -> tuple[str, str]:
    """How :data:`_SPENT_KEYS` holds ``key``: its variable, and the SHA-256 hex digest of its value, never the value.
    A provider key is long and random, so its unsalted digest reveals nothing of it."""
    variable, value = key
    return variable, hashlib.sha256(value.encode()).hexdigest()


@dataclass(frozen=True, slots=True)
class _KeyChain:
    """The keys a model sends on, in order: its provider's variable, then each variable ``THREETEARS_EVALS_<VARIABLE>_FALLBACKS`` names.

    One key (one passed as ``api_key=``, or a variable with no fallbacks) never fails over. Every model whose chain
    holds a key reads the same :data:`_SPENT_KEYS`, and marking a key spent is idempotent and runs without an
    ``await``, so two calls refused on the same key at once move every model to the same next key, once.
    """

    #: Each key as its variable and its value; never in the repr, which would print every key.
    keys: tuple[tuple[str, str], ...] = field(repr=False)

    def current(self) -> tuple[str, str]:
        """The first key not spent, or the last when every one is, which then meets its refusal as before."""
        return next((key for key in self.keys if _spent_id(key) not in _SPENT_KEYS), self.keys[-1])

    def spend(self, key: tuple[str, str], *, provider: Provider, model: str) -> tuple[str, str] | None:
        """Mark ``key`` spent: the key to send on next, or ``None`` when every key in the chain is spent.

        The switch is logged at WARNING by the call that first found the key spent, naming the two variables and the
        fallback list that named the next (``listed``), never a value; a call that meets the same refusal after it
        moves to the same key, unlogged.
        """
        spent = _spent_id(key)
        first = spent not in _SPENT_KEYS
        _SPENT_KEYS.add(spent)
        after = next((other for other in self.keys if _spent_id(other) not in _SPENT_KEYS), None)
        if first and after is not None:
            log.warning(
                "eval.providers a key's credit is spent, failing over provider=%s model=%s from=%s to=%s listed=%s",
                provider,
                model,
                key[0],
                after[0],
                fallback_list_variable(self.keys[0][0]),
            )
        return after

    def variables(self) -> str:
        """Every variable in the chain, in order, as a refusal names them."""
        return ", ".join(variable for variable, _ in self.keys)


def _keys_from_environment(variable: str) -> _KeyChain | None:
    """The chain ``variable`` and ``THREETEARS_EVALS_<variable>_FALLBACKS`` name (:func:`fallback_key_variables`, which refuses a list
    naming an unset variable, ``variable`` itself or one twice), read from the environment; ``None`` when ``variable``
    itself is unset, which the caller refuses as a missing key."""
    primary = os.environ.get(variable)
    if not primary:
        return None
    names = fallback_key_variables(variable)
    return _KeyChain(((variable, primary), *((name, os.environ[name]) for name in names)))


@cache
def _run_started_at() -> float:
    """When this run first built a model to record under ``THREETEARS_EVALS_RECORD=1``, read once and kept.

    Under ``THREETEARS_EVALS_RECORD=1`` a recording last written before it is from an earlier run and is started afresh; one written
    since is this run's, and is added to. The clock is read on the first call, never at import, so importing the
    module is a pure definition. A file system stamps a write with a clock coarser than ``time.time()``, so the
    instant is taken one second early: a recording written just after the first call is never read as older than it.

    :return: epoch seconds, one second before the first call
    """
    return time.time() - _FILE_CLOCK_SLACK_SECONDS


#: The engine's roles (:data:`~threetears.evals.kernel.host.CompletionRole`).
_ROLES: Final = frozenset(get_args(CompletionRole))

#: The request settings the engine records as asked of a role, which :class:`Clients` builds that role from when
#: given a model id alone.
_ASKED: Final[Mapping[str, ClientRequestSettings]] = {
    "judge": JUDGE_REQUEST_SETTINGS,
    "simulator": SIMULATOR_REQUEST_SETTINGS,
}


@dataclass(frozen=True, slots=True, kw_only=True)
class Completion:
    """One reply: the completion port's ten members, and seven of the client's own.

    Implements :class:`~threetears.evals.schema.CompletionResult`. Every count and the cost are ``None`` where the
    provider reported nothing, never ``0``.

    :ivar content: The reply's text, never a thinking block; under a schema, the raw JSON the model wrote.
    :ivar input_tokens: Prompt tokens, cache reads and writes included.
    :ivar output_tokens: Completion tokens, reasoning included.
    :ivar reasoning_tokens: The reasoning share of ``output_tokens``, or ``None`` when unsplit.
    :ivar cost_usd: What the call cost, or ``None`` when unpriced (``pricing_failure`` says why).
    :ivar price_source: Who priced it, in :class:`~threetears.evals.providers.PriceSource`'s words:
        ``openrouter:reported`` (OpenRouter's figure), ``openrouter:reported+upstream`` (its fee and a
        bring-your-own-key upstream's charge), or ``openrouter-catalogue:<id>`` (the reply's tokens priced by the
        catalogue row, ending ``;cache-approximate`` when a cache share was priced at a rate the row does not list for
        it); for a call the model's pricer priced, the source its rates name (``anthropic-published:<date>`` for the
        default's).
    :ivar model: The model id the client was built for.
    :ivar served_model: The model the reply named; ``None`` when it named none, or named a requested alias back.
    :ivar temperature: The temperature the served request carried, or ``None``.
    :ivar stop_reason: Why it stopped, in the engine's words: an absent or unknown reason is ``truncated``.
    :ivar sent_settings: What the served request carried: its cap, its reasoning word or budget, ``strict_output``
        exactly when it was enforced, and ``unsent_reasoning_max_tokens`` when a budget asked went as a word.
    :ivar provider_stop_reason: The stop reason as the provider named it, or ``None``.
    :ivar served_provider: The upstream OpenRouter routed the call to; ``None`` on a direct provider.
    :ivar pricing_failure: Why ``cost_usd`` is ``None``; ``None`` when priced.
    :ivar pricing_stale_since: When the catalogue rates that priced the call expired with every refresh since failing
        (UTC): the cost is the last rates read, kept rather than failing the call. ``None`` when the rates were
        fresh, and for a cost the provider reported (OpenRouter's), which no catalogue priced.
    :ivar resent_after: What each resend of the call followed, oldest first, as a tool turn's reply names them
        (:attr:`~threetears.evals.schema.TurnReply.resent_after`); empty when the first send was answered.
    :ivar maybe_billed_sends: How many sends of the call broke before any response began and were sent again: the
        provider may have served and billed each, and ``cost_usd`` holds none of it. A usage row counts them
        (``RoleUsage.maybe_billed_sends``).
    """

    content: str
    input_tokens: int | None
    output_tokens: int | None
    reasoning_tokens: int | None
    cost_usd: float | None
    price_source: str | None
    model: str
    served_model: str | None
    temperature: float | None
    stop_reason: StopReason
    sent_settings: ClientRequestSettings | None
    provider_stop_reason: str | None
    served_provider: str | None
    pricing_failure: str | None
    pricing_stale_since: datetime | None
    resent_after: tuple[str, ...] = ()
    maybe_billed_sends: int = 0


#: What a resend after a first send that broke before any response began follows, as its words open: what
#: :attr:`Completion.maybe_billed_sends` counts.
_DROPPED_BEFORE_RESPONSE: Final = "the connection broke before any response began"


def _dropped(resent_after: Sequence[str]) -> int:
    """How many of a call's resends followed a send that broke before any response began: the sends the provider may
    have billed, which no reply's cost holds."""
    return sum(1 for after in resent_after if after.startswith(_DROPPED_BEFORE_RESPONSE))


#: What :meth:`Model.refresh_prices` answers while replaying, and for a model its pricer prices: no catalogue is read,
#: and none needs to be.
_NOTHING_READ: Final = PriceRefresh(refreshed=False, fetched_at=None, failure=None)


@dataclass(slots=True, eq=False)
class _MadeRead:
    """A catalogue read ``refresh_prices`` made, belonging to the task that made it: that task's request.

    Every pricing use in that task shares it (a price ceiling, then the call), and the call consumes it, ending the
    request. A use from any other task, a child that inherited the context included, reads for itself, and so does
    any use once the read is older than ``max_age_s`` (the catalogue's ``ceiling_stale_after``).
    """

    read: PriceRefresh
    task: asyncio.Task[object] | None
    taken_at: float
    max_age_s: float
    consumed: bool = False

    def held(self) -> bool:
        """Whether the current task may price from the read: its own, not consumed, and young enough."""
        return (
            not self.consumed
            and self.task is not None
            and self.task is asyncio.current_task()
            and time.monotonic() - self.taken_at <= self.max_age_s
        )


def _provider_of(model_id: str, provider: Provider | None, base_url: str | None) -> Provider:
    """The provider a model id goes to: as named; else OpenRouter for a ``vendor/model`` id, an OpenAI-compatible
    endpoint for a ``base_url``; a bare id with neither is refused, never guessed."""
    if provider is not None:
        if provider not in KEY_VARIABLES:
            raise ValueError(f"provider {provider!r} is not one of {', '.join(KEY_VARIABLES)}")
        return provider
    if base_url is not None:
        return "openai"
    if "/" in model_id:
        return "openrouter"
    raise ValueError(
        f"{model_id!r} names no provider: pass provider='anthropic' or provider='openai' (or base_url= for an "
        "OpenAI-compatible endpoint), or a vendor/model id, which goes to OpenRouter"
    )


def _address(base_url: str) -> str:
    """An endpoint's address as a record may keep it: its scheme, host and port, and a digest of its path, so another path
    is another address, never the path, user, password or query a URL can carry a credential in."""
    parts = urlsplit(base_url)
    host = f"{parts.scheme}://{parts.netloc.rpartition('@')[2]}"
    path = parts.path.rstrip("/")
    return f"{host} (path {hashlib.sha256(path.encode()).hexdigest()[:16]})" if path else host


def _asked(
    provider: Provider, max_tokens: int | None, effort: str | int | None, temperature: float | None
) -> WireSettings:
    """What the model is asked for, checked: the caller's own errors are refused by name."""
    cap = DEFAULT_MAX_TOKENS if max_tokens is None else max_tokens
    if isinstance(cap, bool) or not isinstance(cap, int) or cap <= 0:
        raise ValueError(f"max_tokens {max_tokens!r} is not a positive number of tokens")
    if isinstance(effort, bool) or (effort is not None and not isinstance(effort, str | int)):
        raise ValueError(f"effort {effort!r} is neither an effort word nor a token budget")
    if isinstance(effort, str) and effort not in EFFORT_LADDER:
        raise ValueError(f"effort {effort!r} is not one of {', '.join(EFFORT_LADDER)}, nor a token budget")
    if isinstance(effort, int):
        if effort >= cap:
            raise ValueError(f"a reasoning budget ({effort}) not below max_tokens ({cap}) leaves the answer no room")
        if provider == "anthropic" and effort < ANTHROPIC_MIN_THINKING_BUDGET:
            raise ValueError(f"Anthropic refuses a thinking budget below {ANTHROPIC_MIN_THINKING_BUDGET} tokens")
    return WireSettings(
        max_tokens=cap,
        temperature=temperature,
        reasoning_effort=effort if isinstance(effort, str) else None,
        reasoning_max_tokens=effort if isinstance(effort, int) else None,
    )


class _CatalogueRoute:
    """The default pricer's last resort, for a call no pricer answers rates for: OpenRouter's own reported figure for
    an OpenRouter call, else the reply's tokens priced by OpenRouter's catalogue row, as calls were always priced."""

    def __init__(self, model_name: str, provider: Provider, catalogue: Catalogue, *, direct_openai: bool) -> None:
        self._model_name = model_name
        self._provider: Provider = provider
        self._catalogue = catalogue
        self._direct_openai = direct_openai

    def catalogue_id(self) -> str | None:
        """The catalogue's id for this model: its own on OpenRouter, the matching row's elsewhere."""
        if self._provider == "openrouter":
            return self._model_name
        vendor = None if not self._direct_openai and self._provider == "openai" else self._provider
        return self._catalogue.match(self._model_name, vendor=vendor)

    def ceiling(self, *, prompt_tokens: int, output_tokens: int) -> tuple[float | None, str | None]:
        """The catalogue row's bound on a call, or ``None`` and why it cannot give one."""
        matched = self.catalogue_id()
        if matched is None:
            if not self._catalogue.loaded:
                return None, "the price catalogue has not been read (await Catalogue.load() or Clients.load_prices())"
            return None, f"no single row of OpenRouter's catalogue matches {self._model_name!r}"
        ceiling, why = self._catalogue.ceiling(matched, prompt_tokens=prompt_tokens, output_tokens=output_tokens)
        if ceiling is None:
            return None, why or "the catalogue gave no reason"
        return float(ceiling), None

    def price(self, reply: Reply, unread: str | None) -> CallPrice:
        """The call's price; ``unread`` is why the call's catalogue read failed, which unprices it while the catalogue
        holds no rows."""
        if self._provider == "openrouter":
            cost, source, why = reported_cost(reply.usage)
            return CallPrice(usd=cost, source=source, unpriced_reason=why)
        if not self._catalogue.loaded:
            return CallPrice(usd=None, source=None, unpriced_reason=unread or "the price catalogue has not been read")
        matched = self.catalogue_id()
        if matched is None or self._catalogue.rates(matched) is None:
            return CallPrice(
                usd=None,
                source=None,
                unpriced_reason=f"no single priced row of OpenRouter's catalogue matches {self._model_name!r}",
            )
        if reply.input_tokens is None or reply.output_tokens is None:
            return CallPrice(usd=None, source=None, unpriced_reason=NOTHING_TO_PRICE)
        dollars, approximate, why = self._catalogue.cost(
            matched,
            input_tokens=reply.input_tokens,
            output_tokens=reply.output_tokens,
            reasoning_tokens=reply.reasoning_tokens,
            cache_read_tokens=reply.cache_read_tokens,
            cache_write_tokens=reply.cache_write_tokens,
            cache_write_1h_tokens=reply.cache_write_1h_tokens,
        )
        if dollars is None:
            return CallPrice(usd=None, source=None, unpriced_reason=why or "the catalogue gave no reason")
        marker = _CACHE_APPROXIMATE if approximate else ""
        return CallPrice(
            usd=float(dollars),
            source=f"{PriceSource.OPENROUTER_CATALOGUE}:{matched}{marker}",
            stale_since=self._catalogue.stale_since,
        )

    def unbounded_because(self, last_refresh: PriceRefresh | None) -> tuple[str, bool] | None:
        """Why the catalogue cannot bound a call, and whether the model is at fault; ``None`` when it can."""
        if not self._catalogue.loaded:
            failed = last_refresh.failure if last_refresh is not None else None
            return failed or "the price catalogue has not been read", False
        matched = self.catalogue_id()
        if matched is None or self._catalogue.rates(matched) is None:
            return f"no single priced row of OpenRouter's catalogue matches {self._model_name!r}", True
        _, why = self._catalogue.ceiling(matched, prompt_tokens=1, output_tokens=1)
        return (why, False) if why is not None else None


def _known_layers(
    provider: str, key: str, model: str, catalogue: Catalogue | None
) -> tuple[SettingFacts, SettingFacts]:
    """What the client knows of ``model`` under ``key`` before a request, split where ``catalogue``'s own lessons go:
    a deployment's override above them, and below them what the process's refusals taught, then what the provider
    published, then, for the router, the catalogue's row (what no endpoint takes, and the top endpoint's cap).

    The one statement of the order. A completion's negotiation is handed the two halves and reads the catalogue's
    store between them itself; :func:`_known_facts` joins them over that store for a tool turn and the pre-send check.
    Read at each call, on purpose: a lesson another client of the process learned, or a refreshed list, applies from
    the next call.

    :param provider: The provider (the router adds the catalogue's row).
    :param key: The key the model's facts are kept under (``endpoint_provider``).
    :param model: The model id.
    :param catalogue: The catalogue the client reads, or ``None`` for none.
    :return: The override, and what lies below the catalogue's own lessons.
    """
    declared = declared_facts(key, model)
    below = shared_learned_settings().facts(key, model).over(declared.published)
    if provider == "openrouter" and catalogue is not None:
        listed = facts_from_router_catalogue(catalogue.supported_parameters(model))
        below = below.over(listed).over(SettingFacts(max_output_tokens=catalogue.max_output_tokens(model)))
    return declared.override, below


def _known_facts(provider: str, key: str, model: str, catalogue: Catalogue | None) -> SettingFacts:
    """Everything the client knows of ``model`` under ``key`` before a request: :func:`_known_layers`' override, then
    what refusals taught ``catalogue``'s own store, then the rest of those layers. A completion, a tool turn and the
    pre-send check all read in this order, so a lesson one learned reaches the others.

    :param provider: The provider.
    :param key: The key the model's facts are kept under (``endpoint_provider``).
    :param model: The model id.
    :param catalogue: The catalogue whose store the model's completions learn into, or ``None`` for none.
    :return: The facts.
    """
    override, below = _known_layers(provider, key, model, catalogue)
    own = catalogue.learned.facts(key, model) if catalogue is not None else SettingFacts()
    return override.over(own).over(below)


class _Live:
    """The model over HTTP: what :class:`Model` sends through when it is not replaying a recording."""

    def __init__(
        self,
        model_name: str,
        provider: Provider,
        *,
        keys: _KeyChain,
        base_url: str | None,
        asked: WireSettings,
        catalogue: Catalogue,
        http: httpx.AsyncClient | None,
        transport: httpx.AsyncBaseTransport | None,
        timeout: float | httpx.Timeout | None,
        headers: Mapping[str, str] | None,
        catalogue_fetch_timeout: float | None,
        retry: DeclinedRetry,
        pricer: Pricer | None,
    ) -> None:
        self.model_name = model_name
        self._pricer = pricer
        self._retry = retry
        self._catalogue_fetch_timeout = catalogue_fetch_timeout
        self.provider: Provider = provider
        self._keys = keys
        self._url = (base_url or BASE_URLS[provider]).rstrip("/")
        self._direct_openai = provider == "openai" and base_url is None
        #: The key the model's request facts are kept under: the provider on its own API, else per endpoint host, as
        #: every chat model ``threetears.models`` builds keys them.
        self._facts_key = endpoint_provider(provider, base_url)
        self._asked = asked
        self._catalogue = catalogue
        #: Where a call no pricer answers rates for is priced and bounded: the default's catalogue route.
        self._fallback = _CatalogueRoute(
            model_name, provider, catalogue, direct_openai=provider == "openai" and base_url is None
        )
        self._http = http
        self._transport = transport
        self._timeout = _REQUEST_TIMEOUT if timeout is None else timeout
        self._headers = dict(headers) if headers is not None else None
        self._opened: httpx.AsyncClient | None = None
        # The distinct notes and reasons logged once each: a handful per model, so frozensets grown whole.
        self._logged: frozenset[tuple[str, ...]] = frozenset()
        self._unbounded: frozenset[str] = frozenset()
        #: What the last :meth:`refresh_prices` found, or ``None`` before the first.
        self.last_refresh: PriceRefresh | None = None
        #: The catalogue read this model's last ``refresh_prices`` made, belonging to the task that made it
        #: (:class:`_MadeRead`): that task's ceiling and call share it and the call consumes it; any other task reads
        #: for itself. The model's own, so no other model, and no other host, ever takes it.
        self._made_read: ContextVar[_MadeRead | None] = ContextVar(
            f"threetears_evals_read_for_call_{id(self):x}", default=None
        )

    def turn_refusal(self) -> str | None:
        """Why the model's settings send no tool turn (:func:`turn_settings_refusal`), or ``None``."""
        return turn_settings_refusal(self._declared(), self.model_name, self._asked)

    def http_client(self) -> httpx.AsyncClient:
        """The client it sends through: the one handed in, else the one it opens, once, and :meth:`aclose` closes."""
        if self._http is not None:
            return self._http
        if self._opened is None:
            self._opened = httpx.AsyncClient(timeout=self._timeout, headers=self._headers, transport=self._transport)
        return self._opened

    def rated(self) -> HostRates | None:
        """The rates the model's pricer answers for its calls, or ``None`` when it has none or leaves them to the
        default's catalogue route. Asked before every call is bounded, and again before it is priced."""
        return self._pricer.rates_for(self.model_name, provider=self.provider) if self._pricer is not None else None

    def ceiling_is_estimate(self) -> bool:
        """Whether a bound on the model's calls is an estimate: built on rates its pricer does not guarantee, or on
        OpenRouter's catalogue row, which is a third party's listing and not the host's bill (OpenRouter may route to
        an endpoint priced otherwise, and under bring-your-own-key the upstream bills at its own rates)."""
        rated = self.rated()
        return rated is None or not rated.guaranteed

    def bound(self, *, prompt_tokens: int, output_tokens: int) -> TurnCeiling | None:
        """The one bound on a call, completion or turn: the engine's arithmetic on the rates the pricer answered,
        an estimate when the pricer does not guarantee them; else the catalogue row's, always an estimate
        (:meth:`ceiling_is_estimate`). ``None`` (logged once per reason) when neither bounds it."""
        if (rated := self.rated()) is not None:
            dollars = rated.rates.ceiling(prompt_tokens=prompt_tokens, output_tokens=output_tokens)
            return TurnCeiling(usd=float(dollars), estimate=not rated.guaranteed)
        usd, why = self._fallback.ceiling(prompt_tokens=prompt_tokens, output_tokens=output_tokens)
        if usd is None:
            self._unbounded_because(why or "the catalogue gave no reason")
            return None
        return TurnCeiling(usd=usd, estimate=True)

    def _price(self, reply: Reply, unread: str | None) -> CallPrice:
        """The one price of a call, completion or turn: the pricer's, from the raw usage block, when it answered rates
        for the call; else the default's catalogue route's. ``unread`` is why the call's catalogue read failed."""
        if self._pricer is not None and self.rated() is not None:
            return self._pricer.price(
                self.model_name, provider=self.provider, usage=reply.usage, served_provider=reply.served_provider
            )
        return self._fallback.price(reply, unread)

    async def _read_for_call(self) -> PriceRefresh:
        """The catalogue read this call makes: the one ``refresh_prices`` made in this task, which the call consumes,
        or a read of its own (:meth:`Catalogue.read`); none for a model its pricer prices."""
        if self.rated() is not None:
            return _NOTHING_READ
        made = self._made_read.get()
        if made is not None and made.held():
            made.consumed = True
            return made.read
        return await self._catalogue.read(timeout=self._catalogue_fetch_timeout)

    def _layers(self) -> tuple[SettingFacts, SettingFacts]:
        """What is known of the model before a call, as the override and what lies below this catalogue's own
        lessons (:func:`_known_layers`); each completion records the settings it sent (``sent_settings``)."""
        return _known_layers(self.provider, self._facts_key, self.model_name, self._catalogue)

    def _declared(self) -> SettingFacts:
        """What is known of the model, every layer: what a completion's negotiation reads, a tool turn's body is
        built from and the pre-send check refuses by (:func:`_known_facts`)."""
        return _known_facts(self.provider, self._facts_key, self.model_name, self._catalogue)

    def _json_mode(self) -> bool:
        listed = self._catalogue.supported_parameters(self.model_name)
        return listed is None or "response_format" in listed

    def _log_moves(self, notes: tuple[str, ...]) -> None:
        if notes and notes not in self._logged:
            self._logged = self._logged | {notes}
            log.info(
                "eval.providers sends the closest settings the model takes provider=%s model=%s: %s",
                self.provider,
                self.model_name,
                "; ".join(notes),
            )

    async def _post(
        self, body: Mapping[str, Any], *, betas: Sequence[str] = (), failure_attempts: int = 1
    ) -> tuple[int, Mapping[str, Any], tuple[str, ...]]:  # Any: JSON
        """The provider's answer to ``body`` on the model's current key (:meth:`_post_on`), the same request sent
        again on the next key while the answer says a key's credit is spent (:attr:`ProviderError.credit_spent`),
        each such resend first among what the call's resends followed.

        Each key gets the whole resend policy and time bound of its own: the refusal came back at once and was not
        billed. Any other failure is raised as it came, as is a spent key's refusal on a chain of one key. When every
        key's credit is spent, the account failure is raised naming every variable the chain holds, never a value.
        """
        failed_over: list[str] = []
        while True:
            key = self._keys.current()
            try:
                status, parsed, resent_after = await self._post_on(
                    key[1], body, betas=betas, failure_attempts=failure_attempts
                )
                return status, parsed, (*failed_over, *resent_after)
            except ProviderError as error:
                if not error.credit_spent or len(self._keys.keys) == 1:
                    raise
                # What the resend followed, as a decline's resend records it: the provider's answer, never a key's name.
                failed_over.append(f"the key's credit was spent, so the call went to the next key: {error}")
                if self._keys.spend(key, provider=self.provider, model=self.model_name) is None:
                    said = error.message or "the response carried no message"
                    raise ProviderError(
                        self.provider,
                        error.status,
                        f"{said} (every key's credit is spent: tried {self._keys.variables()})",
                        attempts=error.attempts,
                    ) from error

    async def _post_on(
        self, key: str, body: Mapping[str, Any], *, betas: Sequence[str], failure_attempts: int
    ) -> tuple[int, Mapping[str, Any], tuple[str, ...]]:  # Any: JSON
        """The provider's answer to ``body`` sent on ``key``, parsed, the call sent again while the provider declines
        it, and what each resend followed (:attr:`~threetears.evals.schema.TurnReply.resent_after`); ``betas`` go as
        Anthropic's ``anthropic-beta`` header.

        A declined answer (the ``provider`` owner: a 429 that is no spent quota, a 529, a 503, as a status or as the
        code a 200's body carries) is sent again up to the policy's attempts, after its wait (:class:`DeclinedRetry`).
        With ``failure_attempts`` above 1 (a tool turn's: the policy's ``turn_failure_attempts``), a call the provider
        failed with a 5xx status that is no decline, or whose connection was never made, is sent again too, up to that
        many attempts in all: nothing came back, so nothing was billed. A gateway's timeout (504, 524) is not: the
        provider may still have served it. A first send whose connection broke before any response began
        (``httpx.RemoteProtocolError`` or an ``ssl.SSLError`` out of sending it: "Server disconnected without sending a response", a TLS read error) is sent
        again once, whatever ``failure_attempts`` is: a completion request changes nothing but what it bills, so one
        resend costs at most a second call, and the drop, with its own text, is named among what the resend followed,
        since the provider may have served the first and billed it. The first send is read streamed so that a
        ``RemoteProtocolError`` while its body is read (a response begun and cut short: served and billed) is told
        apart, and raised as it came, never resent. Every wait and resend ends within one
        request's timeout of the first attempt. Any other failure, and the last decline or failure, is raised as it
        came; an error in a 200's body that is no decline is left to :func:`read_reply`, as before.
        """
        if self.provider == "anthropic":
            path, headers = "/messages", {"x-api-key": key, "anthropic-version": "2023-06-01"}
            if betas:
                headers["anthropic-beta"] = ",".join(betas)
        else:
            path, headers = "/chat/completions", {"authorization": f"Bearer {key}"}
        client = self.http_client()
        budget = client.timeout.read
        until = time.monotonic() + budget if budget is not None else None
        made = declined = failed = 0
        resent_after: list[str] = []
        # The answer the next resend follows, re-read if that resend brings none; or the first send that brought none:
        # a connection never made, or one the server dropped with no response.
        previous: httpx.Response | None = None
        unsent: httpx.ConnectError | httpx.ConnectTimeout | httpx.RemoteProtocolError | ssl.SSLError | None = None
        while True:
            if made == 0:
                # Sent streamed, so a failure before the response began is told apart from one while its body was
                # read: only the first is a drop with no response.
                request = client.build_request("POST", self._url + path, json=body, headers=headers)
                response: httpx.Response | None
                try:
                    begun = await client.send(request, stream=True)
                except (httpx.ConnectError, httpx.ConnectTimeout) as never:
                    if failure_attempts < 2:
                        raise
                    # NOSILENT: the request never reached the provider; it is sent again below, or raised there.
                    response, unsent = None, never
                except (httpx.RemoteProtocolError, ssl.SSLError) as dropped:
                    # NOSILENT: the connection broke before any response began (a TLS read error escapes httpx as
                    # itself); sent again once below, or raised there.
                    response, unsent = None, dropped
                else:
                    try:
                        # A body cut short here (RemoteProtocolError too) was served and billed: raised as it came.
                        await begun.aread()
                    finally:
                        await begun.aclose()
                    response = begun
            else:
                response, lost = await self._resend(client, path, body, headers, until=until)
                if response is None:
                    # The resend brought no answer: cut at the call's time bound, or lost on the way (a reset, a
                    # connect timeout). What the attempt before it met is what the provider said, so it is raised.
                    log.warning(
                        "eval.providers a resend brought no answer provider=%s model=%s attempt=%d: %s",
                        self.provider,
                        self.model_name,
                        made + 1,
                        "cut at the call's time bound" if isinstance(lost, TimeoutError) else type(lost).__name__,
                    )
                    if previous is None:
                        assert unsent is not None, "a resend follows an answer or a connection never made"
                        raise unsent from lost
                    error, _ = self._read(previous, made + 1)
                    assert error is not None, "the answer before a resend is a failure"
                    raise error from lost
            made += 1
            if response is None:
                assert unsent is not None
                failed += 1
                dropped_once = isinstance(unsent, httpx.RemoteProtocolError | ssl.SSLError)
                if failed >= failure_attempts and not dropped_once:
                    raise unsent
                after, wait = (
                    (
                        f"{_DROPPED_BEFORE_RESPONSE} ({type(unsent).__name__}: {unsent}), so the provider may have served "
                        "and billed the call"
                        if dropped_once
                        else f"the connection was never made ({type(unsent).__name__})"
                    ),
                    self._retry.wait_s(failed, None),
                )
                standing: BaseException = unsent
            else:
                error, parsed = self._read(response, made)
                if error is None:
                    assert parsed is not None
                    return response.status_code, parsed, tuple(resent_after)
                if error.owner == "provider":
                    declined += 1
                    if declined >= self._retry.attempts:
                        raise error
                    tried = declined
                elif response.status_code >= 500 and response.status_code not in _GATEWAY_TIMEOUTS:
                    failed += 1
                    if failed >= failure_attempts:
                        raise error
                    tried = failed
                else:
                    raise error
                after, wait = str(error), self._retry.wait_s(tried, response.headers.get("retry-after"))
                standing, previous, unsent = error, response, None
            if wait is None or (until is not None and time.monotonic() + wait >= until):
                raise standing
            log.warning(
                "eval.providers sending a call again provider=%s model=%s attempt=%d wait_s=%.1f after: %s",
                self.provider,
                self.model_name,
                made + 1,
                wait,
                after,
            )
            await self._retry.sleep(wait)
            resent_after.append(after)

    def _read(
        self, response: httpx.Response, made: int
    ) -> tuple[ProviderError | None, Mapping[str, Any] | None]:  # Any: JSON
        """The answer's failure, or its parsed body: a failed status, a body that is no JSON object, or a decline a
        200's body carries is the failure; any other error in a 200's body is left in the body for ``read_reply``."""
        if not response.is_success:
            return error_from_response(self.provider, response.status_code, response.content, attempts=made), None
        try:
            parsed = response.json()
        except ValueError:
            # NOSILENT: an unreadable reply is returned as the call's failure, which the caller raises.
            return ProviderError(self.provider, response.status_code, "the reply is not JSON", attempts=made), None
        if not isinstance(parsed, Mapping):
            return ProviderError(
                self.provider, response.status_code, "the reply is not a JSON object", attempts=made
            ), None
        failed = in_body_error(self.provider, response.status_code, parsed, attempts=made)
        if failed is not None and failed.owner == "provider":
            return failed, None
        return None, parsed

    async def _resend(
        self,
        client: httpx.AsyncClient,
        path: str,
        body: Mapping[str, Any],
        headers: Mapping[str, str],
        *,
        until: float | None,
    ) -> tuple[httpx.Response | None, BaseException | None]:  # Any: JSON
        """Send ``body`` again: its answer, or ``None`` and why none came (still running at ``until``, a
        ``time.monotonic`` reading, or an ``httpx`` transport error)."""
        window = asyncio.timeout(None if until is None else max(until - time.monotonic(), 0.0))
        try:
            async with window:
                return await client.post(self._url + path, json=body, headers=headers), None
        except TimeoutError as cut:
            if not window.expired():
                raise
            # NOSILENT: the resend ran past the call's time bound; the caller logs it and raises the decline before it.
            return None, cut
        except (httpx.TransportError, ssl.SSLError) as lost:
            # NOSILENT: the resend was lost on the way; the caller logs it and raises the decline before it, chained.
            return None, lost

    async def generate(
        self, *, system: str, user: str, response_format: dict[str, Any] | None = None
    ) -> Completion:  # Any: a JSON directive
        directive = directive_of(response_format)
        read = await self._read_for_call()
        override, declared = self._layers()
        asked = replace(self._asked, strict_output=directive.asks_strict(self.provider))
        refused: list[tuple[dict[str, Any], ProviderError]] = []  # Any: a JSON body
        resent: list[str] = []

        async def send(wire: WireSettings, facts: SettingFacts) -> tuple[int, Mapping[str, Any]]:  # Any: JSON
            body = request_body(
                self.provider,
                self.model_name,
                system=system,
                user=user,
                sent=wire,
                facts=facts,
                directive=directive,
                direct_openai=self._direct_openai,
                json_mode=self._json_mode(),
            )
            if refused and refused[-1][0] == body:
                raise refused[-1][1]  # nothing closer to send: the refusal stands, as it came
            try:
                status, parsed, after = await self._post(body)
                resent.extend(after)
                return status, parsed
            except ProviderError as failure:
                refused.append((body, failure))
                raise

        negotiated = await negotiate(
            asked,
            provider_family=FAMILIES[self.provider],
            provider=self._facts_key,
            model=self.model_name,
            send=send,
            read_refusal=lambda exc: exc.refusal() if isinstance(exc, ProviderError) else None,
            learned=self._catalogue.learned,
            declared=declared,
            override=override,
        )
        self._log_moves(negotiated.notes)
        status, body = negotiated.reply
        reply = read_reply(self.provider, self.model_name, status, body)
        price = self._price(reply, read.failure)
        if reply.stop_reason == "truncated":
            log.warning(
                "eval.providers reply read as truncated provider=%s model=%s provider_stop_reason=%s",
                self.provider,
                self.model_name,
                reply.provider_stop_reason or "none",
            )
        return Completion(
            content=reply.content,
            input_tokens=reply.input_tokens,
            output_tokens=reply.output_tokens,
            reasoning_tokens=reply.reasoning_tokens,
            cost_usd=price.usd,
            price_source=price.source,
            model=self.model_name,
            served_model=reply.served_model,
            temperature=negotiated.temperature,
            stop_reason=reply.stop_reason,
            sent_settings=negotiated.sent_settings,
            provider_stop_reason=reply.provider_stop_reason,
            served_provider=reply.served_provider,
            pricing_failure=price.unpriced_reason,
            pricing_stale_since=price.stale_since,
            resent_after=tuple(resent),
            maybe_billed_sends=_dropped(resent),
        )

    async def turn(
        self,
        *,
        system: str,
        messages: Sequence[TurnMessage],
        tools: Sequence[TurnToolSpec],
        max_tokens: int,
        clearing: ToolResultClearing | None = None,
        binding: ThinkingBinding | None = None,
    ) -> TurnReply:
        """One tool turn over the Messages API, priced as a completion is; declined calls, and a 5xx or a connection
        never made, resent as :meth:`_post` does, and nothing else (a tool turn negotiates no setting: the caller
        chose them). A clearing goes as the body's ``context_management``, and a binding as its
        ``thinking.block_binding`` where the body thinks, each under its beta header."""
        read = await self._read_for_call()
        body = turn_body(
            self.model_name,
            system=system,
            messages=messages,
            tools=tools,
            max_tokens=max_tokens,
            sent=self._asked,
            facts=self._declared(),
            clearing=clearing,
            binding=binding,
        )
        betas = [ToolResultClearing.BETA] if clearing is not None else []
        if "block_binding" in body.get("thinking", {}):
            betas.append(ThinkingBinding.BETA)
        status, parsed, resent_after = await self._post(
            body, betas=betas, failure_attempts=self._retry.turn_failure_attempts
        )
        reply = read_reply(self.provider, self.model_name, status, parsed)
        turned: TurnRead = read_turn(status, parsed)
        price = self._price(reply, read.failure)
        if turned.stop_reason == "truncated":
            log.warning(
                "eval.providers tool turn read as truncated provider=%s model=%s provider_stop_reason=%s",
                self.provider,
                self.model_name,
                turned.provider_stop_reason or "none",
            )
        return TurnReply(
            content=turned.content,
            stop_reason=turned.stop_reason,
            provider_stop_reason=turned.provider_stop_reason,
            model=self.model_name,
            served_model=reply.served_model,
            input_tokens=reply.input_tokens,
            output_tokens=reply.output_tokens,
            reasoning_tokens=reply.reasoning_tokens,
            cache_read_tokens=turned.cache_read_tokens,
            cache_write_tokens=turned.cache_write_tokens,
            cost_usd=price.usd,
            price_source=price.source,
            pricing_failure=price.unpriced_reason,
            sent_binding=body.get("thinking", {}).get("block_binding", {}).get("prefix_mismatch_behavior"),
            input_transformations=turned.input_transformations,
            resent_after=resent_after,
            maybe_billed_sends=_dropped(resent_after),
        )

    def turn_price_ceiling(
        self, *, system: str, messages: Sequence[TurnMessage], tools: Sequence[TurnToolSpec], max_tokens: int
    ) -> TurnCeiling | None:
        """The most one tool turn can cost: its blocks and tool definitions bounded as a prompt's text, its cap as
        the output (:meth:`bound`)."""
        return self.bound(prompt_tokens=turn_prompt_token_bound(system, messages, tools), output_tokens=max_tokens)

    def unbounded_because(self) -> tuple[str, bool] | None:
        """Why a call on the model cannot be bounded before it is sent, as things stand, and whether the model is at
        fault (the catalogue was read and holds no row that prices it, so another model could be); ``None`` when it
        can be: rates from its pricer, or a catalogue row read young enough that bounds it. Reads nothing."""
        if self.rated() is not None:
            return None
        return self._fallback.unbounded_because(self.last_refresh)

    def price_ceiling_refusal(self) -> str | None:
        """Why :meth:`price_ceiling` answers no ceiling as things stand, or ``None`` when it bounds one."""
        if self._asked.max_tokens is None:
            return "the request has no output cap"
        unbounded = self.unbounded_because()
        return unbounded[0] if unbounded is not None else None

    async def refresh_prices(self) -> PriceRefresh:
        if self.rated() is not None:
            self.last_refresh = _NOTHING_READ
            return _NOTHING_READ
        read = await self._catalogue.read(timeout=self._catalogue_fetch_timeout)
        self.last_refresh = read
        self._made_read.set(
            _MadeRead(
                read,
                task=asyncio.current_task(),
                taken_at=time.monotonic(),
                max_age_s=self._catalogue.ceiling_stale_after.total_seconds(),
            )
        )
        return read

    def price_ceiling(self, *, system: str, user: str, response_format: dict[str, Any] | None = None) -> float | None:
        if self._asked.max_tokens is None:
            self._unbounded_because("the request has no output cap")
            return None
        bound = self.bound(
            prompt_tokens=prompt_token_bound(system, user, response_format), output_tokens=self._asked.max_tokens
        )
        return bound.usd if bound is not None else None

    def _unbounded_because(self, why: str) -> None:
        """No ceiling, logged at WARNING once per reason: an enforced cap holds such a call against nothing."""
        if why not in self._unbounded:
            self._unbounded = self._unbounded | {why}
            log.warning(
                "eval.providers price_ceiling cannot bound a call provider=%s model=%s: %s",
                self.provider,
                self.model_name,
                why,
            )
        return None

    async def aclose(self) -> None:
        if self._opened is not None:
            opened, self._opened = self._opened, None
            await opened.aclose()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        await self.aclose()


class Model:
    """One model, as the engine's completion client and as three helpers for a runner of your own.

    ``Model("deepseek/deepseek-v4-flash")`` goes to OpenRouter on ``OPENROUTER_API_KEY``: an id with a ``/`` is
    OpenRouter's. A bare id names its provider, ``provider="anthropic"`` (``ANTHROPIC_API_KEY``) or
    ``provider="openai"`` (``OPENAI_API_KEY``), never guessed; ``base_url=`` takes any OpenAI-compatible endpoint
    (DeepSeek direct, Gemini's compatibility endpoint, vLLM). A missing key is refused when the model is built,
    naming the variable, unless a recording will serve every call.

    Implements :class:`~threetears.evals.schema.CompletionClient` and
    :class:`~threetears.evals.schema.BoundCompletionClient`; ``generate`` is safe to call concurrently. The
    resends below are made, and nothing else is retried. A provider's refusal of a setting the request carried, which
    the provider did not bill, is answered with the closest setting the model then takes, learned for every model sharing the
    :class:`~threetears.evals.providers.Catalogue`. A call the provider declined at that moment (a 429 that is no
    spent quota, a 529 overloaded, a 503 unavailable, as a status or as the code a 200's body carries), which it also
    did not bill, is sent again after a wait, at most three attempts in all, all within one request's timeout of the
    first (``retry=``, :class:`~threetears.evals.providers.DeclinedRetry`), each resend logged at WARNING; a provider
    that asks to wait longer than the policy's longest wait is not sent it again. The answer that stands names how
    many attempts it took. A tool turn (:meth:`turn`) the provider failed with a 5xx that is no decline and no gateway
    timeout (a 500, a 502, a 520 from its edge; never a 504 or a 524, which it may still have served), or whose
    connection was never made, is sent again too, two attempts in all by default
    (``DeclinedRetry.turn_failure_attempts``), within the same bound: no completion came back, so nothing was billed,
    and the reply names what each resend followed (``TurnReply.resent_after``). A call or a turn whose first send's
    connection broke before any response began (``httpx.RemoteProtocolError``, ``ssl.SSLError``) is sent again once, after the same wait;
    one cut short while its body was read was served and is raised, never resent. The
    request changes nothing but what it bills, and the provider may have served and billed the first: a WARNING logs it,
    a turn's reply names it, and a completion names it (``Completion.resent_after``) and counts it
    (``Completion.maybe_billed_sends``), which its usage row counts in turn (``RoleUsage.maybe_billed_sends``).

    **Keys.** A model handed no ``api_key=`` reads its provider's variable (``ANTHROPIC_API_KEY``), then the
    variables ``THREETEARS_EVALS_<VARIABLE>_FALLBACKS`` names, a comma list tried in order
    (``ANTHROPIC_API_KEY_LUMENS,ANTHROPIC_API_KEY_3``).
    When the provider says a key's credit is spent (:attr:`ProviderError.credit_spent
    <threetears.evals.providers.ProviderError>`), the same request is sent again on the next key, which the refused
    call left unbilled; a spent key is never sent again in the process, by any model, and each switch is logged at
    WARNING naming the two variables, never a key. When every key is spent, the account failure is raised naming every
    variable tried. No other failure fails over. A fallback the environment does not set is refused at construction.

    **Recording.** Given ``recording=``, a file that exists is replayed, offline and free, and
    ``THREETEARS_EVALS_RECORD=1`` in the environment records it again live (started afresh by the first model built on it in the
    run). ``THREETEARS_EVALS_RECORD=missing`` replays every call the file holds and records only those it lacks, rewriting none
    (what completes a recording after a release, or your code, asks something more). A file that does
    not exist yet is recorded live. A replay serves only calls recorded under the same model and request settings,
    and refuses any other by name (:class:`~threetears.evals.testing.RecordingRefused`). **A replay serves each
    recorded call once per model, so build a model per eval:** one model shared by two evals in a process, or by one
    eval run twice, serves the second eval nothing, and its calls are refused naming the eval that took them; the
    recording is whole, so recording it again is never the remedy.

    **Spend.** A call made inside an eval's runner call, live or replayed, is added to that call's spend
    (:func:`~threetears.evals.kernel.runner_spend.note_spend`), so a runner that calls a model reports what it cost with no
    ``Answer``.

    **Tool turns.** On Anthropic, :meth:`turn` sends one turn of a tool-calling loop (the
    :class:`~threetears.evals.schema.ToolTurnClient` port) and :meth:`turn_price_ceiling` bounds it; any other route
    is refused, naming the one that works. ``turn_recording=`` records or replays them per named session
    (:meth:`turn_session`, through :class:`~threetears.evals.testing.RecordedTurns`): a file that exists is always
    replayed, whatever ``THREETEARS_EVALS_RECORD`` says, and one that does not is recorded live; a turn recording is never recorded
    again. With one set, :meth:`turn` itself refuses and names :meth:`turn_session`.

    **Pricing.** Every call, a completion and a tool turn alike, is bounded before it is sent and priced after it
    returns through one pricer, the :class:`~threetears.evals.providers.Pricer` it is handed (``pricer=``): the host's
    port. The pricer answers the rates a call is billed at (``rates_for``), from which the model computes the bound
    (:meth:`price_ceiling`, :meth:`turn_price_ceiling`), and prices the reply from its raw usage block (``price``). A
    call it answers no rates for is left to the default: OpenRouter's reported cost for an OpenRouter call, else the
    catalogue's row, as every call is without a pricer. A model handed neither a ``pricer`` nor a ``catalogue`` is
    given the default for standalone and development use, :class:`~threetears.evals.providers.AnthropicPublishedRates`:
    a direct Anthropic call is priced and bounded from Anthropic's published rates, which ship with the package, with
    no network read. A host that hands its models a catalogue (``Clients`` does) is priced from it as before; one whose
    prices are its own hands each model its pricer.

    **HTTP.** A model sends through a client it opens itself on its first live call, set up by ``transport=``,
    ``timeout=`` and ``headers=``, or through one handed in with ``http=``. :meth:`aclose` closes the one it opened
    (and with it, as ``httpx`` does, the transport it was opened on), and one handed in only with ``own_http=True``.

    :ivar model_name: The model id, which every completion is attributed to.
    :ivar provider: The provider it goes to.
    :ivar base_url: The OpenAI-compatible endpoint it was built on, or ``None`` for its provider's own.
    :ivar recording: The recording's path, or ``None``.
    :ivar pricer: The pricer it was handed, which every model derived from it keeps; ``None`` when it was handed none
        (it is then priced by the default, or by its catalogue: the class docstring says which).
    """

    def __init__(
        self,
        id: str,
        *,
        provider: Provider | None = None,
        api_key: str | None = None,
        base_url: str | None = None,
        max_tokens: int | None = None,
        effort: str | int | None = None,
        temperature: float | None = None,
        recording: str | os.PathLike[str] | None = None,
        turn_recording: str | os.PathLike[str] | None = None,
        catalogue: Catalogue | None = None,
        http: httpx.AsyncClient | None = None,
        own_http: bool = False,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout: float | httpx.Timeout | None = None,
        headers: Mapping[str, str] | None = None,
        catalogue_fetch_timeout: float | None = None,
        retry: DeclinedRetry | None = None,
        pricer: Pricer | None = None,
    ) -> None:
        """Build the client; nothing is sent until the first call.

        :param id: The model id: ``vendor/model`` for OpenRouter, the provider's own id otherwise.
        :param provider: ``"openrouter"``, ``"anthropic"`` or ``"openai"``; required for a bare id with no ``base_url``.
        :param api_key: The key, or ``None`` to read the provider's variable and the fallback keys
            ``THREETEARS_EVALS_<VARIABLE>_FALLBACKS`` names (the class docstring's **Keys**). A key passed here never fails over:
            which key a call spends is then the host's choice.
        :param base_url: An OpenAI-compatible endpoint's root (``https://api.deepseek.com/v1``), or ``None``.
        :param max_tokens: The output cap, reasoning included; ``None`` sends :data:`DEFAULT_MAX_TOKENS`. Above the
            model's own cap (as the catalogue or a refusal says), that cap.
        :param effort: Reasoning, as an effort word (``none`` to ``max``) or a token budget, sent as the family takes
            it: Anthropic's ``output_config.effort`` over adaptive thinking or a thinking budget
            (``thinking.budget_tokens``), OpenAI's ``reasoning_effort``, OpenRouter's ``reasoning.effort`` or
            ``reasoning.max_tokens``. A budget where only words are taken (OpenAI's chat completions, a model
            that refused a budget) goes as the word its share of ``max_tokens`` maps to, and the completion's
            ``sent_settings.unsent_reasoning_max_tokens`` names it. ``None`` sends none.
        :param temperature: The sampling temperature, or ``None`` for the model's own. Never sent to a Claude 5.5
            model, nor beside Anthropic thinking; each completion says what was sent.
        :param recording: A JSONL recording to replay, or to record into; a relative path is read beside the eval
            file being loaded (``python -m threetears.evals FILE``), else in the working directory.
        :param turn_recording: A tool-turn recording, per session (:meth:`turn_session`): replayed when the file exists,
            whatever ``THREETEARS_EVALS_RECORD`` says, else recorded live; read where ``recording`` is. Anthropic only. A model replaying
            one still sends its completions live, so it still needs a key unless ``recording`` replays those.
        :param catalogue: The price catalogue to share with other models, or ``None`` for one of its own.
        :param http: An ``httpx.AsyncClient`` to send through, used as it is built, or ``None`` to open one.
        :param own_http: Whether the model owns ``http``, so :meth:`aclose` closes it; ``False`` leaves it the caller's.
            Refused without ``http``.
        :param transport: The ``httpx`` transport of the client the model opens itself (HTTP/2, a proxy, a test's mock),
            or ``None`` for ``httpx``'s own. Closing the model closes it with that client, as ``httpx`` does, so
            a transport shared between models is closed by the first one closed. Refused beside ``http``.
        :param timeout: The timeout of the client the model opens itself (seconds, or an ``httpx.Timeout``); ``None``
            is 600 seconds a request, 20 to connect. Refused beside ``http``, whose own timeout holds.
        :param headers: Headers every request on the client the model opens itself carries; ``None`` for none. The
            provider's key and version headers, which each request sets, win over one of the same name. Refused
            beside ``http``, whose own headers hold.
        :param catalogue_fetch_timeout: How long this model's price-catalogue read waits, in seconds: on a fetch another
            task started (it then gives up, unpriced, while that fetch goes on for its starter), and as the timeout of
            a fetch it starts itself on a client the catalogue opens. ``None`` is
            :data:`~threetears.evals.providers.CATALOGUE_FETCH_TIMEOUT_S`. Models sharing a catalogue each keep their own.
        :param retry: How a call the provider declined (a 429 that is no spent quota, a 529, a 503) is sent again;
            ``None`` is :class:`~threetears.evals.providers.DeclinedRetry`'s defaults: three attempts, waiting the
            provider's ``retry-after`` or one then two seconds, any wait at most twenty; and two attempts of a tool
            turn the provider failed with a 5xx, or whose connection was never made.
        :param pricer: What the host pays for a call (:class:`~threetears.evals.providers.Pricer`): asked for its rates
            before every call is bounded and, when it answered them, for the call's price after it returns; a call it
            answers no rates for is bounded and priced by the default's catalogue route. ``None`` with no ``catalogue`` either is the default for
            standalone and development use, :class:`~threetears.evals.providers.AnthropicPublishedRates`; ``None``
            beside a ``catalogue`` prices every call from that catalogue, as before.
        :raises ValueError: A bare id with no provider, an unknown provider, no key for a live model (naming the
            variable), a ``THREETEARS_EVALS_<VARIABLE>_FALLBACKS`` naming a variable the environment does not set, the primary itself
            or one variable twice, ``transport``, ``timeout`` or ``headers`` beside ``http``, ``own_http`` without it,
            or a setting that is the caller's error (an effort that is neither a word nor a budget, a budget not below
            ``max_tokens``, an Anthropic budget below 1024), or a ``catalogue_fetch_timeout`` that is not above zero;
            a ``turn_recording`` on a route other than Anthropic's, beside settings a tool turn refuses (a temperature;
            a thinking budget, or ``effort='none'``, on a model whose declared facts say it takes none), or to be
            recorded by a model that replays its completions and so has no live client.
        """
        if catalogue_fetch_timeout is not None and catalogue_fetch_timeout <= 0:
            raise ValueError(f"catalogue_fetch_timeout {catalogue_fetch_timeout} is not above zero seconds")
        if http is not None and (transport is not None or timeout is not None or headers is not None):
            raise ValueError(
                "transport=, timeout= and headers= set up the client the model opens itself, and http= hands it one: "
                "set them on that client instead"
            )
        if own_http and http is None:
            raise ValueError("own_http=True says the model closes the client handed in with http=, and none was")
        self.model_name = id
        self.pricer = pricer
        #: Whether the model is priced by the default pricer, given when it is handed neither a pricer nor a catalogue.
        self._default_pricing = pricer is None and catalogue is None
        self.provider: Provider = _provider_of(id, provider, base_url)
        self.base_url = base_url
        self.recording = beside_eval_file(recording) if recording is not None else None
        self.turn_recording = beside_eval_file(turn_recording) if turn_recording is not None else None
        self._options: dict[str, Any] = {  # Any: the constructor's keyword values, for derive()
            "provider": provider,
            "api_key": api_key,
            "base_url": base_url,
            "max_tokens": max_tokens,
            "effort": effort,
            "recording": self.recording,
            "http": http,
            "transport": transport,
            "timeout": timeout,
            "headers": headers,
            "catalogue_fetch_timeout": catalogue_fetch_timeout,
            "retry": retry,
            "pricer": pricer,
        }
        #: The client handed in that :meth:`aclose` closes, live or replaying: ``http`` when the model owns it.
        self._owned_http = http if own_http else None
        asked = _asked(self.provider, max_tokens, effort, temperature)
        #: What every request asks beside its text, for whoever records what a call was made with.
        self.asked: Final[dict[str, Any]] = {  # Any: a JSON object
            "model": [self.provider, id, None if base_url is None else _address(base_url)],
            "settings": {
                "max_tokens": asked.max_tokens,
                "effort": effort,
                "temperature": temperature,
            },
        }
        self._settings = ClientRequestSettings(
            max_tokens=asked.max_tokens or DEFAULT_MAX_TOKENS,
            reasoning_effort=asked.reasoning_effort,
            reasoning_max_tokens=asked.reasoning_max_tokens,
        )
        rerecording = rerecording_asked()
        held = self.recording is not None and self.recording.exists() and not rerecording
        #: Over a file that is there: its calls replayed, and only those it lacks sent and appended.
        completing = held and recording_missing()
        replaying = held and not completing
        self._client: _Live | RecordedCompletions
        self._live: _Live | None = None
        self._last_price_refresh: PriceRefresh | None = None
        self._turns: RecordedTurns | None = None
        #: Whether the tool turns replay a recording: offline, free, and priced by nothing.
        self._turns_replay = False
        if self.turn_recording is not None:
            self._refuse_turns_off_anthropic()
            known = _known_facts(self.provider, endpoint_provider(self.provider, base_url), id, catalogue)
            if (refused := turn_settings_refusal(known, id, asked)) is not None:
                raise ValueError(refused)
            # A turn recording that exists is only ever replayed, whatever THREETEARS_EVALS_RECORD says: it is never recorded again.
            if self.turn_recording.exists():
                self._turns = RecordedTurns.replay(self.turn_recording)
                self._turns_replay = True
            elif replaying:
                raise ValueError(
                    f"turn_recording {self.turn_recording} is recorded live, and this model replays its completions "
                    f"from {self.recording} with no live client: record the turns with a model that sends live"
                )
        if replaying:
            assert self.recording is not None
            replay = RecordedCompletions.replay(self.recording, settings=self._settings, temperature=asked.temperature)
            # A recording holds one model's calls, so one of another model's is no answer for this one.
            if replay.model_name != id:
                raise RecordingRefused(
                    self.recording,
                    f"it holds calls of model {replay.model_name!r}, and this client is {id!r}",
                    f"record {id!r} into a file of its own",
                )
            self._client = replay
            return
        variable = KEY_VARIABLES[self.provider]
        keys = _KeyChain((("api_key=", api_key),)) if api_key else _keys_from_environment(variable)
        if keys is None:
            # Each says how to run with no key too: a recording made once with one replays offline after.
            where = (
                f"; or record {self.recording} once with it set"
                if self.recording is not None
                else f'; or pass recording="recordings/{id.rsplit("/", 1)[-1]}.jsonl" and run once with it set, and '
                "every run after replays that file with no key"
            )
            raise ValueError(f"no key for {self.provider}: pass api_key= or set {variable}{where}")
        live = _Live(
            id,
            self.provider,
            keys=keys,
            base_url=base_url,
            asked=asked,
            catalogue=catalogue if catalogue is not None else Catalogue(),
            http=http,
            transport=transport,
            timeout=timeout,
            headers=headers,
            catalogue_fetch_timeout=catalogue_fetch_timeout,
            retry=retry if retry is not None else DeclinedRetry(),
            pricer=pricer if pricer is not None or catalogue is not None else AnthropicPublishedRates(),
        )
        self._live = live
        if self.turn_recording is not None and self._turns is None:
            self._turns = RecordedTurns.record(live, self.turn_recording)
        if self.recording is None:
            self._client = live
            return
        if completing:
            self._client = RecordedCompletions.record_missing(
                live, self.recording, settings=self._settings, temperature=asked.temperature
            )
            return

        # The run's start is read whenever this run records, before the file is looked at: a file this run goes on to
        # write is then never older than it, however much later another model is built on the same file.
        started = _run_started_at() if rerecording else None
        stale = started is not None and self.recording.exists() and self.recording.stat().st_mtime < started
        self._client = RecordedCompletions.record(
            live, self.recording, settings=self._settings, replace=stale, temperature=asked.temperature
        )

    def derive(self, id: str | None = None, *, temperature: float | None, catalogue: Catalogue | None = None) -> Model:
        """This model's settings for another model id or temperature: how :class:`Clients` builds a role's client.

        The new model sends through this one's client but never owns it: closing it leaves the client open. That is
        the ``http`` client this one was handed, which its owner closes, or the one this one opens for itself (on its
        ``transport``, ``timeout`` and ``headers``), which only this one's :meth:`aclose` closes, so closing every
        derived model leaves this one on an open transport.

        :param id: The model id, or ``None`` for this one.
        :param temperature: The temperature, or ``None`` for the model's own.
        :param catalogue: The catalogue to share, or ``None`` for one of its own.
        :return: A new model, built as this one was in every other setting but ``turn_recording``, which stays this
            model's: a derived model serves a role's completions.
        """
        options = dict(self._options)
        if self._live is not None and options["http"] is None:
            options.update(http=self._live.http_client(), transport=None, timeout=None, headers=None)
        return Model(id or self.model_name, temperature=temperature, catalogue=catalogue, **options)

    async def generate(
        self, *, system: str, user: str, response_format: dict[str, Any] | None = None
    ) -> CompletionResult:  # Any: a JSON directive
        """Send a prompt pair, or serve it from the recording: the completion port's one call.

        :param system: The system message; an empty one is not sent.
        :param user: The user message.
        :param response_format: ``None``, a ``json_object`` directive, or a strict ``json_schema`` one, which goes as
            each provider enforces it (and as JSON mode, or no format on Anthropic, where it cannot be).
        :return: The completion: a :class:`Completion` live, a replayed one from a recording.
        :raises ProviderError: The provider refused or failed the request (a refused setting is resent first).
        :raises httpx.HTTPError: The request could not be sent, or timed out.
        :raises ValueError: ``response_format`` is not a directive the client sends.
        :raises RecordingRefused: The recording holds no answer for the call.
        """
        try:
            completion = await self._client.generate(system=system, user=user, response_format=response_format)
        except RecordingRefused as refused:
            # Sent, paid for, and then refused by the recording: still what the runner's call spent.
            if refused.paid is not None:
                note_spend(refused.paid)
            raise
        # Inside an eval's runner call, what the call spent is the runner's, reported with no Answer.
        note_spend(completion)
        return completion

    async def text(self, user: str, *, system: str | None = None) -> str:
        """The reply to ``user``, as text.

        :param user: The user message.
        :param system: A system message, or ``None``.
        :return: The reply's text.
        :raises ValueError: The reply did not finish (cut short, filtered, or an error), named with its stop reason.
        """
        return _finished(await self.generate(system=system or "", user=user)).content

    async def json[T: BaseModel](self, user: str, schema: type[T], *, system: str | None = None) -> T:
        """The reply to ``user`` as ``schema``, sent as a strict ``json_schema`` and validated on return.

        :param user: The user message.
        :param schema: The pydantic model the reply must be.
        :param system: A system message, or ``None``.
        :return: The validated reply.
        :raises ValueError: The reply did not finish, named with its stop reason.
        :raises pydantic.ValidationError: The reply is not a ``schema``: pydantic's message says why. Never a default.
        """
        directive = strict_response_format(schema.__name__, schema.model_json_schema())
        completion = await self.generate(system=system or "", user=user, response_format=directive)
        return schema.model_validate_json(_finished(completion).content)

    def prompt[T: BaseModel](
        self, template: str, schema: type[T] | None = None, *, system: str | None = None
    ) -> Callable[[Mapping[str, Any]], Awaitable[str | T]]:  # Any: a case's values
        """A runner: ``template`` filled from each case, answered as text or as ``schema``.

        ``{field}`` is the case's ``field``; ``{{`` and ``}}`` are literal braces. A field the case lacks is refused
        by name when the runner is called, and a placeholder that is not a plain name when the template is read.

        :param template: The user message, with ``{field}`` placeholders.
        :param schema: The pydantic model each answer must be, or ``None`` for text.
        :param system: A system message, or ``None``.
        :return: ``async (case) -> answer``, whose docstring is the template's first line, and whose ``asked`` is
            everything it sends beside the case, as JSON: the template, the system message, the schema, and the
            model's own ``asked``. An eval records it with each run, so an edit to any of it is never read as the
            version that ran before.
        :raises ValueError: A placeholder that is not a plain name (``{0}``, ``{a.b}``, ``{a!r}``), or an unbalanced
            brace.
        """
        fields: list[str] = []
        for _, name, spec, conversion in string.Formatter().parse(template):
            if name is None:
                continue
            if not name.isidentifier() or spec or conversion:
                raise ValueError(f"the prompt's placeholder {{{name}}} is not a plain field name like {{email}}")
            fields.append(name)

        async def run(case: Mapping[str, Any]) -> str | T:  # Any: a case's values
            if missing := [name for name in fields if name not in case]:
                has = ", ".join(map(str, case))
                raise KeyError(f"the prompt names {', '.join(missing)}, which the case lacks (it has {has})")
            user = template.format_map({name: case[name] for name in fields})
            if schema is None:
                return await self.text(user, system=system)
            return await self.json(user, schema, system=system)

        run.__doc__ = next((line.strip() for line in template.splitlines() if line.strip()), None)
        run.__dict__["asked"] = {
            "template": template,
            "system": system or "",
            "schema": None if schema is None else [schema.__name__, schema.model_json_schema()],
            **self.asked,
        }
        return run

    async def turn(
        self,
        *,
        system: str,
        messages: Sequence[TurnMessage],
        tools: Sequence[TurnToolSpec],
        max_tokens: int,
        clearing: ToolResultClearing | None = None,
        binding: ThinkingBinding | None = None,
    ) -> TurnReply:
        """Send one turn of a tool-calling loop to Anthropic's Messages API, live.

        The request carries the tool definitions, the conversation's blocks as each message holds them (a thinking
        block exactly as its reply carried it), and three ``cache_control`` breakpoints: the system prompt, the last
        tool and the last message. Thinking and the effort word are the model's own (``effort=``); a tool turn sends
        no temperature. A call the provider declined is sent again as :meth:`generate`'s is; no setting is negotiated.
        The reply is priced as a completion is, ``None`` when unpriced, never ``0``.

        :param system: The system prompt; an empty one is not sent.
        :param messages: The conversation, oldest first.
        :param tools: The tools the model may call.
        :param max_tokens: The turn's output cap, thinking included.
        :param clearing: Old tool results the provider clears itself past its trigger (server-side context editing,
            sent as ``context_management`` with the ``context-management-2025-06-27`` beta); ``None`` clears nothing.
        :param binding: The check the provider runs on the thinking blocks the conversation replays, sent as
            ``thinking.block_binding`` with the ``thinking-binding-controls-2026-08-01`` beta where the turn sends
            thinking; ``None`` asks for none. With ``error``, a history changed under a replayed thinking block is
            the provider's 400, a :class:`ProviderError`.
        :return: The model's reply.
        :raises ValueError: A route other than Anthropic's, naming the one that works; a model with a
            ``turn_recording``, whose turns go through :meth:`turn_session`; settings a tool turn refuses (a
            temperature; a thinking budget, or ``effort='none'``, on a model whose declared facts say it takes none: a
            model the facts do not cover is sent them, and the provider's refusal comes back as a ``ProviderError``);
            a model that replays its completions and sends nothing live; or a turn the wire refuses (no messages, a
            cap not above a thinking budget).
        :raises ProviderError: The provider refused or failed the turn.
        :raises httpx.HTTPError: The request could not be sent, or timed out.
        """
        return await self._turn_client().turn(
            system=system, messages=messages, tools=tools, max_tokens=max_tokens, clearing=clearing, binding=binding
        )

    def turn_price_ceiling(
        self, *, system: str, messages: Sequence[TurnMessage], tools: Sequence[TurnToolSpec], max_tokens: int
    ) -> TurnCeiling | None:
        """The most one :meth:`turn` with this conversation can cost, or ``None`` when the client cannot say.

        Bounded as :meth:`price_ceiling` bounds a completion: every block and tool definition's JSON as the prompt's
        text (:func:`~threetears.evals.kernel.capped_completion.turn_prompt_token_bound`), and ``max_tokens`` as the
        output, from the rates the model's pricer answers, else the catalogue's row. A bound on rates the pricer does
        not guarantee is an estimate (:attr:`TurnCeiling.estimate <threetears.evals.schema.TurnCeiling.estimate>`).
        ``None``, never a lower figure, for a model neither prices, and for a catalogue not yet loaded
        (:meth:`turn_pricing_refusal` says which before a loop starts).

        :param system: The system prompt the turn would send.
        :param messages: The conversation it would send.
        :param tools: The tools it would send.
        :param max_tokens: Its output cap.
        :return: The ceiling, or ``None``.
        :raises ValueError: As :meth:`turn` refuses the model.
        """
        return self._turn_client().turn_price_ceiling(
            system=system, messages=messages, tools=tools, max_tokens=max_tokens
        )

    async def turn_pricing_refusal(self) -> str | None:
        """Why a tool turn on this model could not be bounded before it is sent, or ``None`` when every one can be.

        A loop asks it before it starts, so a run whose turns its budget could not admit is refused before it spends
        anything rather than stopped after. It brings the prices up to date first (:meth:`refresh_prices`: nothing is
        read for a model its pricer prices; the catalogue is, otherwise), then answers ``None`` when the pricer's
        rates or a catalogue row bound a turn, and for a model whose turns replay a recording, which costs nothing.

        The refusal names what prices the model and what failed: the default pricer's rates not listing it (and only
        then the shipped rates' remedy), the host's pricer answering no rates for it, or the catalogue a call falls to
        not read, too old, or holding no row for it.

        :return: ``None``, or the pricing refusal, naming the model, why, and what to do.
        :raises ValueError: As :meth:`turn` refuses the model (a route other than Anthropic's, settings a tool turn
            refuses, completions replayed with no live client): that is no pricing refusal, so it is not returned as one.
        """
        if self._turns_replay:
            return None
        live = self._turn_client(session=True)
        await live.refresh_prices()
        unbounded = live.unbounded_because()
        if unbounded is None:
            return None
        why, model_at_fault = unbounded
        lead = f"no turn on {self.model_name!r} can be bounded before it is sent"
        own = "hand the model a pricer with the host's own rates (Model(..., pricer=...))"
        if self._default_pricing:
            return (
                f"{lead}: the default pricer answers no rates for it, and the price catalogue it leaves the call to "
                f"cannot bound it ({why}). {AnthropicPublishedRates().unlisted(self.model_name)}"
            )
        if self.pricer is not None:
            return (
                f"{lead}: the pricer it was handed answers no rates for it, and the price catalogue it leaves the call "
                f"to cannot bound it ({why}): have the host's pricer answer rates for {self.model_name!r}"
            )
        remedy = (
            f"use a model the catalogue prices, or {own}"
            if model_at_fault
            else f"the model is not at fault, so naming another will not help: retry once the catalogue reads, or {own}"
        )
        return f"{lead}: it is priced by the price catalogue it was handed, which cannot bound it ({why}); {remedy}"

    def turn_session(self, name: str, *, snapshot: str) -> ToolTurnClient:
        """The client one named session of tool turns goes through: this model, or its ``turn_recording``'s session.

        With no ``turn_recording`` the session is the model itself, live. With one, it is the recording's session of
        that name (:meth:`RecordedTurns.turn_session <threetears.evals.testing.RecordedTurns.turn_session>`):
        replayed, or sent live and recorded, the snapshot id held in each reply as ``{snapshot}`` and each price
        ceiling it answers kept for its turn.

        :param name: The session's name (``analyst``, ``editor-1``).
        :param snapshot: The snapshot the session reads.
        :return: The session's client.
        :raises ValueError: As :meth:`turn` refuses the model, or an empty name or snapshot id.
        """
        if self._turns is not None:
            return self._turns.turn_session(name, snapshot=snapshot)
        self._turn_client()
        return self

    def _refuse_turns_off_anthropic(self) -> None:
        if self.provider != "anthropic":
            raise ValueError(
                f"tool turns go to Anthropic's Messages API alone, and {self.model_name!r} goes to {self.provider}: "
                "build Model('<claude model id>', provider='anthropic', api_key=<the key the host holds for it>)"
            )

    def _turn_client(self, *, session: bool = False) -> _Live:
        """The live client a tool turn goes through, or the refusal naming why this model sends none; ``session``
        allows a model whose turns are recorded, which sends them through a named session."""
        self._refuse_turns_off_anthropic()
        if self._turns is not None and not session:
            raise ValueError(
                f"this model records or replays its tool turns in {self.turn_recording}, so a turn goes through a "
                "named session: send it through model.turn_session(name, snapshot=...)"
            )
        if self._live is None:
            raise ValueError(
                f"this model replays its completions from {self.recording} and sends nothing live, so it sends no "
                "tool turns: build it with a key, and replay turns from a turn_recording"
            )
        if (refused := self._live.turn_refusal()) is not None:
            raise ValueError(refused)
        return self._live

    def price_ceiling(self, *, system: str, user: str, response_format: dict[str, Any] | None = None) -> float | None:
        """The most one :meth:`generate` with this prompt pair can cost, or ``None`` when the client cannot say.

        A bound on the prompt (one token per UTF-8 byte of each text, as written or after NFKC normalisation,
        whichever is more, and an allowance for framing) and the output cap, priced by every price the catalogue row
        lists (:meth:`Catalogue.ceiling`): the highest rate a prompt or output token can bill at, a per-request fee, a
        long-context tier the prompt bound reaches. ``None``, never a lower figure, until the catalogue is loaded
        (await :meth:`Catalogue.load` on the one handed in, or :meth:`Clients.load_prices`), once its rows are
        ``Catalogue.ceiling_stale_after`` old, for a model it does not price, and for a row listing a price the client
        cannot bound; each reason is logged at WARNING once. The engine awaits :meth:`refresh_prices` before it prices
        a call, so rows go that old only when a refresh failed, not because the model sat idle. ``0.0`` while
        replaying.

        :param system: The system message the call would send.
        :param user: The user message the call would send.
        :param response_format: The directive the call would send, or ``None``.
        :return: The ceiling in dollars, or ``None``.
        """
        return self._client.price_ceiling(system=system, user=user, response_format=response_format)

    def price_ceiling_refusal(self) -> str | None:
        """Why :meth:`price_ceiling` answers no ceiling as things stand, or ``None`` when it bounds a call. Reads nothing.

        What a launch quotes when it refuses an arm under a cost cap whose call this model cannot price: the catalogue
        not read (or its first read failing), its rows too old after a failed refresh, no row that prices the model,
        a price the client cannot bound, or a request with no output cap. ``None`` while replaying, which costs
        nothing. Await :meth:`refresh_prices` first, as the engine does, so it answers from the read the ceiling
        would be priced from.

        :return: The reason, or ``None``.
        """
        if self._live is None:
            return None
        return self._live.price_ceiling_refusal()

    def ceiling_is_estimate(self) -> bool:
        """Whether this model's price ceilings are estimates: bounds on rates its pricer does not guarantee.

        :meth:`price_ceiling` answers dollars alone, as the completion port has it, so this says what kind of bound
        they are. A run's cap is then checked against estimates
        (:attr:`CallCeiling.estimate <threetears.evals.run.CallCeiling.estimate>`), which its summary says. A host
        wrapping a model forwards it beside ``price_ceiling``, or its runs read as checked against guaranteed rates.
        Only rates a pricer guarantees are no estimate: Anthropic's published rates for a direct call
        (:class:`~threetears.evals.providers.AnthropicPublishedRates`) and a host's ``guaranteed=True``. A bound from
        OpenRouter's catalogue row is one, since OpenRouter may route a call to an endpoint priced otherwise and a
        bring-your-own-key upstream bills at its own rates. ``False`` for a replay, which costs nothing.

        :return: Whether the bound is an estimate.
        """
        return self._live.ceiling_is_estimate() if self._live is not None else False

    @property
    def served_over_changed_prompts(self) -> int:
        """How many calls this model's replay served by their inputs over a prompt that has changed since they were
        recorded (:attr:`RecordedCompletions.served_over_changed_prompts
        <threetears.evals.testing.RecordedCompletions.served_over_changed_prompts>`): answers about a page as it was
        then. ``0`` for a model that sends live or records.

        :return: The count so far.
        """
        if isinstance(self._client, RecordedCompletions):
            return self._client.served_over_changed_prompts
        return 0

    @property
    def last_price_refresh(self) -> PriceRefresh | None:
        """What the last :meth:`refresh_prices` found, or ``None`` before the first; a call's own read leaves it."""
        return self._last_price_refresh

    async def refresh_prices(self) -> PriceRefresh:
        """Read the catalogue, or refresh rows past ``refresh_after``, as a live call does before it is sent.

        What the engine awaits before it prices a call
        (:func:`~threetears.evals.kernel.capped_completion.refresh_prices`), so a model idle past
        ``Catalogue.ceiling_stale_after`` is priced from fresh rows rather than refused. Loads made together share one
        fetch. The read belongs to the task that awaited this: its :meth:`price_ceiling` and its next :meth:`generate`
        price from it, and that call consumes it, so one request reads the catalogue once and a read that failed is not
        tried again by the call it was made for. A call from any other task, a child that inherited the context
        included, reads for itself, as does any call once the read is older than ``Catalogue.ceiling_stale_after``.
        Never raises: a first read that fails leaves :meth:`price_ceiling` ``None`` and the call unpriced, and a refresh
        that fails keeps the rows, stale, as a live call does; either is logged. Free while replaying, and for a
        model its pricer prices, which reads nothing.

        :return: What the read found (:class:`~threetears.evals.providers.PriceRefresh`), also kept as
            :attr:`last_price_refresh`: whether it fetched the rows anew, when the rows held were fetched, and why the
            prices are not current. While replaying, nothing read and no failure.
        """
        await self._client.refresh_prices()  # recording, the recorder forwards it to the live client
        read = _NOTHING_READ if self._live is None else self._live.last_refresh
        assert read is not None, "a live client's refresh_prices records what it read"
        self._last_price_refresh = read
        return read

    async def aclose(self) -> None:
        """Close the HTTP client the model opened, and the one handed in when ``own_http=True``; either only once."""
        owned, self._owned_http = self._owned_http, None
        try:
            await self._client.aclose()
        finally:
            if owned is not None:
                await owned.aclose()

    async def __aenter__(self) -> Self:
        """Enter a scope that closes the model on exit."""
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        """Close the model, whether or not the body raised."""
        await self.aclose()


def _finished(completion: CompletionResult) -> CompletionResult:
    """``completion`` when it finished; else refused naming why it stopped."""
    if completion.stop_reason != "end_turn":
        raw = getattr(completion, "provider_stop_reason", None)
        said = f" ({raw})" if raw else ""
        raise ValueError(f"the reply did not finish: it stopped at {completion.stop_reason}{said}")
    return completion


class _Lease:
    """A role's client as the engine is handed it: the factory's model, with an ``aclose`` that releases nothing."""

    def __init__(self, model: Model) -> None:
        self._model = model
        self.model_name = model.model_name

    async def generate(
        self, *, system: str, user: str, response_format: dict[str, Any] | None = None
    ) -> CompletionResult:  # Any: a JSON directive
        return await self._model.generate(system=system, user=user, response_format=response_format)

    def price_ceiling(self, *, system: str, user: str, response_format: dict[str, Any] | None = None) -> float | None:
        return self._model.price_ceiling(system=system, user=user, response_format=response_format)

    def ceiling_is_estimate(self) -> bool:
        return self._model.ceiling_is_estimate()

    def price_ceiling_refusal(self) -> str | None:
        return self._model.price_ceiling_refusal()

    async def refresh_prices(self) -> PriceRefresh:
        return await self._model.refresh_prices()

    async def turn_pricing_refusal(self) -> str | None:
        """The model's own answer (:meth:`Model.turn_pricing_refusal`): the ``analyst`` role writes a report in turns."""
        return await self._model.turn_pricing_refusal()

    def turn_session(self, name: str, *, snapshot: str) -> ToolTurnClient:
        """The model's own session client (:meth:`Model.turn_session`), for the ``analyst`` role's report writer."""
        return self._model.turn_session(name, snapshot=snapshot)

    async def aclose(self) -> None:
        """Release nothing: the factory closes its models in :meth:`Clients.aclose`."""

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        """Leave the scope; the factory's model stays open."""


class Clients:
    """A host's role factory (``EvalHost.clients``): one :class:`Model` per role, model id and temperature.

    ``Clients(default="deepseek/deepseek-v4-flash", judge="google/gemini-3.5-flash-lite")``. Each role is a model id
    or a :class:`Model` whose settings that role's models are built with; a role not named takes ``default``. Every
    model shares one :class:`~threetears.evals.providers.Catalogue`, so the catalogue is fetched once and a refusal
    one model met is known to all. A ``judge`` or ``simulator`` given as a model id is asked as the run records it
    asked (:data:`~threetears.evals.run.JUDGE_REQUEST_SETTINGS`,
    :data:`~threetears.evals.run.SIMULATOR_REQUEST_SETTINGS`): its output cap and its reasoning, the judge's budget
    sent as a budget wherever the provider takes one.

    The engine closes what it is handed after each unit of work; that releases nothing here, and :meth:`aclose`
    closes every model once, at shutdown, and then the ``http`` client when the factory owns it (``own_http=True``).
    A role given as a :class:`Model` stays the caller's: the models built from it send through its client, the
    ``http`` one it was handed or the one it opens on its ``transport``, without closing it (:meth:`Model.derive`),
    so the caller's model works after :meth:`aclose`. Await :meth:`load_prices` at boot so every price ceiling can
    answer.
    """

    def __init__(
        self,
        default: str | Model | None = None,
        *,
        catalogue: Catalogue | None = None,
        http: httpx.AsyncClient | None = None,
        own_http: bool = False,
        **roles: str | Model,
    ) -> None:
        """Hold the configuration; nothing is built and no key is read until a role is asked for.

        :param default: The model a role named nowhere else gets, or ``None``.
        :param catalogue: The catalogue every model shares, or ``None`` for one of the factory's own.
        :param http: The ``httpx.AsyncClient`` every model given by id sends through, never closing it, or ``None``
            for each to open its own.
        :param own_http: Whether the factory owns ``http``, so :meth:`aclose` closes it after every model; ``False``
            leaves it the caller's. Refused without ``http``.
        :param **roles: Role (``judge``, ``simulator``, ``analysis``, ``variation``, ``proposer``) -> its model.
        :raises ValueError: A keyword that is not one of the engine's roles, or ``own_http`` without ``http``.
        """
        if own_http and http is None:
            raise ValueError("own_http=True says the factory closes the client handed in with http=, and none was")
        if unknown := sorted(set(roles) - _ROLES):
            roles_text = ", ".join(sorted(_ROLES))
            raise ValueError(f"{unknown[0]!r} is not a role the engine asks a client for ({roles_text})")
        self._default = default
        self._roles = dict(roles)
        self.catalogue = catalogue if catalogue is not None else Catalogue()
        self._http = http
        self._owned_http = http if own_http else None
        # One model per (role, model, temperature) a run asks for (a handful), so a frozen map rebuilt whole.
        self._models: Mapping[tuple[str, str, float | None], Model] = MappingProxyType({})

    def __call__(
        self, role: CompletionRole, model: str | None, *, temperature: float | None = None
    ) -> BoundCompletionClient:
        """A client for ``role`` bound to ``model``, built on first use and kept.

        :param role: The role it serves.
        :param model: The model id, or ``None`` for the role's own.
        :param temperature: The temperature, or ``None`` for the model's own.
        :return: A lease on the factory's model; closing it releases nothing.
        :raises ValueError: No model was named and the role has none, or the model cannot be built (no key, no
            provider).
        """
        template = self._roles.get(role, self._default)
        named = template.model_name if isinstance(template, Model) else template
        chosen = model if model is not None else named
        if chosen is None:
            raise ValueError(f"the engine named no model for {role!r}, and Clients has none for it nor a default")
        key = (role, chosen, temperature)
        built = self._models.get(key)
        if built is None:
            if isinstance(template, Model):
                built = template.derive(chosen, temperature=temperature, catalogue=self.catalogue)
            else:
                asked = _ASKED.get(role)
                effort = None if asked is None else (asked.reasoning_effort or asked.reasoning_max_tokens)
                cap = None if asked is None else asked.max_tokens
                built = Model(
                    chosen,
                    max_tokens=cap,
                    effort=effort,
                    temperature=temperature,
                    catalogue=self.catalogue,
                    http=self._http,
                )
            self._models = MappingProxyType({**self._models, key: built})
        return _Lease(built)

    async def refresh_prices(self) -> PriceRefresh:
        """Read the one catalogue every model shares, once, or refresh rows past ``refresh_after``: one outcome for
        every role, since each prices from the same rows. Never raises; a first read that fails is logged.

        :return: What the read found (:class:`~threetears.evals.providers.PriceRefresh`).
        """
        return await self.catalogue.read()

    async def load_prices(self) -> dict[str, str]:
        """Read the catalogue, so every model's price ceiling can answer: the boot step.

        A role given as a :class:`Model` handed a pricer that answers rates for it is priced by them (the models built
        from it keep the pricer), and needs no row.

        :return: Model id -> why it is unpriced, for each model named in the factory the catalogue cannot price; empty
            when every one is priced.
        """
        named = {
            template if isinstance(template, str) else template.model_name: template
            for template in (self._default, *self._roles.values())
            if template is not None
            and not (
                isinstance(template, Model)
                and template.pricer is not None
                and template.pricer.rates_for(template.model_name, provider=template.provider) is not None
            )
        }
        if not named:
            return {}
        read = await self.catalogue.read()
        if not self.catalogue.loaded:
            return dict.fromkeys(sorted(named), read.failure or "the price catalogue has not been read")
        unpriced: dict[str, str] = {}
        for model_id, template in sorted(named.items()):
            provider = template.provider if isinstance(template, Model) else ("openrouter" if "/" in model_id else None)
            if provider == "openrouter":
                matched: str | None = model_id
            else:
                matched = self.catalogue.match(model_id, vendor=provider)
            if matched is None or self.catalogue.rates(matched) is None:
                unpriced[model_id] = f"no single priced row of OpenRouter's catalogue matches {model_id!r}"
        return unpriced

    async def model_listing(self, model: str, *, role: CompletionRole | None = None) -> ModelListing | None:
        """Whether the provider a call to ``model`` goes to still lists it, read now: the engine's served-model check.

        A launch asks this of every model an arm names before the arm is priced, and refuses an arm whose model the
        provider no longer lists. OpenRouter's list is the price catalogue every model here shares, so the read is
        the one a price ceiling needs and one catalogue read serves both: rows younger than ``refresh_after`` are
        kept, older ones are fetched again. A list that cannot be read now, or whose refresh failed so the rows held
        are stale, answers ``listed=None`` saying why, and the launch goes ahead saying the check was skipped.

        The provider is the one the factory builds ``model`` on in ``role``: the role's own (a role given as a
        :class:`Model` keeps its provider), else OpenRouter for a ``vendor/model`` id. Only OpenRouter's list is read
        here, so a model going to Anthropic or OpenAI directly, or to an OpenAI-compatible ``base_url``, answers
        ``None``: there is no list to check it against. ``role=None`` is a model the host calls through its own route
        (a subject's candidate): this factory does not build it, so it does not know where it goes and answers
        ``None``, which the launch reports as a check skipped. A host whose own route is one this factory reads a list
        of says so by answering for ``role=None`` in a factory of its own.

        :param model: The model id, as the launch names it.
        :param role: The engine role the model serves, or ``None`` for a candidate the host calls itself.
        :return: The listing, or ``None`` when the factory reads no list for the model in that role.
        """
        if role is None:
            return None
        if "/" not in model:
            return None
        # A vendor/model id goes to the router whose list the catalogue is, as Model builds it; a role's Model built
        # on another provider or a base_url derives every model of that role there, where no list is read.
        routed = _provider_of(model, None, None)
        template = self._roles.get(role, self._default)
        if isinstance(template, Model) and (template.base_url is not None or template.provider != routed):
            return None
        read = await self.catalogue.read()
        listed = self.catalogue.lists(model)
        if listed is None:
            return ModelListing(
                provider=routed,
                listed=None,
                detail=read.failure or "the provider's model list (the price catalogue) has not been read",
            )
        fetched = self.catalogue.fetched_at
        when = fetched.isoformat(timespec="seconds") if fetched is not None else "an unknown time"
        if self.catalogue.stale_since is not None:
            return ModelListing(
                provider=routed,
                listed=None,
                detail=(
                    f"the provider's model list held was read at {when} and reading it again failed "
                    f"({self.catalogue.refresh_failure or 'no reason given'}), so it is not current"
                ),
            )
        return ModelListing(provider=routed, listed=listed, detail=f"the provider's model list, read at {when}")

    async def aclose(self) -> None:
        """Close every model the factory built, and forget them, then the ``http`` client it owns; a failure to close
        one is raised once all are tried.

        :raises ExceptionGroup: One or more models, or the client, failed to close.
        """
        models, self._models = list(self._models.values()), MappingProxyType({})
        owned, self._owned_http = self._owned_http, None
        failures: list[Exception] = []
        for model in models:
            try:
                await model.aclose()
            except Exception as failure:  # collected, and raised below once every other model is closed
                contain(
                    failure, log=log, what="a model failed to close; collected and raised once every other is closed"
                )
                failures.append(failure)
        if owned is not None:
            try:
                await owned.aclose()
            except Exception as failure:  # collected with the models' and raised below
                contain(failure, log=log, what="the owned http client failed to close; collected and raised below")
                failures.append(failure)
        if failures:
            closed = f"{len(models)} models" + (" and the http client" if owned is not None else "")
            raise ExceptionGroup(f"{len(failures)} of {closed} failed to close", failures)
