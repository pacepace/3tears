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

import hashlib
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

#: large enough that a copy of it on the loop is many bounded sends' worth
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


#: one bounded ``sendmsg``'s worth (``SEND_BOUND_BYTES``): a request this size is sent in about one turn on either
#: publish, so its heaviest turn is what one send costs on this host at this moment
_ONE_SEND_BYTES = 1024 * 1024

#: how many times one send's heaviest turn the large request's heaviest turn may spend. The unjoined publish's large
#: request is sent a bounded send a turn, so its heaviest turn is about one send's (1.0-1.5x measured); nats-py's own
#: publish copies all 64 MB in the turn that publishes, 64 sends' worth and more
_TIMES_ONE_SEND = 8


async def _heaviest_turn(client: NatsClient, payload: bytes, *, rounds: int) -> tuple[float, str]:
    """the loop thread's CPU in the heaviest turn while ``payload`` is requested ``rounds`` times, and what ran in it.

    :param client: a connected client
    :ptype client: NatsClient
    :param payload: the request's payload
    :ptype payload: bytes
    :param rounds: requests sent
    :ptype rounds: int
    :return: the heaviest turn's CPU seconds and its handle
    :rtype: tuple[float, str]
    """
    with turn_holds() as holds:
        for _ in range(rounds):
            await client.request_raw(subject=Subject.raw("3tears.copy"), payload=payload, timeout=_REQUEST_TIMEOUT)
    heaviest, what = max(holds)
    return heaviest, str(what)


# bounds its own time on the host (turn_holds): run apart, never beside other work (tests/timing_suite.py)
@pytest.mark.loop_timing
async def test_no_turn_of_the_loop_grows_with_a_large_requests_payload() -> None:
    """Flips if a 64 MB request's heaviest turn of the loop spends more than 8x the heaviest turn of a request one
    bounded send long, both timed on the loop thread's CPU clock in the same run, taken turn about.

    nats-py's one-``bytes`` publish copies the whole payload in the turn that publishes: that turn grows with the
    payload, 64x the one-send request's. The unjoined publish copies none of it on the loop and offers each
    ``sendmsg`` at most ``SEND_BOUND_BYTES``, so no turn grows with the payload. Both sides are measured the same way on
    the same host at the same moment, so neither a loaded host's preemption (a CPU clock skips it) nor a host whose
    kernel sends dearly against its memory copies (brooks-14th-mbp: a 1 MB ``sendmsg`` 5.0 ms against a 64 MB copy's
    2.0 ms, which failed the half-a-copy bound this replaced) moves the judgement. Measured 2026-12-02 (Linux x86_64,
    Python 3.14): the large request's heaviest turn 0.55-0.62 ms against one send's 0.39-0.45 ms; with a copy of the
    payload put back on the loop, 65-73 ms against 0.2-0.6 ms.
    """
    large, small = _payload(_TIMED_BYTES), _payload(_ONE_SEND_BYTES)
    async with _connected("large-request-loop") as (client, _server):
        await client.flush()
        sides: dict[str, list[tuple[float, str]]] = {"small": [], "large": []}
        for _ in range(3):
            sides["small"].append(await _heaviest_turn(client, small, rounds=2))
            sides["large"].append(await _heaviest_turn(client, large, rounds=1))
    one_send, _ = min(sides["small"])
    heaviest, what = min(sides["large"])
    assert heaviest <= one_send * _TIMES_ONE_SEND, (
        f"a {_TIMED_BYTES}-byte request's heaviest turn spent {heaviest * 1000:.2f} ms of the loop's CPU, against"
        f" {one_send * 1000:.2f} ms for a {_ONE_SEND_BYTES}-byte one (bound {_TIMES_ONE_SEND}x): {what}"
    )
