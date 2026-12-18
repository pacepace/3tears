"""``web_fetch``'s own transport fingerprints and inflates what it receives in the tool's page worker, never on the loop.

The tool hands Extract its page worker (``workers=``, this module's one process worker by default), so a page is read
to text off the loop. Its default transport is built by
:func:`~threetears.agent.tools.search_transport.build_fetch_transport`; on 0.98.0 that built a
:class:`~threetears.search.standalone.StandaloneTransport` with no workers, so every received body's SHA-1 and its
inflate (:func:`~threetears.search.received.received_body`) still ran on the caller's event loop, chunk by chunk
growing with the body. These tests serve a gzip page over a real socket through the tool's default transport and
record the thread every SHA-1 and inflater was made on.
"""

from __future__ import annotations

import asyncio
import gzip
import hashlib
import threading
import zlib
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

from threetears.agent.tools import search_transport
from threetears.agent.tools.builtin.web_fetch import WebFetchTool
from threetears.search.standalone import StandaloneTransport
from threetears.search.testing import LocalHttpServer, Reply

_ARTICLE = (Path(__file__).parent / "fixtures" / "web" / "article.html").read_bytes()


class ThreadWorkers:
    """The tool's page worker on a thread pool of this process: what runs here is off the caller's loop thread."""

    def __init__(self) -> None:
        self._threads = ThreadPoolExecutor(max_workers=1)
        self.jobs: list[str] = []

    async def run(self, job: Callable[..., Any], *args: Any) -> Any:
        self.jobs.append(job.__name__)
        return await asyncio.get_running_loop().run_in_executor(self._threads, job, *args)

    def shutdown(self) -> None:
        self._threads.shutdown(wait=True)


@pytest.fixture
def workers() -> Iterator[ThreadWorkers]:
    """The tool's page worker: one that records its jobs and runs them on a thread."""
    pool = ThreadWorkers()
    yield pool
    pool.shutdown()


@pytest.fixture
def built(monkeypatch: pytest.MonkeyPatch) -> list[StandaloneTransport]:
    """The tool's default transport, built as the tool builds it, but let to reach the test server on loopback."""
    made: list[StandaloneTransport] = []
    real = search_transport.build_fetch_transport

    def loopback(**kwargs: Any) -> StandaloneTransport:
        transport = real(allow_private_addresses=True, **kwargs)
        made.append(transport)
        return transport

    monkeypatch.setattr("threetears.agent.tools.builtin.web_fetch.build_fetch_transport", loopback)
    return made


@pytest.fixture
def made_on(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, int]]:
    """Every SHA-1 and inflater made from here on, and the thread it was made on."""
    made: list[tuple[str, int]] = []
    sha1, decompressobj = hashlib.sha1, zlib.decompressobj

    def recording(name: str, make: Callable[..., Any]) -> Callable[..., Any]:
        def made_here(*args: Any, **kwargs: Any) -> Any:
            made.append((name, threading.get_ident()))
            return make(*args, **kwargs)

        return made_here

    monkeypatch.setattr(hashlib, "sha1", recording("sha1", sha1))
    monkeypatch.setattr(zlib, "decompressobj", recording("inflate", decompressobj))
    return made


async def test_the_default_transport_fingerprints_and_inflates_each_body_in_the_page_worker(
    workers: ThreadWorkers, built: list[StandaloneTransport], made_on: list[tuple[str, int]]
) -> None:
    robots = Reply(status=200, body=b"User-agent: *\nAllow: /\n", headers={"Content-Type": "text/plain"})
    page = Reply(
        status=200,
        body=gzip.compress(_ARTICLE, 1),
        headers={"Content-Type": "text/html", "Content-Encoding": "gzip"},
    )
    tool = WebFetchTool(workers=workers)
    async with LocalHttpServer((robots, page)) as server:
        made_on.clear()
        result = await tool.execute(url=f"{server.base_url}/otters")
    here = threading.get_ident()
    on_the_loop = [name for name, thread in made_on if thread == here]

    assert result.success is True, result.content
    assert len(built) == 1, "the tool built its own default transport"
    assert on_the_loop == [], "the received bytes were hashed or inflated on the caller's loop"
    assert workers.jobs.count("received_body") == 2, "the robots file and the page each crossed to the worker"
    assert "page_article" in workers.jobs, "Extract reads the page in the same workers"
