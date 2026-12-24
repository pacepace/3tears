"""The completion client over scripted HTTP: routing, the three wires, stop reasons, pricing, refusals and replay.

Every test sends through ``httpx.MockTransport``: the request bodies a model POSTs are kept and read, and each answer
is the provider's own shape. The live behaviour against OpenRouter is ``test_providers_live.py``, replayed from its
recording.
"""

from __future__ import annotations

import asyncio
import json
import os
import ssl
import subprocess
import sys
import time
from collections.abc import AsyncIterator, Callable, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Final, Literal

import httpx
from threetears.evals.kernel import RECORD_ENV
import pytest
from pydantic import BaseModel, ValidationError

from threetears.evals import Model as RootModel
from threetears.evals.providers import (
    Catalogue,
    Clients,
    Completion,
    DeclinedRetry,
    Model,
    PriceSource,
    ProviderError,
    describe_failure,
)
from threetears.evals.kernel import RoleUsageLedger
from threetears.evals.schema import ClientRequestSettings, ProviderFailure
from threetears.evals.testing import (
    RecordedCompletions,
    RecordingRefused,
    check_completion_conformance,
    check_refusal_negotiation,
)

#: The catalogue every scripted model reads: three priced rows, a variant row and an alias, as OpenRouter lists them.
CATALOGUE: dict[str, Any] = {
    "data": [
        {
            "id": "deepseek/deepseek-v4-flash",
            "pricing": {"prompt": "0.0000001", "completion": "0.0000002"},
            "supported_parameters": ["max_tokens", "temperature", "reasoning", "response_format", "structured_outputs"],
            "top_provider": {"max_completion_tokens": 100000},
        },
        {
            "id": "z-ai/glm-5.3-flashx",
            "pricing": {"prompt": "0.0000004", "completion": "0.0000012"},
            "supported_parameters": ["max_tokens", "temperature", "reasoning", "response_format"],
        },
        {
            "id": "anthropic/claude-haiku-5.5",
            "pricing": {"prompt": "0.000001", "completion": "0.000005"},
            "supported_parameters": ["max_tokens", "reasoning", "response_format", "structured_outputs"],
        },
        {"id": "anthropic/claude-haiku-5.5:batch", "pricing": {"prompt": "0.0000005", "completion": "0.0000025"}},
        {"id": "openai/gpt-5-nano", "pricing": {"prompt": "0.00000005", "completion": "0.0000004"}},
        {"id": "~deepseek/deepseek-flash-latest", "pricing": {"prompt": "0.0000001", "completion": "0.0000002"}},
    ]
}

Answer = tuple[int, Mapping[str, Any]]


class Scripted:
    """A provider that answers each request in turn and keeps what it was sent.

    :ivar sent: Each request: its URL, its headers and its JSON body.
    """

    def __init__(self, *answers: Answer | Callable[[Mapping[str, Any]], Answer]) -> None:
        self._answers = list(answers)
        self.sent: list[tuple[str, httpx.Headers, dict[str, Any]]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        self.sent.append((str(request.url), request.headers, body))
        answer = self._answers.pop(0) if len(self._answers) > 1 else self._answers[0]
        status, payload = answer(body) if callable(answer) else answer
        return httpx.Response(status, json=payload)

    @property
    def bodies(self) -> list[dict[str, Any]]:
        """The request bodies, in order."""
        return [body for _, _, body in self.sent]


def catalogue(rows: Mapping[str, Any] | None = None) -> Catalogue:
    """A catalogue read from ``rows`` (:data:`CATALOGUE` by default) over a scripted fetch."""
    payload = CATALOGUE if rows is None else rows
    return Catalogue(http=httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200, json=payload))))


def model(model_id: str, server: Scripted, /, **options: Any) -> Model:
    """A model with a key, sending through ``server``, reading :data:`CATALOGUE` unless told otherwise."""
    options.setdefault("catalogue", catalogue())
    options.setdefault("api_key", "test-key")
    return Model(model_id, http=httpx.AsyncClient(transport=httpx.MockTransport(server)), **options)


def chat(
    content: str = "hello",
    *,
    finish: str | None = "stop",
    usage: Mapping[str, Any] | None = None,
    served: str = "deepseek/deepseek-v4-flash",
    **extra: Any,
) -> Answer:
    """An OpenAI-shaped reply (OpenRouter's, with ``extra`` at the top level)."""
    choice: dict[str, Any] = {"index": 0, "message": {"role": "assistant", "content": content}}
    if finish is not None:
        choice["finish_reason"] = finish
    return 200, {
        "model": served,
        "choices": [choice],
        "usage": {"prompt_tokens": 10, "completion_tokens": 4, **(usage or {})},
        **extra,
    }


def message(text: str = "hello", *, stop: str | None = "end_turn", usage: Mapping[str, Any] | None = None) -> Answer:
    """An Anthropic Messages reply."""
    return 200, {
        "model": "claude-haiku-5-5-20260901",
        "content": [{"type": "thinking", "thinking": "hidden"}, {"type": "text", "text": text}],
        "stop_reason": stop,
        "usage": {"input_tokens": 10, "output_tokens": 4, **(usage or {})},
    }


class Triage(BaseModel):
    """What the json helper is asked for."""

    category: Literal["billing", "bug"]
    urgent: bool


# --- routing and refusals at construction ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("model_id", "options", "url", "auth"),
    [
        ("deepseek/deepseek-v4-flash", {}, "https://openrouter.ai/api/v1/chat/completions", "authorization"),
        ("claude-haiku-5-5", {"provider": "anthropic"}, "https://api.anthropic.com/v1/messages", "x-api-key"),
        ("gpt-5-nano", {"provider": "openai"}, "https://api.openai.com/v1/chat/completions", "authorization"),
        (
            "deepseek-chat",
            {"base_url": "https://api.deepseek.com/v1/"},
            "https://api.deepseek.com/v1/chat/completions",
            "authorization",
        ),
    ],
)
async def test_an_id_goes_where_its_shape_or_provider_says(
    model_id: str, options: dict[str, Any], url: str, auth: str
) -> None:
    answer = message() if url.endswith("/messages") else chat()
    provider = Scripted(answer)
    await model(model_id, provider, **options).generate(system="", user="hi")
    [(sent_to, headers, _)] = provider.sent
    assert sent_to == url
    assert "test-key" in headers[auth]


def test_a_bare_id_names_its_provider_or_is_refused() -> None:
    with pytest.raises(ValueError, match="names no provider: pass provider='anthropic'"):
        Model("claude-haiku-5-5", api_key="k")


def test_a_missing_key_is_refused_at_construction_naming_the_variable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    with pytest.raises(ValueError, match="set ANTHROPIC_API_KEY"):
        Model("claude-haiku-5-5", provider="anthropic")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "from-env")
    assert Model("claude-haiku-5-5", provider="anthropic").provider == "anthropic"


@pytest.mark.parametrize(
    ("options", "refusal"),
    [
        ({"effort": "extreme"}, "is not one of none, minimal"),
        ({"effort": 4096, "max_tokens": 4096}, "not below max_tokens"),
        ({"effort": 512, "provider": "anthropic"}, "below 1024"),
        ({"max_tokens": 0}, "not a positive number"),
        ({"provider": "bedrock"}, "is not one of openrouter"),
    ],
)
def test_the_callers_own_errors_are_refused_by_name(options: dict[str, Any], refusal: str) -> None:
    with pytest.raises(ValueError, match=refusal):
        Model("vendor/m", api_key="k", **options)


def test_the_package_root_exports_the_same_model() -> None:
    assert RootModel is Model


# --- what each wire carries --------------------------------------------------------------------------------------

STRICT = {
    "type": "json_schema",
    "json_schema": {"name": "Triage", "strict": True, "schema": {"type": "object", "properties": {}}},
}


async def test_openrouter_sends_a_strict_schema_enforced_with_reasoning_and_usage() -> None:
    provider = Scripted(chat("{}"))
    await model("deepseek/deepseek-v4-flash", provider, effort="low", temperature=0.2).generate(
        system="Be brief.", user="hi", response_format=STRICT
    )
    [body] = provider.bodies
    assert body["messages"] == [{"role": "system", "content": "Be brief."}, {"role": "user", "content": "hi"}]
    assert body["response_format"] == {"type": "json_schema", "json_schema": STRICT["json_schema"]}
    assert body["provider"] == {"require_parameters": True}
    assert body["usage"] == {"include": True}
    assert body["reasoning"] == {"effort": "low"}
    assert (body["max_tokens"], body["temperature"]) == (8192, 0.2)


async def test_a_router_model_no_endpoint_of_which_takes_a_schema_is_sent_json_mode_unenforced() -> None:
    provider = Scripted(chat("{}"))
    completion = await model("z-ai/glm-5.3-flashx", provider).generate(system="", user="hi", response_format=STRICT)
    assert isinstance(completion, Completion)
    [body] = provider.bodies
    assert body["response_format"] == {"type": "json_object"}
    assert body["provider"] == {"require_parameters": False}
    assert completion.sent_settings is not None and completion.sent_settings.strict_output is False


