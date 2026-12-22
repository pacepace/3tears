"""A fetched body's fingerprints and its content decoding run in the host's workers, never on the caller's loop.

Each is CPU that grows with the body: a 20 MB PDF's SHA-256 alone held the loop ~9 ms on a laptop, and the
standalone transport's SHA-1 and inflate ran on the loop chunk by chunk. A host that passes workers gets all of it
off the loop; these tests serve a real-size body and record the thread every SHA-256, SHA-1 and inflater was made on.
On the code before the move, each of them was made on the loop's own thread.
"""

from __future__ import annotations

import asyncio
import gzip
import hashlib
import threading
import zlib
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import pytest

from threetears.interfaces.media import EXTRACTION_STATUS_COMPLETE
from threetears.search.contracts import Candidate, Converter, Locator, sha1_base32, sha256_hex
from threetears.search.extract import EXTRACTION_STATUS_FACET, CarrierReader, CarrierText, extract
from threetears.search.standalone import StandaloneTransport
from threetears.search.testing import LocalHttpServer, RecordedFetchTransport, RecordedPage, Reply

from packages.search.tests.search_instances import PROVENANCE

SITE = "https://journal.example.org"
ROBOTS = f"{SITE}/robots.txt"
ALLOW = RecordedPage(body=b"User-agent: *\nAllow: /\n", content_type="text/plain")

#: A real-size PDF: the size whose SHA-256 held the loop ~9 ms on a laptop.
PDF_BYTES = 20 * 1024 * 1024

#: Paragraphs enough for trafilatura to call it an article.
PARAGRAPHS = b"".join(
    f"<p>Capybaras range across most of South America, favouring wetlands and slow rivers "
    f"(field note {n}).</p>".encode()
    for n in range(1, 31)
)


def _real_size_pdf() -> bytes:
    """20 MiB that do not compress to nothing, made once per test outside the timed read."""
    block = hashlib.sha256(b"seed").digest() * 2048  # 64 KiB
    return b"%PDF-1.7\n" + block * (PDF_BYTES // len(block))


def _real_size_page() -> bytes:
    """A page near its 2 MiB cap: an article and a long tail of markup."""
    tail = b"<div>" + b"<span>x</span>" * 120_000 + b"</div>"
    return (
        b"<html><head><title>Capybaras</title></head><body><article>"
        + PARAGRAPHS
        + b"</article>"
        + tail
        + b"</body></html>"
    )


class ThreadWorkers:
    """A host's workers on a thread pool of this process: what runs here is off the caller's loop thread."""

    def __init__(self) -> None:
        self._threads = ThreadPoolExecutor(max_workers=2)
        self.jobs: list[str] = []

    async def run(self, job: Callable[..., Any], *args: Any) -> Any:
        self.jobs.append(job.__name__)
        return await asyncio.get_running_loop().run_in_executor(self._threads, job, *args)

    def shutdown(self) -> None:
        self._threads.shutdown(wait=True)


@pytest.fixture
def workers() -> Iterator[ThreadWorkers]:
    pool = ThreadWorkers()
    yield pool
    pool.shutdown()


#: A digest of at least this many bytes is a body's, not a small identity's (a candidate's canonical form).
BODY_SIZED = 1024 * 1024


@pytest.fixture
def made_on(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, int, int]]:
    """Every SHA-256, SHA-1 and inflater made from here on: its name, the thread it was made on, and the bytes it
    was made with (a SHA-1 the old transport fed chunk by chunk was made with none)."""
    made: list[tuple[str, int, int]] = []
    sha256, sha1, decompressobj = hashlib.sha256, hashlib.sha1, zlib.decompressobj

    def recording(name: str, make: Callable[..., Any]) -> Callable[..., Any]:
        def made_here(*args: Any, **kwargs: Any) -> Any:
            data = args[0] if args and isinstance(args[0], (bytes, bytearray, memoryview)) else b""
            made.append((name, threading.get_ident(), len(data)))
            return make(*args, **kwargs)

        return made_here

    monkeypatch.setattr(hashlib, "sha256", recording("sha256", sha256))
    monkeypatch.setattr(hashlib, "sha1", recording("sha1", sha1))
    monkeypatch.setattr(zlib, "decompressobj", recording("inflate", decompressobj))
    return made


