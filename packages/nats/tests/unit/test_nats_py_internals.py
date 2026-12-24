"""the nats-py private surface ``threetears.nats`` depends on is present in the installed nats-py.

Nothing else fails when it is not: every use of it is behind a call that a health probe, a
subscribe or a pull-consumer stop catches and degrades. A nats-py release that renames one of
these attributes must fail here, by name, before anything ships against it.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import importlib.metadata
import secrets
import inspect
import shutil
import socket
import string
import subprocess
import sys
import tomllib
import types
from collections import Counter
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from nats.aio.client import Client

from threetears.core.testing.calibrate import budget_problem, thread_cpu_seconds
from threetears.core.testing.loop_lateness import quietly
from threetears.nats import NatsClient, Subject, set_default_namespace
from threetears.nats._nats_py_internals import (
    NUID_LENGTH,
    PRIVATE_SURFACE,
    CsprngNuid,
    SEND_BOUND_BYTES,
    TRANSPORT_NAME,
    PrivateAttribute,
    bound_transport,
    bounded_send_buffers,
    missing_private_attributes,
    send_bound_gaps,
    send_path_gaps,
    sends_are_bounded,
    take_queued_messages,
)

from .byte_server import ByteServer, byte_server
from .wire_server import wire_server


def test_the_installed_nats_py_has_every_private_attribute_the_wrapper_uses() -> None:
    """each declared attribute exists, with the declared kind, on a real nats-py object."""
    missing = missing_private_attributes()
    assert not missing, (
        f"nats-py {importlib.metadata.version('nats-py')} no longer provides what "
        f"threetears.nats._nats_py_internals depends on: {missing}. Read the module docstring "
        "before moving the nats-py cap."
    )


def test_every_declared_nats_py_range_admits_only_the_minor_the_suites_run() -> None:
    """Flips if a pyproject admits a nats-py the suites never run: a floor below the installed minor let a
    consumer resolve 2.15.0, which lacks a private attribute the wrapper reads (every large reply failed there),
    while this repo's lock ran 2.16 and hid it. Each declaration must be ``>=<installed minor>,<<next minor>``."""
    major, minor = (int(part) for part in importlib.metadata.version("nats-py").split(".")[:2])
    wanted = f">={major}.{minor},<{major}.{minor + 1}"
    root = Path(__file__).resolve().parents[4]
    found: dict[str, str] = {}
    for path in sorted([root / "pyproject.toml", *root.glob("packages/**/pyproject.toml")]):
        if ".venv" in path.parts:
            continue
        project = tomllib.loads(path.read_text(encoding="utf-8"))
        declared = [
            *project.get("project", {}).get("dependencies", []),
            *(d for extra in project.get("project", {}).get("optional-dependencies", {}).values() for d in extra),
            *(d for group in project.get("dependency-groups", {}).values() for d in group if isinstance(d, str)),
            *project.get("tool", {}).get("uv", {}).get("dev-dependencies", []),
        ]
        for text in declared:
            named = re.match(r"^\s*nats-py\s*(?P<specifier>[^;\[]*)", text)
            if named is not None:
                found[path.relative_to(root).as_posix()] = re.sub(r"\s", "", named.group("specifier"))
    assert found, "no pyproject declares nats-py"
    wrong = {where: specifier for where, specifier in found.items() if specifier != wanted}
    assert not wrong, f"nats-py must be declared {wanted} (the minor the suites run): {wrong}"


def test_the_check_reports_an_attribute_nats_py_does_not_have() -> None:
    """non-vacuity: the check above can fail, for an absent attribute and for a changed kind."""
    surface = (
        PrivateAttribute("Client", "_renamed_in_a_future_release", list),
        PrivateAttribute("Subscription", "_id", str),
        PrivateAttribute("Client", "_pending", "method"),
        PrivateAttribute("_SelectorSocketTransport", "_buffer", "callable"),
        PrivateAttribute("TcpTransport", "_io_writer_renamed", "declared"),
    )
    assert missing_private_attributes(surface) == [
        "Client._renamed_in_a_future_release: absent",
        "Subscription._id: expected str, found int",
        "Client._pending: no longer a coroutine method",
        "_SelectorSocketTransport._buffer: no longer callable",
        "TcpTransport._io_writer_renamed: absent",
    ]