async def test_openai_sends_its_own_cap_and_effort_and_a_compatible_endpoint_the_common_cap() -> None:
    direct, compatible = Scripted(chat()), Scripted(chat())
    await model("gpt-5-nano", direct, provider="openai", effort="minimal", max_tokens=500).generate(system="", user="x")
    await model("deepseek-chat", compatible, base_url="https://api.deepseek.com/v1").generate(system="", user="x")
    assert direct.bodies[0]["max_completion_tokens"] == 500 and direct.bodies[0]["reasoning_effort"] == "minimal"
    assert compatible.bodies[0]["max_tokens"] == 8192 and "max_completion_tokens" not in compatible.bodies[0]


async def test_a_claude_5_5_model_is_sent_no_temperature_and_its_effort_over_adaptive_thinking() -> None:
    provider = Scripted(message('{"category": "bug", "urgent": true}'))
    claude = model("claude-haiku-5-5", provider, provider="anthropic", effort="low", temperature=0.3)
    served = await claude.generate(system="Triage.", user="email", response_format=STRICT)
    [body] = provider.bodies
    assert "temperature" not in body and served.temperature is None
    assert body["system"] == "Triage." and body["max_tokens"] == 8192
    assert body["thinking"] == {"type": "adaptive"}
    assert body["output_config"] == {
        "effort": "low",
        "format": {"type": "json_schema", "schema": {"type": "object", "properties": {}}},
    }
    assert served.content == '{"category": "bug", "urgent": true}'  # the text block only, never the thinking


async def test_an_anthropic_budget_goes_as_thinking_enabled() -> None:
    provider = Scripted(message())
    await model("claude-sonnet-4-6", provider, provider="anthropic", effort=2048, max_tokens=4096).generate(
        system="", user="x"
    )
    assert provider.bodies[0]["thinking"] == {"type": "enabled", "budget_tokens": 2048}
    assert "system" not in provider.bodies[0]


async def test_a_reasoning_budget_goes_as_a_budget_where_the_provider_takes_one() -> None:
    """OpenRouter's ``reasoning.max_tokens`` (never beside ``effort``), Anthropic's thinking budget; OpenAI's chat
    completions take none, so the word goes and the completion names the budget unsent."""
    router, claude, direct = Scripted(chat()), Scripted(message()), Scripted(chat())
    routed = await model("deepseek/deepseek-v4-flash", router, effort=8192, max_tokens=10240).generate(
        system="", user="x"
    )
    assert isinstance(routed, Completion)
    assert router.bodies[0]["reasoning"] == {"max_tokens": 8192}
    assert routed.sent_settings == ClientRequestSettings(max_tokens=10240, reasoning_max_tokens=8192)
    thought = await model("claude-sonnet-4-6", claude, provider="anthropic", effort=8192, max_tokens=10240).generate(
        system="", user="x"
    )
    assert isinstance(thought, Completion)
    assert claude.bodies[0]["thinking"] == {"type": "enabled", "budget_tokens": 8192}
    assert claude.bodies[0]["max_tokens"] == 10240 and "output_config" not in claude.bodies[0]
    assert thought.sent_settings == ClientRequestSettings(max_tokens=10240, reasoning_max_tokens=8192)
    worded = await model("gpt-5-nano", direct, provider="openai", effort=8192, max_tokens=10240).generate(
        system="", user="x"
    )
    assert isinstance(worded, Completion)
    assert direct.bodies[0]["reasoning_effort"] == "high" and "reasoning" not in direct.bodies[0]
    assert worded.sent_settings == ClientRequestSettings(
        max_tokens=10240, reasoning_effort="high", unsent_reasoning_max_tokens=8192
    )


async def test_a_router_model_catalogued_without_reasoning_is_sent_no_budget_and_says_so() -> None:
    """The catalogue's refusal path still applies to a budget: no ``reasoning`` listed, none is sent, and named."""
    rows = {"data": [{"id": "vendor/plain", "supported_parameters": ["max_tokens", "temperature"]}]}
    provider = Scripted(chat())
    completion = await model(
        "vendor/plain", provider, effort=8192, max_tokens=10240, catalogue=catalogue(rows)
    ).generate(system="", user="x")
    assert isinstance(completion, Completion)
    assert "reasoning" not in provider.bodies[0]
    assert completion.sent_settings == ClientRequestSettings(max_tokens=10240, unsent_reasoning_max_tokens=8192)


def test_a_body_no_provider_could_take_as_built_is_refused_never_clamped_or_dropped() -> None:
    """An Anthropic budget its ``max_tokens`` does not exceed, named with both; a budget on OpenAI's wire."""
    from threetears.evals.negotiation import SettingFacts, WireSettings
    from threetears.evals.providers.wire import Directive, request_body

    def body(provider: Any, sent: WireSettings) -> dict[str, Any]:
        return request_body(
            provider,
            "m",
            system="",
            user="x",
            sent=sent,
            facts=SettingFacts(),
            directive=Directive(None),
            direct_openai=True,
            json_mode=False,
        )

    with pytest.raises(ValueError, match=r"max_tokens \(8192\) must exceed the thinking budget \(8192\)"):
        body("anthropic", WireSettings(max_tokens=8192, reasoning_max_tokens=8192))
    with pytest.raises(ValueError, match="take no reasoning budget"):
        body("openai", WireSettings(max_tokens=10240, reasoning_max_tokens=8192))
    both = body("openrouter", WireSettings(max_tokens=10240, reasoning_effort="low", reasoning_max_tokens=8192))
    assert both["reasoning"] == {"max_tokens": 8192}, "OpenRouter takes one: the budget wins"


async def test_a_directive_the_client_does_not_send_is_refused() -> None:
    with pytest.raises(ValueError, match="is not one the client sends"):
        await model("vendor/m", Scripted(chat())).generate(system="", user="x", response_format={"type": "xml"})


# --- what a reply says -------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("finish", "native", "stop", "raw"),
    [
        ("stop", None, "end_turn", "stop"),
        ("length", None, "max_tokens", "length"),
        ("content_filter", None, "content_filter", "content_filter"),
        ("error", None, "error", "error"),
        ("stop", "end_turn", "end_turn", "end_turn"),
        (None, None, "truncated", None),
        ("something_new", None, "truncated", "something_new"),
    ],
)
async def test_an_openai_shaped_stop_maps_onto_the_engines_words(
    finish: str | None, native: str | None, stop: str, raw: str | None
) -> None:
    answer = chat(finish=finish)
    if native is not None:
        answer[1]["choices"][0]["native_finish_reason"] = native
    completion = await model("vendor/m", Scripted(answer)).generate(system="", user="x")
    assert isinstance(completion, Completion)
    assert (completion.stop_reason, completion.provider_stop_reason) == (stop, raw)


async def test_a_refusal_beside_empty_content_is_the_content_filter() -> None:
    answer = chat(finish="stop")
    answer[1]["choices"][0]["message"] = {"role": "assistant", "content": None, "refusal": "I can't."}
    completion = await model("vendor/m", Scripted(answer)).generate(system="", user="x")
    assert (completion.stop_reason, completion.content) == ("content_filter", "")


@pytest.mark.parametrize(
    ("raw", "stop"),
    [
        ("end_turn", "end_turn"),
        ("stop_sequence", "end_turn"),
        ("max_tokens", "max_tokens"),
        ("refusal", "content_filter"),
        ("pause_turn", "truncated"),
        ("model_context_window_exceeded", "truncated"),
        (None, "truncated"),
    ],
)
async def test_an_anthropic_stop_maps_onto_the_engines_words(raw: str | None, stop: str) -> None:
    completion = await model("claude-x", Scripted(message(stop=raw)), provider="anthropic").generate(
        system="", user="x"
    )
    assert isinstance(completion, Completion)
    assert (completion.stop_reason, completion.provider_stop_reason) == (stop, raw)


async def test_counts_are_none_when_unreported_and_cache_reads_count_as_input() -> None:
    status, body = chat()
    bare: Answer = (status, {**body, "usage": {}})
    silent = await model("vendor/m", Scripted(bare)).generate(system="", user="x")
    assert (silent.input_tokens, silent.output_tokens, silent.reasoning_tokens) == (None, None, None)
    split = await model(
        "vendor/m", Scripted(chat(usage={"completion_tokens_details": {"reasoning_tokens": 3}}))
    ).generate(system="", user="x")
    assert split.reasoning_tokens == 3
    cached = message(usage={"cache_read_input_tokens": 100, "output_tokens_details": {"thinking_tokens": 2}})
    claude = await model("claude-haiku-5-5", Scripted(cached), provider="anthropic").generate(system="", user="x")
    assert (claude.input_tokens, claude.reasoning_tokens) == (110, 2)


