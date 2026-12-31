"""A fetched carrier read to text: the CPU half of Extract (:mod:`threetears.search.extract`), plain data in and out.

**Why a module of its own.** Decoding a page (the charset detector on a page that names none), its article
(trafilatura), its title and date, and a thin page's frames are CPU that grows with the page, up to the 2 MiB a page
may be. On an event loop they hold it: the agent tools' web fetch held the loop 0.334 s reading a small fixture page,
38 of 39 samples in trafilatura (its first read loading justext's stoplists; the loop-stall guard on the testament
pool, 2026-11-26). So every job here is a module function taking the body's bytes and plain values and answering
plain values -- text, numbers, ``None``, tuples of them -- so a host runs it in a worker process
(:class:`~threetears.search.extract.PageWorkers`), and the fetch stays on the loop. A host that passes no workers
(an embedded consumer with no worker pool) runs the same functions on its own thread, as before.

**A page is parsed once.** :func:`page_article` reads the text, the title and the date from one lxml tree, in one
job. The date is htmldate's ordinary search, given the address that answered unless the page names its own address
(a canonical link, ``og:url``), never its *extensive* search: on real pages that search found a date only where none
was stated (a citation in the body, a year in running text) and was most of the date's cost, while the address is
where a dated article most often says its day.

**What a job absorbs is carried back.** A job records a failure it absorbs where it runs (:func:`contain`), which in a
worker process is the worker's log and counters, read by no operator. So it hands back what it absorbed as plain
text (the failure's type by module and name, its message and its traceback), with the host and process it ran in, and
Extract records it again in its own process when that is not the one the job ran in
(:func:`~threetears.search.extract.extract`).

This module imports only what the read needs, never the leaf's contracts or transports, so the worker that imports
it stays small.
"""

from __future__ import annotations

import codecs
import json
import os
import re
import socket
import traceback
from datetime import UTC, datetime
from html.parser import HTMLParser
from collections.abc import Mapping
from importlib.metadata import version
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Final

if TYPE_CHECKING:
    from threetears.search.contracts.fetch_record import CharsetSource
from urllib.parse import urljoin, urlsplit

from threetears.observe import contain, get_logger
from threetears.search.received import body_sha256

try:
    import htmldate
    import trafilatura
    import trafilatura.metadata
    import trafilatura.settings

    TRAFILATURA_INSTALLED = True
except ImportError:  # NOSILENT: the extract extra is optional; extract() refuses with its name
    TRAFILATURA_INSTALLED = False

#: the installed trafilatura's version, for the record of what made a page's text; read apart from the import, so
#: missing package metadata raises as itself rather than reading as the extra not being installed.
TRAFILATURA_VERSION: Final[str | None] = version("trafilatura") if TRAFILATURA_INSTALLED else None

try:
    import charset_normalizer

    _CHARSET_DETECTOR = True
except ImportError:  # NOSILENT: no detector; UTF-8 with replacement is the stated last resort
    _CHARSET_DETECTOR = False

_logger = get_logger(__name__)

__all__ = [
    "ARTICLE_OPTIONS",
    "JSON_INDENT",
    "POINTER_UNREADABLE",
    "SEARCH_VERSION",
    "TRAFILATURA_INSTALLED",
    "TRAFILATURA_VERSION",
    "WEB_SCHEMES",
    "page_article",
    "page_pointer",
    "page_written",
    "this_process",
]

#: The schemes a frame or a pointer can be read at; any other is not an article's address.
WEB_SCHEMES: Final[tuple[str, ...]] = ("http", "https")

#: what :func:`page_pointer` raises on markup or an address it cannot read: the stdlib HTML parser's
#: ``AssertionError`` on a declaration it cannot make sense of, and ``urljoin``'s ``ValueError``.
#: Anything else is a bug in the frame scan and propagates.
POINTER_UNREADABLE: Final[tuple[type[Exception], ...]] = (AssertionError, ValueError)

#: What :func:`page_article` records, and hands back, when a page's title and date could not be read at all.
_METADATA_UNREAD: Final[str] = "a page's metadata could not be read; the page is read without it"

#: What it records, and hands back, when a page's JSON-LD could not be read and the title came from its other markup.
_JSON_LD_UNREAD: Final[str] = "a page's JSON-LD could not be read; its title is read from its other markup"

#: One failure a job absorbed, as plain data: what it recorded, the failure type's module and qualified name, its
#: message, and its traceback.
type _Absorbed = tuple[str, str, str, str, str]

