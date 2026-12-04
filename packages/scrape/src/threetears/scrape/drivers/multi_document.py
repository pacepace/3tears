"""MultiDocumentDriver -- ``ScrapeDriver`` backend for a page that publishes a
LIST of links, each pointing at one document that is itself one complete
record (not a row in a table).

**Design (scrape-task-04, 2026-07-15):** Hawaii and West Virginia's real WARN
Act pages both publish one PDF per individual notice with no consolidated
current-period listing -- a materially different shape from every other
driver in this package, none of which turn "N separate document fetches"
into the one ``RenderedPage`` the eval loop expects.

Two independently pluggable axes, matching how heterogeneous the two real
targets driving this design already are:

- **Discovery strategy** -- how to find the N document URLs. ``link_selector``
  set: HTML mode (fetch the listing as a page, ``BeautifulSoup.select()`` for
  ``<a href>`` elements, e.g. Hawaii's real listing). ``results_path``/
  ``fragment_field`` set: JSON mode (fetch the listing as an API response,
  reuse :func:`~threetears.scrape.drivers.api._resolve_path` -- the exact same
  helper ``ApiDriver`` already uses, not a second JSON-path walker -- then
  read *fragment_field* off each record as the document URL, e.g. West
  Virginia's WordPress ``wp-json/wp/v2/media`` endpoint's own ``source_url``).
- **Fetch strategy** -- how to retrieve one document's bytes, constructor-
  injected. Plain :class:`~threetears.scrape.drivers.document.DocumentDriver`
  for a document reachable by a stateless HTTP GET (Hawaii). A browser-backed
  driver (:class:`~threetears.scrape.drivers.nodriver_download.
  NodriverDownloadDriver`) for one behind a real bot challenge a plain client
  can't pass (West Virginia).

Each document's synthetic HTML is wrapped in a delimiting
``<div class="notice" data-was-ocr="true|false">`` block (see
``extraction.NOTICE_DOCUMENT_CLASS``) and concatenated into one combined page --
``data-was-ocr`` carries the injected *document_driver*'s own
``RenderedPage.was_ocr`` flag through, since the combined-page HTML is the only
channel a per-document caller downstream (``eval_loop._run_per_document_extraction``)
has into what any one sub-document actually was.

**Revision (2026-07-15):** the first version of this design assumed
``extraction_strategy_type: regex`` (Pennsylvania/Michigan's existing pattern) would
apply unmodified once documents were combined -- live-verified wrong. Regex/CSS
strategies both assume one shared template repeated across every row on a page, learned
once and cached forever; West Virginia's real documents are independently-worded
business letters (a different employer's own prose per notice), sharing no boilerplate a
single pattern could ever generalize across (verified: candidates each hardcoded one
specific letter's exact wording, matching 1 of 10 real documents).
``extraction_strategy_type: per_document`` (``eval_loop.StrategyType``) is the correct
fit instead: no cached pattern, a fresh, independent extraction per document plus a
grounding judge for each, every poll -- ``extraction.split_notice_documents`` is this
driver's own combined-page convention's other half.

**Revision (2026-07-16):** per_document's own OCR'd-text path
(``extraction.extract_fields_directly_chunked``) turned out unreliable on real
scanned WARN letters -- full-set live comparison against all 10 of West
Virginia's real documents: 2/10 complete records via OCR'd text vs. 10/10 via a
vision-capable model reading the page images directly (``anthropic/claude-sonnet-5``
via OpenRouter, zero new API key needed). Two senses, picked by document shape,
not one sense with a sad backup: a scanned document (``was_ocr=True``, this
driver's own ``data-was-ocr`` attribute) now routes to vision extraction
(``extraction.extract_fields_from_images``, reading the page images
:func:`~threetears.scrape.drivers.document._embed_ocr_page_images` already
embedded); a born-digital document stays on the fast/cheap OCR-free text path,
unchanged -- vision's real cost/latency is only paid where OCR was needed anyway.

**Revision (2026-07-16): document-level dedup.** Every prior version
re-fetched, re-OCR'd, and re-extracted every document ``render()`` discovered
on EVERY call -- with no memory of documents already processed on a prior
poll. For a real, continuously-polled target (WARN Act's daily cadence,
this driver's one real consumer), that means paying the full fetch/OCR/LLM
cost for the same historical documents indefinitely, not just once. `render`
now accepts an optional ``seen_urls: set[str] | None`` (part of every
driver's shared :meth:`~threetears.scrape.driver.ScrapeDriver.render`
signature, accepted-and-ignored by every other backend, same convention as
``link_selector``/``results_path``) -- a caller-owned, caller-persisted set
this driver only reads from and mutates in place, never stores itself
(keeping this module's own zero-domain-coupling design intact: it has no
opinion on how or where the caller durably persists the set between calls).
"""