async def test_an_alias_echoed_back_names_no_served_model_and_the_upstream_is_kept() -> None:
    alias = "~deepseek/deepseek-flash-latest"
    echoed = await model(alias, Scripted(chat(served=alias, provider="DeepInfra"))).generate(system="", user="x")
    assert isinstance(echoed, Completion)
    named = await model("deepseek/deepseek-v4-flash", Scripted(chat(provider="DeepInfra"))).generate(
        system="", user="x"
    )
    assert (echoed.served_model, echoed.served_provider) == (None, "DeepInfra")
    assert named.served_model == "deepseek/deepseek-v4-flash"


async def test_a_completion_meets_the_port_and_reports_what_was_sent() -> None:
    completion = await model("vendor/m", Scripted(chat())).generate(system="", user="x")
    assert isinstance(completion, Completion)
    check_completion_conformance(completion, require_sent_settings=True)
    assert completion.sent_settings == ClientRequestSettings(max_tokens=8192, strict_output=False)


# --- pricing -----------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("usage", "cost", "source", "why"),
    [
        ({"cost": 0.0003}, None, None, "carried no is_byok"),
        ({"cost": 0.0003, "is_byok": "false"}, None, None, "carried no is_byok"),
        ({"cost": 0.0003, "is_byok": False}, 0.0003, "openrouter:reported", None),
        ({"cost": 0.0, "is_byok": False}, 0.0, "openrouter:reported", None),
        (
            {"cost": 0.0001, "is_byok": True, "cost_details": {"upstream_inference_cost": 0.002}},
            0.0021,
            "openrouter:reported+upstream",
            None,
        ),
        ({"cost": 0.0001, "is_byok": True}, None, None, "no cost_details.upstream_inference_cost"),
        ({}, None, None, "carried no cost"),
    ],
)
async def test_openrouter_is_priced_by_its_own_figure_and_absent_is_unpriced_never_zero(
    usage: dict[str, Any], cost: float | None, source: str | None, why: str | None
) -> None:
    completion = await model("deepseek/deepseek-v4-flash", Scripted(chat(usage=usage))).generate(system="", user="x")
    assert isinstance(completion, Completion)
    assert completion.cost_usd == pytest.approx(cost) if cost is not None else completion.cost_usd is None
    assert completion.price_source == source
    assert (completion.pricing_failure is None) if why is None else why in (completion.pricing_failure or "")


async def test_the_client_writes_exactly_the_price_source_words_a_host_compares_with() -> None:
    byok = {"cost": 0.0001, "is_byok": True, "cost_details": {"upstream_inference_cost": 0.002}}
    upstream = await model("deepseek/deepseek-v4-flash", Scripted(chat(usage=byok))).generate(system="", user="x")
    reported = await model(
        "deepseek/deepseek-v4-flash", Scripted(chat(usage={"cost": 0.1, "is_byok": False}))
    ).generate(system="", user="x")
    direct = await model("claude-haiku-5-5", Scripted(message()), provider="anthropic").generate(system="", user="x")

    assert upstream.price_source is PriceSource.OPENROUTER_REPORTED_UPSTREAM
    assert PriceSource.OPENROUTER_REPORTED_UPSTREAM.value == "openrouter:reported+upstream", "the stored word is stable"
    assert reported.price_source is PriceSource.OPENROUTER_REPORTED
    assert PriceSource.OPENROUTER_REPORTED.value == "openrouter:reported"
    assert direct.price_source == f"{PriceSource.OPENROUTER_CATALOGUE}:anthropic/claude-haiku-5.5"
    assert PriceSource.OPENROUTER_CATALOGUE.value == "openrouter-catalogue"
    assert {source.value for source in PriceSource} == {
        "openrouter:reported",
        "openrouter:reported+upstream",
        "openrouter-catalogue",
    }


async def test_a_direct_call_is_priced_by_the_matching_catalogue_row() -> None:
    plain = await model("claude-haiku-5-5", Scripted(message()), provider="anthropic").generate(system="", user="x")
    assert plain.cost_usd == pytest.approx(10 * 0.000001 + 4 * 0.000005)
    assert plain.price_source == "openrouter-catalogue:anthropic/claude-haiku-5.5"
    cached = message(usage={"cache_creation_input_tokens": 5})
    approx = await model("claude-haiku-5-5", Scripted(cached), provider="anthropic").generate(system="", user="x")
    assert approx.price_source == "openrouter-catalogue:anthropic/claude-haiku-5.5;cache-approximate"


async def test_a_direct_call_the_catalogue_cannot_price_is_returned_unpriced_saying_why() -> None:
    unlisted = await model("claude-opus-9", Scripted(message()), provider="anthropic").generate(system="", user="x")
    assert isinstance(unlisted, Completion)
    assert unlisted.cost_usd is None and "matches 'claude-opus-9'" in (unlisted.pricing_failure or "")

    def down(_: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="unavailable")

    unread = Catalogue(http=httpx.AsyncClient(transport=httpx.MockTransport(down)))
    answered = await model("claude-haiku-5-5", Scripted(message()), provider="anthropic", catalogue=unread).generate(
        system="", user="x"
    )
    assert isinstance(answered, Completion)
    assert answered.content == "hello" and answered.cost_usd is None
    assert "could not be read (HTTPStatusError" in (answered.pricing_failure or "")


class CatalogueServer:
    """A catalogue endpoint answering each fetch in turn (the last answer repeating), counting the fetches."""

    def __init__(self, *answers: tuple[int, Mapping[str, Any]]) -> None:
        self._answers = list(answers)
        self.fetches = 0

    def __call__(self, _: httpx.Request) -> httpx.Response:
        self.fetches += 1
        status, payload = self._answers.pop(0) if len(self._answers) > 1 else self._answers[0]
        return httpx.Response(status, json=payload)

    def catalogue(self, refresh_after: timedelta) -> Catalogue:
        return Catalogue(http=httpx.AsyncClient(transport=httpx.MockTransport(self)), refresh_after=refresh_after)


def _repriced(rate: str) -> dict[str, Any]:
    """:data:`CATALOGUE` with the Haiku row's input rate moved to ``rate``."""
    rows = [
        {**row, "pricing": {**row["pricing"], "prompt": rate}} if row["id"] == "anthropic/claude-haiku-5.5" else row
        for row in CATALOGUE["data"]
    ]
    return {"data": rows}


async def test_the_catalogue_refreshes_on_the_first_call_after_it_expires_and_not_before() -> None:
    kept = CatalogueServer((200, CATALOGUE), (200, _repriced("0.000002")))
    haiku = model(
        "claude-haiku-5-5", Scripted(message()), provider="anthropic", catalogue=kept.catalogue(timedelta(hours=6))
    )
    first = await haiku.generate(system="", user="x")
    second = await haiku.generate(system="", user="x")
    assert kept.fetches == 1 and first.cost_usd == second.cost_usd == pytest.approx(10 * 0.000001 + 4 * 0.000005)

    expiring = CatalogueServer((200, CATALOGUE), (200, _repriced("0.000002")))
    shared = expiring.catalogue(timedelta(0))
    haiku = model("claude-haiku-5-5", Scripted(message()), provider="anthropic", catalogue=shared)
    before = await haiku.generate(system="", user="x")
    assert isinstance(before, Completion)
    after = await haiku.generate(system="", user="x")
    assert isinstance(after, Completion)
    assert expiring.fetches == 2, "an expired catalogue is fetched again on the next call"
    assert before.cost_usd == pytest.approx(10 * 0.000001 + 4 * 0.000005)
    assert after.cost_usd == pytest.approx(10 * 0.000002 + 4 * 0.000005), "the refreshed rates price the call"
    assert before.pricing_stale_since is None and after.pricing_stale_since is None and shared.stale_since is None


async def test_a_failed_refresh_keeps_the_last_rates_and_marks_the_pricing_stale_never_failing_the_call() -> None:
    down = (503, {"error": "down"})
    server = CatalogueServer((200, CATALOGUE), down, down, (200, _repriced("0.000002")))
    shared = server.catalogue(timedelta(0))
    haiku = model("claude-haiku-5-5", Scripted(message()), provider="anthropic", catalogue=shared)
    fresh = await haiku.generate(system="", user="x")
    read_by = datetime.now(UTC)

    stale = await haiku.generate(system="", user="x")
    assert isinstance(stale, Completion)

    assert stale.content == "hello" and stale.cost_usd == fresh.cost_usd, "the last rates price it"
    assert stale.pricing_stale_since is not None and stale.pricing_stale_since <= read_by
    assert stale.pricing_stale_since == shared.stale_since
    assert "could not be refreshed (HTTPStatusError" in (shared.refresh_failure or "")
    router = await model(
        "deepseek/deepseek-v4-flash", Scripted(chat(usage={"cost": 0.001, "is_byok": False})), catalogue=shared
    ).generate(system="", user="x")
    assert isinstance(router, Completion)
    assert shared.stale_since is not None, "the second refresh failed too"
    assert router.pricing_stale_since is None, "OpenRouter's own figure priced it, not the stale rates"

    recovered = await haiku.generate(system="", user="x")
    assert isinstance(recovered, Completion)
    assert server.fetches == 4 and recovered.pricing_stale_since is None and shared.stale_since is None
    assert shared.refresh_failure is None
    assert recovered.cost_usd == pytest.approx(10 * 0.000002 + 4 * 0.000005)


