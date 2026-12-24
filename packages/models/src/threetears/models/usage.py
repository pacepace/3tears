"""Per-run usage totals, and adding callbacks to a factory-built model.

:class:`~threetears.models.UsageTracker` records one row per LLM call. Metering a TURN -- a chat turn
that calls the model several times, a capture pass, a continuity check -- needs the total of the calls
it made, and both multi-tenant consumers hand-rolled that accumulator. :class:`UsageAccumulator` is it.

``create_chat_model`` returns a ``RunnableBinding`` (the model with its tracker and breaker callbacks
bound), where ``model_copy(update={"callbacks": ...})`` silently does nothing. :func:`attach_callbacks`
adds handlers to it (or to a bare model) and keeps the ones already bound.
"""

from __future__ import annotations

import threading
from collections.abc import Mapping
from decimal import Decimal
from types import MappingProxyType, SimpleNamespace
from typing import Any, cast
from uuid import UUID

from langchain_core.callbacks import BaseCallbackHandler, BaseCallbackManager
from langchain_core.language_models import BaseChatModel
from langchain_core.outputs import LLMResult
from langchain_core.runnables import RunnableBinding

from threetears.observe import get_logger

from threetears.models.capabilities import get_capabilities
from threetears.models.pricing import TokenRates, cost_of_usage
from threetears.models.tracking import TokenSource, extract_usage

__all__ = ["UsageAccumulator", "attach_callbacks"]

_logger = get_logger(__name__)

#: the run-metadata key ``create_chat_model`` stamps on every call with the catalogue id it was built for, the id
#: ``get_capabilities`` knows its prices by (a provider class's own ``ls_model_name`` may be another spelling)
MODEL_ID_METADATA_KEY = "threetears_model_id"

#: the run-metadata key langchain sets from the chat model's own model field: the id for a model built elsewhere
_LANGCHAIN_MODEL_KEY = "ls_model_name"


def _model_id_of(metadata: Mapping[str, Any] | None) -> str | None:
    """the catalogue id a call's run metadata names: the factory's stamp, else langchain's model name.

    :param metadata: the run's metadata
    :ptype metadata: Mapping[str, Any] | None
    :return: the model id, ``None`` when neither key names one
    :rtype: str | None
    """
    for key in (MODEL_ID_METADATA_KEY, _LANGCHAIN_MODEL_KEY):
        value = (metadata or {}).get(key)
        if isinstance(value, str) and value:
            return value
    return None


def _rates_of(model_id: str | None) -> TokenRates | None:
    """the prices ``get_capabilities`` holds for a model, at the moment of the call.

    :param model_id: the model's catalogue id
    :ptype model_id: str | None
    :return: its rates, ``None`` without both an input and an output price
    :rtype: TokenRates | None
    """
    capabilities = get_capabilities(model_id) if model_id is not None else None
    if capabilities is None or capabilities.cost_per_input_token is None or capabilities.cost_per_output_token is None:
        return None
    return TokenRates(
        cost_per_input_token=capabilities.cost_per_input_token,
        cost_per_output_token=capabilities.cost_per_output_token,
        cost_per_cache_read_token=capabilities.cost_per_cache_read_token,
        cost_per_cache_write_token=capabilities.cost_per_cache_write_token,
        cost_per_request=capabilities.cost_per_request,
    )


def _combine(current: TokenSource | None, new: TokenSource) -> TokenSource:
    """the source of a total.

    ``"reported"`` only while every call was reported, and ``"unavailable"`` only while no call
    counted anything. any mix -- a reported call beside an estimated one, or beside one that counted
    nothing -- is ``"estimated"``: the total is not the provider's exact figure.

    :param current: the source so far (``None`` before the first call)
    :ptype current: TokenSource | None
    :param new: the next call's source
    :ptype new: TokenSource
    :return: the combined source
    :rtype: TokenSource
    """
    return new if current is None or current == new else "estimated"


