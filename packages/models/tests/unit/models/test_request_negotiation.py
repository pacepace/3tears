"""Every chat model the factories build sends its body as the model takes it, and answers a refusal with a resend.

Each route is driven through its public factory against a scripted provider: the refusals are the 400s Claude
Sonnet 5.5 and 5.6 answered every metallm tool turn with, verbatim, and the model id is a fresh one no table could
name, so the only way a test passes is the negotiation reading the provider's own answer.
"""

from __future__ import annotations

import json
import socket
import sys
from collections.abc import Callable, Iterator
from typing import Any, Final
from uuid import uuid4

import httpx
import openrouter
import pytest
from langchain_anthropic import ChatAnthropic
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.tools import tool

from threetears.interfaces.negotiation import SettingFacts, publish_request_facts, shared_learned_settings
from threetears.interfaces.negotiation import request_facts as family_request_facts
from threetears.models import load_published_request_facts, request_facts
from threetears.models.providers.anthropic import create_anthropic_chat
from threetears.models.providers.openai import create_openai_chat
from threetears.models.providers.openrouter import create_openrouter_chat

from .provider_wire import AnthropicMessagesWire, ChatCompletionsWire, serve_http_handler

BINDING: Final = (
    "messages.1.content.0: Invalid `signature` in `thinking` block. The block is bound to a different conversation. "
    'Remove the block, or set `thinking.block_binding.prefix_mismatch_behavior` to "drop_block". That setting '
    "requires the `thinking-binding-controls-2026-08-01` value in the `anthropic-beta` header. The `system` prompt "
    "and the `tools` list both differ from when this block was created."
)
FORCED: Final = 'tool_choice: type "tool" and "any" are not supported for this model.'
DISABLED: Final = '"thinking.type.disabled" is not supported for this model. Use "thinking.type.adaptive" ...'
BETA: Final = "thinking-binding-controls-2026-08-01"


def anthropic_refusal(message: str) -> httpx.Response:
    return httpx.Response(400, json={"type": "error", "error": {"type": "invalid_request_error", "message": message}})


def chat_anthropic(model_name: str, **settings: Any) -> ChatAnthropic:
    """An Anthropic API-key model from the public factory, as the ``ChatAnthropic`` it is."""
    model = create_anthropic_chat(model_name, "sk-ant-api03-test", **settings)
    assert isinstance(model, ChatAnthropic)
    return model


@tool
def lookup(query: str) -> str:
    """Look a thing up.

    :param query: what to look up
    """
    return query


@pytest.fixture
def model_id() -> Iterator[str]:
    """A model id nothing has ever named, with what the process learned and published of it taken back after."""
    name = f"model-test-{uuid4().hex[:12]}"
    yield name
    for provider in ("anthropic", "openai", "openrouter"):
        shared_learned_settings().forget(provider, name)
        publish_request_facts(provider, name, SettingFacts())


class Scripted:
    """A provider that answers each request with the next scripted response, recording every request."""

    def __init__(self, *answers: Callable[[httpx.Request], httpx.Response]) -> None:
        self.answers = list(answers)
        self.requests: list[httpx.Request] = []

    @property
    def bodies(self) -> list[dict[str, Any]]:
        return [json.loads(request.content) for request in self.requests]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self.answers.pop(0)(request)


def anthropic_answer(streamed: bool = False) -> Callable[[httpx.Request], httpx.Response]:
    wire = AnthropicMessagesWire()

    def answer(request: httpx.Request) -> httpx.Response:
        model = json.loads(request.content)["model"]
        if streamed:
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=wire.events(model))
        return httpx.Response(200, headers={"content-type": "application/json"}, content=wire.answer(model))

    return answer


def refusing(message: str) -> Callable[[httpx.Request], httpx.Response]:
    return lambda _request: anthropic_refusal(message)