def test_the_declared_surface_covers_every_class_the_wrapper_reaches_into() -> None:
    """the surface names the four nats-py classes and the one asyncio class the wrapper reaches into."""
    assert {attribute.owner for attribute in PRIVATE_SURFACE} == {
        "Client",
        "Subscription",
        "PullSubscription",
        "TcpTransport",
        "_SelectorSocketTransport",
    }


def test_the_running_python_sends_through_the_path_the_send_bound_replaces() -> None:
    """asyncio's socket transport still sends a large write through ``_get_sendmsg_buffer``, the method the bound sets."""
    assert send_path_gaps() == []


def test_the_send_path_check_names_each_step_a_python_release_could_change() -> None:
    """non-vacuity: a transport without ``sendmsg``, with a missing method, or whose send no longer reads the
    replaced method is named, step by step."""

    class _ChangedTransport:
        def __init__(self) -> None:
            self.ready = self.send_plainly

        def send_plainly(self) -> None:
            return None

        def writelines(self) -> None:
            return None

    changed = types.ModuleType("selector_events")
    setattr(changed, TRANSPORT_NAME, _ChangedTransport)
    assert send_path_gaps(changed) == [
        "asyncio.selector_events._HAS_SENDMSG: not True, so the socket transport sends with send() and never "
        "reads _get_sendmsg_buffer",
        "_SelectorSocketTransport.__init__: no longer reads _write_sendmsg",
        "_SelectorSocketTransport.writelines: no longer reads _write_ready",
        "_SelectorSocketTransport._write_sendmsg: absent",
        "_SelectorSocketTransport._write_sendmsg: absent",
        "_SelectorSocketTransport._get_sendmsg_buffer: absent",
    ]
    assert send_path_gaps(types.ModuleType("selector_events")) == [
        "asyncio.selector_events._SelectorSocketTransport: absent"
    ]


def _declared_python_minors() -> list[str]:
    """every released CPython minor the workspace's ``requires-python`` admits, floor to the newest uv knows."""
    root = Path(__file__).resolve().parents[4]
    floors: set[tuple[int, int]] = set()
    for path in sorted([root / "pyproject.toml", *root.glob("packages/**/pyproject.toml")]):
        if ".venv" in path.parts:
            continue
        declared = tomllib.loads(path.read_text(encoding="utf-8")).get("project", {}).get("requires-python")
        if declared is None:
            continue
        found = re.fullmatch(r">=\s*3\.(\d+)", declared.strip())
        assert found is not None, f"{path.relative_to(root)}: requires-python {declared!r} is not an open >=3.N floor"
        floors.add((3, int(found.group(1))))
    assert floors, "no pyproject declares requires-python"
    uv = shutil.which("uv")
    assert uv is not None, "uv is not on PATH: the send path must be checked under every declared Python minor"
    listed = subprocess.run(
        [uv, "python", "list", "--all-versions", "--output-format", "json"],
        check=True,
        capture_output=True,
        text=True,
        timeout=120,
    )
    released = {
        (entry["version_parts"]["major"], entry["version_parts"]["minor"])
        for entry in json.loads(listed.stdout)
        if entry["implementation"] == "cpython" and re.fullmatch(r"\d+\.\d+\.\d+", entry["version"])
    }
    floor = min(floors)
    return [f"{major}.{minor}" for major, minor in sorted(released) if (major, minor) >= floor]


