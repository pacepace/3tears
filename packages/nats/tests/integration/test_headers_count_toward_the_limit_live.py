"""Integration test: the client's size check and a real nats-server's agree to the byte, headers included.

The server measures a message's header block and payload together against ``max_payload``, and closes the connection
over one that passes it: every subscription on it is lost and the sender waits out its timeout. So the client has to
refuse exactly what the server would. Each test sends a message of exactly the limit, which the server takes, and one
a byte larger, which must be refused here with the connection left as it was.

Its server comes from ``threetears.core.testing.services``: a child process on the testament pool, a testcontainer
elsewhere.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from datetime import timedelta

import pytest
from nats.errors import MaxPayloadError

from threetears.nats import IncomingMessage, NatsClient, Subject, set_default_namespace
from threetears.nats.errors import KvValueTooLargeError, RequestError

from .nats_support import running_nats, until

pytestmark = pytest.mark.integration

#: over ``UNJOINED_FROM_BYTES``, so the request is one the client queues itself; the KV write is nats-py's to send
_LIMIT = 128 * 1024

#: the header block every request carries, as it crosses the wire
_REQUEST_BLOCK = b"NATS/1.0\r\nThreetears-Expects-Answer: 1\r\n\r\n"

#: the header block of a KV write that expects its key to hold nothing
_KV_BLOCK = b"NATS/1.0\r\nNats-Expected-Last-Subject-Sequence: 0\r\n\r\n"


@pytest.fixture(scope="module")
def server_uri() -> Iterator[str]:
    with running_nats(f"max_payload: {_LIMIT}\njetstream: enabled\n") as uri:
        yield uri


@asynccontextmanager
async def _client_that_must_stay_connected(uri: str) -> AsyncIterator[NatsClient]:
    """a client whose connection must be the same one, still delivering, when the block ends.

    :param uri: the server
    :ptype uri: str
    :return: the client
    :rtype: AsyncIterator[NatsClient]
    """
    set_default_namespace("hdrlimit")
    async with await NatsClient.connect(
        nats_url=uri, nats_subject_namespace="hdrlimit", client_name="near-limit", verify_jetstream=False
    ) as client:
        heard: list[bytes] = []

        async def _hear(msg: IncomingMessage) -> None:
            heard.append(bytes(msg.data))

        await client.subscribe(Subject.raw("hdrlimit.bystander"), cb=_hear)
        await client.flush()
        yield client
        await client.publish_raw(subject=Subject.raw("hdrlimit.bystander"), payload=b"still here")
        await until(lambda: heard == [b"still here"], within=10, what="the bystander subscription still delivers")
        assert client.raw.stats["reconnects"] == 0
        assert client.raw.last_error is None


async def test_a_request_of_exactly_the_limit_is_answered_and_one_byte_more_is_refused(server_uri: str) -> None:
    """the request's own header is what takes the second one over."""
    fits = _LIMIT - len(_REQUEST_BLOCK)
    subject = Subject.raw("hdrlimit.size")
    async with _client_that_must_stay_connected(server_uri) as client:

        async def _answer(msg: IncomingMessage) -> None:
            assert msg.reply_subject is not None
            await client.publish_raw_reply(reply_subject=msg.reply_subject, payload=str(len(msg.data)).encode())

        await client.subscribe(subject, cb=_answer)
        await client.flush()
        reply = await client.request_raw(subject=subject, payload=bytes(fits), timeout=timedelta(seconds=10))
        assert reply == str(fits).encode()
        with pytest.raises(RequestError) as refused:
            await client.request_raw(subject=subject, payload=bytes(fits + 1), timeout=timedelta(seconds=10))
        assert isinstance(refused.value.__cause__, MaxPayloadError)


async def test_a_guarded_kv_write_of_exactly_the_limit_is_stored_and_one_byte_more_is_refused(server_uri: str) -> None:
    """a compare-and-set write names the revision it expects in a header, which counts too."""
    fits = _LIMIT - len(_KV_BLOCK)
    async with _client_that_must_stay_connected(server_uri) as client:
        bucket = await client.kv_bucket(name="near-limit")
        assert await bucket.update(key="fits", value=bytes(fits), revision=0) is not None
        with pytest.raises(KvValueTooLargeError):
            await bucket.update(key="over", value=bytes(fits + 1), revision=0)
