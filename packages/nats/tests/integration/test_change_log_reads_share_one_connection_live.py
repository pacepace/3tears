"""Integration test: big change log reads at once on one connection, beside a key watch, never pass its max_pending.

Cobalt dev, 2026-12-16 11:35:39Z: "Slow Consumer Detected: MaxPending of 67108864 Exceeded" cut both reports pods.
Each read through :meth:`~threetears.nats.NatsChangeLog.records_after` is flow controlled, so the server holds at most
its window (up to 32 MiB, nats-server v2.14.2) unread for it; but the limit is the connection's, and two big reads at
once reach it, with the connection's watches and requests on top. The read then resumes with no record lost, but the
cut reconnects every watch on the connection (on dev, that hung moves).

Here the server lets a connection hold 48 MiB unread and the client is told so (``server_max_pending``). Three reads
of ~40 MiB each run at once on one connection, which also watches a key, while the event loop is kept busy as a
pod's is (so the server holds what it sends meanwhile). Every read returns every record, the watch hears a record
appended after them, and the connection never reconnected, all within 30 s.

Its server comes from ``threetears.core.testing.services``: a child process on the testament pool, a
testcontainer elsewhere. A checkout with neither skips; the pool's integration suite fails instead.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
from datetime import timedelta
from typing import Any

import pytest

from threetears.nats import NatsClient, set_default_namespace
from threetears.nats.subject_permissions import JsCapability
from threetears.nats.user_jwt import js_api_grants_for_stream

from .nats_support import running_nats

pytestmark = pytest.mark.integration

_NS = "readshare"
_LOG = "changes"
_BUCKET = f"{_NS}-{_LOG}"
_STREAM = f"KV_{_BUCKET}"
_KEYS = ("a", "b", "c")
_WATCHED = "w"
_MIB = 1024 * 1024
_MAX_PENDING = 48 * _MIB
_RECORD_BYTES = 64 * 1024
#: ~40 MiB a read: past the 15 MiB a consumer's window takes to grow to 32 MiB, then most of a full window more
_RECORDS_A_KEY = 640
_ADMIN_PW = "admin-pw"  # noqa: S105 - ephemeral test server credential
_READER_PW = "reader-pw"  # noqa: S105 - ephemeral test server credential
_READER_INBOX = "_INBOX_reader"

#: the busy loop: the loop blocked this long at a time (a pod's CPU work), free this long between, so the reads'
#: windows grow while it is free and the server fills them while it is blocked
_BUSY_BLOCK_SECONDS = 0.2
_FREE_SECONDS = 0.05


def _config() -> str:
    """a JetStream server letting a connection hold 48 MiB unread, with an admin and a reader on a pod's bucket grant.

    :return: the nats-server configuration text
    :rtype: str
    """
    reader_publish = [
        "$JS.API.INFO",
        "$JS.API.STREAM.NAMES",
        *js_api_grants_for_stream(_STREAM, capability=JsCapability.KV_BUCKET_KEYS, bucket=_BUCKET),
    ]
    authorization = {
        "users": [
            {
                "user": "admin",
                "password": _ADMIN_PW,
                "permissions": {"publish": ">", "subscribe": ">", "allow_responses": True},
            },
            {
                "user": "reader",
                "password": _READER_PW,
                "permissions": {
                    "publish": {"allow": reader_publish},
                    "subscribe": {"allow": [f"{_READER_INBOX}.>"]},
                    "allow_responses": True,
                },
            },
        ]
    }
    return (
        "max_pending: 48MB\n"
        "jetstream { store_dir: /tmp/js-store }\n"
        "port: 4222\n"
        f"authorization {json.dumps(authorization)}\n"
    )


async def _busy(reads: asyncio.Future[Any]) -> None:
    """keep the event loop busy while ``reads`` run, as a pod's is: its socket is read only between the blocks.

    :param reads: the reads
    :ptype reads: asyncio.Future[Any]
    :return: nothing
    :rtype: None
    """
    while not reads.done():
        time.sleep(_BUSY_BLOCK_SECONDS)  # blocks the loop on purpose: a busy pod's
        await asyncio.sleep(_FREE_SECONDS)


def _value(key: str, index: int) -> bytes:
    return f"{key}{index:08d}".encode().ljust(_RECORD_BYTES, b".")


async def test_big_reads_at_once_beside_a_watch_never_get_the_connection_cut() -> None:
    """Flips if the reads together trip the server's slow-consumer cut (the reader's connection reconnects; before:
    three windows of 32 MiB on a 48 MiB connection), any read returns a record missing, extra or out of order, the
    watch stops hearing its key, or all of it takes past 30 s."""
    set_default_namespace(_NS)
    with running_nats(_config()) as uri:
        async with (
            await NatsClient.connect(
                nats_url=uri, nats_subject_namespace=_NS, client_name="admin", user="admin", password=_ADMIN_PW
            ) as admin,
            await NatsClient.connect(
                nats_url=uri,
                nats_subject_namespace=_NS,
                client_name="reader",
                user="reader",
                password=_READER_PW,
                inbox_prefix=_READER_INBOX,
                server_max_pending=_MAX_PENDING,
            ) as reader,
        ):
            change_log = admin.change_log(_LOG)
            await change_log.declare(max_age=timedelta(hours=1), max_bytes=256 * _MIB, replicas=None)
            seqs: dict[str, list[int]] = {}
            for key in _KEYS:
                seqs[key] = []
                for start in range(0, _RECORDS_A_KEY, 160):
                    seqs[key].extend(
                        await asyncio.gather(
                            *(
                                change_log.append(key, _value(key, index), msg_id=f"{key}{index}")
                                for index in range(start, min(start + 160, _RECORDS_A_KEY))
                            )
                        )
                    )
            await change_log.append(_WATCHED, b"before", msg_id="w0")
            head = max(max(found) for found in seqs.values())

            heard: list[bytes] = []
            reader_log = reader.change_log(_LOG)

            async def watch() -> None:
                async for update in reader_log.watch(_WATCHED):
                    heard.append(update.value or b"")

            watching = asyncio.create_task(watch())
            try:
                async with asyncio.timeout(30):
                    while not heard:
                        await asyncio.sleep(0.01)
                    reads = asyncio.gather(*(reader_log.records_after(key, 0, head) for key in _KEYS))
                    await _busy(reads)
                    records = await reads
                    await change_log.append(_WATCHED, b"after", msg_id="w1")
                    while heard[-1] != b"after":
                        await asyncio.sleep(0.01)
            finally:
                watching.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await watching

            assert reader.raw.stats["reconnects"] == 0, "the server cut the reader's connection as a slow consumer"
            for key, read in zip(_KEYS, records, strict=True):
                assert [record.seq for record in read] == sorted(seqs[key])
                by_seq = dict(zip(seqs[key], range(_RECORDS_A_KEY), strict=True))
                assert [record.value for record in read] == [_value(key, by_seq[record.seq]) for record in read]