def test_every_declared_python_minor_sends_through_the_path_the_send_bound_replaces() -> None:
    """Flips if a Python the packages admit changed asyncio's send path: the bound would silently stop applying there
    while the suites, on one interpreter, stayed green. The check imports only the standard library, so it runs by
    path in a bare interpreter of each minor (uv fetches one that is not installed)."""
    minors = _declared_python_minors()
    assert f"{sys.version_info.major}.{sys.version_info.minor}" in minors, minors
    uv = shutil.which("uv")
    assert uv is not None
    gaps: dict[str, object] = {}
    for minor in minors:
        ran = subprocess.run(
            [uv, "run", "--no-project", "--python", minor, "python", "-I", inspect.getfile(send_path_gaps)],
            check=False,
            capture_output=True,
            text=True,
            timeout=600,
        )
        assert ran.returncode == 0, f"Python {minor}: the send path check did not run: {ran.stderr[-2000:]}"
        found = json.loads(ran.stdout.strip().splitlines()[-1])
        if found:
            gaps[minor] = found
    assert not gaps, f"asyncio's send path differs on a declared Python minor: {gaps}"


def test_a_changed_send_path_refuses_the_import() -> None:
    """an interpreter whose socket transport no longer sends with sendmsg cannot import the bound, rather than run
    every large publish unbounded."""
    ran = subprocess.run(
        [
            sys.executable,
            "-c",
            "from asyncio import selector_events; selector_events._HAS_SENDMSG = False; "
            "import threetears.nats._nats_py_internals",
        ],
        check=False,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert ran.returncode != 0
    assert "ImportError: asyncio's socket send path changed" in ran.stderr
    assert "_HAS_SENDMSG: not True" in ran.stderr


#: what send_bound_gaps says when an unbounded send took more than the bound
_OVER_THE_BOUND = re.compile(r"one send of a \d+-byte write took \d+ bytes; the bound is \d+ \(room \d+\)")


def _capped_loopback(monkeypatch: pytest.MonkeyPatch, cap: int) -> None:
    """every socket's send and receive buffer asked for capped at ``cap`` bytes, as a host's kernel caps them (a Linux
    default: net.core.wmem_max / rmem_max 212992)."""
    asked = socket.socket.setsockopt

    def capped(self: socket.socket, level: int, option: int, value: Any, *rest: Any) -> None:
        if level == socket.SOL_SOCKET and option in (socket.SO_SNDBUF, socket.SO_RCVBUF) and isinstance(value, int):
            value = min(value, cap)
        asked(self, level, option, value, *rest)

    monkeypatch.setattr(socket.socket, "setsockopt", capped)


def test_one_send_on_a_real_socket_takes_no_more_than_the_bound() -> None:
    """over a loopback socket, the bounded transport's one send takes at most its bound; left as asyncio built it,
    the same send takes more (so the check can fail)."""
    assert send_bound_gaps() == []
    (over,) = send_bound_gaps(bounded=False)
    assert _OVER_THE_BOUND.fullmatch(over), over


def test_the_send_bound_is_proved_on_a_host_whose_kernel_caps_loopback_buffers(monkeypatch: pytest.MonkeyPatch) -> None:
    """Flips if the proof needs buffers a host does not grant: under a Linux default's cap (212992 bytes a buffer)
    the bounded send still holds its bound and an unbounded one still takes more than it."""
    _capped_loopback(monkeypatch, 212992)
    assert send_bound_gaps() == []
    (over,) = send_bound_gaps(bounded=False)
    assert _OVER_THE_BOUND.fullmatch(over), over


def test_a_host_granting_too_little_loopback_room_fails_the_proof_never_passes_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Flips if a kernel granting buffers too small to tell a bound from its own cut lets either half pass silently:
    both say the room was under the floor."""
    _capped_loopback(monkeypatch, 8 * 1024)
    for bounded in (True, False):
        (short,) = send_bound_gaps(bounded=bounded)
        assert re.fullmatch(r"the kernel granted \d+ bytes of loopback room, under the 65536 a proof .*", short), short


def test_a_transport_the_bound_cannot_reach_is_logged_once_never_skipped_unseen(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """another event loop's plain transport (uvloop's, say) is left as it is, with one warning per transport class."""

    class _OtherLoopTransport(asyncio.Transport):
        pass

    with caplog.at_level(logging.WARNING, logger="threetears.nats._nats_py_internals"):
        assert not bound_transport(_OtherLoopTransport())
        assert not bound_transport(_OtherLoopTransport())
    warned = [record.getMessage() for record in caplog.records]
    assert len(warned) == 1, warned
    assert "_OtherLoopTransport transport is not bounded per send" in warned[0]


def test_a_tls_transport_is_left_alone_without_a_warning(caplog: pytest.LogCaptureFixture) -> None:
    """TLS writes through asyncio's SSL transport, which is not bounded by design: nothing is logged for it."""

    class _TlsTransport(asyncio.Transport):
        pass

    with caplog.at_level(logging.WARNING, logger="threetears.nats._nats_py_internals"):
        assert not bound_transport(_TlsTransport(extra={"sslcontext": object()}))
    assert caplog.records == []


