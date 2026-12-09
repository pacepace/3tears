"""A listing page's links, found in a worker process: the CPU half of :class:`MultiDocumentDriver`'s HTML discovery.

**Why a worker.** Finding the links parses the whole listing with BeautifulSoup's ``html.parser`` and runs the CSS
selector over the tree: CPU that grows with the page. On the event loop it was the loop's turn: the loop-stall guard
(``threetears.core.testing.loop_stall``, 250 ms) measured 0.284 s for one render on a slow pool runner
(``brooks-14th-mbp``, 2026-12-03) -- a two-link test listing, so the turn was the parser's and selector engine's first
use in the process, which a laptop measured at 35 ms against 0.2 ms for every later call. A real listing grows it: a
1.2 MB listing of 20,000 links took 0.375 s on a laptop, 2,000 links 0.031 s (2026-12-04). A thread would hold the
interpreter lock just as long, so the parse runs in a worker process
(:class:`~threetears.core.process_workers.ProcessWorkers`), as the page finder's candidate check does
(:mod:`threetears.scrape.page_structure`); the fetch stays on the loop.

**What crosses.** In: the body's bytes and plain text values. Out: one Arrow IPC stream of ``url`` and ``label``, both text and never null, as
bytes (a listing's links are a small table; :mod:`threetears.core.shared_arrow` is for tables too large for bytes).

This module imports only what the parse needs, so the worker that imports it stays small: never the driver's HTTP
client, egress or extraction stack.
"""

from __future__ import annotations

from typing import Final
from urllib.parse import urljoin

import pyarrow as pa
import pyarrow.ipc as ipc
from bs4 import BeautifulSoup

__all__ = ["discover_links_labeled", "labeled_links_ipc", "links_table"]

#: one row a matched element: its link resolved against the base, and its visible text ("" when it has none)
_LINK_SCHEMA: Final = pa.schema(
    [pa.field("url", pa.string(), nullable=False), pa.field("label", pa.string(), nullable=False)]
)


def discover_links_labeled(
    html: str, base_url: str, link_selector: str, *, attribute: str = "href"
) -> list[tuple[str, str]]:
    """Resolve every ``link_selector`` match's link attribute to ``(absolute_url, element_text)``.

    The label-carrying sibling of :func:`discover_links`: the identical selector walk, but each entry
    also carries the element's **visible text** (whitespace-collapsed to a single line; ``""`` when the
    element has no text, e.g. an image-only link). A listing's anchor text is often the only
    human-readable name a linked document has ("November 2024 schedule"), and it is discarded the moment
    the page is re-parsed -- so a caller that wants it (per-document provenance, a labeled inventory) must
    capture it on the same walk that resolves the URL. Ordering, de-duplication, host policy, and pattern
    filtering remain the caller's, exactly as for :func:`discover_links`.

    ``attribute`` names where each match keeps its link. It is ``href`` for anchors; a page that lists its
    documents another way names that attribute instead, such as a dropdown whose ``<option value>`` is
    each document's path or id (``link_selector="#raceSelect option"``, ``attribute="value"``). A match
    without the attribute, or with it empty, is skipped, as an anchor without ``href`` is. The value is
    resolved against ``base_url`` like an href; a caller that needs the raw value (to fill a URL template
    of its own) passes ``base_url=""``, which resolves nothing.

    A plain function, CPU on the caller's thread: an async caller runs it in a worker process, as
    :class:`~threetears.scrape.drivers.multi_document.MultiDocumentDriver` does (:func:`labeled_links_ipc`).

    :param html: the listing page's HTML
    :ptype html: str
    :param base_url: the URL to resolve relative values against (usually the listing's own URL)
    :ptype base_url: str
    :param link_selector: a CSS selector for the elements to follow
    :ptype link_selector: str
    :param attribute: the attribute of each match that holds its link
    :ptype attribute: str
    :return: ``(resolved_absolute_url, element_text)`` for every match carrying the attribute, in
        document order
    :rtype: list[tuple[str, str]]
    """
    soup = BeautifulSoup(html, "html.parser")
    labeled: list[tuple[str, str]] = []
    for tag in soup.select(link_selector):
        href = tag.get(attribute)
        if href:
            label = " ".join(tag.get_text().split())
            labeled.append((urljoin(base_url, str(href)), label))
    return labeled


def labeled_links_ipc(raw: bytes, encoding: str, base_url: str, link_selector: str, attribute: str) -> bytes:
    """A worker process's job: the body decoded, its links found (:func:`discover_links_labeled`), as Arrow IPC.

    :param raw: the listing's body bytes
    :ptype raw: bytes
    :param encoding: a codec Python knows, to decode the body with, never strictly (as ``httpx.Response.text`` does)
    :ptype encoding: str
    :param base_url: the URL to resolve relative values against
    :ptype base_url: str
    :param link_selector: a CSS selector for the elements to follow
    :ptype link_selector: str
    :param attribute: the attribute of each match that holds its link
    :ptype attribute: str
    :return: one Arrow IPC stream of ``url`` and ``label``, both text and never null, the links in document order
    :rtype: bytes
    """
    labeled = discover_links_labeled(
        raw.decode(encoding, errors="replace"), base_url, link_selector, attribute=attribute
    )
    table = pa.table(
        [pa.array([url for url, _ in labeled], pa.string()), pa.array([label for _, label in labeled], pa.string())],
        schema=_LINK_SCHEMA,
    )
    sink = pa.BufferOutputStream()
    with ipc.new_stream(sink, _LINK_SCHEMA) as writer:
        writer.write_table(table)
    stream: bytes = sink.getvalue().to_pybytes()
    return stream


def links_table(stream: bytes) -> pa.Table:
    """The table :func:`labeled_links_ipc` wrote, its schema checked.

    :param stream: one Arrow IPC stream
    :ptype stream: bytes
    :return: the links, ``url`` and ``label``, both text and never null
    :rtype: pa.Table
    :raises ValueError: when the stream's schema is not ``url`` and ``label``, both text and never null
    """
    table = ipc.open_stream(pa.py_buffer(stream)).read_all()
    if not table.schema.equals(_LINK_SCHEMA):
        raise ValueError(f"a link stream of schema {table.schema}, not {_LINK_SCHEMA}")
    return table
