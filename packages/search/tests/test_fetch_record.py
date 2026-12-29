"""Each fetch records what it received: a fingerprint of the bytes, how they became text, and whether it is whole.

The fingerprints are defined by the test vectors of pacepace/3tears#1469, here verbatim: any implementation, in
any language, proves it agrees by matching them. The gzip vector goes over a real socket, gzip-encoded on the wire,
through the standalone transport, so the digest is proved to be of the decoded body and not of the wire bytes. The
example.com vector is the body of a web archive capture, committed byte for byte, whose SHA-1 is the archive's own
index digest for it.

Then one test per path through Extract that receives a response, each reading the record off what a consumer
receives: :attr:`Candidate.fetches` and :attr:`ContentSlot.fetch`.
"""

from __future__ import annotations

import gzip
import tracemalloc
import zlib
from collections.abc import Callable, Mapping
from concurrent.futures.process import BrokenProcessPool
from datetime import UTC, datetime, timedelta
from importlib.metadata import version
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from threetears.interfaces.media import (
    EXTRACTION_STATUS_COMPLETE,
    EXTRACTION_STATUS_FAILED,
    EXTRACTION_STATUS_REFUSED,
    EXTRACTION_STATUS_UNCHANGED,
)
from threetears.search.adapters.tavily import TAVILY_PROVIDER, TavilyAdapter
from threetears.search.contracts import (
    EGRESS_DIRECT,
    Candidate,
    ContentSlot,
    Converter,
    Decoding,
    FetchRecord,
    Locator,
    SearchRequest,
    Spend,
    TextCoverage,
    TimedOut,
    LocalCapExceeded,
    TransportFailed,
    TransportResponse,
    sha1_base32,
    sha256_hex,
)
from threetears.search.contracts.transport import HeavyFetcher
from threetears.search.extract import (
    EXTRACTION_REASON_FACET,
    EXTRACTION_STATUS_FACET,
    CarrierReader,
    CarrierText,
    CarrierUnreadable,
    extract,
)
from threetears.search.received import received_body
from threetears.search.standalone import StandaloneTransport
from threetears.search.testing import (
    LocalHttpServer,
    RecordedFetchTransport,
    RecordedPage,
    Reply,
    ScriptedTransport,
    TransportScript,
)

from packages.core.tests.copy_workers_support import as_the_pool
from packages.search.tests.search_instances import PROVENANCE
from packages.search.tests.tavily_payloads import CONTENT_RESULT, body

_FIXTURES = Path(__file__).parent / "fixtures"

#: #1469's test vectors: body, length, SHA-256 hex, SHA-1 base32.
_EMPTY = (
    b"",
    0,
    "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
    "3I42H3S6NNFQ2MSVX7XZKYAYSCX5QBYJ",
)
_HELLO = (
    b"hello, world\n",
    13,
    "853ff93762a06ddbf722c4ebe9ddd66d8f63ddaea97f521c3ecc20da7c976020",
    "ZVINDF4ERFYILKGQ4PSBH6DBFMEXYA7R",
)
#: ``hello, world\n`` gzip-encoded, the wire bytes #1469 gives, and the SHA-1 of those 33 received bytes: the archive
#: key for a capture received compressed (WARC 1.1 §5.9), never the SHA-1 of the decoded body.
_HELLO_GZIP_WIRE = bytes.fromhex("1f8b08000000000002ffcb48cdc9c9d75128cf2fca49e10200537424f40d000000")
_HELLO_GZIP_RECEIVED_SHA1 = "4PO6JKZOG3BZWZGFLKSE2WROYITZK6HF"
#: the body of https://web.archive.org/web/20250101004557id_/https://example.com/ and its digests; the SHA-1 is the
#: archive's own CDX digest for that capture.
_EXAMPLE_COM = (
    (_FIXTURES / "example_com_20250101004557.html").read_bytes(),
    1256,
    "ea8fac7c65fb589b0d53560f5251f74f9e9b243478dcb6b3ea79b5e36449c8d9",
    "JI6OR3QR4CI526JD6TMMNZNV4QPMPQCH",
)

_SITE = "https://journal.example.org"
_PAGE = f"{_SITE}/article/42"
_ROBOTS = f"{_SITE}/robots.txt"
_ALLOW = RecordedPage(body=b"User-agent: *\nAllow: /\n", content_type="text/plain")

_ARTICLE = (
    b"<html><head><title>Capybara habitats</title></head><body><article>"
    + b"".join(
        f"<p>Capybaras range across most of South America, favouring wetlands and slow rivers "
        f"(field note {n}).</p>".encode()
        for n in range(1, 31)
    )
    + b"</article></body></html>"
)
_MENU_WITH_FRAME = (
    b"<html><head><title>Journal</title></head><body><nav><a href='/'>Home</a> <a href='/about'>About</a>"
    b"</nav><iframe src='/viewer/42.html'></iframe></body></html>"
)
_MENU_CITING_A_PDF = (
    b"<html><head><title>Journal</title><meta name='citation_pdf_url' content='/pdf/42.pdf'></head>"
    b"<body><nav><a href='/'>Home</a></nav></body></html>"
)


def _candidate(url: str = _PAGE) -> Candidate:
    return Candidate(identity=url, locators=(Locator(url=url, rel="canonical"),), provenance=PROVENANCE)


def _only(result: Candidate) -> FetchRecord:
    """The one record a single-carrier read leaves."""
    assert len(result.fetches) == 1, result.fetches
    return result.fetches[0]


def _assert_body(record: FetchRecord, body: bytes) -> None:
    """The record's body facts are those of exactly ``body``, whole."""
    assert (record.body_sha256, record.body_length, record.body_complete) == (sha256_hex(body), len(body), True)


def _assert_received(record: FetchRecord, received: bytes, codings: tuple[str, ...] = ()) -> None:
    """The record's received facts are those of exactly ``received``, coded ``codings``."""
    assert (record.received_sha1_base32, record.received_length, record.content_encoding) == (
        sha1_base32(received),
        len(received),
        codings,
    )


def _pdf_reader(
    *, pages: tuple[int, int] = (3, 3), fails: CarrierUnreadable | None = None, max_bytes: int = 10_000
) -> CarrierReader:
    """A PDF reader that reads ``pages[0]`` of ``pages[1]`` pages, and says so."""

    async def read(body: bytes) -> CarrierText:
        if fails is not None:
            raise fails
        read_pages, total = pages
        return CarrierText(text=body.decode(), whole=read_pages == total, pages_read=read_pages, pages_total=total)

    return CarrierReader(
        kind="PDF",
        media_types=("application/pdf",),
        max_bytes=max_bytes,
        converter=Converter(name="a-test-pdf-reader", version="2.1", settings={"max_pages": 3}),
        read=read,
    )