def test_taking_the_queue_keeps_nats_py_pending_bytes_right() -> None:
    """taking queued messages empties the queue and the byte count nats-py tracks beside it.

    The messages arrive the way they do in production: a server delivers them to a subscription
    with no callback, and nats-py's read loop queues them and counts their bytes. The queue and the
    count are then read through nats-py's public ``pending_msgs`` and ``pending_bytes``.
    """

    async def scenario() -> None:
        async with wire_server() as server:
            connection = Client()
            await connection.connect(server.url, allow_reconnect=False)
            try:
                subscription = await connection.subscribe("inbox")
                await connection.flush()
                for data in (b"one", b"three"):
                    await server.deliver("inbox", data)
                async with asyncio.timeout(2.0):
                    while subscription.pending_msgs < 2:
                        await asyncio.sleep(0.01)
                assert subscription.pending_bytes == len(b"one") + len(b"three")

                taken = take_queued_messages(subscription)

                assert [msg.data for msg in taken] == [b"one", b"three"]
                assert subscription.pending_msgs == 0
                assert subscription.pending_bytes == 0
            finally:
                await connection.close()

    asyncio.run(scenario())


_BASE62 = set((string.digits + string.ascii_uppercase + string.ascii_lowercase).encode())


def test_a_csprng_token_is_what_nats_py_slices_and_extends() -> None:
    """22 base62 bytes, in a fresh mutable bytearray: nats-py slices at 22 and extends the result."""
    nuid = CsprngNuid()
    first, second = nuid.next(), nuid.next()

    assert isinstance(first, bytearray)
    assert len(first) == NUID_LENGTH == 22
    assert set(first) <= _BASE62
    assert first is not second
    first.extend(b"ab")  # nats-py appends token_hex(2) to a request token
    assert len(second) == NUID_LENGTH


def test_csprng_tokens_share_no_prefix_and_no_step() -> None:
    """10,000 draws: no token repeats, no 12-character prefix repeats, no constant step between them.

    nats-py's NUID holds one 12-character prefix and adds a fixed increment, so one observed token
    predicts the next; these must not.
    """
    nuid = CsprngNuid()
    tokens = [bytes(nuid.next()) for _ in range(10_000)]

    assert len(set(tokens)) == len(tokens)
    assert len({token[:12] for token in tokens}) == len(tokens)
    alphabet = sorted(_BASE62)

    def value(token: bytes) -> int:
        number = 0
        for char in token[12:]:
            number = number * 62 + alphabet.index(char)
        return number

    steps = {value(b) - value(a) for a, b in zip(tokens, tokens[1:], strict=False)}
    assert len(steps) > 9_000


#: a request token's cost (CsprngNuid.next): every nats-py request, KV get included, names its reply with one. Drawn
#: a digit at a time with secrets.choice it took 22 CSPRNG reads, about 17 us, a third of the CPU a follower spent
#: applying one walked grant change (IT3, 2026-11-16). Tokens timed a run, and runs (the best kept)
_NUID_TOKENS = 2_000
_NUID_RUNS = 5

#: the most the host's own idle loop may be late while the two sides are timed
_NUID_HOST_MAY_BE_LATE = 0.020

