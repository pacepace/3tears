"""DocumentDriver -- ``ScrapeDriver`` backend for PDF/DOCX/XLSX/TXT/Markdown/
LaTeX targets, reusing 3tears' own published document reader instead of
reinventing one.

``threetears.agent.tools.document.parse_document`` turns a document's bytes
into clean markdown -- and, critically, turns any table it finds (a PDF
table, a DOCX table, an XLSX sheet) into a GitHub-flavored markdown
pipe-table. That's close enough in shape to an HTML ``<table>`` that
converting it into one lets a document target flow through the *exact
same* AI eval loop (``extraction.py``/``eval_loop.py``, CSS-selector-based
candidate generation and structural validation) that every HTML-page
target already uses -- zero new extraction/validation code needed.
``wait_for``/``nav_steps``/``capture_network`` are accepted for
``ScrapeDriver`` interface conformance but are no-ops here: this is a plain
HTTP GET of a static file, no browser, no JS, nothing to wait for or click.
"""

from __future__ import annotations

import base64
import html as html_lib
import re
import time
from pathlib import PurePosixPath
from typing import Any, NamedTuple
from urllib.parse import urlparse

import httpx
from threetears.agent.tools.document import (
    DocumentParseError,
    DocumentSection,
    OcrConfig,
    detect_mime_from_filename,
    parse_document,
    render_pdf_pages_to_images,
)
from threetears.core.egress import EgressDriver
from threetears.core.http_client import TracedHttpClient, UpstreamHttpError
from threetears.observe import contain, get_logger

from .._private_hosts import refuse_private_hosts
from ..driver import NavStep, RenderedPage, ScrapeDriver, egress_name
from ..extraction import OCR_PAGE_IMAGE_CLASS
from threetears.interfaces.errors import PicklesWhole

__all__ = ["OCR_PAGE_IMAGE_CLASS", "DocumentDriver", "DocumentDriverError", "ParsedDocumentHtml"]

#: Same fix, same reason as ApiDriver's own _DEFAULT_USER_AGENT: a plain httpx
#: client's default User-Agent gets a flat 403/401 from the CDN/WAF in front of
#: some document hosts; a genuine browser UA passes cleanly. Only applied to a
#: client this driver constructs itself -- an injected *client* (test injection,
#: or a caller with its own header policy) is used exactly as given.
_DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36"
)

log = get_logger(__name__)

#: GitHub-flavored markdown pipe-table shape -- exactly what parse_document's
#: own PDF/DOCX/XLSX table extractors emit (see that module's
#: _extract_pdf_tables/_docx_table_to_markdown/_parse_xlsx). Tolerant of
#: alignment colons in the separator row (`:---`, `---:`, `:---:`), which
#: CommonMark-flavored table generators commonly emit.
_TABLE_ROW_RE = re.compile(r"^\s*\|(.+)\|\s*$")
_TABLE_SEP_RE = re.compile(r"^\s*\|[\s:|-]+\|\s*$")
_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+)$")


class DocumentDriverError(PicklesWhole, Exception):
    """Raised when a document fetch or parse fails.

    Mirrors ``NodriverSidecarError``/``CamoufoxDriverError``'s ``code``/
    ``message`` shape.
    """

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(f"{code}: {message}")


class ParsedDocumentHtml(NamedTuple):
    """Return shape of :func:`parse_document_bytes_to_html`.

    ``page_images_fault`` names why an OCR'd document's page images are missing from
    ``html`` (``None`` when they are there, or were never wanted): the OCR'd text still
    stands on its own, but a vision read of this document will find no images, and should
    know that is a failure rather than a document without pages.

    ``page_faults`` is the parser's own account of what it could not read
    (:attr:`~threetears.agent.tools.document.DocumentResult.page_faults`); empty when it read
    everything. A partly read document is not evidence that a recipe stopped working.

    Both name a step and an exception type, never an exception's message.
    """

    html: str
    was_ocr: bool
    page_images_fault: str | None = None
    page_faults: tuple[str, ...] = ()


