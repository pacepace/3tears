"""MultiDocumentDriver's HTML link discovery runs in a worker process, never on the event loop.

The walk itself (``discover_links_labeled``) is unchanged and pinned by ``test_driver_multi_document.py``; these tests
pin where it runs, what crosses (the body's bytes in, one Arrow table of ``url`` and ``label`` out), that the answer is the
same as the walk run in place, and each failure path. Why a worker, with the measured numbers:
:mod:`threetears.scrape.link_discovery`.
"""

from __future__ import annotations

from collections.abc import Callable
from concurrent.futures.process import BrokenProcessPool
from typing import Any

import httpx
import pyarrow as pa
import pyarrow.ipc as ipc
import pytest
import threetears.scrape.link_discovery as link_discovery
from threetears.scrape.link_discovery import discover_links_labeled, labeled_links_ipc, links_table
from threetears.core.process_workers import ProcessWorkers
from threetears.scrape.driver import RenderedPage, ScrapeDriver
from threetears.scrape.drivers import multi_document
from threetears.scrape.drivers.multi_document import MultiDocumentDriver, MultiDocumentDriverError, discover_links
from packages.core.tests.copy_workers_support import as_the_pool

#: links in the large listing: 1.2 MB of HTML, which the walk took 0.375 s over on a laptop (2026-12-04), past the
#: loop-stall guard's 250 ms -- run on the loop, this listing fails the guard on its own
_LARGE_LISTING_LINKS = 20_000

#: (html, base_url, link_selector, attribute): the walk's own pinned shapes, plus malformed markup
_FIXTURES: list[tuple[str, str, str, str]] = [
    (
        '<a class="doc" href="/nov.pdf">November 2024 schedule</a><a class="nav" href="/home">skip</a>'
        '<a class="doc" href="https://cdn.example/dec.pdf">December 2024 schedule</a>',
        "https://gov.example/list",
        "a.doc",
        "href",
    ),
    ('<a class="doc" href="/m.pdf">\n  <span>March</span>   2025\n  schedule\n</a>', "https://h", "a.doc", "href"),
    ('<a class="doc" href="/scan.pdf"><img src="/thumb.png"></a>', "https://h", "a.doc", "href"),
    ('<a class="doc">no href</a><a class="doc" href="/z.pdf">z</a>', "https://h", "a.doc", "href"),
    (
        '<select id="race"><option>Select a race</option><option value="">blank</option>'
        '<option value="60309/">United States Senator</option>'
        '<option value="/other/60310/">  Attorney\n General </option></select>',
        "https://h/Precincts/",
        "#race option",
        "value",
    ),
    (
        '<option class="r" value="60309">Senator</option><option class="r" value="../x">X</option>',
        "",
        "option.r",
        "value",
    ),
    # malformed: unclosed tags, a stray close, an unquoted attribute, a tag cut off at the end
    (
        '<ul><li><a class="doc" href=/a.pdf>A<li><a class="doc" href="b.pdf">B</div></a><a class="doc" href="/c',
        "https://h/l/",
        "a.doc",
        "href",
    ),
    ("", "https://h", "a.doc", "href"),
    ("not html at all", "https://h", "a", "href"),
]


class _FakeDocumentDriver(ScrapeDriver):
    """Returns a canned page for every document URL, recording which were fetched."""

    def __init__(self) -> None:
        self.fetched_urls: list[str] = []

    @property
    def name(self) -> str:
        return "fake_document"

    async def render(self, url: str, **kwargs: object) -> RenderedPage:
        self.fetched_urls.append(url)
        return RenderedPage(html=f"<html><body><p>{url}</p></body></html>", status=200, final_url=url, timing_ms=1.0)


def _client(body: bytes, content_type: str = "text/html") -> httpx.AsyncClient:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=body, headers={"content-type": content_type})

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def _listing(count: int) -> str:
    return (
        "<html><body><ul>"
        + "".join(f'<li><a class="doc" href="/n/{i}.pdf">Notice {i}</a></li>' for i in range(count))
        + "</ul></body></html>"
    )


@pytest.fixture
def large_listing() -> str:
    """Built outside the test's event loop: a sync fixture."""
    return _listing(_LARGE_LISTING_LINKS)


class TestTheWorkerJobAnswersAsTheWalk:
    """Old (the walk, in place) against new (the worker's job, through its Arrow table): equal on every fixture."""

    @pytest.mark.parametrize(("html", "base_url", "selector", "attribute"), _FIXTURES)
    def test_the_table_holds_the_walk_s_links(self, html: str, base_url: str, selector: str, attribute: str) -> None:
        stream = as_the_pool(labeled_links_ipc, html.encode(), "utf-8", base_url, selector, attribute)

        table = links_table(stream)

        assert table.schema.equals(
            pa.schema([pa.field("url", pa.string(), nullable=False), pa.field("label", pa.string(), nullable=False)])
        )
        assert list(zip(table.column("url").to_pylist(), table.column("label").to_pylist(), strict=True)) == (
            discover_links_labeled(html, base_url, selector, attribute=attribute)
        )

    def test_the_body_is_decoded_with_the_codec_given_never_strictly(self) -> None:
        body = '<a class="doc" href="/café.pdf">Café notice</a>'.encode("iso-8859-1") + b"\xff"
        table = links_table(as_the_pool(labeled_links_ipc, body, "iso-8859-1", "https://h", "a.doc", "href"))
        assert table.column("label").to_pylist() == ["Café notice"]

        # bytes the codec cannot read are replaced, as httpx.Response.text replaces them, never raised
        bad = b'<a class="doc" href="/x.pdf">x\xff\xfey</a>'
        table = links_table(as_the_pool(labeled_links_ipc, bad, "utf-8", "https://h", "a.doc", "href"))
        assert table.column("label").to_pylist() == ["x\ufffd\ufffdy"]

    def test_a_stream_of_another_schema_is_refused(self) -> None:
        other = pa.schema([pa.field("url", pa.string())])
        sink = pa.BufferOutputStream()
        with ipc.new_stream(sink, other) as writer:
            writer.write_table(pa.table({"url": ["https://h/a.pdf"]}, schema=other))

        with pytest.raises(ValueError, match="link stream of schema"):
            links_table(sink.getvalue().to_pybytes())