class UsageAccumulator(BaseCallbackHandler):
    """totals the usage of every LLM call it hears, for metering one run.

    attach it for the run (``attach_callbacks(model, accumulator)``, or ``extra_callbacks=`` at
    ``create_chat_model``), then read the totals. runs inline, so the totals are complete the
    moment a call returns.

    Each call is priced as it ends, through :func:`~threetears.models.pricing.cost_of_usage`, so a
    turn's total agrees with the tracker's ``cost_usd`` for the same calls: cache reads and writes at
    their own rates, and ``cost_per_request`` once per call.

    Built with no price at all, it prices each call at its own model's prices, the ones
    :func:`~threetears.models.get_capabilities` holds when the call ends (a capability override a host
    registered included), so a host that builds the accumulator before it knows the model needs no rates
    of its own. The model is the catalogue id ``create_chat_model`` stamps on the call, else the chat
    model's own model name. ``cost_usd`` is then ``None`` once any call's model has no input and output
    price, since a total missing a call would read as the whole cost. Built with any price, every call is
    priced at the prices given, as before.

    :param cost_per_input_token: USD per input token, to total ``cost_usd``
    :ptype cost_per_input_token: Decimal | None
    :param cost_per_output_token: USD per output token
    :ptype cost_per_output_token: Decimal | None
    :param cost_per_cache_read_token: USD per cache-read token; unset prices it at the input rate
    :ptype cost_per_cache_read_token: Decimal | None
    :param cost_per_cache_write_token: USD per cache-write token; unset prices it at the input rate
    :ptype cost_per_cache_write_token: Decimal | None
    :param cost_per_request: flat USD per call
    :ptype cost_per_request: Decimal | None
    :ivar input_tokens: input tokens so far
    :ivar output_tokens: output tokens so far
    :ivar cache_read_tokens: prompt-cache reads so far
    :ivar cache_creation_tokens: prompt-cache writes so far
    :ivar calls: LLM calls heard
    :ivar token_source: ``"reported"`` while every call's counts came from the provider,
        ``"unavailable"`` while none counted anything, ``"estimated"`` for any mix, ``None`` before
        the first call
    """

    run_inline = True

    def __init__(
        self,
        *,
        cost_per_input_token: Decimal | None = None,
        cost_per_output_token: Decimal | None = None,
        cost_per_cache_read_token: Decimal | None = None,
        cost_per_cache_write_token: Decimal | None = None,
        cost_per_request: Decimal | None = None,
    ) -> None:
        super().__init__()
        given = (
            cost_per_input_token,
            cost_per_output_token,
            cost_per_cache_read_token,
            cost_per_cache_write_token,
            cost_per_request,
        )
        # no price given at all: each call is priced at its own model's prices
        self._by_model = all(rate is None for rate in given)
        self._unpriced_calls = 0
        self._rates = TokenRates(
            cost_per_input_token=cost_per_input_token,
            cost_per_output_token=cost_per_output_token,
            cost_per_cache_read_token=cost_per_cache_read_token,
            cost_per_cache_write_token=cost_per_cache_write_token,
            cost_per_request=cost_per_request,
        )
        self._cost = Decimal(0)
        self.input_tokens = 0
        self.output_tokens = 0
        self.cache_read_tokens = 0
        self.cache_creation_tokens = 0
        self.calls = 0
        self.token_source: TokenSource | None = None
        # run_id -> the prompt and the model id, one per call in flight: a read-only snapshot replaced
        # whole under the lock, because a sync invoke runs these callbacks on its caller's thread
        self._prompts: Mapping[Any, tuple[list[Any], str | None]] = MappingProxyType({})
        self._prompts_lock = threading.Lock()

    @property
    def total_tokens(self) -> int:
        """input plus output tokens so far.

        :return: the total
        :rtype: int
        """
        return self.input_tokens + self.output_tokens

    @property
    def cost_usd(self) -> Decimal | None:
        """the cost so far.

        At the prices given: ``None`` without an input and an output price. Priced by each call's model
        (built with no price): ``None`` once any call's model had no input and output price.

        :return: the cost
        :rtype: Decimal | None
        """
        if self._by_model:
            return None if self._unpriced_calls else self._cost
        if not self._priced(self._rates):
            return None
        return self._cost

    @staticmethod
    def _priced(rates: TokenRates) -> bool:
        """whether rates can price a call: both an input and an output price are set.

        :param rates: the rates
        :ptype rates: TokenRates
        :return: whether they price a call
        :rtype: bool
        """
        return rates.cost_per_input_token is not None and rates.cost_per_output_token is not None

    def on_chat_model_start(
        self, serialized: dict[str, Any], messages: list[list[Any]], *, run_id: UUID, **kwargs: Any
    ) -> None:
        """remember the prompt, for an input estimate if the provider reports no usage.

        :param serialized: the model (unused)
        :ptype serialized: dict[str, Any]
        :param messages: the prompt
        :ptype messages: list[list[Any]]
        :param run_id: the call's run id
        :ptype run_id: UUID
        :param kwargs: other callback context; its ``metadata`` names the call's model
        :ptype kwargs: Any
        :return: None
        :rtype: None
        """
        _ = serialized
        self._hold(run_id, [m for batch in messages for m in batch], _model_id_of(kwargs.get("metadata")))

    def on_llm_start(self, serialized: dict[str, Any], prompts: list[str], *, run_id: UUID, **kwargs: Any) -> None:
        """remember a completion-style call's prompt, for an input estimate.

        :param serialized: the model (unused)
        :ptype serialized: dict[str, Any]
        :param prompts: the prompt strings
        :ptype prompts: list[str]
        :param run_id: the call's run id
        :ptype run_id: UUID
        :param kwargs: other callback context; its ``metadata`` names the call's model
        :ptype kwargs: Any
        :return: None
        :rtype: None
        """
        _ = serialized
        self._hold(run_id, [SimpleNamespace(content=p) for p in prompts], _model_id_of(kwargs.get("metadata")))

    def on_llm_end(self, response: LLMResult, *, run_id: UUID, **kwargs: Any) -> None:
        """add one call's usage to the totals.

        :param response: the call's result
        :ptype response: LLMResult
        :param run_id: the call's run id
        :ptype run_id: UUID
        :param kwargs: other callback context (unused)
        :ptype kwargs: Any
        :return: None
        :rtype: None
        """
        _ = kwargs
        prompt, model_id = self._take(run_id)
        extracted = extract_usage(response, prompt_messages=prompt)
        self.input_tokens += extracted.input_tokens
        self.output_tokens += extracted.output_tokens
        self.cache_read_tokens += extracted.cache_read_tokens
        self.cache_creation_tokens += extracted.cache_creation_tokens
        rates: TokenRates | None = self._rates
        if self._by_model:
            rates = _rates_of(model_id)
            if rates is None:
                self._unpriced_calls += 1
                _logger.warning(
                    "A call's model has no price, so the run's cost is unknown",
                    extra={"extra_data": {"model_id": model_id}},
                )
        if rates is not None and self._priced(rates):
            self._cost += cost_of_usage(
                rates,
                input_tokens=extracted.input_tokens,
                output_tokens=extracted.output_tokens,
                cache_read_tokens=extracted.cache_read_tokens,
                cache_write_tokens=extracted.cache_creation_tokens,
            )
        self.calls += 1
        self.token_source = _combine(self.token_source, extracted.source)

    def on_llm_error(self, error: BaseException, *, run_id: UUID, **kwargs: Any) -> None:
        """forget a failed call's prompt.

        :param error: the failure (unused)
        :ptype error: BaseException
        :param run_id: the call's run id
        :ptype run_id: UUID
        :param kwargs: other callback context (unused)
        :ptype kwargs: Any
        :return: None
        :rtype: None
        """
        _ = error, kwargs
        self._take(run_id)

    def _hold(self, run_id: Any, prompt: list[Any], model_id: str | None) -> None:
        """keep a call's prompt and model until it ends.

        :param run_id: the call's run id
        :ptype run_id: Any
        :param prompt: its prompt messages
        :ptype prompt: list[Any]
        :param model_id: the model its run metadata names
        :ptype model_id: str | None
        """
        with self._prompts_lock:
            self._prompts = MappingProxyType({**self._prompts, run_id: (prompt, model_id)})

    def _take(self, run_id: Any) -> tuple[list[Any] | None, str | None]:
        """a call's prompt and model, out of the books.

        :param run_id: the call's run id
        :ptype run_id: Any
        :return: the prompt and the model id, both ``None`` when its start was never seen
        :rtype: tuple[list[Any] | None, str | None]
        """
        with self._prompts_lock:
            held = self._prompts.get(run_id)
            if held is not None:
                self._prompts = MappingProxyType({key: was for key, was in self._prompts.items() if key != run_id})
        return held if held is not None else (None, None)


def attach_callbacks(model: BaseChatModel | RunnableBinding[Any, Any], *handlers: BaseCallbackHandler) -> BaseChatModel:
    """``model`` with ``handlers`` added to the callbacks it already carries.

    works on the ``RunnableBinding`` ``create_chat_model`` returns -- whose tracker and breaker
    callbacks are kept, whether bound as a list or inside a callback manager -- and on a bare chat
    model. (``with_config(callbacks=...)`` REPLACES a binding's callbacks, and ``model_copy`` drops
    them, which is why this exists.)

    :param model: a chat model, bound or bare
    :ptype model: BaseChatModel | RunnableBinding[Any, Any]
    :param handlers: the callbacks to add
    :ptype handlers: BaseCallbackHandler
    :return: the model with every callback attached
    :rtype: BaseChatModel
    """
    existing: list[Any] = []
    if isinstance(model, RunnableBinding) and model.config:
        bound = model.config.get("callbacks")
        if isinstance(bound, list):
            existing = list(bound)
        elif isinstance(bound, BaseCallbackManager):
            existing = list(bound.handlers)
    return cast("BaseChatModel", model.with_config(callbacks=[*existing, *handlers]))