def _embed_ocr_page_images(pdf_data: bytes) -> str:
    """Render *pdf_data*'s leading pages and embed each as a base64 ``<img>`` tag.

    OCR'd text alone has proven unreliable for some real scanned WARN Act
    notices (a numeric table column either dropped by Tesseract's own layout
    analysis or genuinely too scan-degraded to recover -- live-verified on
    real West Virginia notices). Embedding the rendered page images directly in
    the returned HTML -- reusing the SAME html-as-transport-channel
    :class:`~threetears.scrape.drivers.multi_document.MultiDocumentDriver` already
    uses to combine documents -- lets a vision-capable extraction path read them
    later, without a second network fetch and without widening ``RenderedPage``
    beyond the one ``was_ocr`` flag. A rendering failure raises
    (:class:`DocumentParseError`); the caller decides whether the images were
    required, and records the failure when they were not.
    """
    images = render_pdf_pages_to_images(pdf_data)
    tags = [
        f'<img class="{OCR_PAGE_IMAGE_CLASS}" data-page="{i}" '
        f'src="data:image/png;base64,{base64.b64encode(image).decode("ascii")}">'
        for i, image in enumerate(images)
    ]
    return "\n".join(tags)


async def parse_document_bytes_to_html(
    data: bytes,
    *,
    content_type: str,
    filename: str,
    ocr_config: OcrConfig | None = None,
    force_images: bool = False,
    merge_wrapped_table_rows: bool = False,
) -> ParsedDocumentHtml:
    """Parse raw document bytes into synthetic HTML -- the shared core of ``DocumentDriver``.

    Extracted (scrape-task-04, 2026-07-15) so :class:`~threetears.scrape.drivers.
    nodriver_download.NodriverDownloadDriver` -- which gets document bytes from a
    real browser's forced download rather than a plain HTTP GET -- reuses this
    exact parse-and-convert step instead of a second copy of it. ``DocumentDriver.
    render`` itself now just fetches bytes and delegates here.

    :param data: the document's raw bytes
    :ptype data: bytes
    :param content_type: the source's declared content-type (``parse_document``
        falls back to filename-extension detection itself when this isn't one
        it recognizes -- passing it verbatim, even empty, is enough)
    :ptype content_type: str
    :param filename: the document's filename (drives extension-based MIME fallback)
    :ptype filename: str
    :param ocr_config: OCR fallback config for scanned PDF pages, passed
        straight through to ``parse_document``
    :ptype ocr_config: OcrConfig | None
    :param force_images: embed page images even when ``parse_document`` didn't
        need OCR (a born-digital PDF can still defeat table-
        structure extraction -- Nevada's real master WARN PDF has a genuine text
        layer, ``was_ocr`` comes back ``False``, but its dense 8-column table
        still needs a vision read because ``find_tables()`` is defeated both by
        its default strategy (finds only the header) and its text strategy
        (mis-splits words/columns). The failure here is table STRUCTURE, not
        scan quality, so it can't be detected from ``was_ocr`` alone -- callers
        that already know a target needs a vision read (via explicit
        ``multi_row_vision`` strategy config, not auto-detection) opt in directly.
    :ptype force_images: bool
    :param merge_wrapped_table_rows: for a PDF, opt in to
        ``threetears.agent.tools.document._merge_wrapped_table_rows``'s
        continuation-row stitching (a long-text cell
        that word-wraps inside one logical PDF table row becomes its own separate
        row in PyMuPDF's own output, splitting one record across several rows --
        Mississippi's real quarterly WARN PDF). Off by default, same "confirmed
        safe for one target, not a blanket default for every document-backed
        target sharing this tool" posture as *force_images* -- callers that
        already know a target needs it opt in directly.
    :ptype merge_wrapped_table_rows: bool
    :return: synthetic ``<html><body>...</body></html>`` content plus whether OCR
        was needed: when ``True``, or when *force_images* is set,
        the leading pages' own rendered images are ALSO embedded as base64
        ``<img>`` tags inside that same HTML, for a vision-based extraction path
        to use)
    :rtype: ParsedDocumentHtml
    :raises DocumentDriverError: the parser couldn't handle this document, or *force_images*
        was set and the page images could not be rendered (``render_failed``)
    """
    mime_type = content_type or (detect_mime_from_filename(filename) or "")
    try:
        result = await parse_document(
            data, mime_type, filename, ocr_config=ocr_config, merge_wrapped_table_rows=merge_wrapped_table_rows
        )
    except DocumentParseError as exc:
        raise DocumentDriverError("parse_failed", str(exc)) from exc
    html = document_text_to_html(result.text, result.sections)
    page_images_fault: str | None = None
    if result.was_ocr or force_images:
        try:
            tags = _embed_ocr_page_images(data)
        except DocumentParseError as exc:
            if force_images:
                # the caller asked for a vision read of this document, which has nothing to read;
                # exc.detail names the step and the error's type, never its message
                raise DocumentDriverError(
                    "render_failed", f"this target needs its page images for a vision read, and {exc.detail}"
                ) from exc
            # the images were not required: the OCR'd text is the parse result and stands on its
            # own, and the lost images are named on the result's page_images_fault
            contain(exc, log=log, what="an OCR'd document's page images could not be rendered; its text stands alone")
            page_images_fault = exc.detail
            tags = ""
        html = html.replace("</body></html>", tags + "</body></html>")
    return ParsedDocumentHtml(
        html=html,
        was_ocr=result.was_ocr,
        page_images_fault=page_images_fault,
        page_faults=tuple(result.page_faults),
    )