#: ``charset=`` in a ``Content-Type`` header.
_HEADER_CHARSET = re.compile(r"charset\s*=\s*[\"']?([A-Za-z0-9._:-]+)", re.I)
#: ``<meta charset=...>`` or ``<meta http-equiv=content-type content="...; charset=...">``.
_META_CHARSET = re.compile(rb"<meta[^>]+charset\s*=\s*[\"']?([A-Za-z0-9._:-]+)", re.I)
#: How far into a page a ``<meta>`` charset is looked for (the HTML standard's prescan reads 1,024).
_PRESCAN_BYTES: Final[int] = 4096

#: The options :func:`page_article` passes trafilatura: none, so its defaults at :data:`TRAFILATURA_VERSION`. The
#: record of what made a page's text names these, read from this one constant, so the two cannot drift. Read-only:
#: module state every caller shares is never changed in place.
ARTICLE_OPTIONS: Final[Mapping[str, Any]] = MappingProxyType({})

#: The indent :func:`page_written` shows JSON that parses with, recorded as that converter's setting.
JSON_INDENT: Final[int] = 2

#: This package's installed version: what versions :func:`page_written`, the one converter 3tears-search owns.
SEARCH_VERSION: Final[str] = version("3tears-search")


def page_written(body: bytes, content_type: str, as_json: bool) -> tuple[str, str, CharsetSource, bool, str]:
    """A textual carrier, or a page's markup, as it came: decoded, and JSON that parses shown indented.

    It also answers the body's digest, made here from the bytes this job was handed, so it is never made on the
    caller's loop and the body crosses to a worker once.

    :param body: the carrier's bytes
    :ptype body: bytes
    :param content_type: the response's ``Content-Type`` header
    :ptype content_type: str
    :param as_json: whether it says it is JSON, so it is shown indented when it parses
    :ptype as_json: bool
    :return: the text, the charset it was decoded with, where that charset came from (a ``CharsetSource``),
        whether it is JSON that does not parse, and the body's SHA-256 in hex
    :rtype: tuple[str, str, CharsetSource, bool, str]
    """
    digest = body_sha256(body)
    decoded, charset, source = _decode(body, content_type)
    if not as_json:
        return decoded, charset, source, False, digest
    try:
        return json.dumps(json.loads(decoded), indent=JSON_INDENT, ensure_ascii=False), charset, source, False, digest
    except ValueError:
        # NOSILENT: JSON that does not parse is still the text the site sent, and is shown as sent (the caller notes it)
        return decoded, charset, source, True, digest


def page_article(
    body: bytes, content_type: str, url: str
) -> tuple[
    str, str, CharsetSource, str | None, str | None, str | None, tuple[_Absorbed, ...], tuple[str, int] | None, str
]:
    """A page's article, title and publication day, from one parse of its markup, and the body's digest.

    The title and day are read only when there is text, since a page with none is not read at all. A failure reading
    them is absorbed: the page is still read, and the answer says it was read without them (the failure's type name,
    never its message, which can quote the page).

    :param body: the page's bytes
    :ptype body: bytes
    :param content_type: the response's ``Content-Type`` header
    :ptype content_type: str
    :param url: the address that answered, which htmldate reads a day from unless the page names its own address
    :ptype url: str
    :return: the article's text (``""`` when the extractor found none); the charset the page was decoded with;
        where that charset came from (a ``CharsetSource``); the title and the day (``YYYY-MM-DD``, midnight UTC,
        ISO), each None when the page does not say; the type name of the failure that kept the title and day from
        being read, or None; every failure absorbed reading them (each a failure's record, its type's module and
        qualified name, its message and its traceback); the host name and process id this ran in where it absorbed
        any, else None; and the body's SHA-256 in hex, made here from the bytes this job was handed so it is never
        made on the caller's loop
    :rtype: tuple[str, str, CharsetSource, str | None, str | None, str | None, tuple[_Absorbed, ...], tuple[str, int] | None, str]
    """
    digest = body_sha256(body)
    markup, charset, source = _decode(body, content_type)
    tree = trafilatura.load_html(markup)
    # trafilatura extracts from a copy of a tree it is handed, so the tree is still whole for the title and day
    text = (trafilatura.extract(tree, **ARTICLE_OPTIONS) or "") if tree is not None else ""
    if not text or tree is None:
        return text, charset, source, None, None, None, (), None, digest
    absorbed: list[_Absorbed] = []
    try:
        title, day = _page_facts(tree, url, absorbed)
    except Exception as exc:  # noqa: BLE001 -- metadata is extra: the page is still read, and says it was read without it
        contain(exc, log=_logger, what=_METADATA_UNREAD)
        absorbed.append(_carried(exc, _METADATA_UNREAD))
        return text, charset, source, None, None, type(exc).__name__, tuple(absorbed), this_process(), digest
    return (
        text,
        charset,
        source,
        title,
        None if day is None else day.isoformat(),
        None,
        tuple(absorbed),
        this_process() if absorbed else None,
        digest,
    )


