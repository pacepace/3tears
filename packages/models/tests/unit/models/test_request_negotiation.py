"""Every chat model the factories build sends its body as the model takes it, and answers a refusal with a resend.

Each route is driven through its public factory against a scripted provider: the refusals are the 400s Claude
Sonnet 5.5 and 5.6 answered every metallm tool turn with, verbatim, and the model id is a fresh one no table could
name, so the only way a test passes is the negotiation reading the provider's own answer.
"""

from __future__ import annotations

import contextlib
import http.server
import json
import socket
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator
from typing import Any, Final
from uuid import uuid4

import httpx
import openrouter
import pytest
from langchain_anthropic import ChatAnthropic
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.tools import tool
from langchain_openai import ChatOpenAI
from pydantic import SecretStr

from threetears.evals.providers import Model
from threetears.interfaces.negotiation import SettingFacts, SettingRefusal, shared_learned_settings
from threetears.interfaces.negotiation import request_facts as family_request_facts
from threetears.models import (
    DEFAULT_FAST_MODEL,
    ModelCapabilities,
    ModelTier,
    ModelType,
    list_capabilities,
    register_capabilities,
    CapabilityOverride,
    load_published_request_facts,
    register_capability_override,
    register_published_capabilities,
    request_facts,
    unregister_capability_override,
    unregister_published_capabilities,
)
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

#: The environment variables a proxy is read from, cleared where a test needs the direct route.
PROXY_VARIABLES: Final = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy")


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
    """A model id nothing has ever named, with what the process learned and registered of it taken back after."""
    name = f"model-test-{uuid4().hex[:12]}"
    yield name
    for provider in ("anthropic", "openai", "openrouter", "router"):
        shared_learned_settings().forget(provider, name)
    unregister_published_capabilities(name)
    unregister_capability_override(name)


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

#: How a route test calls the model: each of a chat model's ways of sending, so the sync seams are driven too.
CALLS: Final = ("invoke", "ainvoke", "stream", "astream")


async def call(model: Any, how: str, messages: Any) -> None:  # noqa: ANN401 -- a bound chat model
    """Send ``messages`` through ``model`` the way ``how`` names, and read the whole answer."""
    if how == "invoke":
        model.invoke(messages)
    elif how == "ainvoke":
        await model.ainvoke(messages)
    elif how == "stream":
        assert list(model.stream(messages))
    else:
        assert [chunk async for chunk in model.astream(messages)]


@pytest.mark.parametrize("how", CALLS)
async def test_the_anthropic_route_answers_the_sonnet_refusals_and_the_next_call_goes_right_first(
    model_id: str, how: str
) -> None:
    """Sonnet refused thinking disabled, then the forced tool call beside the adaptive thinking sent for it, then the
    bound replayed block. The resend for the first sends the forced call as auto, the API taking none beside thinking,
    so the second never comes."""
    streamed = how in ("stream", "astream")
    provider = Scripted(refusing(DISABLED), refusing(BINDING), anthropic_answer(streamed), anthropic_answer(streamed))
    with serve_http_handler(provider) as base_url:
        model = create_anthropic_chat(
            model_id, "sk-ant-api03-test", base_url=base_url, max_retries=0, thinking={"type": "disabled"}
        )
        bound = model.bind_tools([lookup], tool_choice="any")
        for _ in range(2):
            await call(bound, how, REPLAYED)

    first, rethought, served, following = provider.bodies
    assert first["thinking"] == {"type": "disabled"}
    assert first["tool_choice"]["type"] == "any"
    assert rethought["thinking"] == {"type": "adaptive"} and rethought["tool_choice"]["type"] == "auto"
    assert served["thinking"] == {"type": "adaptive", "block_binding": {"prefix_mismatch_behavior": "drop_block"}}
    assert served["tool_choice"]["type"] == "auto"
    assert BETA in provider.requests[2].headers["anthropic-beta"]
    assert following == served, "what the refusals taught is sent first on the next call"
    assert BETA in provider.requests[3].headers["anthropic-beta"]
    key = f"anthropic@{httpx.URL(base_url).host}"
    known = request_facts(key, model_id)
    assert (known.reasoning_disable, known.forced_tool_choice, known.thinking_binding) == (False, None, "drop_block")
    shared_learned_settings().forget(key, model_id)


