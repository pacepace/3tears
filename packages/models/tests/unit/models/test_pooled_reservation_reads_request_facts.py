"""A pooled call that names no ``max_tokens`` reserves the output cap its requests know (KP-E1).

The cap is read where a request reads it (``request_facts``: a deployment's override, a learned cap, what the
provider publishes), under the key the request is sent under; the static row's ``max_output_tokens`` answers only
where nothing else is known. Each test pins the reservation exactly: a key whose budget is that reservation serves
the call, and one a trillionth of a dollar short is refused before any request.
"""

from __future__ import annotations

from collections.abc import Iterator
from decimal import Decimal
from typing import Any, Final
from uuid import uuid4

import httpx
import pytest
from langchain_core.messages import HumanMessage

from threetears.interfaces.negotiation import SettingFacts, SettingRefusal, shared_learned_settings

from threetears.models import (
    CapabilityOverride,
    ModelCapabilities,
    ModelTier,
    ModelType,
    get_capabilities,
    load_published_request_facts,
    register_capabilities,
    register_published_capabilities,
    unregister_published_capabilities,
)
from threetears.models.factory import create_chat_model
from threetears.models.key_pool import (
    InMemoryKeyPoolStore,
    KeyPool,
    KeySpec,
    NoKeyAvailableError,
    Secret,
    reservation_estimate,
)
from threetears.models.tracking import UsageTracker, estimate_input_tokens

from .key_pool_support import ManualClock
from .provider_wire import ChatCompletionsWire, serve_http_handler

#: The OpenRouter row with no output cap of its own: OpenRouter's list publishes none for it today.
ROUTER_MODEL: Final = "deepseek/deepseek-v4-flash"
#: Less than a key's budget may be short of a reservation by, so one this short is refused.
SHORT: Final = Decimal("0.000000000001")
PROMPT: Final = "hello"


# parity-with: threetears.models.price_lookup.HttpClient
class FakeHttpClient:
    """A client of one ``get``, answering with one JSON body."""

    def __init__(self, payload: dict[str, Any]) -> None:
        self.payload = payload

    async def get(self, url: str, /) -> httpx.Response:
        return httpx.Response(200, json=self.payload, request=httpx.Request("GET", url))


def _pool(provider: str, secret: str, budget: Decimal) -> KeyPool:
    return KeyPool(
        provider,
        "reservation-pool",
        [KeySpec(Secret(secret), "a", budget)],
        InMemoryKeyPoolStore(),
        clock=ManualClock(),
    )


def _reserved_at(model_id: str, cap: int) -> Decimal:
    capabilities = get_capabilities(model_id)
    assert capabilities is not None
    tokens = estimate_input_tokens([HumanMessage(content=PROMPT)])
    return reservation_estimate(capabilities, input_tokens=tokens, max_tokens=cap)


def _register_uncapped_openai_row(model_id: str) -> None:
    register_capabilities(
        model_id,
        ModelCapabilities(
            model_name=model_id,
            provider_name="openai",
            model_type=ModelType.CHAT,
            model_tier=ModelTier.SMALL,
            cost_per_input_token=Decimal("0.000003"),
            cost_per_output_token=Decimal("0.000015"),
        ),
    )


@pytest.fixture
def published_only() -> Iterator[str]:
    """An OpenAI model whose static row states no cap and whose provider published one."""
    model_id = f"model-test-{uuid4().hex[:12]}"
    _register_uncapped_openai_row(model_id)
    register_published_capabilities(model_id, CapabilityOverride(max_output_tokens=12_000))
    yield model_id
    unregister_published_capabilities(model_id)


@pytest.fixture
def learned_only() -> Iterator[str]:
    """An OpenAI model whose static row states no cap and whose only cap a refusal taught the process."""
    model_id = f"model-test-{uuid4().hex[:12]}"
    _register_uncapped_openai_row(model_id)
    refusal = SettingRefusal("max_tokens", "max_tokens is too large: the model's limit is 9000", limit=9_000)
    shared_learned_settings().learn("openai", model_id, [refusal], declared=SettingFacts(), sent="max_tokens 9000")
    yield model_id
    shared_learned_settings().forget("openai", model_id)