def test_a_negative_refresh_interval_is_refused() -> None:
    with pytest.raises(ValueError, match="refresh_after .* is negative"):
        Catalogue(refresh_after=timedelta(seconds=-1))


async def test_the_price_ceiling_answers_once_the_catalogue_is_loaded() -> None:
    shared = catalogue()
    deepseek = model("deepseek/deepseek-v4-flash", Scripted(chat()), catalogue=shared, max_tokens=1000)
    assert deepseek.price_ceiling(system="", user="hi") is None
    await shared.load()
    ceiling = deepseek.price_ceiling(system="", user="hi")
    assert ceiling == pytest.approx((2 + 2048) * 0.0000001 + 1000 * 0.0000002)


# --- refusals and failures ---------------------------------------------------------------------------------------

NO_ENDPOINT: Answer = (
    404,
    {"error": {"code": 404, "message": "No endpoints found that can handle the requested parameters."}},
)


async def test_a_router_refusal_is_resent_without_the_temperature_and_learned_across_the_catalogue() -> None:
    shared = catalogue({"data": []})

    def router(body: Mapping[str, Any]) -> Answer:
        return NO_ENDPOINT if "temperature" in body else chat("{}")

    provider = Scripted(router)
    first = await model("openai/gpt-5-nano", provider, temperature=0.2, catalogue=shared).generate(
        system="", user="x", response_format=STRICT
    )
    assert isinstance(first, Completion)
    assert ["temperature" in body for body in provider.bodies] == [True, False]
    assert first.temperature is None and first.sent_settings is not None and first.sent_settings.strict_output
    second = await model("openai/gpt-5-nano", provider, temperature=0.2, catalogue=shared).generate(
        system="", user="x", response_format=STRICT
    )
    assert len(provider.bodies) == 3 and "temperature" not in provider.bodies[2] and second.temperature is None


async def test_the_client_negotiates_a_routers_refusals_as_the_conformance_kit_scripts_them() -> None:
    def build(transport: Callable[[Mapping[str, object]], Any]) -> Model:
        async def handler(request: httpx.Request) -> httpx.Response:
            status, payload = await transport(json.loads(request.content))
            return httpx.Response(status, json=dict(payload))

        return Model(
            "vendor/model",
            api_key="k",
            max_tokens=10240,
            effort="high",
            temperature=0.2,
            catalogue=catalogue({"data": []}),
            http=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        )

    await check_refusal_negotiation(build)


@pytest.mark.parametrize(
    ("provider_name", "model_id", "refused"),
    [
        (
            "openai",
            "gpt-5-nano",
            (
                400,
                {
                    "error": {
                        "message": "Unsupported value: 'temperature'",
                        "param": "temperature",
                        "code": "unsupported_value",
                    }
                },
            ),
        ),
        (
            "anthropic",
            "claude-sonnet-4-6",
            (
                400,
                {
                    "type": "error",
                    "error": {
                        "type": "invalid_request_error",
                        "message": "`temperature` is deprecated for this model.",
                    },
                },
            ),
        ),
    ],
)
async def test_a_direct_providers_refusal_of_the_temperature_is_resent_without_it(
    provider_name: str, model_id: str, refused: Answer
) -> None:
    served = message() if provider_name == "anthropic" else chat()
    provider = Scripted(lambda body: refused if "temperature" in body else served)
    completion = await model(model_id, provider, provider=provider_name, temperature=0.5).generate(system="", user="x")
    assert len(provider.bodies) == 2 and completion.temperature is None


async def test_any_other_failure_is_raised_naming_the_provider_and_never_its_envelope() -> None:
    envelope = {"error": {"code": 402, "message": "Insufficient credits", "metadata": {"account_id": "acct-SECRET"}}}
    with pytest.raises(ProviderError) as raised:
        await model("vendor/m", Scripted((402, envelope))).generate(system="", user="x")
    assert str(raised.value) == "openrouter 402: Insufficient credits"
    assert raised.value.owner == "account" and "acct-SECRET" not in str(raised.value)
    failure = describe_failure(raised.value)
    assert (failure.description, failure.payload_withheld, failure.owner) == (str(raised.value), False, "account")


async def test_an_error_in_a_200_body_is_a_failure_not_a_reply() -> None:
    with pytest.raises(ProviderError, match="openrouter 502: upstream died"):
        await model("vendor/m", Scripted((200, {"error": {"code": 502, "message": "upstream died"}}))).generate(
            system="", user="x"
        )


#: OpenRouter's budget 403 as its errors page shows it: a guardrail, workspace or key budget spent, rejected before any
#: provider, with when the window rolls over.
ROUTER_BUDGET_403: Final[dict[str, Any]] = {
    "error": {
        "code": 403,
        "message": (
            "Budget limit exceeded (weekly limit). Contact your org admin. $52.00 of $50.00 used; "
            "resets 2026-10-12T00:00:00.000Z."
        ),
        "metadata": {
            "limit_source": "openrouter_guardrail_budget",
            "scope": "workspace_default_member",
            "limit_usd": 50,
            "spend_usd": 52,
            "resets_at": "2026-10-12T00:00:00.000Z",
            "remedy_hint": "Wait for the budget window to reset (see metadata.resets_at).",
        },
    }
}

#: OpenRouter's guardrail 403 as its errors page shows it: the request's content matched a blocked pattern.
ROUTER_GUARDRAIL_403: Final[dict[str, Any]] = {
    "error": {
        "code": 403,
        "message": "Request blocked: prompt injection patterns detected",
        "metadata": {"patterns": ["ignore all previous instructions"]},
    }
}

#: OpenRouter's moderation 403, its metadata the errors page's ``ModerationErrorMetadata``.
ROUTER_MODERATION_403: Final[dict[str, Any]] = {
    "error": {
        "code": 403,
        "message": "Input was flagged",
        "metadata": {
            "reasons": ["violence"],
            "flagged_input": "a passage...the rest",
            "provider_name": "Moderator",
            "model_slug": "vendor/m",
        },
    }
}

#: OpenRouter's 403 for a key that lacks a permission: its typed ``error_type`` and no content metadata.
ROUTER_PERMISSION_403: Final[dict[str, Any]] = {
    "error": {
        "code": 403,
        "message": "This key lacks the required permission",
        "metadata": {"error_type": "permission_denied"},
    }
}


@pytest.mark.parametrize(
    ("provider_name", "status", "body", "owner"),
    [
        # The account: every model behind the key would get the same answer.
        ("openrouter", 401, {"error": {"message": "bad key"}}, "account"),
        ("openrouter", 402, {"error": {"message": "Insufficient credits"}}, "account"),
        ("anthropic", 403, {"error": {"type": "permission_error", "message": "key not allowed"}}, "account"),
        (
            "anthropic",
            400,
            {"error": {"type": "invalid_request_error", "message": "Your credit balance is too low"}},
            "account",
        ),
        ("openai", 429, {"error": {"message": "quota", "code": "insufficient_quota"}}, "account"),
        # OpenRouter's 403 is the account's unless its body says the request's content was blocked: a spent budget,
        # a key lacking a permission, a message alone, and a body that is not JSON.
        ("openrouter", 403, ROUTER_BUDGET_403, "account"),
        ("openrouter", 403, ROUTER_PERMISSION_403, "account"),
        ("openrouter", 403, {"error": {"message": "flagged by moderation"}}, "account"),
        ("openrouter", 403, "<html>Forbidden</html>", "account"),
        ("openrouter", 403, {"error": {"code": 403, "message": "no", "metadata": "patterns"}}, "account"),
        # A spent budget is the account's whatever else its metadata carries: no filter saw the call.
        (
            "openrouter",
            403,
            {"error": {"code": 403, "message": "Budget", "metadata": {"limit_source": "x", "patterns": ["y"]}}},
            "account",
        ),
        # Another provider's 403 is the account's, content metadata or not.
        (
            "anthropic",
            403,
            {"error": {"type": "permission_error", "message": "x", "metadata": {"patterns": []}}},
            "account",
        ),
        ("openai", 403, {"error": {"message": "x", "metadata": {"reasons": ["violence"]}}}, "account"),
        ("openai", 403, {"error": {"message": "x", "metadata": {"error_type": "content_policy_violation"}}}, "account"),
        # The provider: it declined the call (rate-limited, overloaded or unavailable), which says nothing about the
        # model.
        ("openai", 429, {"error": {"message": "slow down", "code": "rate_limit_exceeded"}}, "provider"),
        ("openrouter", 429, {"error": {"code": 429, "message": "Rate limit exceeded: upstream"}}, "provider"),
        ("anthropic", 429, {"error": {"type": "rate_limit_error", "message": "Number of requests"}}, "provider"),
        ("openai", 429, "", "provider"),
        (
            "anthropic",
            529,
            {"type": "error", "error": {"type": "overloaded_error", "message": "Overloaded"}},
            "provider",
        ),
        ("openrouter", 503, {"error": {"code": 503, "message": "No available provider"}}, "provider"),
        ("openai", 503, "<html>Service Unavailable</html>", "provider"),
        # The candidate: OpenRouter's 403 for the request's content (a guardrail's patterns, moderation's metadata,
        # or a typed content flag or refusal, on either wire), and everything else, charged as any failure.
        ("openrouter", 403, ROUTER_GUARDRAIL_403, "candidate"),
        ("openrouter", 403, ROUTER_MODERATION_403, "candidate"),
        (
            "openrouter",
            403,
            {"error": {"code": 403, "message": "flagged", "metadata": {"error_type": "content_policy_violation"}}},
            "candidate",
        ),
        ("openrouter", 403, {"error": {"code": 403, "message": "declined", "error_type": "refusal"}}, "candidate"),
        ("anthropic", 400, {"error": {"type": "invalid_request_error", "message": "bad request"}}, "candidate"),
        ("openai", 500, "<html>oops</html>", "candidate"),
        (
            "anthropic",
            500,
            {"type": "error", "error": {"type": "api_error", "message": "Internal server error"}},
            "candidate",
        ),
        ("openrouter", 502, {"error": {"code": 502, "message": "upstream died"}}, "candidate"),
        ("anthropic", 502, "<html>Bad Gateway</html>", "candidate"),
    ],
)
def test_whose_failure_a_providers_answer_is_read_off_its_status_and_body(
    provider_name: Any, status: int, body: object, owner: str
) -> None:
    from threetears.evals.providers.failures import error_from_response

    raw = body if isinstance(body, str) else json.dumps(body)
    error = error_from_response(provider_name, status, raw)
    assert error.owner == owner
    assert describe_failure(error).owner == owner


