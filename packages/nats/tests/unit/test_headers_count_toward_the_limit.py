"""a message whose headers take it past the server's ``max_payload`` is refused before anything is sent.

A server closes the connection over such a message, so the refusal has to come from the client. Both ways a message
leaves are driven through a real nats-py client against :mod:`.byte_server`: a large request, which
:class:`~threetears.nats.NatsClient` queues itself, and a JetStream publish, which nats-py sends. Where exactly the
limit falls is a real server's to say: ``test_headers_count_toward_the_limit_live`` holds it.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import Any

import pytest
from nats.errors import MaxPayloadError

from threetears.nats import NatsClient, Subject, set_default_namespace
from threetears.nats.errors import PayloadTooLargeError, RequestError, RequestTimeoutError

from .byte_server import byte_server

_SUBJECT = "3tears.near.the.limit"

#: only a send that was not refused waits this long, and then the test fails
_TIMEOUT = timedelta(seconds=5)


async def _request(client: NatsClient, payload: bytes) -> Any:
    return await client.request_raw(subject=Subject.raw(_SUBJECT), payload=payload, timeout=_TIMEOUT)


async def _jetstream_publish(client: NatsClient, payload: bytes) -> Any:
    headers = {"Nats-Expected-Last-Subject-Sequence": "0"}
    return await client.jetstream_context().publish(
        _SUBJECT, payload, timeout=_TIMEOUT.total_seconds(), headers=headers
    )


@pytest.mark.parametrize("send", [_request, _jetstream_publish])
async def test_a_payload_that_fits_only_without_its_headers_is_refused_unsent(
    send: Callable[[NatsClient, bytes], Awaitable[Any]],
) -> None:
    """a payload one byte under the limit, with headers on top, is refused as too large and never reaches the server."""
    set_default_namespace("3tears")
    with byte_server() as server:
        async with await NatsClient.connect(
            nats_url=server.url, nats_subject_namespace="3tears", client_name="near-limit", verify_jetstream=False
        ) as client:
            limit = client.max_payload
            assert limit is not None
            with pytest.raises((RequestError, MaxPayloadError)) as refused:
                await send(client, bytes(limit - 1))
            await client.flush()
    assert not isinstance(refused.value, RequestTimeoutError)
    if isinstance(refused.value, RequestError):
        # what a caller reads to tell "too large", the same every time, from an unreachable broker
        cause = refused.value.__cause__
        assert isinstance(cause, PayloadTooLargeError)
        assert (cause.size_bytes, cause.max_payload) == (limit - 1, limit)
        assert isinstance(cause.__cause__, MaxPayloadError)
    assert [subject for subject, _, _ in server.received if subject == _SUBJECT] == []


@pytest.mark.parametrize(("size", "named"), [(1000, True), (1001, False)])
def test_the_error_says_the_headers_count_only_when_the_payload_alone_fits(size: int, named: bool) -> None:
    """ "payload is 1000 bytes, max_payload is 1000 bytes" reads as a mistake, so it says what else was counted."""
    error = PayloadTooLargeError(subject=_SUBJECT, size_bytes=size, max_payload=1000)
    assert ("headers count toward" in str(error)) is named
