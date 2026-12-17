"""an answer encoded where it was computed is stored and answered with no encoding in the storing process.

The reports pod's serving process gzipped and base64-encoded every answer its compute workers built: on a whole data
load (2026-12-06) 12 ``BytesIO`` of 319 MiB at once, its private memory swinging between 1.2 and 3.5 GiB. A worker
process now encodes the answer (``encode_answer``) and the compute hands ``VersionedAnswers`` the encoded bytes. These
tests hold that the storing side then calls no gzip and no base64 encode, and that what it stores and answers is byte
for byte what the in-process path stores for the same answer.
"""

from __future__ import annotations

import asyncio
import base64
import gzip
import json
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from sqlalchemy import MetaData

from threetears.core.cache.sqlite import SQLiteBackend

from threetears.core.collections.registry import CollectionRegistry
from threetears.core.collections.versioned_answers import (
    AnswerOutcome,
    EncodedAnswer,
    VersionedAnswers,
    answer_json,
    encode_answer,
)
from threetears.core.config import DefaultCoreConfig
from threetears.core.testing.kv import FakeKvBucket, FakeNatsClient

_SCOPE = "tool_pod-answersencoded"
_TABLE = "encoded_answers"

#: an answer large enough that its base64 is written in several slices and its row is read off the loop
_LARGE = {"rows": [{"id": n, "name": f"row {n}", "share": n / 7} for n in range(60_000)]}

_SMALL = {"rows": [1, 2, 3]}


def _answers(nats: FakeNatsClient, *, l1: bool = False) -> VersionedAnswers:
    registry = CollectionRegistry()
    backend: Any = None
    if l1:
        backend = SQLiteBackend(db_name=f"encoded-l1-{uuid.uuid4().hex}")
        backend.initialize(MetaData())
    registry.configure(l1_backend=backend, l2_client=nats, l3_pool=None, kv_key_scope=_SCOPE)
    return VersionedAnswers(registry, DefaultCoreConfig(), nats, table_name=_TABLE)


async def _stored(nats: FakeNatsClient, version: str) -> bytes:
    """the one answer of ``version`` in the bucket, as L2 holds it."""
    bucket: FakeKvBucket = await nats.kv_bucket(name="collections")
    keys = [key for key in bucket.keys() if key.startswith(f"{_SCOPE}.{_TABLE}.{version}_")]
    assert len(keys) == 1, keys
    value = await bucket.get(key=keys[0])
    assert value is not None
    return value


def _giving(value: Any) -> Callable[[], Awaitable[Any]]:
    async def compute() -> Any:
        return value

    return compute


class _Spies:
    """counts every gzip compress, base64 encode and base64 decode made while installed."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.gzips = 0
        self.encodes = 0
        self.decodes = 0
        compress, b64encode, b64decode = gzip.compress, base64.b64encode, base64.b64decode

        def counted_compress(*args: Any, **kwargs: Any) -> bytes:
            self.gzips += 1
            return compress(*args, **kwargs)

        def counted_encode(*args: Any, **kwargs: Any) -> bytes:
            self.encodes += 1
            return b64encode(*args, **kwargs)

        def counted_decode(*args: Any, **kwargs: Any) -> bytes:
            self.decodes += 1
            return b64decode(*args, **kwargs)

        monkeypatch.setattr(gzip, "compress", counted_compress)
        monkeypatch.setattr(base64, "b64encode", counted_encode)
        monkeypatch.setattr(base64, "b64decode", counted_decode)


# The answers' JSON and their encodings are made in sync fixtures, outside the event loop: the large answer's
# answer_json and encode_answer took 27 ms and 99 ms of CPU (markpace-mbp, 2026-12-16), one turn of ~130 ms when a
# test made them in its own body, past the loop-stall guard's limit on a loaded pool runner (the 0.97.0 release run).


@pytest.fixture
def text(answer: Any) -> bytearray:
    """the answer's JSON text, as a compute gives it."""
    return answer_json(answer)