def test_an_openrouter_budget_403_says_when_the_budget_resets_and_is_no_spent_credit() -> None:
    """A spent budget stops the run as the account's until its window rolls over; it is not spent credit."""
    from threetears.evals.providers.failures import error_from_response

    error = error_from_response("openrouter", 403, json.dumps(ROUTER_BUDGET_403))
    assert (error.owner, error.credit_spent) == ("account", False)
    assert error.resets_at == datetime(2026, 10, 12, tzinfo=UTC)
    assert str(error) == f"openrouter 403: {ROUTER_BUDGET_403['error']['message']}"


@pytest.mark.parametrize(
    ("resets", "expected"),
    [
        (None, None),  # a lifetime budget
        ("not a time", None),
        ("2026-10-12T02:00:00+02:00", datetime(2026, 10, 12, tzinfo=UTC)),
        ("2026-10-12T00:00:00", datetime(2026, 10, 12, tzinfo=UTC)),
    ],
    ids=["lifetime", "unreadable", "offset", "naive-read-as-utc"],
)
def test_a_budget_403_reset_is_an_instant_in_utc_or_none(resets: str | None, expected: datetime | None) -> None:
    from threetears.evals.providers.failures import error_from_response

    body = {"error": {"code": 403, "message": "Budget", "metadata": {"limit_source": "x", "resets_at": resets}}}
    error = error_from_response("openrouter", 403, json.dumps(body))
    assert (error.owner, error.resets_at) == ("account", expected)


@pytest.mark.parametrize(
    ("provider_name", "status", "body"),
    [
        ("openrouter", 403, ROUTER_GUARDRAIL_403),
        ("openrouter", 403, ROUTER_MODERATION_403),
        ("openrouter", 403, ROUTER_PERMISSION_403),
        ("openrouter", 403, "<html>Forbidden</html>"),
        (
            "openrouter",
            402,
            {"error": {"code": 402, "message": "Budget", "metadata": ROUTER_BUDGET_403["error"]["metadata"]}},
        ),
        ("anthropic", 403, ROUTER_BUDGET_403),
        ("openai", 403, ROUTER_BUDGET_403),
    ],
)
def test_no_answer_but_an_openrouter_budget_403_names_a_reset(provider_name: Any, status: int, body: object) -> None:
    from threetears.evals.providers.failures import error_from_response

    raw = body if isinstance(body, str) else json.dumps(body)
    assert error_from_response(provider_name, status, raw).resets_at is None


@pytest.mark.parametrize(
    ("body", "owner"),
    [(ROUTER_GUARDRAIL_403, "candidate"), (ROUTER_BUDGET_403, "account"), (ROUTER_PERMISSION_403, "account")],
)
def test_an_openrouter_403_in_a_200_body_is_owned_by_its_metadata(body: dict[str, Any], owner: str) -> None:
    from threetears.evals.providers.wire import read_reply

    with pytest.raises(ProviderError) as raised:
        read_reply("openrouter", "vendor/m", 200, body)
    assert (raised.value.status, raised.value.owner) == (403, owner)


@pytest.mark.parametrize(
    ("code", "owner"),
    [(429, "provider"), (529, "provider"), (503, "provider"), (402, "account"), (500, "candidate"), (502, "candidate")],
)
def test_an_error_in_a_200_body_is_owned_by_the_code_it_names(code: int, owner: str) -> None:
    """OpenRouter answers some failures with a 200 and the status in the body: the body's code is the one read."""
    from threetears.evals.providers.wire import read_reply

    with pytest.raises(ProviderError) as raised:
        read_reply("openrouter", "vendor/m", 200, {"error": {"code": code, "message": "upstream said no"}})
    assert raised.value.status == code
    assert raised.value.owner == owner and describe_failure(raised.value).owner == owner


class Waits:
    """The retry's sleep, waiting for nothing and keeping each wait it was asked for, in seconds."""

    def __init__(self) -> None:
        self.asked: list[float] = []

    async def __call__(self, seconds: float) -> None:
        self.asked.append(seconds)