async def test_an_anthropic_endpoint_keeps_its_own_facts_apart_from_anthropic_s(model_id: str) -> None:
    """A gateway's refusal is learned for the gateway alone, and what Anthropic publishes reaches Anthropic's key only."""
    register_published_capabilities(model_id, CapabilityOverride(reasoning_disable=False))
    provider = Scripted(refusing(FORCED), anthropic_answer())
    with serve_http_handler(provider) as base_url:
        gateway = create_anthropic_chat(model_id, "sk-ant-api03-test", base_url=base_url, max_retries=0)
        await gateway.bind_tools([lookup], tool_choice="any").ainvoke("hi")
    key = f"anthropic@{httpx.URL(base_url).host}"

    assert request_facts(key, model_id).forced_tool_choice is False
    assert request_facts("anthropic", model_id).forced_tool_choice is None, "Anthropic's own API learned nothing"
    assert request_facts("anthropic", model_id).reasoning_disable is False
    assert request_facts(key, model_id).reasoning_disable is None, "the Models API speaks for Anthropic's API alone"
    shared_learned_settings().forget(key, model_id)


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

    register_published_capabilities(model_id, CapabilityOverride(max_output_tokens=64000))
    assert chat_anthropic(model_id).max_tokens == 64000
    assert chat_anthropic(model_id, max_tokens=1000).max_tokens == 1000

    late = f"{model_id}-late"
    key = ""
    provider = Scripted(anthropic_answer(), anthropic_answer(), anthropic_answer(), anthropic_answer())
    try:
        with serve_http_handler(provider) as base_url:
            built_before = create_anthropic_chat(late, "sk-ant-api03-test", base_url=base_url, max_retries=0)
            capped = create_anthropic_chat(late, "sk-ant-api03-test", base_url=base_url, max_retries=0, max_tokens=500)
            # A cap the endpoint taught after the build (a refusal naming the model's own), for the endpoint the
            # models were built for.
            key = f"anthropic@{httpx.URL(base_url).host}"
            shared_learned_settings().learn(
                key, late, [SettingRefusal("max_tokens", "m", limit=32000)], declared=SettingFacts(), sent="m"
            )
            await built_before.ainvoke("hi")
            await capped.ainvoke("hi")
            await built_before.bind(max_tokens=4096).ainvoke("hi")
            await built_before.ainvoke("hi", max_tokens=700)
    finally:
        shared_learned_settings().forget(key, late)

    sent = [body["max_tokens"] for body in provider.bodies]
    assert sent[0] == 32000, "a cap learned after the build reaches a model whose caller named none"
    assert sent[1] == 500, "a cap the caller named at build is the caller's"
    assert sent[2] == 4096, "a cap bound per call is the caller's, even when it equals LangChain's fallback"
    assert sent[3] == 700, "a cap passed with the call is the caller's"


def openai_refusal(param: str, code: str = "unsupported_parameter") -> Callable[[httpx.Request], httpx.Response]:
    error = {"message": f"Unsupported parameter: '{param}'.", "param": param, "code": code, "type": "x"}
    return lambda _request: httpx.Response(400, json={"error": error})


@pytest.mark.parametrize("how", ("invoke", "ainvoke"))
async def test_the_openai_route_drops_a_refused_parameter_and_sends_a_forced_call_as_auto(
    model_id: str, how: str
) -> None:
    provider = Scripted(
        openai_refusal("top_p"), openai_refusal("tool_choice", "unsupported_value"), ChatCompletionsWire().handle
    )
    transport = httpx.MockTransport(provider)
    model = create_openai_chat(
        model_id,
        "sk-test",
        max_retries=0,
        top_p=0.5,
        http_client=httpx.Client(transport=transport),
        http_async_client=httpx.AsyncClient(transport=transport),
    )
    await call(model.bind_tools([lookup], tool_choice="required"), how, "hi")

    first, second, served = provider.bodies
    assert first["top_p"] == 0.5 and first["tool_choice"] == "required"
    assert "top_p" not in second
    assert "top_p" not in served and served["tool_choice"] == "auto"
    known = request_facts("openai", model_id)
    assert known.refused_parameters == frozenset({"top_p"}) and known.forced_tool_choice is False


