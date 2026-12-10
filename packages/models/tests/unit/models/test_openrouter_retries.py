"""``create_openrouter_chat``'s retry contract: ``max_retries=0`` is one attempt, and a caller's ``client=`` owns its own.

``langchain-openrouter`` (0.2.9) builds the SDK's ``RetryConfig`` only when ``max_retries > 0``. At ``0`` it
passes none, and the ``openrouter`` SDK (0.10.8) reads "none" as its own default: an exponential backoff on
every 5XX bounded by an hour. A caller asking for no retries got the longest retry window there is.

Every test drives the real ``openrouter`` SDK and ``langchain-openrouter`` over an ``httpx.MockTransport``
answering 502, and counts what reached the wire. The model's own SDK client is built by LangChain, as in
production; the test only hands it the mock transport.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from typing import Any

import httpx
import openrouter
import pytest
from openrouter.errors import BadGatewayResponseError
from openrouter.utils import BackoffStrategy, RetryConfig

from threetears.models.providers.openrouter import create_openrouter_chat

_MODEL = "anthropic/claude-sonnet-4.5"

_ANSWER = {
    "id": "gen-1",
    "provider": "Anthropic",
    "model": _MODEL,
    "created": 1790000000,
    "object": "chat.completion",
    "system_fingerprint": None,
    "choices": [
        {"index": 0, "finish_reason": "stop", "logprobs": None, "message": {"role": "assistant", "content": "ok"}}
    ],
}


class _Wire:
    """answers 502 to the first ``failures`` requests and a whole answer after; never more than ``limit`` requests.

    A request past ``limit`` raises, which the SDK does not retry, so a model that would retry for an hour
    fails the test at once instead of hanging it.

    :ivar sent: how many requests reached the wire
    """

    def __init__(self, *, failures: int, limit: int) -> None:
        self.sent = 0
        self._failures = failures
        self._limit = limit

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.sent += 1
        if self.sent > self._limit:
            raise AssertionError(f"request {self.sent} reached the wire; at most {self._limit} were allowed")
        if self.sent <= self._failures:
            return httpx.Response(502, json={"error": {"code": 502, "message": "Bad gateway"}})
        if json.loads(request.content).get("stream"):
            chunk = {
                **_ANSWER,
                "object": "chat.completion.chunk",
                "choices": [{"index": 0, "delta": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
            }
            body = f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n".encode()
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=body)
        return httpx.Response(200, json=_ANSWER)


@pytest.fixture
def wired(monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[[_Wire], None]]:
    """route the SDK client LangChain builds through a wire, keeping every setting LangChain gave it.

    :param monkeypatch: pytest's monkeypatch
    :ptype monkeypatch: pytest.MonkeyPatch
    :return: a function that sets the wire
    :rtype: Iterator[Callable[[_Wire], None]]
    """
    real = openrouter.OpenRouter

    def use(wire: _Wire) -> None:
        transport = httpx.MockTransport(wire.handle)

        def build(**kwargs: Any) -> Any:
            assert "client" not in kwargs  # no default headers are set, so LangChain passes no client of its own
            return real(
                **kwargs, client=httpx.Client(transport=transport), async_client=httpx.AsyncClient(transport=transport)
            )

        monkeypatch.setattr(openrouter, "OpenRouter", build)

    yield use


async def _ask(model: Any, how: str) -> Any:
    if how == "invoke":
        return model.invoke("hi")
    if how == "ainvoke":
        return await model.ainvoke("hi")
    if how == "stream":
        return list(model.stream("hi"))
    return [chunk async for chunk in model.astream("hi")]


_HOW = [pytest.param(how, id=how) for how in ("invoke", "ainvoke", "stream", "astream")]


@pytest.mark.parametrize("how", _HOW)
async def test_max_retries_zero_sends_a_5xx_once(how: str, wired: Callable[[_Wire], None]) -> None:
    """``max_retries=0``: the 502 is the answer; the request is sent once and the error raised."""
    wire = _Wire(failures=10, limit=1)
    wired(wire)
    model = create_openrouter_chat(_MODEL, "sk-or-test", max_retries=0)
    with pytest.raises(BadGatewayResponseError):
        await _ask(model, how)
    assert wire.sent == 1


async def test_max_retries_zero_keeps_a_callers_own_model_kwargs(wired: Callable[[_Wire], None]) -> None:
    """the no-retry setting sits beside the caller's own ``model_kwargs``, and an explicit ``retries`` of theirs wins."""
    wire = _Wire(failures=1, limit=2)
    wired(wire)
    own = RetryConfig("backoff", BackoffStrategy(1, 1, 1.0, 10_000), retry_connection_errors=False)
    model = create_openrouter_chat(_MODEL, "sk-or-test", max_retries=0, model_kwargs={"retries": own})
    await model.ainvoke("hi")
    assert wire.sent == 2


async def test_a_positive_max_retries_still_retries(wired: Callable[[_Wire], None]) -> None:
    """``max_retries=1``: a 502 is retried, and the retry's answer is the call's."""
    wire = _Wire(failures=1, limit=2)
    wired(wire)
    model = create_openrouter_chat(_MODEL, "sk-or-test", max_retries=1)
    answer = await model.ainvoke("hi")
    assert answer.content == "ok"
    assert wire.sent == 2


async def test_a_callers_client_owns_its_retries() -> None:
    """with ``client=``, ``max_retries`` does not apply: the caller's client retries as it was built to."""
    wire = _Wire(failures=1, limit=2)
    transport = httpx.MockTransport(wire.handle)
    sdk = openrouter.OpenRouter(
        api_key="sk-or-test",
        client=httpx.Client(transport=transport),
        async_client=httpx.AsyncClient(transport=transport),
        retry_config=RetryConfig("backoff", BackoffStrategy(1, 1, 1.0, 10_000), retry_connection_errors=False),
    )
    model = create_openrouter_chat(_MODEL, "sk-or-test", max_retries=0, client=sdk)
    answer = await model.ainvoke("hi")
    assert answer.content == "ok"
    assert wire.sent == 2


@pytest.mark.parametrize("how", _HOW)
async def test_max_retries_zero_with_client_none_still_sends_a_5xx_once(
    how: str, wired: Callable[[_Wire], None]
) -> None:
    """``client=None`` is no client of the caller's: LangChain builds one, and ``max_retries=0`` still sends once."""
    wire = _Wire(failures=10, limit=1)
    wired(wire)
    model = create_openrouter_chat(_MODEL, "sk-or-test", max_retries=0, client=None)
    with pytest.raises(BadGatewayResponseError):
        await _ask(model, how)
    assert wire.sent == 1