class Answers:
    """A provider answering each request in turn with a status, a body and headers (the last answer repeating)."""

    def __init__(self, *answers: tuple[int, Mapping[str, Any], Mapping[str, str]]) -> None:
        self._answers = list(answers)
        self.sent = 0
        self.bodies: list[dict[str, Any]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.sent += 1
        self.bodies.append(json.loads(request.content))
        status, body, headers = self._answers.pop(0) if len(self._answers) > 1 else self._answers[0]
        return httpx.Response(status, json=body, headers=dict(headers))


def answering(
    server: Any,
    waits: Waits,
    *,
    timeout: float = 600.0,
    model_id: str = "claude-haiku-5-5",
    provider: Any = "anthropic",
    temperature: float | None = None,
    **retry: Any,
) -> Model:
    """A model (Anthropic's, unless named) sending through ``server``, waiting through ``waits``."""
    client = httpx.AsyncClient(transport=httpx.MockTransport(server), timeout=timeout)
    return Model(
        model_id,
        provider=provider,
        api_key="test-key",
        catalogue=catalogue(),
        http=client,
        temperature=temperature,
        retry=DeclinedRetry(sleep=waits, **retry),
    )


_OVERLOADED: Final = {"type": "error", "error": {"type": "overloaded_error", "message": "Overloaded"}}
_UNAVAILABLE: Final = {"type": "error", "error": {"type": "api_error", "message": "Service unavailable"}}


async def test_an_overloaded_call_is_sent_again_and_its_answer_returned() -> None:
    status, reply = message()
    server, waits = Answers((529, _OVERLOADED, {}), (status, reply, {})), Waits()
    completion = await answering(server, waits).generate(system="", user="x")
    assert completion.content == "hello"
    assert server.sent == 2 and waits.asked == [1.0], "one resend, after the first backoff wait"


async def test_a_call_declined_on_every_attempt_raises_the_providers_answer_after_three() -> None:
    server, waits = Answers((503, _UNAVAILABLE, {})), Waits()
    with pytest.raises(ProviderError) as raised:
        await answering(server, waits).generate(system="", user="x")
    assert server.sent == 3 and waits.asked == [1.0, 2.0], "three attempts, the wait doubling"
    assert (raised.value.owner, raised.value.attempts, raised.value.status) == ("provider", 3, 503)
    assert str(raised.value) == "anthropic 503: Service unavailable (after 3 attempts)"
    assert describe_failure(raised.value).owner == "provider"


@pytest.mark.parametrize(
    ("retry_after", "waited"),
    [("2", 2.0), ("0.5", 0.5), ("20", 20.0), ("soon", 1.0)],
    ids=["seconds", "a fraction", "at the cap", "unreadable: the backoff's own"],
)
async def test_a_resend_waits_the_providers_retry_after_at_most_the_cap(retry_after: str, waited: float) -> None:
    status, reply = message()
    server, waits = Answers((429, _OVERLOADED, {"retry-after": retry_after}), (status, reply, {})), Waits()
    await answering(server, waits).generate(system="", user="x")
    assert waits.asked == [waited]


@pytest.mark.parametrize(
    ("offset_s", "zone", "low", "high"),
    [(10, "GMT", 8.0, 10.0), (10, "-0000", 8.0, 10.0), (-60, "GMT", 0.0, 0.0)],
    ids=["ahead", "a date naming no zone (-0000), read as UTC", "past: resent at once"],
)
async def test_a_retry_after_given_as_a_date_waits_until_then(
    offset_s: int, zone: str, low: float, high: float
) -> None:
    status, reply = message()
    when = (datetime.now(UTC) + timedelta(seconds=offset_s)).strftime(f"%a, %d %b %Y %H:%M:%S {zone}")
    server, waits = Answers((529, _OVERLOADED, {"retry-after": when}), (status, reply, {})), Waits()
    await answering(server, waits).generate(system="", user="x")
    [wait] = waits.asked
    assert low <= wait <= high


async def test_a_provider_that_asks_to_wait_past_the_cap_is_not_sent_the_call_again() -> None:
    """Waiting 20 s for a provider that asked for 120 would meet the same answer: its answer is raised at once."""
    server, waits = Answers((429, _OVERLOADED, {"retry-after": "120"})), Waits()
    with pytest.raises(ProviderError) as raised:
        await answering(server, waits).generate(system="", user="x")
    assert server.sent == 1 and waits.asked == []
    assert (raised.value.owner, raised.value.attempts) == ("provider", 1)


async def test_a_decline_in_a_200_body_is_sent_again_as_a_declined_status_is() -> None:
    """OpenRouter answers an upstream's overload as a 200 carrying the code; it is the same decline."""
    status, reply = chat()
    server, waits = Answers((200, {"error": {"code": 529, "message": "Overloaded"}}, {}), (status, reply, {})), Waits()
    completion = await answering(server, waits, model_id="vendor/m", provider="openrouter").generate(
        system="", user="x"
    )
    assert completion.content == "hello" and server.sent == 2 and waits.asked == [1.0]

    every, waits = Answers((200, {"error": {"code": 503, "message": "No allowed providers"}}, {})), Waits()
    with pytest.raises(ProviderError) as raised:
        await answering(every, waits, model_id="vendor/m", provider="openrouter").generate(system="", user="x")
    assert every.sent == 3 and (raised.value.status, raised.value.owner, raised.value.attempts) == (503, "provider", 3)


async def test_an_error_in_a_200_body_that_is_no_decline_is_never_sent_again() -> None:
    server, waits = Answers((200, {"error": {"code": 502, "message": "upstream died"}}, {})), Waits()
    with pytest.raises(ProviderError, match="openrouter 502: upstream died$"):
        await answering(server, waits, model_id="vendor/m", provider="openrouter").generate(system="", user="x")
    assert server.sent == 1 and waits.asked == []


async def test_a_resend_still_running_at_the_calls_time_bound_is_cut_and_the_decline_raised() -> None:
    """No attempt outlives one request's timeout from the call's first: the resend is cut, the 529 before it stands."""
    sent: list[float] = []

    async def overloaded_then_slow(request: httpx.Request) -> httpx.Response:
        sent.append(time.monotonic())
        if len(sent) == 1:
            return httpx.Response(529, json=_OVERLOADED, headers={"retry-after": "0"})
        await asyncio.sleep(30)
        raise AssertionError("unreachable: the resend is cut at the bound")

    waits = Waits()
    started = time.monotonic()
    with pytest.raises(ProviderError) as raised:
        await answering(overloaded_then_slow, waits, timeout=0.5).generate(system="", user="x")
    took = time.monotonic() - started
    assert len(sent) == 2 and took < 5.0, "the resend was cut at the bound, not run to its own end"
    assert (raised.value.status, raised.value.owner, raised.value.attempts) == (529, "provider", 2)


@pytest.mark.parametrize(
    "lost",
    [httpx.ConnectError("connection reset by peer"), httpx.ConnectTimeout("connect timed out")],
    ids=["a reset", "a connect timeout"],
)
async def test_a_resend_lost_on_the_way_raises_the_decline_before_it_never_the_transport_error(lost: Exception) -> None:
    """The provider declined; the retry's own transport failing says nothing about the candidate."""
    sent: list[int] = []

    def unavailable_then_lost(request: httpx.Request) -> httpx.Response:
        sent.append(1)
        if len(sent) == 1:
            return httpx.Response(503, json=_UNAVAILABLE)
        raise lost

    with pytest.raises(ProviderError) as raised:
        await answering(unavailable_then_lost, Waits()).generate(system="", user="x")
    assert len(sent) == 2
    assert (raised.value.status, raised.value.owner, raised.value.attempts) == (503, "provider", 2)
    assert raised.value.__cause__ is lost
    assert describe_failure(raised.value).owner == "provider"


async def test_a_call_the_server_dropped_with_no_response_is_sent_again_once() -> None:
    """A completion changes nothing but what it bills, so a first send dropped with no response is sent again, once,
    after the first wait; a call that drops on its resend too raises the first drop, from the second."""
    status, reply = message("answered")
    sent: list[int] = []

    def dropped_then_answered(request: httpx.Request) -> httpx.Response:
        sent.append(1)
        if len(sent) == 1:
            raise httpx.RemoteProtocolError("Server disconnected without sending a response.", request=request)
        return httpx.Response(status, json=reply)

    waits = Waits()
    completion = await answering(dropped_then_answered, waits).generate(system="", user="x")
    assert isinstance(completion, Completion)
    assert len(sent) == 2 and waits.asked == [1.0] and completion.content == "answered"
    # The first send may have been served and billed: the completion names it and counts it, and so does its usage row.
    assert completion.resent_after == (
        "the connection broke before any response began (RemoteProtocolError: Server disconnected without sending a "
        "response.), so the provider may have served and billed the call",
    )
    assert completion.maybe_billed_sends == 1
    ledger = RoleUsageLedger(role="judge")
    ledger.add_llm_result(completion)
    (row,) = ledger.rows()
    assert (row.call_count, row.maybe_billed_sends) == (1, 1)
    assert row.model_dump(mode="json")["maybe_billed_sends"] == 1

    drops: list[httpx.RemoteProtocolError] = []

    def always_dropped(request: httpx.Request) -> httpx.Response:
        drops.append(httpx.RemoteProtocolError(f"drop {len(drops) + 1}", request=request))
        raise drops[-1]

    with pytest.raises(httpx.RemoteProtocolError) as raised:
        await answering(always_dropped, Waits()).generate(system="", user="x")
    assert len(drops) == 2 and raised.value is drops[0] and raised.value.__cause__ is drops[1]


async def test_a_tls_read_error_before_any_response_is_sent_again_once_and_is_no_provider_refusal() -> None:
    """An ``ssl.SSLError`` escapes httpx as itself when the socket's TLS fails reading the response headers: the same
    case as a drop with no response, so it is sent again once, named among what the resend followed; a second one
    raises the first, and is described as the transport's, never withheld."""
    status, reply = message("answered")
    sent: list[int] = []

    def bad_record_then_answered(request: httpx.Request) -> httpx.Response:
        sent.append(1)
        if len(sent) == 1:
            raise ssl.SSLError(1, "[SSL: SSLV3_ALERT_BAD_RECORD_MAC] ssl/tls alert bad record mac")
        return httpx.Response(status, json=reply)

    waits = Waits()
    completion = await answering(bad_record_then_answered, waits).generate(system="", user="x")
    assert isinstance(completion, Completion)
    assert len(sent) == 2 and waits.asked == [1.0] and completion.content == "answered"
    assert completion.resent_after == (
        "the connection broke before any response began (SSLError: [SSL: SSLV3_ALERT_BAD_RECORD_MAC] ssl/tls alert "
        "bad record mac), so the provider may have served and billed the call",
    )
    assert completion.maybe_billed_sends == 1

    faults: list[ssl.SSLError] = []

    def always_bad(request: httpx.Request) -> httpx.Response:
        faults.append(ssl.SSLError(1, f"fault {len(faults) + 1}"))
        raise faults[-1]

    with pytest.raises(ssl.SSLError) as raised:
        await answering(always_bad, Waits()).generate(system="", user="x")
    assert len(faults) == 2 and raised.value is faults[0] and raised.value.__cause__ is faults[1]
    failure = describe_failure(raised.value)
    assert (failure.owner, failure.payload_withheld) == ("candidate", False)
    assert "withheld" not in failure.description


class _CutShort(httpx.AsyncByteStream):
    """A response body the connection broke part-way through: the response began, so the call was served."""

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield b'{"model": "claude-haiku-5-5", "content": ['
        raise httpx.RemoteProtocolError("peer closed connection without sending complete message body")


async def test_a_response_cut_short_while_its_body_is_read_is_raised_never_sent_again() -> None:
    """The same exception type as a drop with no response, but the provider served this one and billed it."""
    sent: list[int] = []

    def begun_then_cut(request: httpx.Request) -> httpx.Response:
        sent.append(1)
        return httpx.Response(200, headers={"content-type": "application/json"}, stream=_CutShort())

    waits = Waits()
    with pytest.raises(httpx.RemoteProtocolError, match="peer closed connection"):
        await answering(begun_then_cut, waits).generate(system="", user="x")
    assert len(sent) == 1 and waits.asked == []


async def test_a_call_answered_first_time_names_no_resend_and_its_row_counts_none() -> None:
    status, reply = message("answered")
    completion = await answering(Answers((status, reply, {})), Waits()).generate(system="", user="x")
    assert isinstance(completion, Completion)
    assert (completion.resent_after, completion.maybe_billed_sends) == ((), 0)
    ledger = RoleUsageLedger(role="judge")
    ledger.add_llm_result(completion)
    (row,) = ledger.rows()
    assert row.maybe_billed_sends is None and "maybe_billed_sends" not in row.model_dump(mode="json")


async def test_a_derived_model_keeps_its_retry_policy() -> None:
    status, reply = message()
    server, waits = Answers((529, _OVERLOADED, {}), (status, reply, {})), Waits()
    derived = answering(server, waits, first_wait_s=0.25).derive(temperature=None)
    await derived.generate(system="", user="x")
    assert server.sent == 2 and waits.asked == [0.25]


async def test_a_decline_then_a_setting_refusal_is_resent_once_for_each() -> None:
    """The 529 is sent again after its wait; the temperature the provider then refused is dropped and sent once more."""
    status, reply = message()
    refused = {
        "type": "error",
        "error": {"type": "invalid_request_error", "message": "`temperature` is deprecated for this model."},
    }
    server = Answers((529, _OVERLOADED, {}), (400, refused, {}), (status, reply, {}))
    waits = Waits()
    completion = await answering(server, waits, model_id="claude-sonnet-4-6", temperature=0.5).generate(
        system="", user="x"
    )
    assert server.sent == 3 and waits.asked == [1.0]
    assert ["temperature" in body for body in server.bodies] == [True, True, False]
    assert completion.temperature is None


@pytest.mark.parametrize(
    ("status", "body"),
    [
        (401, {"type": "error", "error": {"type": "authentication_error", "message": "invalid x-api-key"}}),
        (500, {"type": "error", "error": {"type": "api_error", "message": "Internal server error"}}),
        (502, {"type": "error", "error": {"type": "api_error", "message": "Bad gateway"}}),
        (429, {"error": {"message": "quota", "code": "insufficient_quota"}}),
    ],
    ids=["the account's 401", "the candidate's 500", "the candidate's 502", "the account's spent quota"],
)
async def test_a_failure_the_provider_did_not_decline_is_never_sent_again(status: int, body: dict[str, Any]) -> None:
    server, waits = Answers((status, body, {"retry-after": "1"})), Waits()
    with pytest.raises(ProviderError) as raised:
        await answering(server, waits).generate(system="", user="x")
    assert server.sent == 1 and waits.asked == []
    assert raised.value.attempts == 1 and "attempts" not in str(raised.value)


async def test_one_attempt_sends_a_declined_call_once() -> None:
    server, waits = Answers((529, _OVERLOADED, {})), Waits()
    with pytest.raises(ProviderError) as raised:
        await answering(server, waits, attempts=1).generate(system="", user="x")
    assert server.sent == 1 and waits.asked == [] and raised.value.owner == "provider"


async def test_no_resend_waits_past_the_requests_own_timeout() -> None:
    """A wait that would end after one request's timeout, counted from the first attempt, is not waited."""
    server, waits = Answers((529, _OVERLOADED, {"retry-after": "5"})), Waits()
    with pytest.raises(ProviderError) as raised:
        await answering(server, waits, timeout=3.0).generate(system="", user="x")
    assert server.sent == 1 and waits.asked == [] and raised.value.attempts == 1


@pytest.mark.parametrize(
    "policy",
    [{"attempts": 0}, {"attempts": True}, {"first_wait_s": -1.0}, {"max_wait_s": float("inf")}],
    ids=["no attempt", "a bool", "a negative wait", "an unbounded cap"],
)
def test_a_retry_policy_that_sends_nothing_or_waits_unboundedly_is_refused(policy: dict[str, Any]) -> None:
    with pytest.raises(ValueError, match="DeclinedRetry"):
        DeclinedRetry(**policy)


@pytest.mark.parametrize(
    "exc",
    [
        httpx.ReadTimeout("read timed out"),
        httpx.ConnectError("refused"),
        TimeoutError(),
        RuntimeError("the client's own defect"),
    ],
)
def test_a_failure_that_is_not_a_providers_answer_is_the_candidates(exc: BaseException) -> None:
    assert describe_failure(exc).owner == "candidate"


def test_an_owner_outside_the_four_is_refused_at_construction() -> None:
    with pytest.raises(
        ValueError, match="ProviderFailure.owner is 'Provider'; it is one of account, provider, unserved, candidate"
    ):
        ProviderFailure("openrouter 429: slow down", payload_withheld=False, owner="Provider")  # type: ignore[arg-type]


def test_describe_failure_is_total_and_withholds_what_it_cannot_vouch_for() -> None:
    request = httpx.Request("POST", "https://openrouter.ai/api/v1/chat/completions")
    assert describe_failure(httpx.ConnectTimeout("slow", request=request)).description == (
        "the request to openrouter.ai timed out (ConnectTimeout)"
    )
    try:
        Triage.model_validate_json('{"category": "sales", "urgent": true}')
    except ValidationError as invalid:
        validation = describe_failure(invalid)
    assert validation.payload_withheld and "sales" not in validation.description
    assert describe_failure(RuntimeError("secret body")).description.startswith("RuntimeError (its text is withheld")


# --- the runner helpers ------------------------------------------------------------------------------------------


async def test_json_sends_the_schema_strict_and_validates_the_reply() -> None:
    provider = Scripted(chat('{"category": "bug", "urgent": false}'))
    answer = await model("deepseek/deepseek-v4-flash", provider).json("Triage this.", Triage)
    assert answer == Triage(category="bug", urgent=False)
    sent = provider.bodies[0]["response_format"]["json_schema"]
    assert sent["strict"] is True and sent["schema"]["additionalProperties"] is False
    assert sent["schema"]["required"] == ["category", "urgent"]


async def test_json_refuses_a_reply_that_is_not_the_schema_with_pydantics_message() -> None:
    with pytest.raises(ValidationError, match="category"):
        await model("vendor/m", Scripted(chat('{"category": "sales", "urgent": true}'))).json("x", Triage)


async def test_a_reply_that_did_not_finish_is_refused_naming_its_stop() -> None:
    with pytest.raises(ValueError, match=r"stopped at max_tokens \(length\)"):
        await model("vendor/m", Scripted(chat("half", finish="length"))).text("x")


async def test_prompt_fills_the_case_and_refuses_a_field_it_lacks() -> None:
    provider = Scripted(chat("an answer"))
    runner = model("vendor/m", provider).prompt("Triage this email:\n\n{email} {{literal}}")
    assert runner.__doc__ == "Triage this email:"
    assert await runner({"email": "my card was charged twice"}) == "an answer"
    assert provider.bodies[0]["messages"][-1]["content"] == "Triage this email:\n\nmy card was charged twice {literal}"
    with pytest.raises(KeyError, match="names email, which the case lacks"):
        await runner({"subject": "x"})
    with pytest.raises(ValueError, match="not a plain field name"):
        model("vendor/m", provider).prompt("{email.subject}")


# --- the role factory --------------------------------------------------------------------------------------------


async def test_clients_builds_each_role_once_sharing_one_catalogue_and_asks_a_judge_as_the_run_records() -> None:
    provider = Scripted(chat())
    template = model("deepseek/deepseek-v4-flash", provider)
    clients = Clients(default=template, judge="z-ai/glm-5.3-flashx", catalogue=catalogue())
    analysis = clients("analysis", None)
    assert analysis.model_name == "deepseek/deepseek-v4-flash"
    await analysis.generate(system="", user="x")
    await analysis.aclose()  # releases nothing
    await clients("analysis", None).generate(system="", user="y")
    assert len(provider.bodies) == 2
    with pytest.raises(ValueError, match="is not a role"):
        Clients(critic="vendor/m")
    with pytest.raises(ValueError, match="named no model for 'judge'"):
        Clients()("judge", None)
    unpriced = await clients.load_prices()
    assert unpriced == {}
    await clients.aclose()


async def test_a_judge_named_by_id_is_built_from_the_judges_request_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    provider = Scripted(chat())
    http = httpx.AsyncClient(transport=httpx.MockTransport(provider))
    clients = Clients(judge="vendor/judge", catalogue=catalogue({"data": []}), http=http)
    judge = clients("judge", None, temperature=0.0)
    assert judge.price_ceiling(system="", user="x") is None  # the catalogue is not loaded yet
    completion = await judge.generate(system="", user="x")
    assert isinstance(completion, Completion)
    [body] = provider.bodies
    # JUDGE_REQUEST_SETTINGS: a 10240 cap and an 8192 budget, which a router takes as a budget.
    assert (body["max_tokens"], body["reasoning"], body["temperature"]) == (10240, {"max_tokens": 8192}, 0.0)
    assert completion.sent_settings == ClientRequestSettings(max_tokens=10240, reasoning_max_tokens=8192)
    unpriced = await Clients(judge="vendor/unlisted", catalogue=catalogue()).load_prices()
    assert "vendor/unlisted" in unpriced


# --- recording ---------------------------------------------------------------------------------------------------


async def test_a_recording_is_made_live_once_then_replayed_with_no_key_and_no_network(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(RECORD_ENV, raising=False)
    path = tmp_path / "recordings" / "triage.jsonl"
    live = model("deepseek/deepseek-v4-flash", Scripted(chat('{"category": "bug", "urgent": true}')), recording=path)
    assert await live.json("Triage.", Triage) == Triage(category="bug", urgent=True)
    assert path.exists()
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    replayed = Model("deepseek/deepseek-v4-flash", recording=path)
    assert await replayed.json("Triage.", Triage) == Triage(category="bug", urgent=True)
    assert replayed.price_ceiling(system="", user="x") == 0.0
    with pytest.raises(RecordingRefused, match="no call is recorded"):
        await replayed.text("something else")
    with pytest.raises(RecordingRefused):
        await Model("deepseek/deepseek-v4-flash", recording=path, effort="high").json("Triage.", Triage)
    with pytest.raises(RecordingRefused, match="holds calls of model 'deepseek/deepseek-v4-flash'"):
        Model("vendor/other", recording=path)  # a recording holds one model's calls


@pytest.mark.testament_pin(
    clock="live",
    why="compares a file's mtime, stamped on the real clock, with the process's cached run start: both must be real",
)
async def test_record_starts_a_stale_recording_afresh_and_adds_to_one_written_this_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "triage.jsonl"
    monkeypatch.delenv(RECORD_ENV, raising=False)
    await model("vendor/m", Scripted(chat("old")), recording=path).text("x")
    os.utime(path, (time.time() - 3600, time.time() - 3600))
    monkeypatch.setenv(RECORD_ENV, "1")
    await model("vendor/m", Scripted(chat("new")), recording=path).text("x")
    await model("vendor/m", Scripted(chat("newer")), recording=path).text("x")
    monkeypatch.delenv(RECORD_ENV)
    lines = path.read_text(encoding="utf-8").splitlines()
    assert [json.loads(line)["result"]["content"] for line in lines] == ["new", "newer"]
    replay = RecordedCompletions.replay(path, settings=ClientRequestSettings(max_tokens=8192))
    assert (await replay.generate(system="", user="x")).content == "new"


async def test_record_missing_sends_only_what_the_recording_lacks_and_no_mode_sends_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(RECORD_ENV, raising=False)
    path = tmp_path / "triage.jsonl"
    await model("vendor/m", Scripted(chat("held")), recording=path).text("x")
    held = path.read_bytes()
    server = Scripted(chat("new"))
    # A key and a transport are there, and a miss with no mode set is still refused with nothing sent.
    with pytest.raises(RecordingRefused, match=f"{RECORD_ENV}=missing"):
        await model("vendor/m", server, recording=path).text("y")
    assert server.sent == [] and path.read_bytes() == held

    monkeypatch.setenv(RECORD_ENV, "missing")
    filling = model("vendor/m", server, recording=path)
    assert (await filling.text("x"), await filling.text("y")) == ("held", "new")
    assert len(server.sent) == 1 and path.read_bytes().startswith(held)

    monkeypatch.delenv(RECORD_ENV)
    replayed = Model("vendor/m", recording=path)
    assert (await replayed.text("x"), await replayed.text("y")) == ("held", "new")


def test_importing_the_model_module_reads_no_clock() -> None:
    script = (
        "import time\n"
        "def refuse(*a, **k):\n"
        "    raise AssertionError('the clock was read at import')\n"
        "time.time = refuse\n"
        "import threetears.evals.providers.model\n"
    )
    done = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, check=False)
    assert done.returncode == 0, done.stderr


@pytest.mark.testament_pin(
    clock="live",
    why="compares a file's mtime, stamped on the real clock, with the process's cached run start: both must be real",
)
async def test_the_run_start_is_read_on_first_use_and_kept(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "triage.jsonl"
    monkeypatch.delenv(RECORD_ENV, raising=False)
    await model("vendor/m", Scripted(chat("old")), recording=path).text("x")
    os.utime(path, (time.time() - 3600, time.time() - 3600))
    monkeypatch.setenv(RECORD_ENV, "1")
    await model("vendor/m", Scripted(chat("first")), recording=path).text("x")
    stamp = path.stat().st_mtime
    # a later call within the same run keeps what was written since the first check
    await model("vendor/m", Scripted(chat("second")), recording=path).text("x")
    assert path.stat().st_mtime >= stamp
    assert len(path.read_text(encoding="utf-8").splitlines()) == 2


#: A fresh process recording one file twice under ``THREETEARS_EVALS_RECORD=1``: the first model creates it, the second is built ten
#: seconds later, as a second eval deriving the same model is, and the count of lines the file kept is printed.
_RECORDS_A_NEW_FILE_TWICE: Final = """
import asyncio, os, sys, time
from pathlib import Path
from threetears.evals.kernel import RECORD_ENV
os.environ[RECORD_ENV] = "1"
from packages.evals.tests.test_providers_model import Scripted, chat, model
path = Path(sys.argv[1])
async def record() -> None:
    await model("vendor/m", Scripted(chat("first")), recording=path).text("x")
    clock = time.time
    time.time = lambda: clock() + 10
    await model("vendor/m", Scripted(chat("second")), recording=path).text("x")
asyncio.run(record())
print(len(path.read_text(encoding="utf-8").splitlines()))
"""


def test_a_file_this_run_created_is_never_read_as_an_earlier_run_s(tmp_path: Path) -> None:
    # A fresh process, so the run's start is unread when the first model is built, and the file does not exist yet.
    done = subprocess.run(
        [sys.executable, "-c", _RECORDS_A_NEW_FILE_TWICE, str(tmp_path / "new.jsonl")],
        capture_output=True,
        text=True,
        check=False,
        cwd=Path(__file__).resolve().parents[3],
    )
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "2", "the second model kept the first's line: the file is this run's"


async def test_an_openai_compatible_endpoint_reads_its_own_request_facts_not_openai_s() -> None:
    """The client keys a base_url's model per host, as every chat model ``threetears.models`` builds does: what is
    declared of a model on OpenAI's own API says nothing of the same id on a gateway."""
    from threetears.interfaces.negotiation import DeclaredFacts, SettingFacts, set_declared_facts_source

    no_temperature = DeclaredFacts(published=SettingFacts(accepts_temperature=False))
    before = set_declared_facts_source(
        lambda provider, model_id: (
            no_temperature if (provider, model_id) == ("openai", "keyed-m") else before(provider, model_id)
        )
    )
    try:
        gateway, direct = Scripted(chat()), Scripted(chat())
        await model("keyed-m", gateway, base_url="https://gw.example/v1", temperature=0.3).generate(system="", user="x")
        await model("keyed-m", direct, provider="openai", temperature=0.3).generate(system="", user="x")
    finally:
        set_declared_facts_source(before)

    assert gateway.sent[0][2]["temperature"] == 0.3, "the gateway is told only what was declared of it"
    assert "temperature" not in direct.sent[0][2], "OpenAI's own API is told what was declared of it"


async def test_a_deployment_s_override_reaches_what_generate_sends_over_what_was_published() -> None:
    """The client reads in the family's order: a deployment's override over what refusals taught over what the
    provider published. Published says no temperature; the override says one is taken; the request carries it."""
    from threetears.interfaces.negotiation import DeclaredFacts, SettingFacts, set_declared_facts_source

    declared = {
        "overridden-m": DeclaredFacts(
            override=SettingFacts(accepts_temperature=True), published=SettingFacts(accepts_temperature=False)
        ),
        "published-m": DeclaredFacts(published=SettingFacts(accepts_temperature=False)),
    }
    before = set_declared_facts_source(
        lambda provider, model_id: (
            declared[model_id] if provider == "openai" and model_id in declared else before(provider, model_id)
        )
    )
    try:
        overridden, published = Scripted(chat()), Scripted(chat())
        await model("overridden-m", overridden, provider="openai", temperature=0.3).generate(system="", user="x")
        await model("published-m", published, provider="openai", temperature=0.3).generate(system="", user="x")
    finally:
        set_declared_facts_source(before)

    assert overridden.sent[0][2]["temperature"] == 0.3, "the override wins over the published fact"
    assert "temperature" not in published.sent[0][2], "with no override, the published fact holds"