class _Renderer(HeavyFetcher):  # parity-with: threetears.search.contracts.HeavyFetcher
    """A renderer that answers with one rendered document."""

    def __init__(self, reply: TransportResponse) -> None:
        self._reply = reply

    async def fetch_rendered(
        self,
        url: str,
        *,
        max_bytes: int,
        timeout_seconds: float | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> TransportResponse:
        """Answer with the rendered document, whatever was asked."""
        del url, max_bytes, timeout_seconds, headers
        return self._reply


def _rendered(markup: bytes, *, status: int = 200, complete: bool = True) -> TransportResponse:
    return TransportResponse(
        status_code=status,
        body=markup,
        final_url=_PAGE,
        egress=EGRESS_DIRECT,
        elapsed_seconds=0.1,
        headers={"content-type": "text/html; charset=utf-8", "etag": '"r1"'},
        body_complete=complete,
    )


# --- the fingerprints, on the issue's vectors ---------------------------------


@pytest.mark.parametrize("vector", [_EMPTY, _HELLO, _EXAMPLE_COM], ids=["empty", "hello", "example.com"])
def test_the_digests_match_the_identity_coded_vectors(vector: tuple[bytes, int, str, str]) -> None:
    """With no content coding the received bytes are the body, so both digests are over the same bytes."""
    body, length, sha256, sha1 = vector
    assert len(body) == length
    assert (sha256_hex(body), sha1_base32(body)) == (sha256, sha1)


def test_the_gzip_vector_keys_the_archive_by_the_compressed_bytes() -> None:
    _, length, sha256, decoded_sha1 = _HELLO
    assert len(_HELLO_GZIP_WIRE) == 33
    assert sha1_base32(_HELLO_GZIP_WIRE) == _HELLO_GZIP_RECEIVED_SHA1 != decoded_sha1
    assert sha256_hex(gzip.decompress(_HELLO_GZIP_WIRE)) == sha256 and length == 13


def _socket_transport() -> StandaloneTransport:
    return StandaloneTransport(allow_private_addresses=True)


async def _served_over_a_socket(reply: Reply, path: str = "/hello") -> Candidate:
    """One read of ``reply`` through the real transport, over a real socket."""
    async with LocalHttpServer((reply,)) as server:
        return await extract(
            _candidate(f"{server.base_url}{path}"), transport=_socket_transport(), respect_robots=False
        )


async def test_a_gzip_body_is_identified_decoded_and_keyed_as_received() -> None:
    """The vector's wire bytes, served ``Content-Encoding: gzip`` over a socket, through the standalone transport."""
    _, length, sha256, _ = _HELLO
    reply = Reply(
        body=_HELLO_GZIP_WIRE, headers={"Content-Type": "text/plain; charset=utf-8", "Content-Encoding": "gzip"}
    )

    result = await _served_over_a_socket(reply)

    record = _only(result)
    assert (record.body_sha256, record.body_length) == (sha256, length), "the identity is the decoded body"
    assert (record.received_sha1_base32, record.received_length, record.content_encoding) == (
        _HELLO_GZIP_RECEIVED_SHA1,
        33,
        ("gzip",),
    ), "the archive key is the bytes as received"
    assert result.content is not None and result.content.text == "hello, world\n"
    assert result.content.size_bytes == record.body_length, "size_bytes counts the same decoded bytes"


async def test_an_identity_response_over_a_socket_is_received_as_its_body() -> None:
    """No content coding: the transport states the received facts, and the received SHA-1 is the body's own."""
    body, length, sha256, sha1 = _HELLO

    result = await _served_over_a_socket(Reply(body=body, headers={"Content-Type": "text/plain; charset=utf-8"}))

    record = _only(result)
    assert (record.body_sha256, record.body_length) == (sha256, length)
    assert (record.received_sha1_base32, record.received_length, record.content_encoding) == (sha1, length, ())


async def test_an_explicit_identity_coding_is_dropped_and_a_listed_one_kept() -> None:
    plain = await _served_over_a_socket(
        Reply(body=_HELLO[0], headers={"Content-Type": "text/plain", "Content-Encoding": "identity"})
    )
    zipped = await _served_over_a_socket(
        Reply(body=_HELLO_GZIP_WIRE, headers={"Content-Type": "text/plain", "Content-Encoding": " Identity , GZIP "})
    )

    assert _only(plain).content_encoding == ()
    assert _only(plain).received_sha1_base32 == _HELLO[3]
    assert _only(zipped).content_encoding == ("gzip",)
    assert _only(zipped).received_sha1_base32 == _HELLO_GZIP_RECEIVED_SHA1
    assert zipped.content is not None and zipped.content.text == "hello, world\n"


def _raw_deflate(data: bytes) -> bytes:
    squeeze = zlib.compressobj(wbits=-zlib.MAX_WBITS)
    return squeeze.compress(data) + squeeze.flush()


@pytest.mark.parametrize(
    ("coding", "wire"),
    [
        ("deflate", zlib.compress(_HELLO[0])),
        ("deflate", _raw_deflate(_HELLO[0])),
        ("deflate, gzip", gzip.compress(zlib.compress(_HELLO[0]))),
    ],
    ids=["deflate-zlib", "deflate-raw", "deflate-then-gzip"],
)
async def test_every_coding_the_transport_asks_for_decodes_and_is_keyed_as_received(coding: str, wire: bytes) -> None:
    result = await _served_over_a_socket(
        Reply(body=wire, headers={"Content-Type": "text/plain; charset=utf-8", "Content-Encoding": coding})
    )

    record = _only(result)
    _assert_body(record, _HELLO[0])
    _assert_received(record, wire, tuple(part.strip() for part in coding.split(",")))
    assert result.content is not None and result.content.text == "hello, world\n"


async def test_codings_are_kept_in_the_header_s_order_and_one_not_decoded_is_recorded_not_raised() -> None:
    """``gzip, br``: br is not decoded here, so what arrived is recorded with why, in the header's order."""
    wire = gzip.compress(b"not really brotli inside")
    result = await _served_over_a_socket(
        Reply(body=wire, headers={"Content-Type": "text/plain", "Content-Encoding": "gzip, br"})
    )

    assert result.facets[EXTRACTION_STATUS_FACET] == EXTRACTION_STATUS_FAILED
    assert result.content is None
    record = _only(result)
    _assert_received(record, wire, ("gzip", "br"))
    assert (record.body_sha256, record.body_length, record.body_complete) == (None, None, None)
    assert (record.converter, record.coverage) == (None, None)
    assert record.reason is not None and "br, which this transport does not decode" in record.reason
    assert record.reason == result.facets[EXTRACTION_REASON_FACET]


@pytest.mark.parametrize("coding", ["compress", "zstd"])
async def test_a_coding_the_transport_does_not_decode_is_recorded_as_received_with_why(coding: str) -> None:
    wire = b"\x1f\x9d\x90compressed-ish"
    result = await _served_over_a_socket(
        Reply(body=wire, headers={"Content-Type": "text/plain", "Content-Encoding": coding})
    )

    record = _only(result)
    _assert_received(record, wire, (coding,))
    assert record.body_sha256 is None
    assert record.reason is not None and f"{coding}, which this transport does not decode" in record.reason


async def test_corrupt_gzip_is_recorded_as_received_with_why_and_no_body_is_invented() -> None:
    wire = b"\x1f\x8b\x08\x00garbage that is no deflate stream at all"
    result = await _served_over_a_socket(
        Reply(body=wire, headers={"Content-Type": "text/plain", "Content-Encoding": "gzip"})
    )

    assert result.facets[EXTRACTION_STATUS_FACET] == EXTRACTION_STATUS_FAILED
    assert result.content is None
    record = _only(result)
    _assert_received(record, wire, ("gzip",))
    assert (record.body_sha256, record.body_length, record.converter) == (None, None, None)
    assert record.reason is not None and record.reason.startswith("the page's bytes could not be decoded: the gzip")


@pytest.mark.parametrize(
    ("coding", "wire"),
    [
        ("gzip", gzip.compress(_HELLO[0] * 200)[:-12]),
        ("deflate", zlib.compress(_HELLO[0] * 200)[:-6]),
        ("deflate", _raw_deflate(_HELLO[0] * 200)[:-4]),
    ],
    ids=["gzip", "deflate-zlib", "deflate-raw"],
)
async def test_a_well_formed_body_cut_short_is_recorded_as_received_with_why(coding: str, wire: bytes) -> None:
    """A coded body that stops before its coding ends is not the page: what arrived is recorded, and why."""
    result = await _served_over_a_socket(
        Reply(body=wire, headers={"Content-Type": "text/plain", "Content-Encoding": coding})
    )

    assert result.content is None
    record = _only(result)
    _assert_received(record, wire, (coding,))
    assert (record.body_sha256, record.body_length, record.body_complete) == (None, None, None)
    assert record.reason == f"the page's bytes could not be decoded: the {coding} stream ended before its end"


async def test_every_member_of_a_gzip_body_is_decoded() -> None:
    """RFC 1952: a gzip body may hold several members, read in turn; zero bytes after one are padding."""
    wire = gzip.compress(b"hello, ") + b"\x00\x00" + gzip.compress(b"world\n")
    result = await _served_over_a_socket(
        Reply(body=wire, headers={"Content-Type": "text/plain; charset=utf-8", "Content-Encoding": "gzip"})
    )

    record = _only(result)
    _assert_body(record, _HELLO[0])
    _assert_received(record, wire, ("gzip",))


async def test_bytes_after_a_deflate_stream_s_end_are_recorded_as_received_with_why() -> None:
    wire = zlib.compress(_HELLO[0]) + b"trailing"
    result = await _served_over_a_socket(
        Reply(body=wire, headers={"Content-Type": "text/plain", "Content-Encoding": "deflate"})
    )

    assert result.content is None
    assert _only(result).reason == "the page's bytes could not be decoded: the deflate stream has bytes after its end"


@pytest.mark.parametrize(
    "tail",
    [b"trailing junk", b"\x00\x00trailing junk after padding", b"\x1f\x00 not a member", b"\x1f"],
    ids=["junk", "junk-after-padding", "1f-without-8b", "a-lone-1f"],
)
async def test_stray_bytes_after_a_complete_gzip_body_keep_the_page(tail: bytes) -> None:
    """zlib, and httpx's decoder over it, ignore what follows a complete gzip body that is not another member."""
    wire = _HELLO_GZIP_WIRE + tail
    result = await _served_over_a_socket(
        Reply(body=wire, headers={"Content-Type": "text/plain; charset=utf-8", "Content-Encoding": "gzip"})
    )

    record = _only(result)
    _assert_body(record, _HELLO[0])
    _assert_received(record, wire, ("gzip",))
    assert result.content is not None and result.content.text == "hello, world\n"


def test_a_gzip_member_whose_magic_is_split_across_received_chunks_is_still_decoded() -> None:
    """The next member's ``1f 8b`` may straddle two reads: the first byte waits for the second before it is judged."""
    second = gzip.compress(b"world\n")
    chunks = (gzip.compress(b"hello, ") + second[:1], second[1:])

    body, fingerprint, undecodable, past_cap = as_the_pool(received_body, chunks, ("gzip",), 1024)

    assert (body, undecodable, past_cap) == (_HELLO[0], None, None)
    assert fingerprint == sha1_base32(b"".join(chunks))


def test_once_stray_bytes_follow_a_gzip_body_every_later_chunk_is_past_it_too() -> None:
    """Stray bytes end the body: a later chunk that happens to begin ``1f 8b`` is more of them, not a member."""
    chunks = (_HELLO_GZIP_WIRE + b"junk", b"\x1f\x8b more junk")

    body, _, undecodable, _ = as_the_pool(received_body, chunks, ("gzip",), 1024)

    assert (body, undecodable) == (_HELLO[0], None)


def test_a_corrupt_member_after_a_complete_gzip_body_is_still_undecodable() -> None:
    """Bytes that begin ``1f 8b`` are another member, and a member that does not decode is not the page."""
    body, _, undecodable, _ = as_the_pool(
        received_body, (_HELLO_GZIP_WIRE + b"\x1f\x8b\x08\x00broken",), ("gzip",), 1024
    )

    assert body == b""
    assert undecodable is not None and undecodable.startswith("the gzip stream")


@pytest.mark.parametrize(
    ("header", "wire", "codings"),
    [
        ("utf-8", _HELLO[0], ("utf-8",)),
        ("none", _HELLO[0], ("none",)),
        ("binary, Identity", _HELLO[0], ("binary",)),
        ("gzip, utf-8", _HELLO_GZIP_WIRE, ("gzip", "utf-8")),
    ],
    ids=["utf-8", "none", "binary-identity", "gzip-then-utf-8"],
)
async def test_a_content_encoding_token_that_names_no_coding_is_read_past(
    header: str, wire: bytes, codings: tuple[str, ...]
) -> None:
    """``Content-Encoding: utf-8`` names no coding: the bytes are read as the codings that are named, as httpx did."""
    result = await _served_over_a_socket(
        Reply(body=wire, headers={"Content-Type": "text/plain; charset=utf-8", "Content-Encoding": header})
    )

    record = _only(result)
    _assert_body(record, _HELLO[0])
    _assert_received(record, wire, codings)
    assert result.content is not None and result.content.text == "hello, world\n"


async def test_x_gzip_is_read_as_gzip() -> None:
    """RFC 9110 §8.4.1.3: a recipient considers ``x-gzip`` equivalent to ``gzip``."""
    result = await _served_over_a_socket(
        Reply(
            body=_HELLO_GZIP_WIRE, headers={"Content-Type": "text/plain; charset=utf-8", "Content-Encoding": "x-gzip"}
        )
    )

    record = _only(result)
    _assert_body(record, _HELLO[0])
    _assert_received(record, _HELLO_GZIP_WIRE, ("x-gzip",))


@pytest.mark.parametrize("coding", ["x-compress", "aes128gcm", "dcb", "dcz", "exi", "pack200-gzip"])
async def test_every_registered_coding_the_transport_lacks_is_recorded_as_received_with_why(coding: str) -> None:
    """The IANA HTTP Content Coding Registry's codings this transport cannot undo: the bytes are not the page."""
    wire = b"\x1f\x9d\x90coded-ish"
    result = await _served_over_a_socket(
        Reply(body=wire, headers={"Content-Type": "text/plain", "Content-Encoding": coding})
    )

    record = _only(result)
    _assert_received(record, wire, (coding,))
    assert record.body_sha256 is None
    assert record.reason is not None and f"{coding}, which this transport does not decode" in record.reason


@pytest.fixture(scope="module")
def stacked_bomb() -> bytes:
    """64 MiB of zero bytes, gzipped twice, built off the event loop and without ever holding the zeros."""
    squeeze = zlib.compressobj(9, zlib.DEFLATED, zlib.MAX_WBITS | 16)
    block = bytes(1 << 20)
    inner = b"".join(squeeze.compress(block) for _ in range(64)) + squeeze.flush()
    return gzip.compress(inner, 9)


async def test_stacked_codings_are_refused_at_the_cap_without_holding_what_they_expand_to(stacked_bomb: bytes) -> None:
    """``gzip, gzip``: a few KiB received would expand to 64 MiB; the read stops at the cap, holding little more."""
    wire = stacked_bomb
    assert len(wire) < 64 << 10, "the bomb is small on the wire"
    reply = Reply(body=wire, headers={"Content-Type": "text/plain", "Content-Encoding": "gzip, gzip"})
    cap = 1 << 20
    async with LocalHttpServer((reply,)) as server:
        tracemalloc.start()
        try:
            with pytest.raises(LocalCapExceeded):
                await _socket_transport().fetch("GET", f"{server.base_url}/bomb", max_bytes=cap)
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()

    assert peak < 8 * cap, f"the read held {peak} bytes refusing a body capped at {cap}"


_WIRE_SHA1 = sha1_base32(b"x")

_PADDING = 32 << 20
_EMPTY_MEMBER = gzip.compress(b"")


@pytest.mark.parametrize(
    "filler",
    [bytes(1 << 20), _EMPTY_MEMBER * ((1 << 20) // len(_EMPTY_MEMBER)), b"x" * (1 << 20)],
    ids=["zero-padding", "empty-members", "bytes-past-the-body"],
)
def test_what_a_coding_hands_the_next_one_counts_against_the_cap(filler: bytes) -> None:
    """``gzip, gzip`` around a small page and 32 MiB that decode to nothing: refused at the cap, not read to its end."""
    squeeze = zlib.compressobj(9, zlib.DEFLATED, zlib.MAX_WBITS | 16)
    wire = squeeze.compress(gzip.compress(_HELLO[0]))
    wire += b"".join(squeeze.compress(filler) for _ in range(_PADDING // len(filler))) + squeeze.flush()
    cap = 1 << 20
    assert len(wire) < cap, "the received bytes are inside the cap, so only the decoding can refuse them"

    decoded, _, undecodable, past_cap = as_the_pool(received_body, (wire,), ("gzip", "gzip"), cap)

    assert (decoded, undecodable) == (b"", None)
    assert past_cap is not None
    assert cap < past_cap <= cap + (64 << 10), "the read stopped within one piece of the cap"


@pytest.mark.parametrize("layers", [2, 5])
def test_stacked_codings_inside_the_cap_are_undone(layers: int) -> None:
    wire = _HELLO[0]
    for _ in range(layers):
        wire = gzip.compress(wire)

    assert as_the_pool(received_body, (wire,), ("gzip",) * layers, 1 << 10)[0] == _HELLO[0]


@pytest.mark.parametrize("layers", [6, 2000])
def test_more_codings_than_any_server_stacks_are_refused_with_why(layers: int) -> None:
    """Each coding may cost a cap's worth of work, so how many a header names is bounded too."""
    decoded, fingerprint, undecodable, past_cap = as_the_pool(received_body, (b"x",), ("gzip",) * layers, 1 << 10)

    assert (decoded, fingerprint, past_cap) == (b"", _WIRE_SHA1, None)
    assert undecodable == f"it names {layers} content codings, more than the 5 this transport undoes"


@pytest.mark.parametrize(
    ("facts", "refusal"),
    [
        ({"received_sha1_base32": _WIRE_SHA1}, "together"),
        ({"received_sha1_base32": "not-base32", "received_length": 1, "content_encoding": ()}, "RFC 4648"),
        ({"received_sha1_base32": _WIRE_SHA1, "received_length": -1, "content_encoding": ("gzip",)}, "not negative"),
        ({"received_sha1_base32": _WIRE_SHA1, "received_length": 1, "content_encoding": ("GZIP",)}, "lower-cased"),
        ({"received_sha1_base32": _WIRE_SHA1, "received_length": 1, "content_encoding": ("identity",)}, "identity"),
        ({"body": b"x", "content_undecodable": "corrupt"}, "never invented"),
        ({"body": b"xy", "received_sha1_base32": _WIRE_SHA1, "received_length": 1, "content_encoding": ()}, "agree"),
    ],
    ids=[
        "partial",
        "malformed-sha1",
        "negative-length",
        "upper-case-coding",
        "identity",
        "undecodable-body",
        "lengths",
    ],
)
def test_a_transport_response_refuses_received_facts_no_wire_could_produce(facts: dict[str, Any], refusal: str) -> None:
    """Refused where the transport builds them, not later inside Extract, far from the transport that broke a rule."""
    stated: dict[str, Any] = {"body": b""} | facts
    with pytest.raises(ValueError, match=refusal):
        TransportResponse(status_code=200, final_url=_PAGE, egress=EGRESS_DIRECT, elapsed_seconds=0.1, **stated)


async def test_a_failed_status_with_an_undecodable_body_and_no_received_facts_is_recorded_without_a_record() -> None:
    """A 503 whose bytes did not decode, from a transport that cannot say what it received: no fact to keep, no raise."""
    reply = TransportResponse(
        status_code=503,
        body=b"",
        final_url=_PAGE,
        egress=EGRESS_DIRECT,
        elapsed_seconds=0.1,
        headers={"content-type": "text/html"},
        content_undecodable="it is coded br, which this renderer does not decode",
    )
    transport = RecordedFetchTransport({_ROBOTS: _ALLOW})

    result = await extract(_candidate(), transport=transport, heavy_fetcher=_Renderer(reply))

    assert result.facets[EXTRACTION_STATUS_FACET] == EXTRACTION_STATUS_FAILED
    assert result.content is None
    assert result.fetches == ()


@pytest.mark.parametrize(
    ("status", "reason"),
    [
        (
            200,
            "the page's bytes could not be decoded: it is coded br, which this renderer does not decode "
            "(a rendered page has no received bytes to record)",
        ),
        (503, "the site had an error (503)"),
    ],
    ids=["2xx", "5xx"],
)
async def test_a_rendered_answer_that_did_not_decode_is_a_failed_read_with_no_record_whatever_it_received(
    status: int, reason: str
) -> None:
    """A rendered page never crossed the wire, so the received facts a renderer states are no record's to keep."""
    reply = TransportResponse(
        status_code=status,
        body=b"",
        final_url=_PAGE,
        egress=EGRESS_DIRECT,
        elapsed_seconds=0.1,
        headers={"content-type": "text/html"},
        received_sha1_base32=sha1_base32(b"coded"),
        received_length=5,
        content_encoding=("br",),
        content_undecodable="it is coded br, which this renderer does not decode",
    )

    transport = RecordedFetchTransport({_ROBOTS: _ALLOW})

    result = await extract(_candidate(), transport=transport, heavy_fetcher=_Renderer(reply))

    assert result.facets[EXTRACTION_STATUS_FACET] == EXTRACTION_STATUS_FAILED
    assert result.facets[EXTRACTION_REASON_FACET] == reason
    assert result.content is None
    assert result.fetches == ()


async def test_a_search_call_whose_body_does_not_decode_raises_rather_than_answers() -> None:
    reply = Reply(body=b"\x1f\x8bnot gzip", headers={"Content-Type": "application/json", "Content-Encoding": "gzip"})
    async with LocalHttpServer((reply,)) as server:
        with pytest.raises(TransportFailed, match="could not be decoded"):
            await _socket_transport().request("GET", f"{server.base_url}/search")


async def test_a_transport_that_cannot_see_the_wire_leaves_the_record_without_an_archive_key() -> None:
    """The seam's None: a recording of a gzip page holds no wire bytes, so the record states no received facts."""
    transport = RecordedFetchTransport(
        {_ROBOTS: _ALLOW, _PAGE: RecordedPage(body=_ARTICLE, headers={"content-encoding": "gzip"})}
    )

    result = await extract(_candidate(), transport=transport)

    record = _only(result)
    _assert_body(record, _ARTICLE)
    assert (record.received_sha1_base32, record.received_length, record.content_encoding) == (None, None, None)
    assert result.content is not None and result.content.fetch == record


async def test_the_archived_example_com_body_fetched_matches_the_archive_s_own_digest() -> None:
    body, length, sha256, sha1 = _EXAMPLE_COM
    url = "https://example.com/"
    transport = RecordedFetchTransport({url: RecordedPage(body=body, content_type="text/html; charset=UTF-8")})

    result = await extract(_candidate(url), transport=transport, respect_robots=False)

    record = _only(result)
    assert (record.body_sha256, record.body_length) == (sha256, length)
    assert (record.received_sha1_base32, record.received_length, record.content_encoding) == (sha1, length, ())


# --- one record per carrier, on every path ------------------------------------


async def test_a_web_page_read_leaves_its_whole_record_on_the_slot_and_the_candidate() -> None:
    transport = RecordedFetchTransport(
        {_ROBOTS: _ALLOW, _PAGE: RecordedPage(body=_ARTICLE, content_type="text/html; charset=utf-8")}
    )
    before = datetime.now(UTC)

    result = await extract(_candidate(), transport=transport)

    record = _only(result)
    assert result.content is not None and result.content.fetch == record
    assert record.acquisition == "served"
    assert (record.url, record.final_url, record.status_code, record.media_type) == (_PAGE, _PAGE, 200, "text/html")
    assert record.fetched_at is not None and before <= record.fetched_at <= datetime.now(UTC)
    _assert_body(record, _ARTICLE)
    assert record.converter == Converter(name="trafilatura", version=version("trafilatura"), settings={})
    assert record.decoding == Decoding(charset="utf-8", source="header")
    assert record.coverage == TextCoverage(characters=len(result.content.text), whole=True)
    assert (record.reached_by, record.reached_from, record.reason) == ("address", None, None)
    assert result.content.size_bytes == record.body_length


@pytest.mark.parametrize(
    ("body", "content_type", "charset", "source"),
    [
        (_ARTICLE, "text/html; charset=utf-8", "utf-8", "header"),
        (b"\xef\xbb\xbf" + _ARTICLE, "text/html", "utf-8-sig", "byte-order-mark"),
        (_ARTICLE.replace(b"<head>", b'<head><meta charset="utf-8">'), "text/html", "utf-8", "meta"),
        (_ARTICLE, "text/html", "utf-8", "utf-8-valid"),
    ],
    ids=["header", "byte-order-mark", "meta", "utf-8-valid"],
)
async def test_the_decoding_says_where_the_charset_came_from(
    body: bytes, content_type: str, charset: str, source: str
) -> None:
    transport = RecordedFetchTransport({_ROBOTS: _ALLOW, _PAGE: RecordedPage(body=body, content_type=content_type)})

    record = _only(await extract(_candidate(), transport=transport))

    assert record.decoding is not None
    assert (record.decoding.charset, record.decoding.source) == (charset, source)
    assert record.decoding.declared is (source != "utf-8-valid")


async def test_a_charset_nothing_declared_and_not_utf_8_is_recorded_as_detected() -> None:
    latin = "Le capybara préfère les rivières lentes et les marécages; il nage très bien. " * 5
    transport = RecordedFetchTransport(
        {_ROBOTS: _ALLOW, _PAGE: RecordedPage(body=latin.encode("cp1252"), content_type="text/plain")}
    )

    record = _only(await extract(_candidate(), transport=transport))

    assert record.decoding is not None and record.decoding.source == "detected"
    assert not record.decoding.declared


async def test_text_read_as_written_names_page_written_and_its_json_indent() -> None:
    transport = RecordedFetchTransport(
        {_ROBOTS: _ALLOW, _PAGE: RecordedPage(body=b'{"a": [1]}', content_type="application/json")}
    )

    result = await extract(_candidate(), transport=transport)

    record = _only(result)
    assert result.content is not None and result.content.fetch == record
    assert record.converter == Converter(
        name="threetears.search.page_read.page_written", version=version("3tears-search"), settings={"json_indent": 2}
    )
    assert record.coverage == TextCoverage(characters=len(result.content.text), whole=True)


async def test_plain_text_and_a_page_s_source_name_page_written_with_no_settings() -> None:
    transport = RecordedFetchTransport(
        {
            _ROBOTS: _ALLOW,
            _PAGE: RecordedPage(body=b"plain words", content_type="text/plain"),
            f"{_SITE}/source": RecordedPage(body=_ARTICLE),
        }
    )

    plain = _only(await extract(_candidate(), transport=transport))
    markup = _only(await extract(_candidate(f"{_SITE}/source"), transport=transport, source=True))

    for record in (plain, markup):
        assert record.converter is not None
        assert (record.converter.name, record.converter.settings) == ("threetears.search.page_read.page_written", {})


async def test_a_carrier_reader_s_text_names_the_reader_and_its_pages() -> None:
    pdf = b"%PDF-1.7 a report on capybara habitats"
    transport = RecordedFetchTransport({_ROBOTS: _ALLOW, _PAGE: RecordedPage(body=pdf, content_type="application/pdf")})

    result = await extract(_candidate(), transport=transport, readers=(_pdf_reader(pages=(3, 7)),))

    record = _only(result)
    assert result.content is not None and result.content.fetch == record
    assert record.converter == Converter(name="a-test-pdf-reader", version="2.1", settings={"max_pages": 3})
    assert record.decoding is None, "a PDF reader does not decode by charset"
    assert record.coverage == TextCoverage(characters=len(pdf), whole=False, pages_read=3, pages_total=7)
    _assert_body(record, pdf)


def test_a_carrier_reader_must_name_its_version() -> None:
    async def read(body: bytes) -> CarrierText:
        return CarrierText(text=body.decode(), whole=True)

    with pytest.raises(ValueError, match="must name its version"):
        CarrierReader(
            kind="PDF",
            media_types=("application/pdf",),
            max_bytes=1,
            converter=Converter(name="unversioned"),
            read=read,
        )
    with pytest.raises(TypeError):
        CarrierReader(kind="PDF", media_types=("application/pdf",), max_bytes=1, read=read)  # type: ignore[call-arg]
    with pytest.raises(TypeError):
        CarrierText(text="a reader that does not say whether it read it all")  # type: ignore[call-arg]


async def test_a_followed_frame_is_a_second_record_linked_to_the_page() -> None:
    frame = f"{_SITE}/viewer/42.html"
    transport = RecordedFetchTransport(
        {_ROBOTS: _ALLOW, _PAGE: RecordedPage(body=_MENU_WITH_FRAME), frame: RecordedPage(body=_ARTICLE)}
    )

    result = await extract(_candidate(), transport=transport, thin_page_chars=1000)

    assert result.facets[EXTRACTION_STATUS_FACET] == EXTRACTION_STATUS_COMPLETE
    page, framed = result.fetches
    assert result.content is not None and result.content.fetch == framed
    assert (page.url, page.reached_by, page.reached_from) == (_PAGE, "address", None)
    _assert_body(page, _MENU_WITH_FRAME)
    assert page.reason == f"only the page's menu was readable; the article is at {frame}"
    assert (framed.url, framed.reached_by, framed.reached_from, framed.reason) == (frame, "frame", _PAGE, None)
    _assert_body(framed, _ARTICLE)


async def test_a_followed_citation_pdf_url_is_recorded_as_reached_by_it() -> None:
    pdf_url = f"{_SITE}/pdf/42.pdf"
    pdf = b"%PDF-1.7 " + b"the article on capybaras in full " * 40
    transport = RecordedFetchTransport(
        {
            _ROBOTS: _ALLOW,
            _PAGE: RecordedPage(body=_MENU_CITING_A_PDF),
            pdf_url: RecordedPage(body=pdf, content_type="application/pdf"),
        }
    )

    result = await extract(_candidate(), transport=transport, thin_page_chars=1000, readers=(_pdf_reader(),))

    page, cited = result.fetches
    assert result.content is not None and result.content.fetch == cited
    assert (cited.reached_by, cited.reached_from) == ("citation_pdf_url", _PAGE)
    assert cited.converter is not None and cited.converter.name == "a-test-pdf-reader"
    assert page.reason is not None


async def test_a_frame_that_answered_with_an_error_still_leaves_its_record() -> None:
    frame = f"{_SITE}/viewer/42.html"
    transport = RecordedFetchTransport(
        {
            _ROBOTS: _ALLOW,
            _PAGE: RecordedPage(body=_MENU_WITH_FRAME),
            frame: RecordedPage(status_code=404, body=b"not here", content_type="text/plain"),
        }
    )

    result = await extract(_candidate(), transport=transport, thin_page_chars=1000)

    assert result.facets[EXTRACTION_STATUS_FACET] == EXTRACTION_STATUS_FAILED
    assert result.content is None
    page, framed = result.fetches
    assert page.reason is not None and page.reason.startswith("only the page's menu was readable")
    assert (framed.status_code, framed.reached_by, framed.converter) == (404, "frame", None)
    _assert_body(framed, b"not here")
    assert framed.reason == "the page was not found (404)"


async def test_a_frame_not_followed_leaves_only_the_page_s_record_with_its_reason() -> None:
    transport = RecordedFetchTransport(
        {
            _ROBOTS: _ALLOW,
            _PAGE: RecordedPage(body=_MENU_WITH_FRAME.replace(b"/viewer/42.html", b"https://elsewhere.example.net/a")),
        }
    )

    result = await extract(_candidate(), transport=transport, thin_page_chars=1000)

    record = _only(result)
    assert result.content is None
    assert record.converter is not None and record.converter.name == "trafilatura"
    assert record.reason == "only the page's menu was readable; the article is at https://elsewhere.example.net/a"


async def test_a_rendered_fetch_is_recorded_as_rendered_not_as_the_server_s_bytes() -> None:
    transport = RecordedFetchTransport({})

    result = await extract(_candidate(), transport=transport, heavy_fetcher=_Renderer(_rendered(_ARTICLE)))

    record = _only(result)
    assert record.acquisition == "rendered"
    _assert_body(record, _ARTICLE)
    assert (record.received_sha1_base32, record.received_length, record.content_encoding) == (None, None, None)
    assert result.content is not None and result.content.origin == "later-fetch"
    assert record.coverage is not None and record.coverage.whole


async def test_a_body_the_renderer_cut_is_recorded_incomplete_and_its_text_not_whole() -> None:
    transport = RecordedFetchTransport({})

    result = await extract(
        _candidate(), transport=transport, heavy_fetcher=_Renderer(_rendered(_ARTICLE, complete=False))
    )

    record = _only(result)
    assert record.body_complete is False
    assert record.coverage is not None and record.coverage.whole is False


async def test_provider_supplied_text_names_the_provider_and_has_no_body_facts() -> None:
    adapter = TavilyAdapter(
        api_key="tvly-test-key",
        transport=ScriptedTransport((TransportScript(body=body((CONTENT_RESULT,))),)),
        default_include_raw_content="markdown",
    )
    searched = (await adapter.search(SearchRequest(query="capybara"))).candidates[0]
    transport = RecordedFetchTransport({})

    result = await extract(searched, transport=transport)

    assert transport.calls == (), "provider text is never fetched again"
    record = _only(result)
    assert result.content is not None and result.content.fetch == record
    assert record.acquisition == "provider-supplied"
    assert record.converter == Converter(name=TAVILY_PROVIDER, settings={"include_raw_content": "markdown"})
    assert record.fetched_at == searched.provenance.retrieved_at
    assert (record.body_sha256, record.body_length, record.status_code) == (None, None, None)
    assert (record.received_sha1_base32, record.received_length, record.content_encoding) == (None, None, None)
    assert record.media_type == "text/markdown"


async def test_a_revalidation_carries_the_reused_fetch_forward_and_adds_its_own_time() -> None:
    first = RecordedFetchTransport({_ROBOTS: _ALLOW, _PAGE: RecordedPage(body=_ARTICLE, headers={"etag": '"v1"'})})
    fetched = await extract(_candidate(), transport=first)
    original = _only(fetched)
    second = RecordedFetchTransport({_ROBOTS: _ALLOW, _PAGE: RecordedPage(status_code=304, body=b"")})

    result = await extract(fetched, transport=second, revalidate=True)

    assert second.calls[-1]["headers"] == {"If-None-Match": '"v1"'}
    assert result.facets[EXTRACTION_STATUS_FACET] == EXTRACTION_STATUS_UNCHANGED
    record = _only(result)
    assert result.content is not None and result.content.fetch == record
    assert result.content.origin == "revalidated"
    assert (record.acquisition, record.reused_acquisition, record.status_code) == ("revalidated", "served", 304)
    assert record.fetched_at == original.fetched_at
    assert record.revalidated_at is not None and original.fetched_at is not None
    assert record.revalidated_at >= original.fetched_at
    assert (record.body_sha256, record.body_length) == (original.body_sha256, original.body_length)
    assert original.received_sha1_base32 is not None, "the reused fetch crossed the wire"
    assert (record.received_sha1_base32, record.received_length, record.content_encoding) == (
        original.received_sha1_base32,
        original.received_length,
        original.content_encoding,
    )
    assert (record.converter, record.decoding, record.coverage) == (
        original.converter,
        original.decoding,
        original.coverage,
    )


async def test_a_second_revalidation_still_says_how_the_reused_bytes_were_got() -> None:
    """Two hops: the rendered fetch's acquisition survives a revalidation of a revalidation."""
    rendered = await extract(
        _candidate(), transport=RecordedFetchTransport({}), heavy_fetcher=_Renderer(_rendered(_ARTICLE))
    )
    not_modified = _Renderer(_rendered(b"", status=304))

    once = await extract(rendered, transport=RecordedFetchTransport({}), heavy_fetcher=not_modified, revalidate=True)
    twice = await extract(once, transport=RecordedFetchTransport({}), heavy_fetcher=not_modified, revalidate=True)

    first, second = _only(once), _only(twice)
    assert first.reused_acquisition == second.reused_acquisition == "rendered"
    assert second.fetched_at == first.fetched_at == _only(rendered).fetched_at
    assert second.body_sha256 == _only(rendered).body_sha256
    assert first.revalidated_at is not None and second.revalidated_at is not None
    assert second.revalidated_at >= first.revalidated_at


async def test_a_revalidation_with_no_record_of_the_reused_fetch_invents_nothing() -> None:
    """A caller that sent only its validators (agent-tools' web_fetch does) gets the 304's own facts and no more."""
    held = _candidate().model_copy(update={"content": ContentSlot(text="", origin="later-fetch", etag='"v1"')})
    transport = RecordedFetchTransport({_ROBOTS: _ALLOW, _PAGE: RecordedPage(status_code=304, body=b"")})

    result = await extract(held, transport=transport, revalidate=True)

    record = _only(result)
    assert (record.acquisition, record.status_code, record.final_url) == ("revalidated", 304, _PAGE)
    assert record.revalidated_at is not None
    assert (record.fetched_at, record.reused_acquisition, record.body_sha256, record.converter) == (
        None,
        None,
        None,
        None,
    )


async def test_a_provider_s_text_a_host_holds_validators_for_revalidates_without_a_version() -> None:
    """A provider names no version; a 304 that reuses its text carries that forward rather than refusing."""
    provider = FetchRecord(
        url=_PAGE, acquisition="provider-supplied", fetched_at=_AT, converter=Converter(name=TAVILY_PROVIDER)
    )
    held = _candidate().model_copy(
        update={
            "content": ContentSlot(text="held", origin="provider-response", etag='"p1"', fetch=provider),
            "fetches": (provider,),
        }
    )
    transport = RecordedFetchTransport({_ROBOTS: _ALLOW, _PAGE: RecordedPage(status_code=304, body=b"")})

    result = await extract(held, transport=transport, revalidate=True)

    record = _only(result)
    assert (record.acquisition, record.reused_acquisition, record.fetched_at) == (
        "revalidated",
        "provider-supplied",
        _AT,
    )
    assert record.converter == provider.converter
    assert record.body_sha256 is None


async def test_a_thin_page_whose_frame_scan_died_says_so_in_its_record_too() -> None:
    page = b"<html><body><iframe src='/viewer/42.html'></iframe></body></html>"
    transport = RecordedFetchTransport({_ROBOTS: _ALLOW, _PAGE: RecordedPage(body=page)})

    result = await extract(
        _candidate(), transport=transport, thin_page_chars=1000, workers=_DyingWorkers("page_pointer")
    )

    record = _only(result)
    assert record.reason == result.facets[EXTRACTION_REASON_FACET]
    assert record.reason is not None and record.reason.endswith("(the process reading them stopped)")


async def test_an_error_page_leaves_its_body_and_its_reason() -> None:
    transport = RecordedFetchTransport(
        {_ROBOTS: _ALLOW, _PAGE: RecordedPage(status_code=403, body=b"go away", content_type="text/html")}
    )

    result = await extract(_candidate(), transport=transport)

    record = _only(result)
    assert result.content is None
    assert (record.status_code, record.converter, record.coverage) == (403, None, None)
    _assert_body(record, b"go away")
    assert record.reason is not None and record.reason.startswith("the site refused the request (403")


async def test_a_page_past_its_cap_but_inside_a_reader_s_leaves_its_body_facts() -> None:
    big = b"<html><body>" + b"x" * 3000 + b"</body></html>"
    transport = RecordedFetchTransport({_ROBOTS: _ALLOW, _PAGE: RecordedPage(body=big)})

    result = await extract(_candidate(), transport=transport, max_bytes=1024, readers=(_pdf_reader(),))

    assert result.facets[EXTRACTION_STATUS_FACET] == EXTRACTION_STATUS_REFUSED
    record = _only(result)
    _assert_body(record, big)
    assert record.converter is None
    assert record.reason is not None and "past the 1 KB a page may be" in record.reason


async def test_a_pdf_its_reader_refused_leaves_its_body_facts_and_the_reader_s_reason() -> None:
    pdf = b"%PDF-1.7 scanned pages"
    transport = RecordedFetchTransport({_ROBOTS: _ALLOW, _PAGE: RecordedPage(body=pdf, content_type="application/pdf")})
    refusal = CarrierUnreadable("the PDF is only scanned images", refused=True)

    result = await extract(_candidate(), transport=transport, readers=(_pdf_reader(fails=refusal),))

    record = _only(result)
    _assert_body(record, pdf)
    assert (record.converter, record.reason) == (None, "the PDF is only scanned images")


async def test_a_page_with_no_readable_text_names_the_converter_that_found_none() -> None:
    empty = b"<html><body><script>render()</script></body></html>"
    transport = RecordedFetchTransport({_ROBOTS: _ALLOW, _PAGE: RecordedPage(body=empty)})

    result = await extract(_candidate(), transport=transport)

    record = _only(result)
    assert result.content is None
    assert record.converter is not None and record.converter.name == "trafilatura"
    assert record.coverage == TextCoverage(characters=0, whole=True)
    assert record.reason == "the page has no readable text"


async def test_a_frame_holding_no_more_text_than_its_page_leaves_both_records() -> None:
    frame = f"{_SITE}/viewer/42.html"
    page = (
        b"<html><body><article>"
        + b"".join(
            f"<p>Capybaras graze along the riverbank in the dry season, note {n}.</p>".encode() for n in range(8)
        )
        + b"</article><iframe src='/viewer/42.html'></iframe></body></html>"
    )
    short = b"<html><body><article><p>The viewer holds one short note.</p></article></body></html>"
    transport = RecordedFetchTransport(
        {_ROBOTS: _ALLOW, _PAGE: RecordedPage(body=page), frame: RecordedPage(body=short)}
    )

    result = await extract(_candidate(), transport=transport, thin_page_chars=5000)

    assert result.content is None
    page_record, framed = result.fetches
    assert page_record.reason == f"only the page's menu was readable; the article is at {frame}"
    assert (framed.reached_by, framed.reached_from) == ("frame", _PAGE)
    assert framed.converter is not None and framed.coverage is not None and framed.coverage.characters > 0
    assert framed.reason == "it held no more text than the page"
    _assert_body(framed, short)


async def test_a_text_body_with_nothing_in_it_names_its_converter_and_why() -> None:
    transport = RecordedFetchTransport({_ROBOTS: _ALLOW, _PAGE: RecordedPage(body=b"  \n", content_type="text/plain")})

    result = await extract(_candidate(), transport=transport)

    record = _only(result)
    assert result.content is None
    assert record.converter is not None and record.converter.name == "threetears.search.page_read.page_written"
    assert record.coverage == TextCoverage(characters=3, whole=True)
    assert record.reason == "the address answered with nothing (text/plain, empty)"
    _assert_body(record, b"  \n")


async def test_a_reader_that_found_no_text_is_named_with_the_pages_it_read() -> None:
    pdf = b"%PDF-1.7 scanned"

    async def read(body: bytes) -> CarrierText:
        return CarrierText(text="   ", whole=True, pages_read=4, pages_total=4)

    reader = CarrierReader(
        kind="PDF",
        media_types=("application/pdf",),
        max_bytes=10_000,
        converter=Converter(name="a-test-pdf-reader", version="2.1"),
        read=read,
    )
    transport = RecordedFetchTransport({_ROBOTS: _ALLOW, _PAGE: RecordedPage(body=pdf, content_type="application/pdf")})

    result = await extract(_candidate(), transport=transport, readers=(reader,))

    record = _only(result)
    assert result.content is None
    assert record.converter == reader.converter
    assert record.coverage == TextCoverage(characters=3, whole=True, pages_read=4, pages_total=4)
    assert record.reason == "the PDF has no readable text"
    _assert_body(record, pdf)


async def test_a_file_past_its_reader_s_cap_leaves_its_body_facts_and_no_converter() -> None:
    pdf = b"%PDF-1.7 " + b"x" * 2000
    transport = RecordedFetchTransport({_ROBOTS: _ALLOW, _PAGE: RecordedPage(body=pdf, content_type="application/pdf")})

    result = await extract(_candidate(), transport=transport, readers=(_pdf_reader(max_bytes=1024),))

    assert result.facets[EXTRACTION_STATUS_FACET] == EXTRACTION_STATUS_REFUSED
    record = _only(result)
    _assert_body(record, pdf)
    assert (record.converter, record.coverage) == (None, None)
    assert record.reason is not None and record.reason.endswith("past the 1 KB a PDF may be")


class _DyingWorkers:
    """A host's pool whose worker process dies on the job named ``dies``; others run here."""

    def __init__(self, dies: str) -> None:
        self.dies = dies

    async def run(self, job: Callable[..., Any], *args: Any) -> Any:
        if job.__name__ == self.dies:
            raise BrokenProcessPool("a worker process died running it")
        return job(*args)


@pytest.mark.parametrize("dies", ["page_article", "page_written"])
async def test_a_read_whose_worker_died_still_leaves_the_body_it_received(dies: str) -> None:
    body, content_type = (b"plain words", "text/plain") if dies == "page_written" else (_ARTICLE, "text/html")
    transport = RecordedFetchTransport({_ROBOTS: _ALLOW, _PAGE: RecordedPage(body=body, content_type=content_type)})

    result = await extract(_candidate(), transport=transport, workers=_DyingWorkers(dies))

    record = _only(result)
    assert result.content is None
    _assert_body(record, body)
    assert (record.converter, record.coverage) == (None, None)
    assert record.reason == "the page could not be read: the process reading it stopped before it finished"


async def test_text_a_frame_supplied_is_revalidated_at_the_frame_not_the_page() -> None:
    """The frame's validators go to the frame: sent to the page, a 304 would vouch for the wrong carrier."""
    frame = f"{_SITE}/viewer/42.html"
    first = RecordedFetchTransport(
        {
            _ROBOTS: _ALLOW,
            _PAGE: RecordedPage(body=_MENU_WITH_FRAME, headers={"etag": '"page"'}),
            frame: RecordedPage(body=_ARTICLE, headers={"etag": '"frame"'}),
        }
    )
    fetched = await extract(_candidate(), transport=first, thin_page_chars=1000)
    framed = fetched.fetches[-1]
    second = RecordedFetchTransport({_ROBOTS: _ALLOW, frame: RecordedPage(status_code=304, body=b"")})

    result = await extract(fetched, transport=second, revalidate=True, thin_page_chars=1000)

    assert [call["url"] for call in second.calls] == [_ROBOTS, frame], "the page is not asked about the frame's copy"
    assert second.calls[-1]["headers"] == {"If-None-Match": '"frame"'}
    record = _only(result)
    assert result.content is not None and result.content.fetch == record
    assert (record.url, record.reached_by, record.reached_from) == (frame, "frame", _PAGE)
    assert (record.body_sha256, record.fetched_at) == (framed.body_sha256, framed.fetched_at)


async def test_a_frame_gone_at_revalidation_sends_the_read_back_to_the_page_and_its_new_frame() -> None:
    """The frame 404s: the page is read afresh, with no validators, and the frame it now points at is followed."""
    old_frame, new_frame = f"{_SITE}/viewer/42.html", f"{_SITE}/viewer/43.html"
    first = RecordedFetchTransport(
        {
            _ROBOTS: _ALLOW,
            _PAGE: RecordedPage(body=_MENU_WITH_FRAME),
            old_frame: RecordedPage(body=_ARTICLE, headers={"etag": '"frame"'}),
        }
    )
    fetched = await extract(_candidate(), transport=first, thin_page_chars=1000)
    moved = _MENU_WITH_FRAME.replace(b"/viewer/42.html", b"/viewer/43.html")
    second = RecordedFetchTransport(
        {
            _ROBOTS: _ALLOW,
            old_frame: RecordedPage(status_code=404, body=b"gone", content_type="text/plain"),
            _PAGE: RecordedPage(body=moved),
            new_frame: RecordedPage(body=_ARTICLE),
        }
    )

    result = await extract(fetched, transport=second, revalidate=True, thin_page_chars=1000)

    assert result.facets[EXTRACTION_STATUS_FACET] == EXTRACTION_STATUS_COMPLETE
    by_url = {call["url"]: call["headers"] for call in second.calls}
    assert by_url[old_frame] == {"If-None-Match": '"frame"'}
    assert by_url[_PAGE] == {}, "the page is read afresh, not asked about the frame's copy"
    gone, page, framed = result.fetches
    assert (gone.url, gone.status_code, gone.reason) == (old_frame, 404, "the page was not found (404)")
    assert (page.url, page.reached_by) == (_PAGE, "address")
    assert (framed.url, framed.reached_by, framed.reached_from) == (new_frame, "frame", _PAGE)
    assert result.content is not None and result.content.fetch == framed
    assert result.content.origin == "later-fetch"


class _ContradictoryReader:
    """A host reader whose answer contradicts itself: whole, though it read 2 of 5 pages."""

    async def __call__(self, body: bytes) -> CarrierText:
        return CarrierText(text=body.decode(), whole=True, pages_read=2, pages_total=5)


def test_carrier_text_that_contradicts_itself_is_refused_where_it_is_made() -> None:
    with pytest.raises(ValueError, match="2 of 5 pages read is not whole"):
        CarrierText(text="t", whole=True, pages_read=2, pages_total=5)
    with pytest.raises(ValueError, match="together"):
        CarrierText(text="t", whole=False, pages_read=2)
    with pytest.raises(ValueError, match="exceeds"):
        CarrierText(text="t", whole=False, pages_read=6, pages_total=5)
    CarrierText(text="t", whole=False, pages_read=2, pages_total=5)


async def test_a_reader_whose_answer_contradicts_itself_fails_its_own_candidate_only() -> None:
    pdf = b"%PDF-1.7 a report"
    reader = CarrierReader(
        kind="PDF",
        media_types=("application/pdf",),
        max_bytes=10_000,
        converter=Converter(name="a-contradictory-reader", version="0.1"),
        read=_ContradictoryReader(),
    )
    report, article = f"{_SITE}/report.pdf", f"{_SITE}/article"
    transport = RecordedFetchTransport(
        {
            _ROBOTS: _ALLOW,
            report: RecordedPage(body=pdf, content_type="application/pdf"),
            article: RecordedPage(body=_ARTICLE),
        }
    )

    failed = await extract(_candidate(report), transport=transport, readers=(reader,))
    read = await extract(_candidate(article), transport=transport, readers=(reader,))

    assert failed.facets[EXTRACTION_STATUS_FACET] == EXTRACTION_STATUS_FAILED
    assert failed.content is None
    record = _only(failed)
    _assert_body(record, pdf)
    assert record.converter is None
    assert record.reason == failed.facets[EXTRACTION_REASON_FACET]
    assert record.reason is not None and "a-contradictory-reader" in record.reason
    assert "2 of 5 pages read is not whole" in record.reason
    assert read.facets[EXTRACTION_STATUS_FACET] == EXTRACTION_STATUS_COMPLETE


async def test_a_read_with_no_response_leaves_no_record_and_keeps_the_content_it_had() -> None:
    first = RecordedFetchTransport({_ROBOTS: _ALLOW, _PAGE: RecordedPage(body=_ARTICLE, headers={"etag": '"v1"'})})
    fetched = await extract(_candidate(), transport=first)
    timed_out = RecordedFetchTransport({_ROBOTS: _ALLOW, _PAGE: RecordedPage(failure=TimedOut("slow", spend=Spend()))})

    result = await extract(fetched, transport=timed_out, revalidate=True)

    assert result.facets[EXTRACTION_STATUS_FACET] == EXTRACTION_STATUS_FAILED
    assert result.fetches == (), "no response arrived, so no carrier was received"
    assert result.content is not None and result.content.fetch == _only(fetched), "the kept text keeps its record"


# --- the record refuses states that cannot have happened -----------------------

_AT = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)
_BODY = {"body_sha256": _HELLO[2], "body_length": 13, "body_complete": True}
_RECEIVED = {"received_sha1_base32": _HELLO[3], "received_length": 13, "content_encoding": ()}


def _served(**changes: object) -> dict[str, object]:
    return {
        "url": _PAGE,
        "acquisition": "served",
        "fetched_at": _AT,
        "status_code": 200,
        "final_url": _PAGE,
        **_BODY,
        **changes,
    }


def test_a_well_formed_record_of_each_acquisition_is_accepted() -> None:
    FetchRecord.model_validate(_served())
    FetchRecord.model_validate(_served(**_RECEIVED))
    FetchRecord.model_validate(_served(**{**_RECEIVED, "content_encoding": ("gzip", "br"), "received_length": 9}))
    FetchRecord.model_validate(
        _served(body_sha256=None, body_length=None, body_complete=None, **_RECEIVED, reason="it would not decode")
    )
    FetchRecord.model_validate(_served(acquisition="rendered"))
    FetchRecord(url=_PAGE, acquisition="provider-supplied", fetched_at=_AT, converter=Converter(name="tavily"))
    FetchRecord.model_validate(
        _served(acquisition="revalidated", status_code=304, revalidated_at=_AT, reused_acquisition="served")
    )
    FetchRecord(
        url=_PAGE, acquisition="revalidated", fetched_at=None, revalidated_at=_AT, status_code=304, final_url=_PAGE
    )


@pytest.mark.parametrize(
    ("record", "refusal"),
    [
        (_served(body_sha256=None), "recorded together"),
        (_served(status_code=None), "holds its fetched_at, status"),
        (_served(fetched_at=None), "holds its fetched_at, status"),
        (_served(revalidated_at=_AT), "is not a revalidation"),
        (_served(converter=Converter(name="trafilatura")), "no version"),
        (_served(coverage=TextCoverage(characters=1, whole=True)), "need the converter"),
        (_served(reached_by="frame"), "reached_from"),
        (_served(reached_from=_SITE), "reached_from"),
        (
            {"url": _PAGE, "acquisition": "provider-supplied", "fetched_at": _AT, "converter": {"name": "t"}, **_BODY},
            "no body",
        ),
        ({"url": _PAGE, "acquisition": "provider-supplied", "fetched_at": _AT}, "the provider that supplied it"),
        (_served(acquisition="revalidated", status_code=304), "records when it happened"),
        (
            _served(acquisition="revalidated", status_code=304, revalidated_at=_AT, fetched_at=None),
            "only from a record of the reused fetch",
        ),
        (
            {
                "url": _PAGE,
                "acquisition": "revalidated",
                "fetched_at": _AT,
                "revalidated_at": _AT,
                "reused_acquisition": "served",
                "status_code": 304,
                "final_url": _PAGE,
            },
            "carries its body facts forward",
        ),
        (
            _served(
                body_complete=False,
                converter=Converter(name="trafilatura", version="2.0"),
                coverage=TextCoverage(characters=1, whole=True),
            ),
            "cut is not whole",
        ),
        (_served(decoding=Decoding(charset="utf-8", source="header")), "need the converter"),
        (_served(body_sha256="A" * 64), "pattern"),
        (_served(**{**_RECEIVED, "received_sha1_base32": "a" * 32}), "pattern"),
        (_served(received_sha1_base32=_HELLO[3]), "received bytes' fingerprint, length and codings"),
        (_served(**{**_RECEIVED, "received_length": 12}), "lengths agree"),
        (_served(**{**_RECEIVED, "content_encoding": ("GZIP",)}), "lower-cased and trimmed"),
        (_served(**{**_RECEIVED, "content_encoding": ("identity",)}), "identity dropped"),
        (_served(acquisition="rendered", **_RECEIVED), "never crossed the wire"),
        (
            _served(body_sha256=None, body_length=None, body_complete=None, **_RECEIVED),
            "received facts and why",
        ),
        (_served(body_sha256=None, body_length=None, body_complete=None), "received facts and why"),
        (
            _served(
                body_sha256=None,
                body_length=None,
                body_complete=None,
                **_RECEIVED,
                reason="undecodable",
                converter=Converter(name="trafilatura", version="2.0"),
            ),
            "no converter",
        ),
        (
            {
                "url": _PAGE,
                "acquisition": "revalidated",
                "fetched_at": None,
                "revalidated_at": _AT,
                "status_code": 304,
                "final_url": _PAGE,
                **_RECEIVED,
            },
            "only from a record of the reused fetch",
        ),
        (
            _served(
                acquisition="revalidated",
                status_code=304,
                revalidated_at=_AT,
                reused_acquisition="rendered",
                **_RECEIVED,
            ),
            "only a reused served fetch",
        ),
        (_served(fetched_at=datetime(2026, 12, 11, 12, 0)), "timezone"),
    ],
)
def test_a_record_that_could_not_have_happened_is_refused(record: dict[str, object], refusal: str) -> None:
    with pytest.raises(ValidationError, match=refusal):
        FetchRecord.model_validate(record)


@pytest.mark.parametrize(
    ("coverage", "refusal"),
    [
        ({"characters": 1, "whole": True, "pages_read": 3}, "together"),
        ({"characters": 1, "whole": False, "pages_read": 4, "pages_total": 3}, "exceeds"),
        ({"characters": 1, "whole": True, "pages_read": 2, "pages_total": 3}, "is not whole"),
    ],
)
def test_coverage_that_contradicts_itself_is_refused(coverage: dict[str, object], refusal: str) -> None:
    with pytest.raises(ValidationError, match=refusal):
        TextCoverage.model_validate(coverage)
    TextCoverage(characters=1, whole=True, pages_read=3, pages_total=3)


@pytest.mark.parametrize(
    ("origin", "acquisition"),
    [("provider-response", "served"), ("later-fetch", "revalidated"), ("revalidated", "rendered")],
)
def test_a_slot_whose_origin_contradicts_its_record_is_refused(origin: str, acquisition: str) -> None:
    record = FetchRecord.model_validate(
        _served(acquisition=acquisition, status_code=304, revalidated_at=_AT, reused_acquisition="served")
        if acquisition == "revalidated"
        else _served(acquisition=acquisition)
    )
    with pytest.raises(ValidationError, match="contradicts"):
        ContentSlot.model_validate({"text": "t", "origin": origin, "fetch": record})
    ContentSlot(text="t", origin="later-fetch", fetch=FetchRecord.model_validate(_served()))


def test_a_candidate_with_its_records_round_trips_as_json() -> None:
    record = FetchRecord.model_validate(
        _served(
            converter=Converter(name="trafilatura", version="2.0.0"),
            decoding=Decoding(charset="utf-8", source="header"),
            coverage=TextCoverage(characters=5, whole=True),
        )
    )
    candidate = _candidate().model_copy(
        update={"content": ContentSlot(text="hello", origin="later-fetch", fetch=record), "fetches": (record,)}
    )

    again = Candidate.model_validate_json(candidate.model_dump_json())

    assert again == candidate
    assert again.content is not None and again.content.fetch == again.fetches[0]
    assert again.fetches[0].fetched_at == _AT and again.fetches[0].fetched_at.tzinfo is not None
    assert again.fetches[0].fetched_at - _AT == timedelta(0)