def _on_this_thread(made: list[tuple[str, int, int]], *names: str, at_least: int = 0) -> list[tuple[str, int]]:
    """What of ``names`` was made on this thread, the caller's loop's, with at least ``at_least`` bytes."""
    here = threading.get_ident()
    return [(name, size) for name, thread, size in made if thread == here and name in names and size >= at_least]


def _candidate(url: str) -> Candidate:
    return Candidate(identity=url, locators=(Locator(url=url, rel="canonical"),), provenance=PROVENANCE)


def _pdf_reader() -> CarrierReader:
    async def read(body: bytes) -> CarrierText:
        return CarrierText(text="Capybaras range across most of South America.", whole=True)

    return CarrierReader(
        kind="PDF",
        media_types=("application/pdf",),
        max_bytes=PDF_BYTES * 2,
        converter=Converter(name="a-test-pdf-reader", version="2.1"),
        read=read,
    )


async def test_a_real_size_pdf_s_digest_is_made_in_the_host_s_workers(
    workers: ThreadWorkers, made_on: list[tuple[str, int, int]]
) -> None:
    pdf, page = _real_size_pdf(), f"{SITE}/paper.pdf"
    transport = RecordedFetchTransport({ROBOTS: ALLOW, page: RecordedPage(body=pdf, content_type="application/pdf")})

    result = await extract(_candidate(page), transport=transport, readers=(_pdf_reader(),), workers=workers)
    on_the_loop = _on_this_thread(made_on, "sha256", at_least=BODY_SIZED)

    assert on_the_loop == [], "the body's SHA-256 was made on the caller's loop"
    assert result.facets[EXTRACTION_STATUS_FACET] == EXTRACTION_STATUS_COMPLETE
    [record] = result.fetches
    assert (record.body_sha256, record.body_length) == (sha256_hex(pdf), len(pdf))
    assert workers.jobs == ["body_sha256"]


async def test_a_real_size_page_s_digest_is_made_by_the_job_that_reads_it(
    workers: ThreadWorkers, made_on: list[tuple[str, int, int]]
) -> None:
    """The page crosses to the workers once: the job that reads it to text also makes its digest."""
    body, page = _real_size_page(), f"{SITE}/article/42"
    transport = RecordedFetchTransport({ROBOTS: ALLOW, page: RecordedPage(body=body)})

    result = await extract(_candidate(page), transport=transport, workers=workers, max_bytes=4 * 1024 * 1024)
    on_the_loop = _on_this_thread(made_on, "sha256", at_least=BODY_SIZED)

    assert on_the_loop == [], "the page's SHA-256 was made on the caller's loop"
    [record] = result.fetches
    assert (record.body_sha256, record.body_length) == (sha256_hex(body), len(body))
    assert workers.jobs == ["page_article"]


async def test_a_real_size_gzip_body_is_fingerprinted_and_inflated_in_the_host_s_workers(
    workers: ThreadWorkers, made_on: list[tuple[str, int, int]]
) -> None:
    """The standalone transport's loop only counts and keeps the received chunks."""
    body = _real_size_pdf()
    wire = gzip.compress(body, 1)
    reply = Reply(body=wire, headers={"Content-Type": "application/pdf", "Content-Encoding": "gzip"})
    transport = StandaloneTransport(allow_private_addresses=True, max_response_bytes=PDF_BYTES * 2, workers=workers)
    async with LocalHttpServer((reply,)) as server:
        made_on.clear()
        response = await transport.fetch("GET", f"{server.base_url}/paper.pdf", max_bytes=PDF_BYTES * 2)
    on_the_loop = _on_this_thread(made_on, "sha1", "inflate")

    assert on_the_loop == [], "the received bytes were hashed or inflated on the caller's loop"
    assert response.body == body
    assert (response.received_sha1_base32, response.received_length) == (sha1_base32(wire), len(wire))
    assert response.content_encoding == ("gzip",)
    assert workers.jobs == ["received_body"]
