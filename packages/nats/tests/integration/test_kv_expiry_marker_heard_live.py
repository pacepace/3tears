"""Integration: a key whose per-entry TTL runs out is heard by every watcher, as a removal, on a bucket that asks.

What a double cannot prove: that a real server (2.11+) takes ``subject_delete_marker_ttl`` from the declaration,
places a marker when a ``Nats-TTL`` key expires on a memory stream (NATS ADR-43 "Limit Markers"), that a named push
consumer delivers that marker, the headers it really carries (``Nats-Marker-Reason: MaxAge``, its own ``Nats-TTL``,
no ``KV-Operation``), that every read reads it as a removal (ADR-48 "Retrieving Values"), that a declaration not
asking leaves it on, and that the marker lapses on its own.

Uses the session-scoped ``nats_container`` fixture; a checkout without docker skips cleanly.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncGenerator
from contextlib import aclosing
from datetime import timedelta

import pytest

from threetears.nats import NatsClient, set_default_namespace
from threetears.nats.kv_watch import KvKeyUpdate
from threetears.nats.subject_permissions import kv_stream_name

pytestmark = pytest.mark.integration

#: the marker's own lifetime: long enough to read it, short enough to see it go
_MARKER_TTL = timedelta(seconds=5)

#: the held key's lifetime: the shortest the server takes (ADR-43: at least one second)
_KEY_TTL = timedelta(seconds=1)

#: the server expires a message on its own clock, not on the second: room for that, never a sleep the test relies on
_WAIT = 20.0


async def _next(watch: AsyncGenerator[KvKeyUpdate | None]) -> KvKeyUpdate | None:
    return await asyncio.wait_for(anext(watch), _WAIT)


async def test_an_expired_key_reaches_every_watcher_as_a_removal(nats_container: str) -> None:
    namespace = f"kexp{uuid.uuid4().hex[:6]}"
    set_default_namespace(namespace)
    async with await NatsClient.connect(
        nats_url=nats_container, nats_subject_namespace=namespace, client_name="owner"
    ) as nc:
        bucket = await nc.ensure_kv_bucket(
            name="leases", history=1, owns_bucket=True, subject_delete_marker_ttl=_MARKER_TTL
        )
        stream = kv_stream_name(bucket.name)
        js = nc.jetstream_context()

        # the server took the option from the declaration
        live = (await js.stream_info(stream)).config
        assert live.subject_delete_marker_ttl == _MARKER_TTL.total_seconds()
        assert live.allow_msg_ttl is True and live.allow_rollup_hdrs is True and not live.deny_purge

        # a declaration that does not ask leaves it on: enable-only, never turned off
        await nc.ensure_kv_bucket(name="leases", history=1, owns_bucket=True)
        assert (await js.stream_info(stream)).config.subject_delete_marker_ttl == _MARKER_TTL.total_seconds()

        async with (
            aclosing(bucket.watch_prefix(prefix="claim.")) as by_prefix,
            aclosing(bucket.watch_key(key="claim.cut-1")) as by_key,
        ):
            assert await _next(by_prefix) is None  # caught up on an empty prefix

            revision = await bucket.put(key="claim.cut-1", value=b"holder-a", ttl=_KEY_TTL)
            held = await _next(by_prefix)
            assert held == KvKeyUpdate(key="claim.cut-1", value=b"holder-a", revision=revision)
            assert await _next(by_key) == held

            # nobody deletes it: the key's TTL runs out and the server marks it
            gone = await _next(by_prefix)
            assert gone is not None
            assert (gone.key, gone.deleted) == ("claim.cut-1", True)
            assert gone.revision > revision
            gone_by_key = await _next(by_key)
            assert gone_by_key is not None and gone_by_key.deleted and gone_by_key.revision == gone.revision

        # what the marker carries, read from the stream itself
        marker = await js.get_last_msg(stream, f"$KV.{bucket.name}.claim.cut-1", direct=True)
        assert int(marker.seq or 0) == gone.revision
        headers = dict(marker.headers or {})
        assert headers.get("Nats-Marker-Reason") == "MaxAge", headers
        assert "KV-Operation" not in headers, headers
        # ADR-43: the stream's SubjectDeleteMarkerTTL, as a Go duration ("5s"); integer seconds where clamped
        assert headers.get("Nats-TTL") in ("5s", "5"), headers
        assert not marker.data

        # every read takes it as a removal, never a live empty value
        assert await bucket.get(key="claim.cut-1") is None
        assert await bucket.get_entry(key="claim.cut-1") is None
        assert await bucket.get_latest(key="claim.cut-1") == (None, gone.revision)
        assert await bucket.get_latest_many(keys=["claim.cut-1"], batched=True) == {
            "claim.cut-1": (None, gone.revision)
        }
        assert await bucket.list_keys(prefix="claim.") == []

        # a watcher arriving now is caught up with no such key, the marker never yielded as one
        async with aclosing(bucket.watch_prefix(prefix="claim.")) as fresh:
            assert await _next(fresh) is None

        # the marker lapses on its own: the subject is empty once its lifetime has passed
        async def _lapsed() -> None:
            while (await js.stream_info(stream)).state.messages:
                await asyncio.sleep(0.5)

        await asyncio.wait_for(_lapsed(), _WAIT)
        assert await bucket.get_latest(key="claim.cut-1") == (None, 0)