#: A conversation whose assistant turn replays a thinking block, as a tool loop does.
REPLAYED: Final = [
    HumanMessage("look it up"),
    AIMessage(
        content=[{"type": "thinking", "thinking": "I will look.", "signature": "sig"}, {"type": "text", "text": "ok"}]
    ),
    HumanMessage("again"),
]


@pytest.mark.parametrize("streamed", [False, True])
async def test_the_anthropic_route_answers_the_three_sonnet_refusals_and_the_next_call_goes_right_first(
    model_id: str, streamed: bool
) -> None:
    provider = Scripted(
        refusing(DISABLED), refusing(FORCED), refusing(BINDING), anthropic_answer(streamed), anthropic_answer(streamed)
    )
    with serve_http_handler(provider) as base_url:
        model = create_anthropic_chat(
            model_id, "sk-ant-api03-test", base_url=base_url, max_retries=0, thinking={"type": "disabled"}
        )
        bound = model.bind_tools([lookup], tool_choice="any")
        for _ in range(2):
            if streamed:
                assert [chunk async for chunk in bound.astream(REPLAYED)]
            else:
                await bound.ainvoke(REPLAYED)

    first, _, _, served, following = provider.bodies
    assert first["thinking"] == {"type": "disabled"}
    assert first["tool_choice"]["type"] == "any"
    assert served["thinking"] == {"type": "adaptive", "block_binding": {"prefix_mismatch_behavior": "drop_block"}}
    assert served["tool_choice"]["type"] == "auto"
    assert BETA in provider.requests[3].headers["anthropic-beta"]
    assert following == served, "what the refusals taught is sent first on the next call"
    assert BETA in provider.requests[4].headers["anthropic-beta"]
    known = request_facts("anthropic", model_id)
    assert (known.reasoning_disable, known.forced_tool_choice, known.thinking_binding) == (False, False, "drop_block")


async def test_an_anthropic_error_the_negotiation_does_not_read_reaches_the_caller_sent_once(model_id: str) -> None:
    provider = Scripted(refusing("messages: roles must alternate between user and assistant"))
    with serve_http_handler(provider) as base_url:
        model = create_anthropic_chat(model_id, "sk-ant-api03-test", base_url=base_url, max_retries=0)
        with pytest.raises(Exception, match="roles must alternate"):
            await model.ainvoke("hi")

    assert len(provider.requests) == 1


async def test_a_model_built_with_no_cap_takes_the_published_one_not_langchain_s_4096(model_id: str) -> None:
    unknown = chat_anthropic(model_id)
    assert unknown.max_tokens == 4096, "LangChain's fallback for a model it has no profile of"

    publish_request_facts("anthropic", model_id, SettingFacts(max_output_tokens=64000))
    built_after = chat_anthropic(model_id)
    named = chat_anthropic(model_id, max_tokens=1000)

    assert built_after.max_tokens == 64000
    assert named.max_tokens == 1000

    late = f"{model_id}-late"
    provider = Scripted(anthropic_answer(), anthropic_answer())
    try:
        with serve_http_handler(provider) as base_url:
            built_before = create_anthropic_chat(late, "sk-ant-api03-test", base_url=base_url, max_retries=0)
            capped = create_anthropic_chat(late, "sk-ant-api03-test", base_url=base_url, max_retries=0, max_tokens=500)
            publish_request_facts("anthropic", late, SettingFacts(max_output_tokens=32000))
            await built_before.ainvoke("hi")
            await capped.ainvoke("hi")
    finally:
        publish_request_facts("anthropic", late, SettingFacts())

    assert provider.bodies[0]["max_tokens"] == 32000, "a cap published after the build reaches the request"
    assert provider.bodies[1]["max_tokens"] == 500, "a cap the caller named is the caller's"