def _page_facts(tree: object, url: str, absorbed: list[_Absorbed]) -> tuple[str | None, datetime | None]:
    """A page's own title and publication date, read from its parsed tree.

    The title is read the way ``trafilatura.metadata.extract_metadata`` reads it -- meta tags, then JSON-LD, then the
    page's headings -- and the date by htmldate's ordinary search, given the page's address. ``extract_metadata``
    itself is not called: it parses again and reads an author, a site name, categories, tags and a licence nobody here
    records, with the extensive date search on, which together cost more than the text. The four trafilatura
    functions used are the ones ``extract_metadata`` calls, outside the module's ``__all__``; a trafilatura that
    renamed one fails this package's tests, not a reader's page.

    :param tree: the page's lxml tree, from ``trafilatura.load_html`` (lxml ships no type stubs)
    :ptype tree: lxml.html.HtmlElement
    :param url: the address that answered, read for a day when the page names no address of its own
    :ptype url: str
    :param absorbed: where a failure this read absorbs is added, so the caller hands back every one
    :ptype absorbed: list[_Absorbed]
    :return: the title and the date, each None when the page does not say
    :rtype: tuple[str | None, datetime | None]
    :raises Exception: whatever trafilatura or htmldate raised reading the page; the caller reads the page without
        them and says so, since "the page does not say" is a different answer
    """
    found = trafilatura.metadata.examine_meta(tree)
    try:
        found = trafilatura.metadata.extract_meta_json(tree, found)
    except Exception as exc:  # noqa: BLE001 -- trafilatura's own metadata read contains its JSON-LD reader too, the part that breaks
        contain(exc, log=_logger, what=_JSON_LD_UNREAD)
        absorbed.append(_carried(exc, _JSON_LD_UNREAD))
    if not found.title:
        found.title = trafilatura.metadata.extract_title(tree)
    found.url = found.url or trafilatura.metadata.extract_url(tree, url)
    found.clean_and_trim()
    params = trafilatura.settings.set_date_params(extensive=False)
    day = htmldate.find_date(tree, **{**params, "url": found.url})
    return (found.title or None), _day(day)


def _carried(exc: Exception, what: str) -> _Absorbed:
    """A failure a job absorbed, as plain text that crosses to the caller's process.

    A worker hands back plain data only, never an object, so the failure is its type's module and qualified name, its
    message, and its traceback as text; the caller rebuilds a built-in type from them.

    :param exc: the failure
    :ptype exc: Exception
    :param what: the record's message
    :ptype what: str
    :return: the failure, plain
    :rtype: _Absorbed
    """
    kind = type(exc)
    return what, kind.__module__, kind.__qualname__, str(exc), "".join(traceback.format_exception(exc))


def this_process() -> tuple[str, int]:
    """The host and process this runs in: a process id alone repeats across containers.

    Asked only of a read that absorbed a failure, to tell whether it was recorded here or in a worker. A test runner
    that keeps results keeps none that asked the host its name, and one asked as a module loads counts against every
    test of the process, so it is asked neither for a page that reads clean nor at import.

    :return: the host name and the process id
    :rtype: tuple[str, int]
    """
    return socket.gethostname(), os.getpid()


def page_pointer(body: bytes, content_type: str, base: str) -> tuple[str | None, int, bool]:
    """Where a thin page says its article is, how many frames it holds, and whether it said so outright.

    ``citation_pdf_url`` is the page saying outright where its article is, so
    it wins; otherwise the page's first ``iframe``, which is followed only
    when it is the page's one frame. An address that is not a web address
    (``about:blank``, ``javascript:``, ``data:``) holds no article: a frame with
    one is a placeholder an ad or an embed fills in later, so it is neither the
    pointer nor counted among the frames, and a ``citation_pdf_url`` with one is
    passed over for the frames. A frame address that will not split is dropped the
    same way, so it cannot hide a readable frame beside it; only when no frame
    address on the page splits is that an answer of its own.

    :param body: the page's bytes
    :ptype body: bytes
    :param content_type: the response's ``Content-Type`` header
    :ptype content_type: str
    :param base: the URL the page answered from, to resolve relative addresses
    :ptype base: str
    :return: the absolute URL (None when the page points nowhere), the frame count, and
        whether the URL came from ``citation_pdf_url``
    :rtype: tuple[str | None, int, bool]
    :raises AssertionError: from the stdlib HTML parser, which reports a declaration it cannot
        make sense of that way; the caller says the frames could not be looked for, since
        "points nowhere" is a different answer
    :raises ValueError: from ``urljoin``, on a ``citation_pdf_url`` that will not split, or when
        no frame address on the page splits (``http://[::1``)
    """
    markup, _, _ = _decode(body, content_type)
    parser = _FramesAndPointers()
    parser.feed(markup)
    parser.close()
    frames: list[str] = []
    resolved = False
    unsplit: ValueError | None = None
    for src in parser.frames:
        try:
            url = urljoin(base, src)
        except ValueError as exc:
            unsplit = unsplit or exc
            continue
        resolved = True
        if urlsplit(url).scheme in WEB_SCHEMES:
            frames.append(url)
    if unsplit is not None and not resolved:
        raise unsplit
    cited = urljoin(base, parser.citation_pdf) if parser.citation_pdf else None
    if cited is not None and urlsplit(cited).scheme in WEB_SCHEMES:
        return cited, len(frames), True
    if frames:
        return frames[0], len(frames), False
    return None, 0, False