def _merge_broken_pipe_rows(lines: list[str]) -> list[str]:
    """Rejoin a table row a source cell's own embedded newline split across
    physical lines.

    Live-found (2026-07-14, California's real WARN Excel file): a header
    cell like "Notice Date" word-wraps inside its own XLSX cell, and
    ``parse_document``'s markdown rendering preserves that literal newline
    -- splitting one logical pipe-table row (``"| County/Parish | Notice
    Date | ... |"``) across several physical lines (``"| County/Parish |
    Notice"``, then ``"Date | ..."``), none of which alone starts AND ends
    with ``|``. Undetected, the whole row (and the table it belongs to)
    silently degrades to plain ``<p>`` paragraphs instead of a real
    ``<table>`` -- wrong, not just incomplete. A line that starts with
    ``|`` but doesn't end with one is treated as unterminated and merged
    (space-joined) with following lines until it closes.
    """
    merged: list[str] = []
    i = 0
    n = len(lines)
    while i < n:
        stripped = lines[i].strip()
        if stripped.startswith("|") and not stripped.endswith("|"):
            accumulated = stripped
            i += 1
            while i < n and not accumulated.endswith("|"):
                accumulated = f"{accumulated} {lines[i].strip()}"
                i += 1
            merged.append(accumulated)
        else:
            merged.append(lines[i])
            i += 1
    return merged


def _split_table_row(line: str) -> list[str]:
    inner = line.strip()
    if inner.startswith("|"):
        inner = inner[1:]
    if inner.endswith("|"):
        inner = inner[:-1]
    return [cell.strip() for cell in inner.split("|")]


def _table_to_html(header: list[str], rows: list[list[str]]) -> str:
    thead = "<tr>" + "".join(f"<th>{html_lib.escape(cell)}</th>" for cell in header) + "</tr>"
    tbody = "".join("<tr>" + "".join(f"<td>{html_lib.escape(cell)}</td>" for cell in row) + "</tr>" for row in rows)
    return f"<table>{thead}{tbody}</table>"


def _known_headings_by_text(sections: list[DocumentSection] | None) -> dict[str, int]:
    """Map each section's exact heading text to its heading level.

    Some parsers (e.g. the PDF path's font-size heuristic) compute real
    headings into ``DocumentResult.sections`` without emitting markdown
    ``#`` syntax in ``.text`` -- this recovers that structure.

    :param sections: ``DocumentResult.sections``, or ``None``.
    :ptype sections: list[DocumentSection] | None
    :return: heading text (stripped) -> level (1-6, clamped defensively).
    :rtype: dict[str, int]
    """
    return {
        section.heading.strip(): max(1, min(6, section.level or 1))
        for section in (sections or [])
        if section.heading and section.heading.strip()
    }