async def test_the_openai_route_drops_a_refused_parameter_and_sends_a_forced_call_as_auto(model_id: str) -> None:
    wire = ChatCompletionsWire()

    def unsupported(param: str, code: str = "unsupported_parameter") -> Callable[[httpx.Request], httpx.Response]:
        error = {"message": f"Unsupported parameter: '{param}'.", "param": param, "code": code, "type": "x"}
        return lambda _request: httpx.Response(400, json={"error": error})

    provider = Scripted(unsupported("top_p"), unsupported("tool_choice", "unsupported_value"), wire.handle)
    transport = httpx.MockTransport(provider)
    model = create_openai_chat(
        model_id,
        "sk-test",
        max_retries=0,
        top_p=0.5,
        http_client=httpx.Client(transport=transport),
        http_async_client=httpx.AsyncClient(transport=transport),
    )
    await model.bind_tools([lookup], tool_choice="required").ainvoke("hi")

    first, second, served = provider.bodies
    assert first["top_p"] == 0.5 and first["tool_choice"] == "required"
    assert "top_p" not in second
    assert "top_p" not in served and served["tool_choice"] == "auto"
    known = request_facts("openai", model_id)
    assert known.refused_parameters == frozenset({"top_p"}) and known.forced_tool_choice is False


async def test_the_openrouter_route_answers_an_upstream_refusal_it_relays(model_id: str) -> None:
    wire = ChatCompletionsWire()
    raw = json.dumps({"type": "error", "error": {"type": "invalid_request_error", "message": FORCED}})
    relayed = {"error": {"code": 400, "message": "Provider returned error", "metadata": {"raw": raw}}}
    provider = Scripted(lambda _request: httpx.Response(400, json=relayed), wire.handle)
    transport = httpx.MockTransport(provider)
    sdk = openrouter.OpenRouter(
        api_key="sk-or-test",
        client=httpx.Client(transport=transport),
        async_client=httpx.AsyncClient(transport=transport),
    )
    model = create_openrouter_chat(model_id, "sk-or-test", max_retries=0, client=sdk)

    await model.bind_tools([lookup], tool_choice="required").ainvoke("hi")

    refused, served = provider.bodies
    assert refused["tool_choice"] == "required"
    assert served["tool_choice"] == "auto"
    assert request_facts("openrouter", model_id).forced_tool_choice is False


# parity-with: threetears.models.price_lookup.HttpClient
class FakeHttpClient:
    """A client of one ``get``, answering one URL with one JSON body."""

    def __init__(self, payload: dict[str, Any]) -> None:
        self.payload = payload
        self.urls: list[str] = []

    async def get(self, url: str, /) -> httpx.Response:
        self.urls.append(url)
        return httpx.Response(200, json=self.payload, request=httpx.Request("GET", url))


async def test_a_host_loads_what_anthropic_publishes_and_every_model_reads_it(model_id: str) -> None:
    listing = {
        "data": [
            {
                "id": model_id,
                "type": "model",
                "max_tokens": 128000,
                "capabilities": {
                    "thinking": {
                        "supported": True,
                        "types": {
                            "enabled": {"supported": False},
                            "adaptive": {"supported": True},
                            "disabled": {"supported": False},
                        },
                    }
                },
            }
        ],
        "has_more": False,
    }

    load = await load_published_request_facts("anthropic", client=FakeHttpClient(listing), max_age_seconds=0)

    assert load.ok
    known = request_facts("anthropic", model_id)
    assert (known.max_output_tokens, known.reasoning_disable, known.reasoning_budget) == (128000, False, False)
    assert chat_anthropic(model_id).max_tokens == 128000
    shared = family_request_facts("anthropic", model_id)
    assert (shared.max_output_tokens, shared.reasoning_disable) == (128000, False), "what the evals client reads too"


async def test_a_host_loads_what_openrouter_publishes(model_id: str) -> None:
    listing = {
        "data": [
            {
                "id": model_id,
                "supported_parameters": ["max_tokens", "tools", "temperature"],
                "top_provider": {"max_completion_tokens": 16000},
            }
        ]
    }

    load = await load_published_request_facts("openrouter", client=FakeHttpClient(listing))

    assert load.ok
    known = request_facts("openrouter", model_id)
    assert known.max_output_tokens == 16000
    assert known.forced_tool_choice is False and "top_p" in known.refused_parameters
    assert known.accepts_temperature is None