@pytest.fixture
async def router_published() -> Any:  # noqa: ANN401 -- an async generator fixture
    """The OpenRouter row priced, and OpenRouter's list publishing a cap for it; both taken back after."""
    register_published_capabilities(
        ROUTER_MODEL,
        CapabilityOverride(cost_per_input_token=Decimal("0.0000001"), cost_per_output_token=Decimal("0.0000003")),
    )
    listing = {"data": [{"id": ROUTER_MODEL, "top_provider": {"max_completion_tokens": 32_768}}]}
    assert (await load_published_request_facts("openrouter", client=FakeHttpClient(listing))).ok
    yield
    await load_published_request_facts("openrouter", client=FakeHttpClient({"data": []}))
    unregister_published_capabilities(ROUTER_MODEL)


def _openai_pooled(model_id: str, budget: Decimal, wire: ChatCompletionsWire) -> Any:  # noqa: ANN401
    transport = httpx.MockTransport(wire.handle)
    return create_chat_model(
        model_id,
        key_pool=_pool("openai", "sk-proj-0123456789abcdef", budget),
        tracker=UsageTracker(),
        max_retries=0,
        http_client=httpx.Client(transport=transport),
        http_async_client=httpx.AsyncClient(transport=transport),
    )


class TestAKnownCap:
    """The cap a request knows, published or learned, is what a call naming none reserves."""

    def test_a_model_whose_only_cap_is_published_reserves_it(self, published_only: str) -> None:
        assert get_capabilities(published_only).max_output_tokens == 12_000  # type: ignore[union-attr]
        reserved = _reserved_at(published_only, 12_000)
        wire = ChatCompletionsWire()
        assert _openai_pooled(published_only, reserved, wire).invoke(PROMPT).content
        assert len(wire.bodies) == 1
        refused = ChatCompletionsWire()
        with pytest.raises(NoKeyAvailableError):
            _openai_pooled(published_only, reserved - SHORT, refused).invoke(PROMPT)
        assert refused.bodies == []

    def test_a_model_whose_only_cap_a_refusal_taught_reserves_it(self, learned_only: str) -> None:
        assert get_capabilities(learned_only).max_output_tokens is None  # type: ignore[union-attr]
        reserved = _reserved_at(learned_only, 9_000)
        wire = ChatCompletionsWire()
        assert _openai_pooled(learned_only, reserved, wire).invoke(PROMPT).content
        assert len(wire.bodies) == 1
        refused = ChatCompletionsWire()
        with pytest.raises(NoKeyAvailableError):
            _openai_pooled(learned_only, reserved - SHORT, refused).invoke(PROMPT)
        assert refused.bodies == []

    @pytest.mark.usefixtures("router_published")
    def test_an_openrouter_model_reserves_the_cap_openrouter_publishes(self) -> None:
        capabilities = get_capabilities(ROUTER_MODEL)
        assert capabilities is not None and capabilities.max_output_tokens is None, "the row states no cap"
        reserved = _reserved_at(ROUTER_MODEL, 32_768)
        for budget, served in ((reserved, True), (reserved - SHORT, False)):
            wire = ChatCompletionsWire()
            with serve_http_handler(wire.handle) as url:
                model = create_chat_model(
                    ROUTER_MODEL,
                    key_pool=_pool("openrouter", "sk-or-v1-a-0123456789abcdef", budget),
                    tracker=UsageTracker(),
                    base_url=url,
                )
                if served:
                    assert model.invoke(PROMPT).content
                else:
                    with pytest.raises(NoKeyAvailableError):
                        model.invoke(PROMPT)
            assert len(wire.bodies) == (1 if served else 0)