def document_text_to_html(text: str, sections: list[DocumentSection] | None = None) -> str:
    """Convert a parsed document's markdown text into synthetic HTML.

    Every GFM-style pipe-table block becomes a real ``<table>``. A line
    becomes ``<h1>``-``<h6>`` when it matches markdown ``#`` syntax OR
    exactly matches a heading already identified in ``sections`` (see
    :func:`_known_headings_by_text` -- some source formats signal headings
    one way, some the other). Every other non-blank line becomes a ``<p>``.

    :param text: a ``DocumentResult.text`` value (clean markdown)
    :ptype text: str
    :param sections: the same result's ``DocumentResult.sections``, when
        available. Optional and backward-compatible: omitted or ``None``
        preserves markdown-``#``-only heading detection.
    :ptype sections: list[DocumentSection] | None
    :return: a minimal ``<html><body>...</body></html>`` document
    :rtype: str
    """
    known_headings = _known_headings_by_text(sections)
    lines = _merge_broken_pipe_rows(text.split("\n"))
    parts: list[str] = []
    i = 0
    n = len(lines)
    while i < n:
        line = lines[i]
        if _TABLE_ROW_RE.match(line) and i + 1 < n and _TABLE_SEP_RE.match(lines[i + 1]):
            header = _split_table_row(line)
            i += 2  # skip header + separator rows
            rows: list[list[str]] = []
            while i < n and _TABLE_ROW_RE.match(lines[i]):
                rows.append(_split_table_row(lines[i]))
                i += 1
            parts.append(_table_to_html(header, rows))
            continue
        stripped = line.strip()
        if stripped:
            heading_match = _HEADING_RE.match(stripped)
            if heading_match:
                level = len(heading_match.group(1))
                parts.append(f"<h{level}>{html_lib.escape(heading_match.group(2))}</h{level}>")
            elif stripped in known_headings:
                level = known_headings[stripped]
                parts.append(f"<h{level}>{html_lib.escape(stripped)}</h{level}>")
            else:
                parts.append(f"<p>{html_lib.escape(stripped)}</p>")
        i += 1
    return "<html><body>" + "\n".join(parts) + "</body></html>"


