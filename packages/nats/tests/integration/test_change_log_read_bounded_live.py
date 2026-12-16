"""Integration test: a change log read larger than the server lets a connection hold unread comes back whole.

Cobalt dev, 2026-12-16: two pods each read ~100k records (~64 MiB) of one key range at once through
:meth:`~threetears.nats.NatsChangeLog.records_after`. The server pushed them all, cut both connections at its
per-connection ``max_pending`` (64 MiB, "Slow Consumer Detected"), the records in flight were lost, and each read
waited forever on its surviving consumer's heartbeats.

Here the server's ``max_pending`` is 1 MB and the key holds ~5 MiB, read by a client holding a pod's grant on the
bucket (:attr:`JsCapability.KV_BUCKET_KEYS`: no ``MSG.NEXT``, flow control answered through ``allow_responses``).
The read returns every record, in order, within 30 s.

Its server comes from ``threetears.core.testing.services``: a child process on the testament pool, a
testcontainer elsewhere. A checkout with neither skips; the pool's integration suite fails instead.
"""

from __future__ import annotations

import asyncio
import json
import time
from datetime import timedelta

import pytest

from threetears.nats import NatsClient, set_default_namespace
from threetears.nats.subject_permissions import JsCapability
from threetears.nats.user_jwt import js_api_grants_for_stream

from .nats_support import running_nats

pytestmark = pytest.mark.integration

_NS = "readbound"
_LOG = "changes"
_BUCKET = f"{_NS}-{_LOG}"
_STREAM = f"KV_{_BUCKET}"
_KEY = "t"
_RECORDS = 5_000
_RECORD_BYTES = 1024
_MIB = 1024 * 1024
_ADMIN_PW = "admin-pw"  # noqa: S105 - ephemeral test server credential
_READER_PW = "reader-pw"  # noqa: S105 - ephemeral test server credential
_READER_INBOX = "_INBOX_reader"

#: the busy loop: blocks of 50 ms with one turn of the loop between them, for at most 2 s
_BUSY_BLOCKS = 40
_BUSY_BLOCK_SECONDS = 0.05


def _config() -> str:
    """a JetStream server letting a connection hold 1 MB unread, with an admin and a reader on a pod's bucket grant.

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
        "max_pending: 1MB\n"
        "jetstream { store_dir: /tmp/js-store }\n"
        "port: 4222\n"
        f"authorization {json.dumps(authorization)}\n"
    )


async def _busy(read: asyncio.Task[object]) -> None:
    """keep the event loop busy while ``read`` runs, as a pod's is: its socket is read only between the blocks, so the
    server holds what it sends meanwhile, as it held cobalt dev's reads.

    :param read: the read
    :ptype read: asyncio.Task[object]
    :return: nothing
    :rtype: None
    """
    for _ in range(_BUSY_BLOCKS):
        if read.done():
            return
        time.sleep(_BUSY_BLOCK_SECONDS)  # blocks the loop on purpose: a busy pod's
        await asyncio.sleep(0)


def _value(index: int) -> bytes:
    return f"{index:08d}".encode().ljust(_RECORD_BYTES, b".")


async def test_a_read_of_more_than_a_connection_may_hold_unread_returns_every_record_in_order() -> None:
    """Flips if the read trips the server's slow-consumer cut and loses records, waits on the consumer's heartbeats
    past 30 s, or returns any record missing, extra or out of order."""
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
            ) as reader,
        ):
            change_log = admin.change_log(_LOG)
            await change_log.declare(max_age=timedelta(hours=1), max_bytes=64 * _MIB, replicas=None)
            heads: list[int] = []
            for start in range(0, _RECORDS, 250):
                heads.extend(
                    await asyncio.gather(
                        *(
                            change_log.append(_KEY, _value(index), msg_id=f"r{index}")
                            for index in range(start, min(start + 250, _RECORDS))
                        )
                    )
                )
            head = max(heads)

            async with asyncio.timeout(30):
                read = asyncio.create_task(reader.change_log(_LOG).records_after(_KEY, 0, head))
                await _busy(read)
                records = await read

            assert [record.seq for record in records] == sorted(heads)
            by_seq = dict(zip(heads, range(_RECORDS), strict=True))
            assert [record.value for record in records] == [_value(by_seq[record.seq]) for record in records]
