"""a listing of a growing stream -- a bucket's keys, an object store's objects -- replays nothing through a consumer.

On cobalt dev on 2026-10-30 every one of six scoped-snapshot retirements failed: the orphan sweep listed the object
store's metadata by replaying all 2345 messages through a named push consumer, and under load the push stalled part
way (``stalled after N of M``). Every listing now reads the subjects from ``STREAM.INFO`` and each subject's latest
message by ``DIRECT.GET``: request and reply, however large the stream. The fakes fail any consumer create, so a
listing that replays would fail here.
"""

from __future__ import annotations

import base64
import json
from datetime import timedelta

from threetears.nats import NatsKvBucket, NatsObjectStore
from threetears.nats.kv import KvTimings
from threetears.nats.object_store import DEFAULT_OBJECT_OP_TIMEOUT

from .listed_stream import SERVER_SUBJECTS_CAP, ListedClient, ListedKv, ListedStream

_BUCKET = "3tears-big"
_KV_STREAM = f"KV_{_BUCKET}"
_STORE = "pod-objects"
_OBJ_STREAM = f"OBJ_{_STORE}"

#: the objects the dev store held when the replay stalled
_DEV_OBJECTS = 2345


def _store(stream: ListedStream, *, op_timeout: timedelta = DEFAULT_OBJECT_OP_TIMEOUT) -> NatsObjectStore:
    return NatsObjectStore(client=ListedClient(stream), full_name=_STORE, op_timeout=op_timeout)  # type: ignore[arg-type]


def _bucket(stream: ListedStream) -> NatsKvBucket:
    return NatsKvBucket(
        client=ListedClient(stream),  # type: ignore[arg-type]
        full_name=_BUCKET,
        kv=ListedKv(stream, _BUCKET),  # type: ignore[arg-type]
        ttl=None,
        timings=KvTimings(key_listing_timeout_seconds=30.0),
    )


def _meta_subject(name: str) -> str:
    return f"$O.{_STORE}.M.{base64.urlsafe_b64encode(name.encode()).decode()}"


def _record(name: str, nuid: str, *, deleted: bool = False) -> bytes:
    body: dict[str, object] = {"name": name, "bucket": _STORE, "nuid": nuid, "size": 1, "chunks": 1, "digest": "d"}
    if deleted:
        body["deleted"] = True
    return json.dumps(body).encode()


class TestAKeyListing:
    async def test_a_large_bucket_lists_its_live_keys_with_no_consumer_and_no_marker(self) -> None:
        live = [(f"$KV.{_BUCKET}.tiles.{n}", b"v", None) for n in range(_DEV_OBJECTS)]
        removed = [
            (f"$KV.{_BUCKET}.tiles.gone-del", b"", {"KV-Operation": "DEL"}),
            (f"$KV.{_BUCKET}.tiles.gone-purge", b"", {"KV-Operation": "PURGE"}),
        ]
        stream = ListedStream(_KV_STREAM, [*live[:10], *removed, *live[10:]])

        keys = await _bucket(stream).list_keys(prefix="tiles.")

        assert keys == [f"tiles.{n}" for n in range(_DEV_OBJECTS)], "a removed key listed, or the order lost"
        assert stream.infos == [(f"$KV.{_BUCKET}.tiles.>", 0)]

    async def test_the_owners_sweep_finds_the_markers_by_direct_read(self) -> None:
        stream = ListedStream(
            _KV_STREAM,
            [
                (f"$KV.{_BUCKET}.a", b"v", None),
                (f"$KV.{_BUCKET}.b", b"", {"KV-Operation": "DEL"}),
            ],
        )

        assert await _bucket(stream).purge_removal_markers() == 1
        assert stream.purged == [(f"$KV.{_BUCKET}.b", 3)]