from __future__ import annotations

import time
from concurrent.futures.process import BrokenProcessPool
from typing import Any, Final

import httpx
import pyarrow as pa
import pyarrow.compute as pc
from threetears.core.egress import EgressDriver
from threetears.core.process_workers import ProcessWorkers
from threetears.observe import contain, get_logger

from ..link_discovery import discover_links_labeled, labeled_links_ipc, links_table
from .._private_hosts import refuse_private_hosts
from ..driver import NavStep, RenderedPage, ScrapeDriver, egress_name
from ..extraction import NOTICE_DOCUMENT_CLASS
from .api import ApiDriverError, _resolve_path

__all__ = ["MultiDocumentDriver", "MultiDocumentDriverError", "discover_links", "discover_links_labeled"]

log = get_logger(__name__)

#: Same fix, same reason as every other driver's own _DEFAULT_USER_AGENT.
_DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36"
)

#: No concrete evidence yet that a real target needs a different depth than
#: "cover a typical poll cycle's worth of new notices with margin" -- a fixed
#: driver default, not a per-target ScrapeTarget field, per this repo's own
#: "don't design for hypothetical future requirements" discipline. Revisit
#: if a real target ever needs otherwise.
_DEFAULT_MAX_DOCUMENTS = 20

#: the worker a listing's links are found in (:mod:`threetears.scrape.link_discovery`, whose docstring holds the
#: measured why): made at its first listing. Always there, never inline for a small listing: the stall it ended was a
#: two-link listing's (the parser's first use in the process), and one render pays one round trip
_LINK_WORKERS: Final = ProcessWorkers(workers=1, name="multi-document link discovery", process_name="3t-scrape-links")


class MultiDocumentDriverError(Exception):
    """Raised when listing discovery fails outright (not a single document's own fetch failure).

    Mirrors ``ApiDriverError``/``DocumentDriverError``'s ``code``/``message`` shape.
    """

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(f"{code}: {message}")


def discover_links(html: str, base_url: str, link_selector: str) -> list[str]:
    """Resolve every ``link_selector``-matching ``<a href>`` on a listing page to an absolute URL.

    A listing/index page carries links to the documents (or detail pages) a crawl then fetches.
    ``link_selector`` is a CSS selector for the anchors to follow; each matched ``href`` is resolved
    against ``base_url`` (typically the listing's own URL) so relative and absolute hrefs both come
    back absolute, in document order. Parsing uses ``html.parser`` (the same parser the extraction
    eval loop is authored against, so selectors resolve consistently). Ordering, de-duplication, host
    policy, and any pattern filtering are the caller's to apply -- this returns the raw resolved set so
    each consumer can weigh them (a crawl inventory, a multi-document driver) without a baked-in policy.

    The URL-only projection of :func:`discover_links_labeled` (same walk; anchor text dropped) -- a caller
    that also needs each anchor's text calls that variant instead.

    :param html: the listing page's HTML
    :ptype html: str
    :param base_url: the URL to resolve relative hrefs against (usually the listing's own URL)
    :ptype base_url: str
    :param link_selector: a CSS selector for the anchors to follow
    :ptype link_selector: str
    :return: every matched href resolved to an absolute URL, in document order
    :rtype: list[str]
    """
    return [url for url, _label in discover_links_labeled(html, base_url, link_selector)]


#: Backwards-compatible private alias -- the function was internal (``_discover_links_html``) before it
#: was promoted to public :func:`discover_links`; kept so any in-tree reference keeps resolving.
_discover_links_html = discover_links


def _discover_links_json(data: Any, results_path: str, fragment_field: str) -> list[str]:
    """Resolve every record's *fragment_field* value to a document URL, reusing ``ApiDriver``'s own path walker."""
    try:
        records = _resolve_path(data, results_path)
    except ApiDriverError as exc:
        raise MultiDocumentDriverError(exc.code, exc.message) from exc
    return [str(record[fragment_field]) for record in records if isinstance(record, dict) and fragment_field in record]


