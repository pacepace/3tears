"""a large publish or request leaves its payload uncopied on the caller's event loop, through real nats-py.

nats-py's ``publish`` builds each ``PUB`` as one ``bytes``: the command line, the payload, CRLF, concatenated on the
event loop. A 12 MB Arrow copy's request then held the loop for the whole copy (4.6-7.2 ms on a pool container).
:class:`~threetears.nats.NatsClient` now publishes a payload from ``UNJOINED_FROM_BYTES`` as three pending items the
socket sends from memoryviews. The kernel then copied as much of that payload as its send buffer had room for in
one ``sendmsg`` on the loop (9 MB in one call, held 8 ms on a loaded host), so each connection's socket now offers
at most ``SEND_BOUND_BYTES`` per call (the bound's own tests are the confinement module's, ``test_nats_py_internals``).

Every test here drives a real nats-py client through ``NatsClient``'s public methods against :mod:`.byte_server`,
which reads on threads of its own and answers each request with the size and sha256 of what it read, so the bytes
are proven whole and the server's side never shows up in what the test measures.
"""

from __future__ import annotations

import asyncio
import hashlib
import time
import tracemalloc
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta

import pytest

from threetears.nats import NatsClient, Subject, set_default_namespace
from threetears.nats.errors import PayloadTooLargeError, PublishError

from threetears.core.testing.loop_lateness import turn_holds

from .byte_server import ByteServer, byte_server

#: the size of the Arrow copy that showed the stall
_COPY_BYTES = 12 * 1024 * 1024

#: large enough that one copy of it dwarfs the most one bounded ``sendmsg`` (1 MB) costs, on any host
_TIMED_BYTES = 64 * 1024 * 1024

_REQUEST_TIMEOUT = timedelta(seconds=30)


@asynccontextmanager
async def _connected(name: str) -> AsyncIterator[tuple[NatsClient, ByteServer]]:
    """a NatsClient connected to a running :func:`byte_server`.

    :param name: the client's name
    :ptype name: str
    :return: the client and its server
    :rtype: AsyncIterator[tuple[NatsClient, ByteServer]]
    """
    set_default_namespace("3tears")
    with byte_server() as server:
        client = await NatsClient.connect(
            nats_url=server.url, nats_subject_namespace="3tears", client_name=name, verify_jetstream=False
        )
        try:
            yield client, server
        finally:
            await client.shutdown(drain_timeout=timedelta(seconds=2))