def _day(value: object) -> datetime | None:
    """A ``YYYY-MM-DD`` string as midnight UTC on that day, or None.

    :param value: what the page's metadata held
    :ptype value: object
    :return: the day, timezone-aware
    :rtype: datetime | None
    """
    if not isinstance(value, str):
        return None
    try:
        return datetime.strptime(value.strip()[:10], "%Y-%m-%d").replace(tzinfo=UTC)
    except ValueError:
        # NOSILENT: a page date that is not a day is a page with no date, the documented None
        return None


def _decode(body: bytes, content_type: str) -> tuple[str, str, CharsetSource]:
    """Decode a page by what it says it is, then what it looks like.

    The header's ``charset`` first, then a byte-order mark, then a ``<meta>``
    charset near the top, then UTF-8 if the bytes are valid UTF-8, then the
    detector trafilatura already depends on. Read as UTF-8 regardless, a page
    in Windows-1252 or Shift JIS came back as replacement characters.

    :param body: the page's bytes
    :ptype body: bytes
    :param content_type: the response's ``Content-Type`` header
    :ptype content_type: str
    :return: the text, the charset it was decoded with, and where that charset came from (a ``CharsetSource``:
        ``header``, ``byte-order-mark``, ``meta``, ``utf-8-valid``, ``detected``, ``utf-8-replacement``)
    :rtype: tuple[str, str, CharsetSource]
    """
    for name, source in _declared_charsets(body, content_type):
        try:
            return body.decode(name), codecs.lookup(name).name, source
        except LookupError, UnicodeDecodeError:
            # NOSILENT: a charset the page names wrongly or that Python lacks; the next candidate is tried
            continue
    try:
        return body.decode("utf-8"), "utf-8", "utf-8-valid"
    except UnicodeDecodeError:
        # NOSILENT: not UTF-8, so the detector below decides
        pass
    if _CHARSET_DETECTOR:
        best = charset_normalizer.from_bytes(body).best()
        if best is not None and best.encoding:
            return str(best), codecs.lookup(best.encoding).name, "detected"
    return body.decode("utf-8", errors="replace"), "utf-8", "utf-8-replacement"


def _declared_charsets(body: bytes, content_type: str) -> list[tuple[str, CharsetSource]]:
    """The charsets a page declares, most authoritative first, each with where it was declared.

    :param body: the page's bytes
    :ptype body: bytes
    :param content_type: the response's ``Content-Type`` header
    :ptype content_type: str
    :return: candidate charset names, each with its ``CharsetSource`` (``header``, ``byte-order-mark``, ``meta``)
    :rtype: list[tuple[str, CharsetSource]]
    """
    names: list[tuple[str, CharsetSource]] = []
    header = _HEADER_CHARSET.search(content_type or "")
    if header:
        names.append((header.group(1), "header"))
    for mark, name in (
        (codecs.BOM_UTF8, "utf-8-sig"),
        (codecs.BOM_UTF16_LE, "utf-16"),
        (codecs.BOM_UTF16_BE, "utf-16"),
    ):
        if body.startswith(mark):
            names.insert(0, (name, "byte-order-mark"))
    meta = _META_CHARSET.search(body[:_PRESCAN_BYTES])
    if meta:
        names.append((meta.group(1).decode("ascii", errors="ignore"), "meta"))
    return names


class _FramesAndPointers(HTMLParser):
    """Collects a page's ``iframe`` sources and its ``citation_pdf_url``."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.frames: list[str] = []
        self.citation_pdf: str | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        named = {key.lower(): (value or "") for key, value in attrs}
        if tag == "iframe" and named.get("src", "").strip():
            self.frames.append(named["src"].strip())
        elif tag == "meta" and named.get("name", "").lower() == "citation_pdf_url" and named.get("content"):
            self.citation_pdf = self.citation_pdf or named["content"].strip()