async def _discover_links_in_worker(
    response: httpx.Response, link_selector: str, workers: ProcessWorkers
) -> pa.StringArray:
    """The listing's document URLs, found in the link worker (*workers*); the loop only waits.

    The body crosses as its bytes and the codec ``response.text`` would decode it with; the links come back as one
    Arrow table (:data:`~threetears.scrape.link_discovery.LINK_SCHEMA`). No fallback to the loop: a worker that dies
    fails this listing, and the pool is replaced at the next.

    :param response: the listing's response
    :ptype response: httpx.Response
    :param link_selector: a CSS selector for the anchors to follow
    :ptype link_selector: str
    :param workers: the worker processes the links are found in
    :ptype workers: ProcessWorkers
    :return: every matched href resolved to an absolute URL, in document order
    :rtype: pa.StringArray
    :raises MultiDocumentDriverError: ``discovery_failed`` when the worker died
    """
    final_url = str(response.url)
    try:
        stream: bytes = await workers.run(
            labeled_links_ipc, response.content, response.encoding or "utf-8", final_url, link_selector, "href"
        )
    except BrokenProcessPool as exc:
        raise MultiDocumentDriverError("discovery_failed", f"finding the links of {final_url}: {exc}") from exc
    urls: pa.StringArray = links_table(stream).column("url").combine_chunks()
    return urls