def _payload(size: int) -> bytes:
    """``size`` bytes no two runs of which can pass for each other by length alone.

    :param size: bytes wanted
    :ptype size: int
    :return: the payload
    :rtype: bytes
    """
    return (hashlib.sha256(str(size).encode()).digest() * (size // 32 + 1))[:size]


async def test_a_large_request_reaches_the_server_whole() -> None:
    """the server reads exactly the request's bytes, and its answer comes back through the request mux."""
    payload = _payload(_COPY_BYTES)
    async with _connected("large-request") as (client, server):
        reply = await client.request_raw(subject=Subject.raw("3tears.copy"), payload=payload, timeout=_REQUEST_TIMEOUT)
    assert reply == f"{len(payload)} {hashlib.sha256(payload).hexdigest()}".encode()
    assert [(subject, size) for subject, size, _ in server.answered] == [("3tears.copy", _COPY_BYTES)]


async def test_a_large_publish_and_a_small_one_keep_their_order() -> None:
    """a large publish between two small ones arrives between them, whole, with nothing interleaved."""
    large = _payload(_COPY_BYTES)
    async with _connected("large-publish") as (client, server):
        for subject, payload in (("3tears.a", b"before"), ("3tears.b", large), ("3tears.c", b"after")):
            await client.publish_raw(subject=Subject.raw(subject), payload=payload)
        await client.flush()
    assert server.answered == [
        ("3tears.a", 6, hashlib.sha256(b"before").hexdigest()),
        ("3tears.b", _COPY_BYTES, hashlib.sha256(large).hexdigest()),
        ("3tears.c", 5, hashlib.sha256(b"after").hexdigest()),
    ]


async def test_a_large_request_copies_nothing_of_its_payload() -> None:
    """no allocation near the payload's size happens while a 12 MB request is published and answered.

    nats-py's own publish allocates a ``bytes`` of the whole payload plus its command line on the loop; the
    unjoined publish allocates the command line only. The server reads into a reused buffer on its own threads, so
    the peak traced here is the client's.
    """
    payload = _payload(_COPY_BYTES)
    async with _connected("large-request-copy") as (client, _server):
        await client.flush()
        tracemalloc.start()
        try:
            tracemalloc.reset_peak()
            before, _ = tracemalloc.get_traced_memory()
            await client.request_raw(subject=Subject.raw("3tears.copy"), payload=payload, timeout=_REQUEST_TIMEOUT)
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
    assert peak - before < _COPY_BYTES // 8, f"publishing a {_COPY_BYTES}-byte request allocated {peak - before} bytes"


async def test_a_payload_over_the_server_limit_is_still_refused() -> None:
    """the unjoined publish keeps nats-py's max-payload refusal: the caller gets the same typed error."""
    async with _connected("too-large") as (client, _server):
        limit = client.raw.max_payload
        with pytest.raises(PayloadTooLargeError):
            await client.publish_raw(subject=Subject.raw("3tears.big"), payload=bytes(limit + 1))


async def test_a_bad_subject_is_still_refused_on_the_unjoined_publish() -> None:
    """a subject holding whitespace is refused before anything is queued, as nats-py refuses it."""
    async with _connected("bad-subject") as (client, server):
        with pytest.raises(PublishError):
            await client.publish_raw(subject=Subject.raw("3tears.bad subject"), payload=_payload(_COPY_BYTES))
        await client.flush()
    assert server.answered == []


def _one_copy_seconds(payload: bytes) -> float:
    """the calling thread's CPU to copy ``payload`` once into a ``PUB``, as nats-py's own publish does: the fastest of
    three.

    What the bound is judged against, taken on this host at this moment: a turn that does the old publish's copy spends
    at least this much CPU, whatever the host's speed or load, since a CPU clock skips the waits for a core that
    stretch the wall clock of a loaded host. Run on a worker thread: three copies on the loop are the very hold the
    loop-stall guard fails a test for.

    :param payload: the payload a request carries
    :ptype payload: bytes
    :return: CPU seconds of the calling thread
    :rtype: float
    """
    took = []
    for _ in range(3):
        began = time.thread_time()
        joined = b"".join((b"PUB 3tears.copy _INBOX.x %d\r\n" % len(payload), payload, b"\r\n"))
        took.append(time.thread_time() - began)
        del joined
    return min(took)


# bounds its own time on the host (turn_holds): run apart, never beside other work (tests/timing_suite.py)
@pytest.mark.loop_timing
async def test_no_turn_of_the_loop_spends_half_a_copy_of_a_large_requests_payload() -> None:
    """Flips if any turn of the loop spends half the CPU of one copy of a 64 MB request's payload while it is sent.

    nats-py's one-``bytes`` publish copies the whole payload in the turn that publishes (and its first ``sendmsg``
    copies as much as the socket's buffer takes): that turn spends at least one copy's CPU. The unjoined publish
    copies none of it on the loop, and each ``sendmsg`` offers at most ``SEND_BOUND_BYTES`` (1 MB, a 64th of the
    payload). Each turn is timed on the loop thread's own CPU clock (``turn_holds``) and judged against one copy
    timed the same way, so a loaded host's preemption, which stretched the wall-clock ticker this replaced (7.1 ms
    against an idle 0.9 ms on a pool laptop runner), never counts, and neither does the server's hashing on its own
    threads. Measured 2026-12-02 (Linux x86_64, Python 3.14): the heaviest turn 0.3-0.5 ms against a 56-67 ms copy;
    with nats-py's own publish put back, 99-115 ms.
    """
    payload = _payload(_TIMED_BYTES)
    copy = await asyncio.to_thread(_one_copy_seconds, payload)
    async with _connected("large-request-loop") as (client, _server):
        await client.flush()
        with turn_holds() as holds:
            for _ in range(3):
                await client.request_raw(subject=Subject.raw("3tears.copy"), payload=payload, timeout=_REQUEST_TIMEOUT)
    heaviest, what = max(holds)
    assert heaviest < copy / 2, (
        f"a turn spent {heaviest * 1000:.1f} ms of the loop's CPU sending a {_TIMED_BYTES}-byte request; one copy of"
        f" it is {copy * 1000:.1f} ms: {what}"
    )