#: the bytes the bare read draws: what a token needs, about 22.7 of them, rounded up as the token draws them
_NUID_BARE_BYTES = 32


def _best_tokens_turn_about(bare: Callable[[], object], path: Callable[[], object]) -> tuple[float, float]:
    """the best of the runs of :data:`_NUID_TOKENS` calls of each of ``bare`` and ``path``, run turn about, in the
    calling thread's CPU seconds.

    The thread's own CPU clock (:func:`thread_cpu_seconds`), never the wall clock: on a host with every core busy, a
    run of tokens waited for a core in each of its runs while the shorter bare run fitted in one time slice, so the
    wall-clock ratio read 2.3-2.8x where the thread's CPU read 1.31-1.42x in the same runs (24 burners on 24 cores,
    2026-12-23). The CSPRNG read is a system call on the calling thread, whose kernel time that clock counts. Turn
    about, so what the host does to a core's speed meanwhile lands on both sides alike."""
    best_bare = best_path = float("inf")
    for _ in range(_NUID_RUNS):
        began = thread_cpu_seconds()
        for _ in range(_NUID_TOKENS):
            bare()
        best_bare = min(best_bare, thread_cpu_seconds() - began)
        began = thread_cpu_seconds()
        for _ in range(_NUID_TOKENS):
            path()
        best_path = min(best_path, thread_cpu_seconds() - began)
    return best_bare, best_path


@pytest.mark.loop_timing
def test_a_token_costs_within_twice_one_csprng_read() -> None:
    """Flips if a token costs over twice one read of the system's CSPRNG of the bytes it needs (a digit drawn a
    read at a time, as before, is about 20x)."""
    nuid = CsprngNuid()
    bare, took = quietly(
        lambda: _best_tokens_turn_about(lambda: secrets.token_bytes(_NUID_BARE_BYTES), nuid.next),
        host_may_be_late=_NUID_HOST_MAY_BE_LATE,
    )
    problem = budget_problem(f"{_NUID_TOKENS:,} request tokens (the thread's CPU)", took, bare)
    assert problem is None, problem


def test_every_digit_is_equally_likely() -> None:
    """Flips if a token's digits are not uniform over base62 (a remainder taken over every byte value, unrejected,
    makes the first 8 digits 5/4 as likely as the rest): 40,000 tokens, each digit within 6% of its share."""
    nuid = CsprngNuid()
    counts: Counter[int] = Counter()
    for _ in range(40_000):
        counts.update(nuid.next())
    alphabet = (string.digits + string.ascii_uppercase + string.ascii_lowercase).encode()
    assert set(counts) == set(alphabet)
    share = 40_000 * NUID_LENGTH / len(alphabet)
    assert all(abs(count - share) < 0.06 * share for count in counts.values()), sorted(counts.values())


def test_nats_py_own_nuid_fails_the_same_checks() -> None:
    """non-vacuity: the sequential NUID these tests replace shares its prefix across draws."""
    from nats.nuid import NUID

    nuid = NUID()
    tokens = [bytes(nuid.next()) for _ in range(100)]
    assert len({token[:12] for token in tokens}) == 1


def test_the_declared_surface_names_the_nuid_override() -> None:
    """the NUID override is declared, so a nats-py release that renames ``_nuid`` fails by name."""
    assert PrivateAttribute("Client", "_nuid", __import__("nats.nuid", fromlist=["NUID"]).NUID) in PRIVATE_SURFACE


def test_a_threetears_connection_names_its_inboxes_from_the_csprng() -> None:
    """every inbox a NatsClient's connection names is unpredictable from any other it named.

    Through the front door: a NatsClient connects (to an in-process server, so no JetStream check)
    and its connection's inboxes are read. Under nats-py's own NUID all of them share one prefix.
    """
    from threetears.nats import NatsClient

    async def scenario() -> None:
        async with wire_server() as server:
            client = await NatsClient.connect(
                nats_url=server.url,
                nats_subject_namespace="3tears",
                client_name="csprng-check",
                verify_jetstream=False,
            )
            try:
                tokens = [client.raw.new_inbox().removeprefix("_INBOX.") for _ in range(200)]
            finally:
                await client.shutdown(drain_timeout=timedelta(seconds=1))
            assert all(len(token) == NUID_LENGTH for token in tokens)
            assert len({token[:12] for token in tokens}) == len(tokens)

    asyncio.run(scenario())