class DocumentDriver(ScrapeDriver):
    """``ScrapeDriver`` backed by 3tears' document reader.

    Fetches *url*'s raw bytes over plain HTTP (no browser -- a document
    target is a static file, not a page needing JS rendering), parses it via
    ``threetears.agent.tools.document.parse_document``, and converts the
    result to synthetic HTML the rest of the pipeline already knows how to
    handle.
    """

    def __init__(
        self,
        *,
        client: httpx.AsyncClient | TracedHttpClient | None = None,
        ocr_config: OcrConfig | None = None,
        force_images: bool = False,
        merge_wrapped_table_rows: bool = False,
        egress: EgressDriver | None = None,
    ) -> None:
        """
        :param client: an already-constructed client to reuse (test injection,
            or a caller sharing its throttle/egress) -- an ``httpx.AsyncClient``
            or a ``TracedHttpClient``, both of which this driver drives through
            ``.get`` / ``.aclose`` alone. A fresh ``httpx.AsyncClient`` is created
            per call when omitted.
        :ptype client: httpx.AsyncClient | TracedHttpClient | None
        :param ocr_config: OCR fallback config for scanned PDF pages, passed
            straight through to ``parse_document``.
        :ptype ocr_config: OcrConfig | None
        :param force_images: embed page images even for a born-digital
            (non-OCR'd) document -- see :func:`parse_document_bytes_to_html`'s
            own docstring (a real target, e.g. Nevada's WARN master PDF, needs
            a vision read despite having a genuine text layer).
        :ptype force_images: bool
        :param merge_wrapped_table_rows: stitch a PDF table's wrapped-cell
            continuation rows back onto their parent record -- see
            :func:`parse_document_bytes_to_html`'s own docstring (Mississippi's
            real quarterly WARN PDF). Off by default.
        :ptype merge_wrapped_table_rows: bool
        :param egress: which exit this driver's fetch leaves by (see
            :mod:`threetears.core.egress`). Applies only to the per-call client
            -- an injected *client* already carries whatever transport its
            owner gave it, and silently rebinding that would be worse than not
            offering the parameter.
        :ptype egress: EgressDriver | None
        """
        self._client = client
        self._ocr_config = ocr_config
        self._force_images = force_images
        self._merge_wrapped_table_rows = merge_wrapped_table_rows
        self._egress = egress

    @property
    def name(self) -> str:
        """Stable string key for this driver."""
        return "document"

    @property
    def egress(self) -> EgressDriver | None:
        """The exit this driver's own fetches leave by, or ``None``."""
        return self._egress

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
        """Fetch and parse the document at *url*.

        :param url: the document's direct download URL
        :ptype url: str
        :param timeout: seconds to wait for the HTTP fetch before failing
        :ptype timeout: float
        :param wait_for: accepted for interface conformance; not applicable
            (no browser, nothing to wait for)
        :ptype wait_for: str | None
        :param capture_network: accepted for interface conformance; not
            applicable (a single plain HTTP GET, not a rendered page)
        :ptype capture_network: bool
        :param nav_steps: accepted for interface conformance; not applicable
            (no browser to drive)
        :ptype nav_steps: list[NavStep] | None
        :param results_path: accepted for interface conformance; not
            applicable (only :class:`~threetears.scrape.drivers.api.ApiDriver` uses it)
        :ptype results_path: str | None
        :param fragment_field: accepted for interface conformance; not
            applicable (only :class:`~threetears.scrape.drivers.api.ApiDriver` uses it)
        :ptype fragment_field: str | None
        :param link_selector: accepted for interface conformance; not
            applicable (only :class:`~threetears.scrape.drivers.multi_document.MultiDocumentDriver` uses it)
        :ptype link_selector: str | None
        :param session_state: accepted and NOT applied -- only
            :class:`~threetears.scrape.drivers.nodriver_sidecar.NodriverSidecarDriver` can use a
            human's exported cookies and storage. Supplying one here logs a warning (once per
            SITE, not per call) rather than failing, because a target re-solved by a person is a
            worse outcome than one rendered unauthenticated, but neither is what was asked for
        :ptype session_state: dict[str, Any] | None
        :return: the parsed document's content as synthetic HTML
        :rtype: RenderedPage
        :raises DocumentDriverError: on a transport failure, a non-2xx HTTP
            response, or a document the parser couldn't handle
        """
        if session_state:
            self._warn_dropped_session_state(url, log)
        start = time.monotonic()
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
            except (httpx.ConnectError, httpx.TimeoutException, UpstreamHttpError) as exc:
                # UpstreamHttpError: an injected TracedHttpClient already retried the
                # transient class (connect/read/timeout/RemoteProtocolError/5xx) and gave up;
                # the self-constructed httpx client raises the raw httpx errors.
                log.warning("document driver transport failure", extra={"extra_data": {"url": url, "error": str(exc)}})
                raise DocumentDriverError("transport", str(exc)) from exc
        finally:
            if owns_client:
                await client.aclose()

        if response.status_code >= 400:
            raise DocumentDriverError("fetch_failed", f"HTTP {response.status_code} fetching {url}")

        filename = PurePosixPath(urlparse(str(response.url)).path).name or "document"
        content_type = response.headers.get("content-type", "").split(";")[0].strip()
        parsed = await parse_document_bytes_to_html(
            response.content,
            content_type=content_type,
            filename=filename,
            ocr_config=self._ocr_config,
            force_images=self._force_images,
            merge_wrapped_table_rows=self._merge_wrapped_table_rows,
        )
        return RenderedPage(
            html=parsed.html,
            status=response.status_code,
            final_url=str(response.url),
            timing_ms=(time.monotonic() - start) * 1000,
            was_ocr=parsed.was_ocr,
            page_faults=list(parsed.page_faults),
            page_images_fault=parsed.page_images_fault,
            # Reported for the same reason ApiDriver reports it: a driver that honours an exit
            # but never says which leaves `last_egress` empty, and "walled" stops being
            # distinguishable from "walled from this exit" -- the distinction that column exists
            # for. `None` when nothing was configured.
            egress=egress_name(self._egress),
        )