class TestRenderFindsTheLinksInTheWorker:
    """The driver's HTML mode: the same documents as the walk in place, found off the loop."""

    @pytest.mark.parametrize(("html", "base_url", "selector", "attribute"), [f for f in _FIXTURES if f[3] == "href"])
    async def test_render_fetches_what_the_walk_finds(
        self, html: str, base_url: str, selector: str, attribute: str
    ) -> None:
        documents = _FakeDocumentDriver()
        driver = MultiDocumentDriver(document_driver=documents, client=_client(html.encode()), max_documents=100)

        await driver.render("https://h/l/", link_selector=selector)

        # the listing's own URL is the base, as before
        assert documents.fetched_urls == discover_links(html, "https://h/l/", selector)

    async def test_the_event_loop_never_runs_the_walk(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Fails on the walk run in place: every way into it from this process raises."""

        def on_the_loop(*args: Any, **kwargs: Any) -> Any:
            raise AssertionError("link discovery ran in the serving process")

        monkeypatch.setattr(multi_document, "discover_links_labeled", on_the_loop)
        monkeypatch.setattr(multi_document, "discover_links", on_the_loop)
        monkeypatch.setattr(link_discovery, "discover_links_labeled", on_the_loop)
        monkeypatch.setattr(link_discovery, "BeautifulSoup", on_the_loop)
        documents = _FakeDocumentDriver()
        html = _listing(3)
        driver = MultiDocumentDriver(document_driver=documents, client=_client(html.encode()))

        await driver.render("https://h/list", link_selector="a.doc")

        assert documents.fetched_urls == [f"https://h/n/{i}.pdf" for i in range(3)]

    async def test_a_large_listing_does_not_hold_the_loop(self, large_listing: str) -> None:
        """At this size the walk in place is past the loop-stall guard's 250 ms; in the worker the loop only waits."""
        documents = _FakeDocumentDriver()
        driver = MultiDocumentDriver(document_driver=documents, client=_client(large_listing.encode()))

        await driver.render("https://h/list", link_selector="a.doc")

        assert documents.fetched_urls == [f"https://h/n/{i}.pdf" for i in range(20)]

    async def test_seen_documents_are_skipped_before_the_cap(self, large_listing: str) -> None:
        documents = _FakeDocumentDriver()
        seen = {f"https://h/n/{i}.pdf" for i in range(0, 40, 2)}
        driver = MultiDocumentDriver(document_driver=documents, client=_client(large_listing.encode()))

        await driver.render("https://h/list", link_selector="a.doc", seen_urls=seen)

        assert documents.fetched_urls == [f"https://h/n/{i}.pdf" for i in range(1, 40, 2)]
        assert len(seen) == 40

    async def test_the_declared_charset_decodes_the_listing(self) -> None:
        body = '<a class="doc" href="/café.pdf">x</a>'.encode("iso-8859-1")
        documents = _FakeDocumentDriver()
        driver = MultiDocumentDriver(document_driver=documents, client=_client(body, "text/html; charset=iso-8859-1"))

        await driver.render("https://h/list", link_selector="a.doc")

        assert documents.fetched_urls == ["https://h/café.pdf"]

    async def test_no_links_is_an_empty_page(self) -> None:
        documents = _FakeDocumentDriver()
        driver = MultiDocumentDriver(document_driver=documents, client=_client(b"<html><body></body></html>"))

        page = await driver.render("https://h/list", link_selector="a.doc", seen_urls=set())

        assert documents.fetched_urls == []
        assert page.html == "<html><body></body></html>"


class _DeadWorkers(ProcessWorkers):
    """A pool whose worker dies running every job, as a killed worker process's pool answers."""

    def __init__(self) -> None:
        super().__init__(workers=1, name="dead link discovery")

    async def run(self, job: Callable[..., Any], *args: Any, inline: bool = False) -> Any:
        raise BrokenProcessPool("a worker process died running it")


class TestTheWorkerDying:
    async def test_a_dead_worker_fails_the_listing_without_running_the_walk_here(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def on_the_loop(*args: Any, **kwargs: Any) -> Any:
            raise AssertionError("link discovery fell back to the serving process")

        monkeypatch.setattr(link_discovery, "BeautifulSoup", on_the_loop)
        documents = _FakeDocumentDriver()
        driver = MultiDocumentDriver(
            document_driver=documents, client=_client(_listing(3).encode()), link_workers=_DeadWorkers()
        )

        with pytest.raises(MultiDocumentDriverError) as caught:
            await driver.render("https://h/list", link_selector="a.doc")

        assert caught.value.code == "discovery_failed"
        assert isinstance(caught.value.__cause__, BrokenProcessPool)
        assert documents.fetched_urls == []
