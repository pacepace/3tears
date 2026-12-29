"""A KV write JetStream refuses for want of room, or for its size, raises a type that says so.

The L2 accessors in 3tears core count every failure they degrade on by reason, and an operator's
remedy differs by reason: a full bucket wants a larger ``max_bytes`` or fewer keys, an exhausted
server wants storage, an oversized value wants a smaller row, and a transport failure wants the
broker back. A plain ``KvError`` for all of them makes a full bucket read exactly like an outage.

Every type here is still a ``KvError``, so a handler that catches ``KvError`` keeps catching it.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from nats.errors import ConnectionClosedError as NatsConnectionClosedError
from nats.errors import MaxPayloadError as NatsMaxPayloadError
from nats.js.errors import APIError, KeyNotFoundError

from threetears.nats import (
    KvError,
    KvFullError,
    KvStoreExhaustedError,
    KvValueTooLargeError,
    NatsChangeLog,
    NatsKvBucket,
)


# parity-exempt: a KeyValue handle whose every write raises one chosen error, counting the attempts it saw
class _RefusingKv:
    """a KeyValue handle that refuses every write with ``error``, counting the attempts."""

    def __init__(self, error: BaseException) -> None:
        self.error = error
        self.attempts = 0

    async def put(self, key: str, value: bytes) -> int:
        self.attempts += 1
        raise self.error

    async def create(self, key: str, value: bytes) -> int:
        self.attempts += 1
        raise self.error

    async def update(self, key: str, value: bytes, last: int | None = None) -> int:
        self.attempts += 1
        raise self.error


# parity-exempt: a client whose JetStream re-open hands back a second refusing handle, so a retry is visible
class _Client:
    def __init__(self, reopened: _RefusingKv) -> None:
        self._reopened = reopened
        self.raw = object()

    def jetstream_context(self) -> _Client:
        return self

    async def add_stream(self, _config: object) -> None:
        # the re-open declares the stream before binding; here it is declared without error
        return None

    async def create_key_value(self, _config: object) -> _RefusingKv:
        return self._reopened

    async def key_value(self, _name: str) -> _RefusingKv:
        return self._reopened


def _bucket(error: BaseException) -> tuple[NatsKvBucket, _RefusingKv, _RefusingKv]:
    """a bucket whose handle, and whose re-opened handle, both refuse with ``error``."""
    first, reopened = _RefusingKv(error), _RefusingKv(error)
    bucket = NatsKvBucket(
        client=_Client(reopened),  # type: ignore[arg-type]
        full_name="KV_collections",
        kv=first,  # type: ignore[arg-type]
        ttl=timedelta(seconds=60),
    )
    return bucket, first, reopened


async def test_a_write_past_the_buckets_max_bytes_is_a_full_bucket_naming_it() -> None:
    bucket, _, _ = _bucket(APIError(code=503, err_code=10077, description="maximum bytes exceeded"))
    with pytest.raises(KvFullError) as raised:
        await bucket.put(key="k", value=b"v")
    assert raised.value.bucket == "KV_collections"
    assert "maximum bytes exceeded" in str(raised.value)
    assert isinstance(raised.value, KvError)
    assert raised.value.server_error_code == 10077


async def test_an_account_storage_limit_is_a_full_bucket() -> None:
    bucket, _, _ = _bucket(APIError(code=500, err_code=10047, description="insufficient storage resources available"))
    with pytest.raises(KvFullError):
        await bucket.put(key="k", value=b"v")


async def test_a_server_out_of_store_is_an_exhausted_store() -> None:
    bucket, _, _ = _bucket(APIError(code=503, err_code=10023, description="insufficient resources"))
    with pytest.raises(KvStoreExhaustedError) as raised:
        await bucket.create(key="k", value=b"v")
    assert raised.value.bucket == "KV_collections"
    assert not isinstance(raised.value, KvFullError)


async def test_a_value_over_the_streams_max_message_size_is_too_large() -> None:
    bucket, _, _ = _bucket(APIError(code=400, err_code=10054, description="message size exceeds maximum allowed"))
    with pytest.raises(KvValueTooLargeError):
        await bucket.update(key="k", value=b"v", revision=3)


async def test_a_value_over_the_brokers_max_payload_is_too_large() -> None:
    bucket, _, _ = _bucket(NatsMaxPayloadError())
    with pytest.raises(KvValueTooLargeError):
        await bucket.put(key="k", value=b"v")


async def test_a_refusal_for_room_is_not_retried_through_a_reopen() -> None:
    """a full bucket is just as full after a re-open; the retry would only double the round trips."""
    bucket, first, reopened = _bucket(APIError(code=503, err_code=10077, description="maximum bytes exceeded"))
    with pytest.raises(KvFullError):
        await bucket.put(key="k", value=b"v")
    assert (first.attempts, reopened.attempts) == (1, 0)


@pytest.mark.parametrize(
    ("error", "server_error_code"),
    [
        (APIError(code=503, err_code=10077, description="maximum messages exceeded"), 10077),
        (APIError(code=500, err_code=10118, description="stream is offline"), 10118),
        (NatsConnectionClosedError(), None),
    ],
)
async def test_any_other_failure_stays_a_plain_kv_error_saying_whether_the_server_answered(
    error: BaseException, server_error_code: int | None
) -> None:
    bucket, _, _ = _bucket(error)
    with pytest.raises(KvError) as raised:
        await bucket.put(key="k", value=b"v")
    assert not isinstance(raised.value, (KvFullError, KvStoreExhaustedError, KvValueTooLargeError))
    assert raised.value.server_error_code == server_error_code


async def test_a_key_not_found_is_never_misread_as_a_refusal_for_room() -> None:
    """Flips if a create the server answers "key not found" (nats-py's KeyNotFoundError, an APIError that sets no
    ``err_code`` or ``description``) crashes the room check with AttributeError: the hub's write-mark reconciler's
    lease create died so on every such pass (local burst replay, 0.95.0 gate 1)."""
    bucket, _, _ = _bucket(KeyNotFoundError())
    with pytest.raises(Exception) as raised:
        await bucket.create(key="k", value=b"v")
    assert not isinstance(raised.value, AttributeError), raised.value
    assert not isinstance(raised.value, (KvFullError, KvStoreExhaustedError, KvValueTooLargeError))


# parity-exempt: a client whose JetStream publish refuses every payload over its advertised max_payload, as nats-py does
class _PayloadBoundClient:
    """a connected client advertising ``max_payload``, whose publish refuses a payload over it client-side.

    ``headers_size`` is what each record's headers add to the payload."""

    def __init__(self, max_payload: int, headers_size: int = 0) -> None:
        self.max_payload = max_payload
        self.headers_size = headers_size
        self.published: list[bytes] = []

    def jetstream_context(self) -> _PayloadBoundClient:
        return self

    async def publish(self, subject: str, payload: bytes, **_kwargs: object) -> object:
        if len(payload) + self.headers_size > self.max_payload:
            raise NatsMaxPayloadError()
        self.published.append(payload)
        return type("_Ack", (), {"seq": len(self.published)})()