@pytest.fixture
def encoded(text: bytearray) -> EncodedAnswer:
    """the answer of version v1, encoded as a worker process would."""
    return encode_answer("v1", "page", text)


@pytest.fixture
def encoded_v2(text: bytearray) -> EncodedAnswer:
    """the answer of version v2, encoded as a worker process would."""
    return encode_answer("v2", "page", text)


@pytest.fixture
def dumped(answer: Any) -> Any:
    """the answer as ``json.dumps`` writes it and ``json.loads`` reads it back."""
    return json.loads(json.dumps(answer))


@pytest.mark.parametrize("answer", [_SMALL, _LARGE], ids=["small", "large"])
class TestAnAnswerEncodedElsewhere:
    async def test_it_is_stored_and_answered_with_no_gzip_or_base64_here(
        self, encoded: EncodedAnswer, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # encoded first (the fixture), as a worker process would, before the spies watch this side
        spies = _Spies(monkeypatch)
        nats = FakeNatsClient()
        given = await _answers(nats).answer_with_outcome("v1", "page", _giving(encoded), order=1)
        assert given.outcome is AnswerOutcome.COMPUTED
        assert (spies.gzips, spies.encodes) == (0, 0), "the storing side encoded an answer that came encoded"
        assert given.body == encoded.gzipped
        # L2 frames the row (its shape first); the row is the worker's bytes as they came
        assert (await _stored(nats, "v1")).endswith(encoded.stored)

    async def test_its_bytes_are_the_in_process_paths(
        self, text: bytearray, encoded: EncodedAnswer, dumped: Any
    ) -> None:
        here = FakeNatsClient()
        in_process = await _answers(here).answer_with_outcome("v1", "page", _giving(text), order=1)
        elsewhere = FakeNatsClient()
        given = await _answers(elsewhere).answer_with_outcome("v1", "page", _giving(encoded), order=1)
        assert given.body == in_process.body
        assert await _stored(elsewhere, "v1") == await _stored(here, "v1")
        # read back on a thread: the large answer's decompress and parse are tens of milliseconds of CPU
        assert await asyncio.to_thread(_read_back, given.body) == dumped

    async def test_a_replica_reads_it_back_as_the_in_process_paths(self, encoded: EncodedAnswer) -> None:
        nats = FakeNatsClient()
        await _answers(nats).answer("v1", "page", _giving(encoded), order=1)

        async def never() -> str:
            raise AssertionError("a stored answer was computed again")

        read = await _answers(nats).answer_with_outcome("v1", "page", never, order=1)
        assert read.outcome is AnswerOutcome.READ
        assert read.body == encoded.gzipped

    async def test_one_given_uncached_is_answered_with_no_gzip_here(
        self, encoded_v2: EncodedAnswer, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        answers = _answers(FakeNatsClient())
        await answers.retire_older_than(5)
        spies = _Spies(monkeypatch)
        given = await answers.answer_with_outcome("v2", "page", _giving(encoded_v2), order=2)
        assert given.outcome is AnswerOutcome.RETIRED
        assert (spies.gzips, spies.encodes) == (0, 0)
        assert given.body == encoded_v2.gzipped


class TestEncodeAnswer:
    def test_equal_answers_are_equal_bytes(self) -> None:
        first = encode_answer("v1", "page", answer_json(_LARGE))
        second = encode_answer("v1", "page", json.dumps(_LARGE))
        assert first == second
        # no time in the gzip header
        assert first.gzipped[4:8] == b"\x00\x00\x00\x00"

    def test_it_is_keyed_as_the_cache_keys_it(self) -> None:
        encoded = encode_answer("v1", "page", "{}")
        assert (encoded.version, encoded.request) == _answers(FakeNatsClient()).key_of("v1", "page")

    def test_a_version_that_cannot_be_a_key_is_refused(self) -> None:
        with pytest.raises(ValueError, match="version key segment"):
            encode_answer("v_1", "page", "{}")


class TestAnAnswerEncodedForAnotherKey:
    @pytest.mark.parametrize(("version", "request_text"), [("v2", "page"), ("v1", "other")])
    async def test_it_is_refused_and_nothing_is_stored(self, version: str, request_text: str) -> None:
        nats = FakeNatsClient()
        encoded = encode_answer(version, request_text, "{}")
        with pytest.raises(ValueError, match="was given for"):
            await _answers(nats).answer("v1", "page", _giving(encoded), order=1)
        bucket: FakeKvBucket = await nats.kv_bucket(name="collections")
        assert not [key for key in bucket.keys() if key.startswith(f"{_SCOPE}.{_TABLE}.v1_")]

    async def test_it_is_refused_when_given_uncached(self) -> None:
        answers = _answers(FakeNatsClient())
        await answers.retire_older_than(5)
        with pytest.raises(ValueError, match="was given for"):
            await answers.answer("v2", "page", _giving(encode_answer("v3", "page", "{}")), order=2)


def _read_back(gzipped: bytes) -> Any:
    """an answer's gzipped JSON, decompressed and parsed."""
    return json.loads(gzip.decompress(gzipped))


def _wire(gzipped: bytes) -> str:
    """the tool result's gzip content as ``threetears.agent.tools.content_encoding.gzipped_content`` writes it."""
    return base64.b64encode(gzipped).decode("ascii")


@pytest.mark.parametrize("answer", [_SMALL, _LARGE], ids=["small", "large"])
class TestTheAnswerIsGivenAsItsStoredBase64:
    """the answer is given as its row's base64 text, so a caller sending it on as base64 neither decodes nor encodes it
    again: every read and compute decoded the row's body here, and the reports pod encoded it again (2026-12-06)."""

    async def test_a_worker_encoded_compute_is_given_with_no_base64_here(
        self, encoded: EncodedAnswer, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        wire = _wire(encoded.gzipped)
        spies = _Spies(monkeypatch)
        given = await _answers(FakeNatsClient()).answer_with_outcome("v1", "page", _giving(encoded), order=1)
        assert (spies.gzips, spies.encodes, spies.decodes) == (0, 0, 0)
        assert given.outcome is AnswerOutcome.COMPUTED
        assert given.base64_body == wire

    @pytest.mark.parametrize("l1", [False, True], ids=["l2", "l1"])
    async def test_a_cached_read_is_given_with_no_base64_here(
        self, encoded: EncodedAnswer, l1: bool, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        nats = FakeNatsClient()
        reader = _answers(nats, l1=l1)
        await _answers(nats).answer("v1", "page", _giving(encoded), order=1)
        if l1:
            # read once from L2 into this replica's L1, so the read below is its L1's
            await reader.answer("v1", "page", _giving(encoded), order=1)
        wire = _wire(encoded.gzipped)
        spies = _Spies(monkeypatch)
        given = await reader.answer_with_outcome("v1", "page", _giving(encoded), order=1)
        assert (spies.gzips, spies.encodes, spies.decodes) == (0, 0, 0)
        assert given.outcome is AnswerOutcome.READ
        assert given.base64_body == wire

    async def test_an_answer_computed_here_is_given_as_the_wire_text_of_its_gzip(
        self, text: bytearray, encoded: EncodedAnswer
    ) -> None:
        given = await _answers(FakeNatsClient()).answer_with_outcome("v1", "page", _giving(text), order=1)
        assert given.base64_body == _wire(given.body)
        assert given.base64_body == _wire(encoded.gzipped)

    async def test_one_given_uncached_is_given_as_the_wire_text_of_its_gzip(self, encoded_v2: EncodedAnswer) -> None:
        answers = _answers(FakeNatsClient())
        await answers.retire_older_than(5)
        given = await answers.answer_with_outcome("v2", "page", _giving(encoded_v2), order=2)
        assert given.outcome is AnswerOutcome.RETIRED
        assert given.base64_body == _wire(given.body)