@pytest.mark.parametrize("how", ("invoke", "ainvoke"))
async def test_the_openrouter_route_answers_an_upstream_refusal_it_relays(model_id: str, how: str) -> None:
    raw = json.dumps({"type": "error", "error": {"type": "invalid_request_error", "message": FORCED}})
    relayed = {"error": {"code": 400, "message": "Provider returned error", "metadata": {"raw": raw}}}
    provider = Scripted(lambda _request: httpx.Response(400, json=relayed), ChatCompletionsWire().handle)
    transport = httpx.MockTransport(provider)
    sdk = openrouter.OpenRouter(
        api_key="sk-or-test",
        client=httpx.Client(transport=transport),
        async_client=httpx.AsyncClient(transport=transport),
    )
    model = create_openrouter_chat(model_id, "sk-or-test", max_retries=0, client=sdk)

    await call(model.bind_tools([lookup], tool_choice="required"), how, "hi")

    refused, served = provider.bodies
    assert refused["tool_choice"] == "required"
    assert served["tool_choice"] == "auto"
    assert request_facts("openrouter", model_id).forced_tool_choice is False


async def test_one_caller_client_shared_by_two_endpoints_keeps_each_endpoint_s_facts(model_id: str) -> None:
    """The flow reads the endpoint off each request, so a client two models share keys each request by its own."""
    provider = Scripted(openai_refusal("seed"), ChatCompletionsWire().handle, ChatCompletionsWire().handle)
    transport = httpx.MockTransport(provider)
    sync, async_ = httpx.Client(transport=transport), httpx.AsyncClient(transport=transport)
    first = create_openai_chat(
        model_id, "k", base_url="https://one.example/v1", seed=1, http_client=sync, http_async_client=async_
    )
    second = create_openai_chat(
        model_id, "k", base_url="https://two.example/v1", seed=1, http_client=sync, http_async_client=async_
    )
    await first.ainvoke("hi")
    await second.ainvoke("hi")

    assert "seed" in request_facts("openai@one.example", model_id).refused_parameters
    assert provider.bodies[2]["seed"] == 1, "the second endpoint is sent what it was asked"
    shared_learned_settings().forget("openai@one.example", model_id)


def test_a_deployment_s_override_reaches_a_built_model_and_the_evals_client_alike(model_id: str) -> None:
    """One reader of what is known: an override a host sets is what every client in the family reads."""
    register_capability_override(model_id, CapabilityOverride(reasoning_disable=False, max_output_tokens=12345))

    assert request_facts is family_request_facts, "threetears.models re-exports the one reader"
    assert family_request_facts("anthropic", model_id).reasoning_disable is False
    with pytest.raises(ValueError, match="cannot have thinking disabled"):
        Model(model_id, provider="anthropic", api_key="k", effort="none", turn_recording="unused-turns.jsonl")
    assert chat_anthropic(model_id).max_tokens == 12345, "a chat model built here reads the same override"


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