async def test_a_change_log_record_over_the_brokers_max_payload_is_too_large_naming_its_size_and_the_limit() -> None:
    """Flips if a change-log append the client refuses for its size reads as a plain failure (an outage), or does not
    carry the record's size and the broker's advertised limit."""
    client = _PayloadBoundClient(max_payload=1024)
    change_log = NatsChangeLog(client, "epoch_changes", "ns_epoch_changes")  # type: ignore[arg-type]

    with pytest.raises(KvValueTooLargeError) as raised:
        await change_log.append("t._all", b"x" * 1025, msg_id="m1")

    assert (raised.value.bucket, raised.value.size, raised.value.limit) == ("ns_epoch_changes", 1025, 1024)
    assert "1025" in str(raised.value) and "1024" in str(raised.value)
    assert client.published == [], "nothing was published"
    assert await change_log.append("t._all", b"x" * 1024, msg_id="m2") == 1, "a record at the limit is appended"


async def test_a_change_log_record_that_fits_only_without_its_headers_says_the_headers_took_it_over() -> None:
    """Flips if the refusal claims a record smaller than the limit is over it, which sends its reader after a wrong
    number."""
    client = _PayloadBoundClient(max_payload=1024, headers_size=100)
    change_log = NatsChangeLog(client, "epoch_changes", "ns_epoch_changes")  # type: ignore[arg-type]

    with pytest.raises(KvValueTooLargeError, match="is 1000 bytes, which with its headers is over the broker's"):
        await change_log.append("t._all", b"x" * 1000, msg_id="m1")