def _expired_and_empty() -> ListedStream:
    """a live key, a key the SERVER marked expired (NATS ADR-43: no body, only ``Nats-Marker-Reason``), and a key
    written with an empty value -- the two read alike through nats-py's ``KeyValue.get`` (an empty body, no
    ``KV-Operation``), so only the message's own headers tell them apart."""
    return ListedStream(
        _KV_STREAM,
        [
            (f"$KV.{_BUCKET}.a", b"v", None),
            (f"$KV.{_BUCKET}.expired", b"", {"Nats-Marker-Reason": "MaxAge", "Nats-TTL": "1m0s"}),
            (f"$KV.{_BUCKET}.empty", b"", None),
        ],
    )


class TestAKeyTheServerMarkedRemoved:
    async def test_it_is_not_listed_and_a_value_written_empty_is(self) -> None:
        stream = _expired_and_empty()

        assert await _bucket(stream).list_keys() == ["a", "empty"]
        # the bucket's handle was opened without saying whether the stream allows direct reads, so the re-read of
        # an empty body asks the stream once (the read nats-py's own handle makes is the one it allows)
        assert stream.infos.count((None, 0)) == 1

    async def test_a_handle_that_knows_its_stream_reads_direct_without_asking(self) -> None:
        stream = _expired_and_empty()
        bucket = NatsKvBucket(
            client=ListedClient(stream),  # type: ignore[arg-type]
            full_name=_BUCKET,
            kv=ListedKv(stream, _BUCKET),  # type: ignore[arg-type]
            ttl=None,
            direct=True,
        )

        assert await bucket.list_keys() == ["a", "empty"]
        assert (None, 0) not in stream.infos

    async def test_the_owners_sweep_counts_it_as_a_marker(self) -> None:
        stream = _expired_and_empty()

        assert await _bucket(stream).purge_removal_markers() == 1
        assert stream.purged == [(f"$KV.{_BUCKET}.expired", 3)]


class TestAnObjectListing:
    async def test_a_large_store_lists_its_objects_by_direct_read_with_no_consumer(self) -> None:
        latest: list[tuple[str, bytes, dict[str, str] | None]] = [
            (_meta_subject(f"o/{n}"), _record(f"o/{n}", f"n{n}"), None) for n in range(_DEV_OBJECTS)
        ]
        latest.append((_meta_subject("o/gone"), _record("o/gone", "ngone", deleted=True), None))
        stream = ListedStream(_OBJ_STREAM, latest)
        store = _store(stream)

        listed = await store.list_objects(prefix="o/")

        assert [info.name for info in listed] == [f"o/{n}" for n in range(_DEV_OBJECTS)]

    async def test_names_past_the_servers_subject_cap_are_read_from_the_next_page(self) -> None:
        names = [f"a/{n}" for n in range(SERVER_SUBJECTS_CAP + 3)]
        stream = ListedStream(_OBJ_STREAM, [(_meta_subject(name), b"{}", None) for name in names])
        store = _store(stream)

        assert await store.list_names(prefix="a/") == sorted(names)
        assert stream.infos == [(f"$O.{_STORE}.M.>", 0), (f"$O.{_STORE}.M.>", SERVER_SUBJECTS_CAP)]
        assert stream.direct_reads == [], "a name listing reads the names from the subjects alone"

    async def test_the_orphan_sweep_reads_the_metadata_by_direct_read_and_purges_only_the_orphan(self) -> None:
        latest: list[tuple[str, bytes, dict[str, str] | None]] = [
            (f"$O.{_STORE}.C.n{n}", b"chunk", None) for n in range(_DEV_OBJECTS)
        ]
        latest.append((f"$O.{_STORE}.C.orphan", b"chunk", None))
        latest.extend((_meta_subject(f"o/{n}"), _record(f"o/{n}", f"n{n}"), None) for n in range(_DEV_OBJECTS))
        stream = ListedStream(_OBJ_STREAM, latest)
        store = _store(stream, op_timeout=timedelta(seconds=5))

        class _NoClaims:
            async def list_keys(self) -> list[str]:
                return []

        assert await store.purge_orphan_chunks(pointers=_NoClaims()) == 1  # type: ignore[arg-type]
        assert stream.purged == [(f"$O.{_STORE}.C.orphan", None)]