@pytest.fixture
def direct(monkeypatch: pytest.MonkeyPatch) -> None:
    """No proxy in the environment: the route LangChain applies its socket options on."""
    for name in (*PROXY_VARIABLES, "OPENAI_PROXY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr("urllib.request.getproxies", dict)
    monkeypatch.delenv("LANGCHAIN_OPENAI_TCP_KEEPALIVE", raising=False)


@pytest.mark.parametrize("how", ("invoke", "ainvoke"))
async def test_an_openai_model_built_with_no_client_is_negotiated_too(direct: None, model_id: str, how: str) -> None:
    """The clients LangChain's builders make for the factory carry the flow, as a caller's own does."""
    provider = Scripted(openai_refusal("seed"), ChatCompletionsWire().handle)
    with serve_http_handler(provider) as base_url:
        model = create_openai_chat(model_id, "sk-test", base_url=f"{base_url}/v1", max_retries=0, seed=7)
        await call(model, how, "hi")

    refused, served = provider.bodies
    assert refused["seed"] == 7 and "seed" not in served


#: The TCP options a connection's socket is read for: SO_KEEPALIVE, and on Linux TCP_KEEPIDLE, TCP_KEEPINTVL,
#: TCP_KEEPCNT and TCP_USER_TIMEOUT.
SOCKET_OPTIONS: Final = [(socket.SOL_SOCKET, socket.SO_KEEPALIVE)] + (
    [(socket.IPPROTO_TCP, number) for number in (4, 5, 6, 18)] if sys.platform == "linux" else []
)


class RecordingSocket(socket.socket):
    """A connection's socket that keeps every option set on it, read after the connection is gone."""

    set_options: list[tuple[int, int, int]]

    def setsockopt(self, level: int, option: int, value: Any, *rest: Any) -> None:  # noqa: ANN401 -- the stdlib's
        self.set_options.append((level, option, value))
        super().setsockopt(level, option, value, *rest)


def connection_options(monkeypatch: pytest.MonkeyPatch, model: BaseChatModel) -> list[tuple[int, int, int]]:
    """The TCP options set on the socket ``model``'s request went out on, as the transport set them."""
    opened: list[RecordingSocket] = []
    real = socket.create_connection

    def recording(*args: Any, **kwargs: Any) -> socket.socket:
        plain = real(*args, **kwargs)
        sock = RecordingSocket(plain.family, plain.type, plain.proto, fileno=plain.detach())
        sock.set_options = []
        opened.append(sock)
        return sock

    monkeypatch.setattr(socket, "create_connection", recording)
    model.invoke("hi")
    monkeypatch.setattr(socket, "create_connection", real)
    assert opened, "the request opened a connection"
    return [option for option in opened[-1].set_options if option[:2] in SOCKET_OPTIONS]


def test_the_clients_built_for_langchain_carry_langchain_s_own_socket_options(
    direct: None, monkeypatch: pytest.MonkeyPatch, model_id: str
) -> None:
    """Read off the sockets themselves: a model built here and a ChatOpenAI LangChain builds alone open the same."""
    provider = Scripted(*(ChatCompletionsWire().handle for _ in range(4)))
    with serve_http_handler(provider) as base_url:
        url = f"{base_url}/v1"
        ours = connection_options(monkeypatch, create_openai_chat(model_id, "k", base_url=url, max_retries=0))
        langchain_s = connection_options(monkeypatch, ChatOpenAI(model=model_id, api_key=SecretStr("k"), base_url=url))
        monkeypatch.setenv("LANGCHAIN_OPENAI_TCP_KEEPIDLE", "30")
        tuned = connection_options(monkeypatch, create_openai_chat(model_id, "k", base_url=url, max_retries=0))
        monkeypatch.setenv("LANGCHAIN_OPENAI_TCP_KEEPALIVE", "0")
        off = connection_options(monkeypatch, create_openai_chat(model_id, "k", base_url=url, max_retries=0))

    assert ours == langchain_s
    assert ours[0] == (socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
    if sys.platform == "linux":
        assert [value for _, _, value in ours[1:]] == [60, 10, 3, 120_000]
        assert tuned[1][2] == 30
    assert off == [], "turned off, no socket option is set"


@contextlib.contextmanager
def serve_proxy(handler: Callable[[httpx.Request], httpx.Response]) -> Iterator[str]:
    """An HTTP proxy on a loopback port: each request it relays is handed to ``handler`` with its absolute URL."""

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802 -- the stdlib's dispatch name
            content = self.rfile.read(int(self.headers["content-length"]))
            response = handler(httpx.Request("POST", self.path, headers=dict(self.headers.items()), content=content))
            payload = response.read()
            self.send_response(response.status_code)
            self.send_header("content-type", response.headers.get("content-type", "application/json"))
            self.send_header("content-length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format: str, *args: Any) -> None:
            del format, args

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


@pytest.mark.parametrize("named", [True, False], ids=["openai_proxy", "OPENAI_PROXY"])
@pytest.mark.parametrize("how", ("invoke", "ainvoke"))
async def test_an_openai_model_behind_a_proxy_builds_and_is_negotiated(
    direct: None, monkeypatch: pytest.MonkeyPatch, model_id: str, how: str, named: bool
) -> None:
    """A proxy (passed, or in the environment) builds a model as LangChain does, and its requests are negotiated."""
    provider = Scripted(openai_refusal("seed"), ChatCompletionsWire().handle)
    with serve_proxy(provider) as proxy:
        settings: dict[str, Any] = {"openai_proxy": proxy} if named else {}
        if not named:
            monkeypatch.setenv("OPENAI_PROXY", proxy)
        model = create_openai_chat(
            model_id, "k", base_url="http://upstream.invalid/v1", max_retries=0, seed=7, **settings
        )
        await call(model, how, "hi")

    refused, served = provider.bodies
    assert str(provider.requests[0].url) == "http://upstream.invalid/v1/chat/completions", "it went through the proxy"
    assert refused["seed"] == 7 and "seed" not in served
    shared_learned_settings().forget("openai@upstream.invalid", model_id)


# --- a static row decides nothing a request carries --------------------------------------------------------------

#: A real static row with an output cap: the family's fast default, and an OpenRouter row whose 8,192 is a guess.
ANTHROPIC_ROW: Final = DEFAULT_FAST_MODEL
ROUTER_ROW: Final = "deepseek/deepseek-chat-v3-0324"


@pytest.mark.parametrize("how", ("invoke", "ainvoke"))
async def test_a_static_row_s_cap_never_clamps_an_explicit_one(how: str) -> None:
    anthropic_provider = Scripted(anthropic_answer())
    with serve_http_handler(anthropic_provider) as base_url:
        await call(
            create_anthropic_chat(ANTHROPIC_ROW, "k", base_url=base_url, max_retries=0, max_tokens=100_000), how, "hi"
        )
    router_provider = Scripted(ChatCompletionsWire().handle)
    transport = httpx.MockTransport(router_provider)
    sdk = openrouter.OpenRouter(
        api_key="k", client=httpx.Client(transport=transport), async_client=httpx.AsyncClient(transport=transport)
    )
    await call(create_openrouter_chat(ROUTER_ROW, "k", max_retries=0, client=sdk, max_tokens=20_000), how, "hi")

    assert anthropic_provider.bodies[0]["max_tokens"] == 100_000, "the row says 64,000"
    assert router_provider.bodies[0]["max_tokens"] == 20_000, "the row says 8,192"


def test_a_model_built_with_no_cap_takes_no_static_row_s_cap(model_id: str) -> None:
    """A row's cap describes the model for the registry; it is not what a request is sent with."""
    assert request_facts("anthropic", ANTHROPIC_ROW).max_output_tokens is None
    assert request_facts("openrouter", ROUTER_ROW).max_output_tokens is None
    register_capabilities(
        model_id,
        ModelCapabilities(
            model_name=model_id,
            provider_name="anthropic",
            model_type=ModelType.CHAT,
            model_tier=ModelTier.SMALL,
            max_output_tokens=777,
        ),
    )
    assert chat_anthropic(model_id).max_tokens == 4096, "LangChain's own fallback, not the row's 777"


def test_every_anthropic_row_s_cap_is_the_one_langchain_s_profile_states() -> None:
    """The rows' caps are copied from the authoritative profile, and held to it, so the registry never disagrees."""
    held = 0
    for model_name, caps in list_capabilities().items():
        if caps.provider_name != "anthropic" or caps.max_output_tokens is None:
            continue
        profile = chat_anthropic(model_name).profile or {}
        if "max_output_tokens" in profile:
            assert caps.max_output_tokens == profile["max_output_tokens"], model_name
            held += 1
    assert held >= 4, "the walk read the family's rows"


# --- the Responses API ---------------------------------------------------------------------------------------------


def responses_answer(request: httpx.Request) -> httpx.Response:
    """A Responses API answer as the SDK reads it: one assistant message of text."""
    model = json.loads(request.content)["model"]
    message = {
        "type": "message",
        "id": "msg_1",
        "role": "assistant",
        "status": "completed",
        "content": [{"type": "output_text", "text": "ok", "annotations": []}],
    }
    answer = {
        "id": "resp_1",
        "object": "response",
        "created_at": 1790000000,
        "model": model,
        "output": [message],
        "parallel_tool_calls": True,
        "tool_choice": "auto",
        "tools": [],
        "status": "completed",
        "usage": {
            "input_tokens": 3,
            "output_tokens": 1,
            "total_tokens": 4,
            "input_tokens_details": {"cached_tokens": 0},
            "output_tokens_details": {"reasoning_tokens": 0},
        },
    }
    return httpx.Response(200, json=answer)


@pytest.mark.parametrize("how", ("invoke", "ainvoke"))
async def test_a_gpt_6_tool_call_lang_chain_sends_to_the_responses_api_is_negotiated(how: str) -> None:
    model_id = f"gpt-6-{uuid4().hex[:8]}"
    provider = Scripted(
        openai_refusal("temperature"), openai_refusal("tool_choice", "unsupported_value"), responses_answer
    )
    transport = httpx.MockTransport(provider)
    model = create_openai_chat(
        model_id,
        "sk-test",
        max_retries=0,
        temperature=0.2,
        http_client=httpx.Client(transport=transport),
        http_async_client=httpx.AsyncClient(transport=transport),
    )
    try:
        await call(model.bind_tools([lookup], tool_choice="required"), how, "hi")
    finally:
        shared_learned_settings().forget("openai", model_id)

    assert all(request.url.path.endswith("/responses") for request in provider.requests), "LangChain chose it"
    first, second, served = provider.bodies
    assert first["temperature"] == 0.2 and first["tool_choice"] == "required"
    assert "temperature" not in second
    assert "temperature" not in served and served["tool_choice"] == "auto"


# --- a call out of resends keeps what it proved, on every seam ------------------------------------------------------

#: Five sampling parameters, one more than a call answers.
FIVE: Final = ("top_p", "seed", "presence_penalty", "frequency_penalty", "top_logprobs")


def five_refusals() -> list[Callable[[httpx.Request], httpx.Response]]:
    return [openai_refusal(name) for name in FIVE]


def anthropic_parameter_refusal(name: str) -> Callable[[httpx.Request], httpx.Response]:
    return refusing(f"`{name}` is not supported for this model.")


@pytest.mark.parametrize("how", ("invoke", "ainvoke"))
async def test_the_anthropic_route_out_of_resends_keeps_what_it_proved(model_id: str, how: str) -> None:
    # stop_sequences is no such parameter: dropping it would send another request, so its refusal is raised
    names = ("top_p", "top_k", "container", "inference_geo", "service_tier")
    provider = Scripted(
        *(anthropic_parameter_refusal(name) for name in names),
        anthropic_parameter_refusal(names[-1]),
        anthropic_answer(),
    )
    settings: dict[str, Any] = {
        "top_p": 0.5,
        "top_k": 3,
        "inference_geo": "us",
        "container": "c",
        "model_kwargs": {"service_tier": "auto"},
    }
    with serve_http_handler(provider) as base_url:
        model = create_anthropic_chat(model_id, "k", base_url=base_url, max_retries=0, **settings)
        with pytest.raises(Exception, match=names[-1]):
            await call(model, how, "hi")
        key = f"anthropic@{httpx.URL(base_url).host}"
        assert request_facts(key, model_id).refused_parameters == frozenset(names[:4])
        await call(model, how, "hi")
    shared_learned_settings().forget(key, model_id)

    assert len(provider.requests) == 7, "five on the first call, two on the next"
    assert not set(names[:4]) & set(provider.bodies[5]), "the next call starts past what the first proved"


@pytest.mark.parametrize("how", ("invoke", "ainvoke"))
async def test_the_openai_route_out_of_resends_keeps_what_it_proved(model_id: str, how: str) -> None:
    provider = Scripted(*five_refusals(), openai_refusal(FIVE[-1]), ChatCompletionsWire().handle)
    transport = httpx.MockTransport(provider)
    model = create_openai_chat(
        model_id,
        "k",
        max_retries=0,
        top_p=0.5,
        seed=1,
        presence_penalty=0.1,
        frequency_penalty=0.1,
        top_logprobs=1,
        http_client=httpx.Client(transport=transport),
        http_async_client=httpx.AsyncClient(transport=transport),
    )
    with pytest.raises(Exception, match=FIVE[-1]):
        await call(model, how, "hi")
    assert request_facts("openai", model_id).refused_parameters == frozenset(FIVE[:4])
    await call(model, how, "hi")

    assert len(provider.requests) == 7
    assert not set(FIVE[:4]) & set(provider.bodies[5])


@pytest.mark.parametrize("how", ("invoke", "ainvoke"))
async def test_the_openrouter_route_out_of_resends_keeps_what_it_proved(model_id: str, how: str) -> None:
    def relayed(name: str) -> Callable[[httpx.Request], httpx.Response]:
        upstream = {
            "error": {"message": f"Unsupported parameter: '{name}'.", "param": name, "code": "unsupported_parameter"}
        }
        body = {"error": {"code": 400, "message": "Provider returned error", "metadata": {"raw": json.dumps(upstream)}}}
        return lambda _request: httpx.Response(400, json=body)

    names = ("top_p", "seed", "presence_penalty", "frequency_penalty", "repetition_penalty")
    provider = Scripted(*(relayed(name) for name in names), relayed(names[-1]), ChatCompletionsWire().handle)
    transport = httpx.MockTransport(provider)
    sdk = openrouter.OpenRouter(
        api_key="k", client=httpx.Client(transport=transport), async_client=httpx.AsyncClient(transport=transport)
    )
    model = create_openrouter_chat(
        model_id,
        "k",
        max_retries=0,
        client=sdk,
        top_p=0.5,
        seed=1,
        presence_penalty=0.1,
        frequency_penalty=0.1,
        model_kwargs={"repetition_penalty": 1.1},
    )
    with pytest.raises(Exception, match="Provider returned error"):
        await call(model, how, "hi")
    assert request_facts("openrouter", model_id).refused_parameters == frozenset(names[:4])
    await call(model, how, "hi")

    assert len(provider.requests) == 7
    assert not set(names[:4]) & set(provider.bodies[5])


# --- a caller's own clients ------------------------------------------------------------------------------------------


async def test_a_caller_s_client_that_carries_an_auth_of_its_own_is_sent_unnegotiated(model_id: str) -> None:
    provider = Scripted(openai_refusal("seed"))
    transport = httpx.MockTransport(provider)
    model = create_openai_chat(
        model_id,
        "k",
        max_retries=0,
        seed=1,
        http_client=httpx.Client(transport=transport, auth=("user", "secret")),
        http_async_client=httpx.AsyncClient(transport=transport, auth=("user", "secret")),
    )
    with pytest.raises(Exception, match="seed"):
        await model.ainvoke("hi")

    assert len(provider.requests) == 1, "sent once, as built: the caller's auth is theirs"


async def test_a_caller_who_passes_one_client_gets_the_other_built_and_both_negotiated(
    direct: None, model_id: str
) -> None:
    provider = Scripted(openai_refusal("seed"), ChatCompletionsWire().handle)
    with serve_http_handler(provider) as base_url:
        model = create_openai_chat(
            model_id,
            "k",
            base_url=f"{base_url}/v1",
            max_retries=0,
            seed=1,
            http_client=httpx.Client(transport=httpx.MockTransport(lambda _request: httpx.Response(500))),
        )
        await model.ainvoke("hi")

    refused, served = provider.bodies
    assert refused["seed"] == 1 and "seed" not in served


#: A host registers its own source, then imports threetears.models, whose source answers over it.
_HOST_SOURCE_PROBE = (
    "from threetears.interfaces.negotiation import DeclaredFacts, SettingFacts, set_declared_facts_source\n"
    "set_declared_facts_source(lambda provider, model: DeclaredFacts(published=SettingFacts(forced_tool_choice=False)))\n"
    "import threetears.models\n"
    "from threetears.models import request_facts\n"
    "assert request_facts('anthropic', 'host-declared-m').forced_tool_choice is False, 'the host source still answers'\n"
)


def test_a_source_a_host_registered_before_importing_models_still_answers() -> None:
    result = subprocess.run(
        [sys.executable, "-c", _HOST_SOURCE_PROBE], capture_output=True, text=True, check=False, timeout=120
    )
    assert result.returncode == 0, result.stderr


async def test_a_model_openrouter_stops_listing_loses_its_listing(model_id: str) -> None:
    """Each read of the list is the whole current answer: a delisted model keeps nothing the old list said."""
    listed = {
        "data": [
            {"id": model_id, "supported_parameters": ["max_tokens"], "top_provider": {"max_completion_tokens": 9000}}
        ]
    }
    await load_published_request_facts("openrouter", client=FakeHttpClient(listed))
    assert request_facts("openrouter", model_id).max_output_tokens == 9000

    await load_published_request_facts("openrouter", client=FakeHttpClient({"data": []}))

    assert request_facts("openrouter", model_id) == SettingFacts()