async def test_a_provider_with_no_catalogue_says_so() -> None:
    load = await load_published_request_facts("openai")

    assert not load.ok and load.failure is not None and "learned as they come" in load.failure


async def test_an_openai_model_built_with_no_client_is_negotiated_too(model_id: str) -> None:
    """The client the factory builds in LangChain's place carries the flow, as a caller's own does."""
    error = {"message": "Unsupported parameter: 'seed'.", "param": "seed", "code": "unsupported_parameter", "type": "x"}
    provider = Scripted(lambda _request: httpx.Response(400, json={"error": error}), ChatCompletionsWire().handle)
    with serve_http_handler(provider) as base_url:
        model = create_openai_chat(model_id, "sk-test", base_url=f"{base_url}/v1", max_retries=0, seed=7)
        await model.ainvoke("hi")

    refused, served = provider.bodies
    assert refused["seed"] == 7 and "seed" not in served


#: LangChain's keepalive profile for its default OpenAI clients on Linux (langchain-openai 1.6): SO_KEEPALIVE, then
#: TCP_KEEPIDLE 60 s, TCP_KEEPINTVL 10 s, TCP_KEEPCNT 3 and TCP_USER_TIMEOUT 120,000 ms.
LINUX_KEEPALIVE: Final = [
    (socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1),
    (socket.IPPROTO_TCP, 4, 60),
    (socket.IPPROTO_TCP, 5, 10),
    (socket.IPPROTO_TCP, 6, 3),
    (socket.IPPROTO_TCP, 18, 120_000),
]


def built_transports(monkeypatch: pytest.MonkeyPatch, **settings: Any) -> list[dict[str, Any]]:
    """The keyword arguments each transport of an OpenAI model built with no client was made with."""
    made: list[dict[str, Any]] = []
    for name in ("HTTPTransport", "AsyncHTTPTransport"):
        real = getattr(httpx, name)

        def recording(*args: Any, _real: Any = real, **kwargs: Any) -> Any:
            made.append(kwargs)
            return _real(*args, **kwargs)

        monkeypatch.setattr(httpx, name, recording)
    create_openai_chat("gpt-test", "sk-test", base_url=f"https://{uuid4().hex}.example/v1", **settings)
    return made


@pytest.mark.skipif(sys.platform != "linux", reason="pins the Linux option numbers")
def test_the_clients_built_in_langchain_s_place_carry_its_keepalive_socket_options(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr("urllib.request.getproxies", dict)
    monkeypatch.delenv("LANGCHAIN_OPENAI_TCP_KEEPALIVE", raising=False)

    made = built_transports(monkeypatch)

    assert [kwargs["socket_options"] for kwargs in made] == [LINUX_KEEPALIVE, LINUX_KEEPALIVE], "sync and async"
    monkeypatch.setenv("LANGCHAIN_OPENAI_TCP_KEEPIDLE", "30")
    assert built_transports(monkeypatch)[0]["socket_options"][1] == (socket.IPPROTO_TCP, 4, 30)
    monkeypatch.setenv("LANGCHAIN_OPENAI_TCP_KEEPALIVE", "0")
    assert built_transports(monkeypatch) == [], "turned off, the clients take httpx's own transport"
    explicit = [(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)]
    assert built_transports(monkeypatch, http_socket_options=explicit)[0]["socket_options"] == explicit


def test_a_proxy_in_the_environment_keeps_httpx_s_own_transport(monkeypatch: pytest.MonkeyPatch) -> None:
    """A custom transport turns httpx's proxy reading off, so with a proxy configured none is built, as LangChain."""
    monkeypatch.delenv("LANGCHAIN_OPENAI_TCP_KEEPALIVE", raising=False)
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.invalid:3128")

    assert built_transports(monkeypatch) == []