class MultiDocumentDriver(ScrapeDriver):
    """``ScrapeDriver`` backed by a listing page/API plus N individual document fetches."""

    def __init__(
        self,
        *,
        document_driver: ScrapeDriver,
        client: httpx.AsyncClient | None = None,
        max_documents: int = _DEFAULT_MAX_DOCUMENTS,
        egress: EgressDriver | None = None,
        link_workers: ProcessWorkers | None = None,
    ) -> None:
        """
        :param document_driver: fetches and parses one document URL into a
            ``RenderedPage`` -- a plain ``DocumentDriver`` for a document
            reachable by a stateless HTTP GET, or a browser-backed driver
            for one behind a real bot challenge
        :ptype document_driver: ScrapeDriver
        :param client: an already-constructed httpx client to reuse for the
            LISTING fetch (test injection); a fresh one is created per call
            when omitted. Does not affect how *document_driver* fetches
            individual documents -- that's entirely its own concern.
        :ptype client: httpx.AsyncClient | None
        :param max_documents: how many of the listing's document URLs to
            fetch, newest-first (the same assumption every dated-listing
            target in this package already relies on)
        :ptype max_documents: int
        :param egress: which exit the LISTING fetch leaves by (see
            :mod:`threetears.core.egress`). Separate from *document_driver*'s
            own exit because they are separately wired; give both the same one
            unless a split is intended, and see :meth:`egress` for what this
            class reports when they disagree.
        :ptype egress: EgressDriver | None
        :param link_workers: the worker processes an HTML listing's links are found in; None shares the process's
            one (:data:`_LINK_WORKERS`). Never the event loop: a pool that fails fails the listing
        :ptype link_workers: ProcessWorkers | None
        """
        self._document_driver = document_driver
        self._client = client
        self._max_documents = max_documents
        self._egress = egress
        self._link_workers = _LINK_WORKERS if link_workers is None else link_workers
        self._warn_on_internal_split()

    @property
    def name(self) -> str:
        """Stable string key for this driver."""
        return "multi_document"

    @property
    def egress(self) -> object | None:
        """The exit this driver's whole render leaves by, or ``None``.

        A render makes TWO kinds of request that are wired separately: this class's own
        listing fetch, and whatever ``document_driver`` does per document. This reports an
        exit only when both leave by the same one.

        Delegating to the document driver alone -- what this did until the listing fetch could
        be pointed at an exit at all -- reported a configured exit while the listing request
        went out on the container's own address. ``ScrapeTool._warn_on_split_egress`` reads
        this property, so a wrapper claiming an exit it half-honours suppressed the one warning
        that would have said so. Disagreement now reports ``None``, which lands on the side
        that warns rather than the side that stays quiet.

        Compared by exit NAME rather than object identity: two equivalently-configured
        :class:`~threetears.core.egress.EgressDriver` instances are the same exit to the target
        and to the health row, and identity would call that pair a split.
        """
        if egress_name(self._document_driver.egress) != egress_name(self._egress):
            return None
        return self._egress

    def _warn_on_internal_split(self) -> None:
        """Say something when the listing fetch and the documents leave by different exits.

        The tool-level check can only see this driver as one thing. Named here, at
        construction, the operator gets the two halves by name instead of a wrapper that
        reports no exit for reasons nothing states.

        A warning rather than a refusal, matching ``ScrapeTool._warn_on_split_egress``: a
        deployment may genuinely want the listing read from a different address than the
        documents. But it should have to be a decision.

        :return: nothing
        :rtype: None
        """
        inner = egress_name(self._document_driver.egress)
        own = egress_name(self._egress)
        if inner == own:
            return
        log.warning(
            "multi_document: the listing fetch leaves by %s but the documents leave by %s, so one "
            "half of every render goes out on a different address than the other. Pass the same "
            "egress driver to both unless that is intended.",
            own or "the container's own address",
            inner or "the container's own address",
            extra={"extra_data": {"listing_egress": own, "document_egress": inner}},
        )

    async def render(
        self,
        url: str,
        *,
        timeout: float = 30.0,
        wait_for: str | None = None,
        capture_network: bool = False,
        nav_steps: list[NavStep] | None = None,
        results_path: str | None = None,
        fragment_field: str | None = None,
        link_selector: str | None = None,
        seen_urls: set[str] | None = None,
        session_state: dict[str, Any] | None = None,
    ) -> RenderedPage:
        """Fetch the listing at *url*, discover document URLs, fetch and combine up to *max_documents*.

        Exactly one discovery mode must be configured: *link_selector* (HTML
        mode) or both *results_path* and *fragment_field* (JSON mode).

        :param url: the listing page or API endpoint
        :ptype url: str
        :param timeout: seconds to wait for the listing fetch before failing
        :ptype timeout: float
        :param wait_for: accepted for interface conformance; not applicable
            (the listing fetch is a plain HTTP GET, no browser)
        :ptype wait_for: str | None
        :param capture_network: accepted for interface conformance; not applicable
        :ptype capture_network: bool
        :param nav_steps: accepted for interface conformance; not applicable
        :ptype nav_steps: list[NavStep] | None
        :param results_path: JSON mode's dotted path to the records list
            (``""`` for a bare-array response) -- paired with *fragment_field*
        :ptype results_path: str | None
        :param fragment_field: JSON mode's field name holding each record's document URL
        :ptype fragment_field: str | None
        :param link_selector: HTML mode's CSS selector for document ``<a href>`` elements
        :ptype link_selector: str | None
        :param seen_urls: document URLs already fetched and extracted by a
            prior call -- skipped entirely here (no HTTP fetch, no OCR, no
            LLM extraction cost), rather than re-processed every poll
            (document-dedup capability, 2026-07-16). Mutated in place: every
            URL this call successfully fetches is added, whether or not it
            was already present, so the caller's own durable store reflects
            the full up-to-date seen set once this call returns. Applied
            BEFORE the ``max_documents`` cap, not after -- a raw listing
            that (briefly) exceeds ``max_documents`` entries would otherwise
            let already-seen documents crowd out genuinely new ones sitting
            just past the cap. ``None`` disables dedup entirely (every
            discovered document is (re-)fetched, matching this driver's
            pre-2026-07-16 behavior).
        :ptype seen_urls: set[str] | None
        :param session_state: a human's exported cookies and storage, forwarded to the inner
            document driver only when one is present. Whether it is honoured is that driver's
            business; this one neither applies nor withholds it
        :ptype session_state: dict[str, Any] | None
        :return: one combined page -- each successfully fetched document's
            content wrapped in its own delimiting block
        :rtype: RenderedPage
        :raises MultiDocumentDriverError: neither or both discovery modes
            configured, the listing fetch/parse fails outright, or JSON-mode
            path resolution fails
        """
        start = time.monotonic()
        html_mode = link_selector is not None
        json_mode = results_path is not None and fragment_field is not None
        if html_mode == json_mode:
            raise MultiDocumentDriverError(
                "missing_config",
                "exactly one of link_selector (HTML mode) or results_path+fragment_field (JSON mode) is required",
            )

        client = self._client
        owns_client = client is None
        if client is None:
            client = httpx.AsyncClient(
                timeout=timeout,
                follow_redirects=True,
                headers={"User-Agent": _DEFAULT_USER_AGENT},
                transport=self._egress.httpx_transport() if self._egress is not None else None,
                # Every request, redirect hops included, passes the SSRF guard when the
                # calling tool has it on; see `threetears.scrape._private_hosts`.
                event_hooks={"request": [refuse_private_hosts]},
            )
        try:
            try:
                response = await client.get(url)
            except (httpx.ConnectError, httpx.TimeoutException) as exc:
                log.warning(
                    "multi-document listing fetch failed", extra={"extra_data": {"url": url, "error": str(exc)}}
                )
                raise MultiDocumentDriverError("transport", str(exc)) from exc
        finally:
            if owns_client:
                await client.aclose()

        if response.status_code >= 400:
            raise MultiDocumentDriverError("fetch_failed", f"HTTP {response.status_code} fetching {url}")

        if html_mode:
            assert link_selector is not None  # narrowed by html_mode above
            document_urls = await _discover_links_in_worker(response, link_selector, self._link_workers)
        else:
            assert results_path is not None and fragment_field is not None  # narrowed by json_mode above
            try:
                data = response.json()
            except ValueError as exc:
                raise MultiDocumentDriverError("invalid_json", f"response from {url} is not valid JSON: {exc}") from exc
            document_urls = pa.array(_discover_links_json(data, results_path, fragment_field), pa.string())

        # Applied before the max_documents cap (see this method's own
        # docstring): filtering to unseen URLs first, then capping, so a
        # raw listing that (briefly) exceeds max_documents entries can't let
        # already-seen documents crowd out genuinely new ones just past the
        # cap. seen_urls=None keeps this driver's pre-2026-07-16 behavior
        # (every discovered document (re-)fetched) byte-for-byte unchanged.
        # In Arrow: only the (at most max_documents) URLs fetched become Python strings, never the whole listing.
        first = document_urls.slice(0, self._max_documents)
        if seen_urls is not None:
            seen = pa.array(list(seen_urls), pa.string())
            candidate_urls = document_urls.filter(pc.invert(pc.is_in(document_urls, value_set=seen)))
            candidate_urls = candidate_urls.slice(0, self._max_documents)
        else:
            candidate_urls = first
        skipped_seen = len(first) - len(candidate_urls) if seen_urls is not None else 0
        if skipped_seen:
            log.debug(
                "multi-document: skipped %d already-seen document(s)",
                skipped_seen,
                extra={"extra_data": {"listing_url": url}},
            )

        bodies: list[str] = []
        page_faults: list[str] = []
        for doc_url in candidate_urls.to_pylist():
            try:
                # Forwarded for the same reason the network-capture wrapper forwards it: a
                # wrapper that silently withholds a credential its inner driver might use
                # makes the capability depend on which wrapper happens to be in the way.
                # Conditional for the same reason as the network-capture wrapper: the inner
                # driver is injected and may predate this parameter.
                doc_extra: dict[str, Any] = {"session_state": session_state} if session_state else {}
                page = await self._document_driver.render(doc_url, timeout=timeout, **doc_extra)
            except Exception as exc:  # noqa: BLE001 -- prawduct:allow prawduct/broad-except -- one bad document must never sink the others: a single unreachable or malformed document would otherwise discard every sibling already fetched in this poll
                contain(
                    exc,
                    log=log,
                    what="multi-document: one document fetch failed, skipping",
                    extra={"url": doc_url, "error": str(exc)},
                )
                continue
            if seen_urls is not None:
                # Marked only on a successful fetch -- a failed fetch (above)
                # must stay eligible for retry on the next poll, not get
                # silently skipped forever (same invariant every checkpoint
                # cursor in this codebase already holds).
                seen_urls.add(doc_url)
            body_start = page.html.find("<body")
            body_open_end = page.html.find(">", body_start) + 1 if body_start != -1 else -1
            body_end = page.html.rfind("</body>")
            inner = page.html[body_open_end:body_end] if body_start != -1 and body_end != -1 else page.html
            # each document's own account of what it could not read, named by the document
            page_faults.extend(f"{doc_url}: {fault}" for fault in page.page_faults)
            if page.page_images_fault is not None:
                page_faults.append(f"{doc_url}: {page.page_images_fault}")
            was_ocr = "true" if page.was_ocr else "false"
            bodies.append(f'<div class="{NOTICE_DOCUMENT_CLASS}" data-was-ocr="{was_ocr}">{inner}</div>')

        combined_html = "<html><body>" + "\n".join(bodies) + "</body></html>"
        return RenderedPage(
            html=combined_html,
            status=response.status_code,
            final_url=str(response.url),
            timing_ms=(time.monotonic() - start) * 1000,
            page_faults=page_faults,
            # The property, not `self._egress`: a render whose two halves left by different
            # exits has no single exit to report, and `egress` is where that is decided once.
            egress=egress_name(self.egress),
        )
