"""An error OpenRouter sends mid-stream reaches the caller as an error, never as a short answer.

OpenRouter documents a mid-stream failure as a chunk whose ``choices`` carry ``finish_reason: "error"``,
with the failure itself in a top-level ``error`` object (``code``, ``message``). ``langchain-openrouter``
(0.2.9) raises only when ``choices`` is empty, so with the documented shape the stream ended and the caller
got the text so far as if it were the whole answer. The factory's model raises the provider's error instead,
as a :class:`~threetears.models.errors.ModelProviderError` (a :class:`ModelRateLimitError` for a 429).

Every test drives the real ``openrouter`` SDK over an ``httpx.MockTransport``, so the chunk is parsed by the
SDK's own models and handled by ``langchain-openrouter``'s own stream code, exactly as a live one would be.
"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from langchain_core.messages import AIMessage

from threetears.models.errors import (
    ModelProviderError,
    ModelRateLimitError,
    is_provider_answer,
    is_provider_error,
    is_rate_limit,
)
from threetears.models.providers.openrouter import create_openrouter_chat

_MODEL = "anthropic/claude-sonnet-4.5"
_BASE = {"id": "gen-1", "provider": "Anthropic", "model": _MODEL, "created": 1790000000}


def _chunk(choice: dict[str, Any], **extra: Any) -> bytes:
    """one server-sent event carrying a chat chunk with ``choice``.

    :param choice: the chunk's only choice
    :ptype choice: dict[str, Any]
    :param extra: top-level fields beside the base ones (``error``)
    :ptype extra: Any
    :return: the event
    :rtype: bytes
    """
    chunk = {**_BASE, "object": "chat.completion.chunk", "choices": [choice], **extra}
    return f"data: {json.dumps(chunk)}\n\n".encode()


def _text(content: str) -> dict[str, Any]:
    return {"index": 0, "delta": {"role": "assistant", "content": content}, "finish_reason": None}


#: the documented mid-stream error chunk: the failure in ``error``, the choice finished with ``error``
_ERROR_CHOICE = {"index": 0, "delta": {"content": ""}, "finish_reason": "error"}


def _wire(*events: bytes) -> httpx.MockTransport:
    """a transport that answers every streamed request with ``events``, then ``[DONE]``.

    :param events: the server-sent events, in order
    :ptype events: bytes
    :return: the transport
    :rtype: httpx.MockTransport
    """
    body = b"".join(events) + b"data: [DONE]\n\n"

    def handle(request: httpx.Request) -> httpx.Response:
        assert json.loads(request.content).get("stream") is True
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=body)

    return httpx.MockTransport(handle)


def _model(transport: httpx.MockTransport) -> Any:
    """an OpenRouter chat model from the factory whose SDK talks to ``transport``.

    :param transport: the scripted API
    :ptype transport: httpx.MockTransport
    :return: the chat model
    :rtype: Any
    """
    import openrouter

    sdk = openrouter.OpenRouter(
        api_key="sk-or-test",
        client=httpx.Client(transport=transport),
        async_client=httpx.AsyncClient(transport=transport),
    )
    return create_openrouter_chat(_MODEL, "sk-or-test", max_retries=0, client=sdk)


async def _ask(model: Any, how: str) -> AIMessage:
    """one streamed ask on ``model`` by ``how``; the aggregated answer.

    :param model: the chat model
    :ptype model: Any
    :param how: ``stream``, ``astream``, or ``ainvoke`` (which streams under the factory's deadline)
    :ptype how: str
    :return: the answer
    :rtype: AIMessage
    """
    answer: Any = None
    if how == "ainvoke":
        answer = await model.ainvoke("hi")
    elif how == "astream":
        async for chunk in model.astream("hi"):
            answer = chunk if answer is None else answer + chunk
    else:
        for chunk in model.stream("hi"):
            answer = chunk if answer is None else answer + chunk
    assert isinstance(answer, AIMessage)
    return answer


_HOW = [pytest.param(how, id=how) for how in ("stream", "astream", "ainvoke")]


@pytest.mark.parametrize("how", _HOW)
async def test_the_documented_error_chunk_raises_the_providers_error(how: str) -> None:
    """text, then the documented error chunk: the call raises with OpenRouter's code and message."""
    transport = _wire(
        _chunk(_text("partial ")),
        _chunk(_ERROR_CHOICE, error={"code": 502, "message": "Provider disconnected unexpectedly"}),
    )
    with pytest.raises(ModelProviderError) as caught:
        await _ask(_model(transport), how)
    err = caught.value
    assert not isinstance(err, ModelRateLimitError)
    assert err.provider == "OpenRouter"
    assert err.status == 502
    assert err.detail == "Provider disconnected unexpectedly"
    assert is_provider_error(err)
    assert is_provider_answer(err)
    assert not is_rate_limit(err)


@pytest.mark.parametrize("how", _HOW)
async def test_a_429_mid_stream_is_a_rate_limit(how: str) -> None:
    """a 429 in the error chunk is the rate-limit error, as a 429 anywhere else is."""
    transport = _wire(
        _chunk(_text("partial ")),
        _chunk(_ERROR_CHOICE, error={"code": 429, "message": "Rate limit exceeded upstream"}),
    )
    with pytest.raises(ModelRateLimitError) as caught:
        await _ask(_model(transport), how)
    assert caught.value.status == 429
    assert is_rate_limit(caught.value)


@pytest.mark.parametrize("how", _HOW)
async def test_an_error_finish_with_no_error_object_still_raises(how: str) -> None:
    """``finish_reason: "error"`` alone is a failure, whatever OpenRouter said about it."""
    transport = _wire(_chunk(_text("partial ")), _chunk(_ERROR_CHOICE))
    with pytest.raises(ModelProviderError) as caught:
        await _ask(_model(transport), how)
    assert caught.value.provider == "OpenRouter"
    assert caught.value.reason == "error"


@pytest.mark.parametrize("how", _HOW)
async def test_an_error_object_beside_a_normal_finish_still_raises(how: str) -> None:
    """an ``error`` object on a chunk whose choice finished some other way is still the failure it reports."""
    stop = {"index": 0, "delta": {"content": ""}, "finish_reason": "stop"}
    transport = _wire(
        _chunk(_text("partial ")),
        _chunk(stop, error={"code": 500, "message": "Upstream failed"}),
    )
    with pytest.raises(ModelProviderError) as caught:
        await _ask(_model(transport), how)
    assert caught.value.status == 500


@pytest.mark.parametrize("how", _HOW)
async def test_a_stream_that_finishes_cleanly_is_the_whole_answer(how: str) -> None:
    """the check reads only failures: a normal stream is answered as before."""
    stop = {"index": 0, "delta": {"content": "whole"}, "finish_reason": "stop"}
    answer = await _ask(_model(_wire(_chunk(_text("the ")), _chunk(stop))), how)
    assert answer.content == "the whole"


@pytest.mark.parametrize("how", _HOW)
async def test_the_error_type_in_the_chunks_metadata_is_the_errors_reason(how: str) -> None:
    """OpenRouter's ``error.metadata.error_type`` names the failure: it becomes the raised error's ``reason``."""
    transport = _wire(
        _chunk(_text("partial ")),
        _chunk(
            _ERROR_CHOICE,
            error={
                "code": 502,
                "message": "Provider disconnected unexpectedly",
                "metadata": {"error_type": "provider_disconnect"},
            },
        ),
    )
    with pytest.raises(ModelProviderError) as caught:
        await _ask(_model(transport), how)
    assert caught.value.reason == "provider_disconnect"