#: a payload large enough that one ``sendmsg`` of it would hold the loop (the large-publish tests' size)
_LARGE_BYTES = 64 * 1024 * 1024

_LARGE_REQUEST_TIMEOUT = timedelta(seconds=30)


def _large_payload() -> bytes:
    """:data:`_LARGE_BYTES` bytes no two runs of which can pass for each other by length alone."""
    return (hashlib.sha256(str(_LARGE_BYTES).encode()).digest() * (_LARGE_BYTES // 32 + 1))[:_LARGE_BYTES]


@asynccontextmanager
async def _connected_to_byte_server(name: str) -> AsyncIterator[tuple[NatsClient, ByteServer]]:
    """a NatsClient connected to a running :func:`byte_server` (it answers each request with its size and sha256)."""
    set_default_namespace("3tears")
    with byte_server() as server:
        client = await NatsClient.connect(
            nats_url=server.url, nats_subject_namespace="3tears", client_name=name, verify_jetstream=False
        )
        try:
            yield client, server
        finally:
            await client.shutdown(drain_timeout=timedelta(seconds=2))


def test_a_send_is_offered_whole_buffers_up_to_the_bound_and_never_more() -> None:
    """small buffers go together while they fit; the one that would cross the bound waits for the next call."""
    buffers: list[bytes | memoryview] = [b"a" * 400, memoryview(b"b" * 500), b"c" * 300, b"d"]
    offered = list(bounded_send_buffers(buffers, 1000, 1024))
    assert [bytes(view) for view in offered] == [b"a" * 400, b"b" * 500]


def test_a_buffer_larger_than_the_bound_is_offered_its_first_bound_bytes() -> None:
    """a 64 MB payload at the front is cut, not copied: the view covers its first ``bound`` bytes."""
    payload = _large_payload()
    offered = list(bounded_send_buffers([memoryview(payload), b"\r\n"], SEND_BOUND_BYTES, 1024))
    assert len(offered) == 1
    assert offered[0].obj is payload
    assert offered[0].nbytes == SEND_BOUND_BYTES
    assert offered[0].tobytes() == payload[:SEND_BOUND_BYTES]


def test_a_send_is_offered_no_more_buffers_than_the_platform_takes() -> None:
    """tiny buffers stop at ``most``, as asyncio's own slice of its buffer does."""
    offered = list(bounded_send_buffers([b"x"] * 50, SEND_BOUND_BYTES, 16))
    assert len(offered) == 16


async def test_a_large_request_bounds_its_socket_and_still_arrives_whole() -> None:
    """after a 64 MB request the connection's socket offers at most a megabyte per send, and the server read all of it.

    Before the bound, ``sendmsg`` was offered the whole 64 MB and the kernel took as much as its autotuned buffer had
    room for on the loop. The bound stays on the connection for every later send.
    """
    payload = _large_payload()
    async with _connected_to_byte_server("large-request-bound") as (client, server):
        assert not sends_are_bounded(client.raw)
        reply = await client.request_raw(
            subject=Subject.raw("3tears.copy"), payload=payload, timeout=_LARGE_REQUEST_TIMEOUT
        )
        assert sends_are_bounded(client.raw)
        again = await client.request_raw(
            subject=Subject.raw("3tears.copy"), payload=payload, timeout=_LARGE_REQUEST_TIMEOUT
        )
    whole = f"{len(payload)} {hashlib.sha256(payload).hexdigest()}".encode()
    assert reply == again == whole
    assert [(subject, size) for subject, size, _ in server.answered] == [("3tears.copy", _LARGE_BYTES)] * 2
