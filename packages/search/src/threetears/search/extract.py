"""Extract -- a carrier, to the information in it (§3.5, Phase 2 item 4).

One candidate in, the same candidate out with its content slot filled and
its extraction status recorded. The web path reads HTML here; any other
carrier is read by a :class:`CarrierReader` the caller passes, so this
package never imports a document library (a PDF reader lives with the host
that has one).

**A candidate that already carries content is untouched, and costs
nothing** (SR-A2). Tavily returns page text with the search response; the
bytes are bought and re-fetching them would pay twice for a worse copy.
This is checked before anything else, including robots -- a fetch that will
not happen needs no permission.

**Everything reaches the network through the injected
:class:`~threetears.search.contracts.transport.FetchTransport`** (P9, SR-L4,
D19): the page, ``robots.txt``, and a thin page's frame too. A fetched URL is
candidate-derived -- the one class of URL in this package a caller can
influence without touching deployment config -- so the D21 guards bind
hardest here, and a second path to the same hosts would be a second, weaker
set of them.

**Per-candidate outcomes are recorded, not raised.** A page that 404s, a
cap that refuses, a robots file that says no: each comes back as a
candidate whose ``extraction_status`` facet says what happened, with the
reason and the next step in words (:data:`EXTRACTION_REASON_FACET`,
:data:`EXTRACTION_NEXT_STEP_FACET`), because one unreadable page must never
take down the extraction of a set. What *does* raise is a configuration
defect that would refuse every candidate identically -- the missing
``[extract]`` extra below.

Rulings taken in this module, recorded here per the Gate A precedent:

- **A missing ``[extract]`` extra raises**
  :class:`~threetears.search.contracts.errors.LocalCapExceeded` **with
  scope** :data:`EXTRACTOR_UNAVAILABLE_SCOPE`.
- **Robots fails closed, and says which way it failed** (D12). A 4xx for
  ``robots.txt`` means no rules exist, so the fetch proceeds. A 2xx is
  parsed whatever content type it declares: a site that serves its app
  shell for every path answers ``/robots.txt`` with ``text/html``, and
  refusing that as "the site refused" told the reader something false. A
  5xx, a timeout or a transport failure means the rules are *unknown*: the
  candidate is recorded ``failed`` with "robots.txt could not be read
  (...)" and "try again", never ``refused``, because the site said no such
  thing. Whether unknown rules may be read past is one deployment setting
  (``robots_unreadable``), ``deny`` by default, never a per-call choice.
- **The robots read has its own bound**,
  :data:`DEFAULT_ROBOTS_TIMEOUT_SECONDS`, apart from the page's: a robots
  file that hangs must not spend the page's time.
- **A thin page may follow one frame, once.** When the caller asks
  (``thin_page_chars``), a page whose readable text is shorter than that
  and which points at its article -- a ``citation_pdf_url`` meta, or a
  single ``iframe`` -- is followed one level, only on the same registrable
  site, through this transport, with robots asked for the frame's URL, out
  of the byte cap and the time budget the first fetch already drew on.
  Anything else is recorded ``failed`` with "only the page's menu was
  readable; the article is at <url>", and the little the page did hold is
  kept on :data:`EXTRACTION_THIN_TEXT_FACET` so nothing is lost.
- **Escalation is a parameter, not a fallback.** Passing ``heavy_fetcher``
  says *use it for this candidate*; Extract never reaches for it after an
  ordinary fetch fails.
- **The robots memo lives and dies inside one call** (§3.5). It is not a
  response cache and D14 is untouched.
- **Every response received leaves a record** (#1469,
  :class:`~threetears.search.contracts.FetchRecord`), made when its facts are
  known: the body's fingerprints when it arrives, the converter, decoding and
  coverage when the converter returns. A fetch that got no response (a
  timeout, a refusal before the body, robots) has none; its facets say why.
- **A page is read in one job, from one parse**
  (:func:`~threetears.search.page_read.page_article`): its text, title and
  date come from one lxml tree, and the date is htmldate's ordinary search
  given the address that answered unless the page names its own address,
  never its extensive search.
- **A worker's death is not the page's failure.** A read whose worker
  process died is recorded ``failed`` with "the page could not be read: the
  process reading it stopped before it finished" and "try again"; a page
  the extractor found no text in is recorded ``failed`` with "the page has
  no readable text". The two reasons stay distinct, so a host's telemetry
  tells a lost worker from a page that could not be read.
"""

from __future__ import annotations

import builtins
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from concurrent.futures.process import BrokenProcessPool
from dataclasses import KW_ONLY, dataclass, field, replace
from datetime import UTC, datetime
from typing import Final, Literal
from urllib.parse import quote, urljoin, urlsplit
from urllib.robotparser import RobotFileParser

from pydantic import JsonValue, ValidationError

from threetears.interfaces.media import (
    EXTRACTION_STATUS_COMPLETE,
    EXTRACTION_STATUS_FAILED,
    EXTRACTION_STATUS_REFUSED,
    EXTRACTION_STATUS_UNCHANGED,
)
from threetears.observe import contain, get_logger
from threetears.search.contracts.candidate import Candidate, ContentSlot
from threetears.search.contracts.errors import LocalCapExceeded, SearchFailure, TimedOut
from threetears.search.contracts.fetch_record import (
    Converter,
    Decoding,
    FetchRecord,
    ReachedBy,
    TextCoverage,
)
from threetears.search.contracts.fidelity import FIDELITY_CONTENT
from threetears.search.contracts.spend import Spend
from threetears.search.contracts.transport import (
    FetchTransport,
    HeavyFetcher,
    TransportResponse,
    media_type_accepted,
)
from threetears.search.received import body_sha256
from threetears.search.workers import PageWorkers, run_job
from threetears.search.page_read import (
    ARTICLE_OPTIONS,
    JSON_INDENT,
    POINTER_UNREADABLE,
    SEARCH_VERSION,
    TRAFILATURA_INSTALLED,
    TRAFILATURA_VERSION,
    WEB_SCHEMES,
    page_article,
    page_pointer,
    page_written,
    this_process,
)

_logger = get_logger(__name__)

__all__ = [
    "DEFAULT_FETCH_TIME_BUDGET_SECONDS",
    "DEFAULT_MAX_BYTES",
    "DEFAULT_ROBOTS_TIMEOUT_SECONDS",
    "DEFAULT_THIN_PAGE_CHARS",
    "DEFAULT_USER_AGENT",
    "EXTRACTION_CHARSET_FACET",
    "EXTRACTION_FINAL_URL_FACET",
    "EXTRACTION_METHOD_FACET",
    "EXTRACTION_METHOD_SOURCE",
    "EXTRACTION_METHOD_TEXT",
    "EXTRACTION_NEXT_STEP_FACET",
    "EXTRACTION_NOTES_FACET",
    "EXTRACTION_REASON_FACET",
    "EXTRACTION_STATUS_FACET",
    "EXTRACTION_THIN_TEXT_FACET",
    "EXTRACTOR_UNAVAILABLE_SCOPE",
    "HTML_CONTENT_TYPES",
    "ROBOTS_UNREADABLE_ALLOW",
    "ROBOTS_UNREADABLE_DENY",
    "CarrierReader",
    "CarrierText",
    "CarrierUnreadable",
    "PageWorkers",
    "RobotsUnreadable",
    "extract",
    "robots_agent_token",
    "same_site",
]

#: Default cap on one fetched page. Two megabytes reads the long tail of
#: real article pages and refuses the video somebody linked as "the report".
DEFAULT_MAX_BYTES: Final[int] = 2 * 1024 * 1024

#: What this package calls itself to a robots file when the caller names no
#: one. A deployment passes its own name (``user_agent``), and the transport
#: it injects sends the same one.
DEFAULT_USER_AGENT: Final[str] = "3tears-search"

#: How long the read of ``robots.txt`` may take, on its own bound.
DEFAULT_ROBOTS_TIMEOUT_SECONDS: Final[float] = 5.0

#: The time a fetch and a thin page's frame share, when the caller states no
#: bound of its own: what is left of it is all the frame may spend.
DEFAULT_FETCH_TIME_BUDGET_SECONDS: Final[float] = 30.0

#: Readable text under this many characters makes a page thin, for a caller
#: that turns frame-following on and names no size of its own.
DEFAULT_THIN_PAGE_CHARS: Final[int] = 1000

#: Unreadable robots rules are honoured as a refusal to read (the default).
ROBOTS_UNREADABLE_DENY: Final[str] = "deny"
#: Unreadable robots rules are read past, by a deployment that says so.
ROBOTS_UNREADABLE_ALLOW: Final[str] = "allow"

type RobotsUnreadable = Literal["deny", "allow"]

#: Media types the web path will read as a page: markup, through the extractor.
HTML_CONTENT_TYPES: Final[tuple[str, ...]] = (
    "text/html",
    "application/xhtml+xml",
)

#: Media types read as text, as written: every ``text/*`` that is not a page (plain text, CSS,
#: CSV, XML, JavaScript, Markdown), JSON, XML, YAML, NDJSON, JavaScript, and any ``application``
#: type with a ``+json`` or ``+xml`` suffix (RSS, Atom, JSON-LD). Entries are gate entries
#: (:func:`~threetears.search.contracts.media_type_accepted`): a prefix, or a prefix and a suffix.
#: A stylesheet, a sitemap or an API's answer is what the reader asked to see, and none of it needs
#: a library to read; JSON that parses is shown indented. The suffixes stay inside ``application/``
#: so an image stays refused: ``image/svg+xml`` is XML, and it is still an image, which can carry
#: scripts.
_TEXT_CONTENT_TYPES: Final[tuple[str, ...]] = (
    "text/",
    "application/json",
    "application/xml",
    "application/javascript",
    "application/x-javascript",
    "application/ecmascript",
    "application/yaml",
    "application/x-yaml",
    "application/x-ndjson",
    "application/*+json",
    "application/*+xml",
)

#: :attr:`Candidate.facets` key carrying the ``threetears.interfaces.media`` ``EXTRACTION_STATUS_*`` vocabulary.
EXTRACTION_STATUS_FACET: Final[str] = "extraction_status"

#: :attr:`Candidate.facets` key carrying why an extraction was refused or failed, in a sentence a
#: person can read: the status alone says "refused" for robots, a content type and a size cap
#: alike, and a caller cannot tell its reader which one stopped the read.
EXTRACTION_REASON_FACET: Final[str] = "extraction_reason"

#: :attr:`Candidate.facets` key carrying what the reader can do next about a read that did not
#: happen ("try again", "find the same facts on another site"), apart from the reason.
EXTRACTION_NEXT_STEP_FACET: Final[str] = "extraction_next_step"

#: :attr:`Candidate.facets` key carrying the URL that actually answered, after redirects or a
#: followed frame -- which is not always the one asked for.
EXTRACTION_FINAL_URL_FACET: Final[str] = "final_url"

#: :attr:`Candidate.facets` key carrying the character set the page was decoded with.
EXTRACTION_CHARSET_FACET: Final[str] = "charset"

#: :attr:`Candidate.facets` key carrying what the reader should know about how the text was
#: got, one sentence each (a followed frame, a PDF read only in part).
EXTRACTION_NOTES_FACET: Final[str] = "extraction_notes"

#: :attr:`Candidate.facets` key carrying the little a thin page did hold, when its frame could
#: not be followed: the read is failed, and this keeps the text from being lost with it.
EXTRACTION_THIN_TEXT_FACET: Final[str] = "readable_text"

#: HTTP's "your copy is still current" (D30).
_STATUS_NOT_MODIFIED: Final[int] = 304

#: :attr:`Candidate.facets` key carrying *how* the text was produced (SR-B6).
EXTRACTION_METHOD_FACET: Final[str] = "extraction_method"

#: :data:`EXTRACTION_METHOD_FACET` value for a textual carrier handed back as written.
EXTRACTION_METHOD_TEXT: Final[str] = "text"

#: :data:`EXTRACTION_METHOD_FACET` value for a page's markup handed back in place of its article
#: (``source``).
EXTRACTION_METHOD_SOURCE: Final[str] = "source"

#: Refusal identity for a call the ``[extract]`` extra is not installed for.
EXTRACTOR_UNAVAILABLE_SCOPE: Final[str] = "extractor-unavailable"

#: What the ``[extract]`` extra installs, named in the refusal.
_EXTRACT_EXTRA: Final[str] = "3tears-search[extract]"

#: Method name recorded when trafilatura produced the text.
_METHOD_TRAFILATURA: Final[str] = "trafilatura"

#: Method name recorded when a caller's heavy fetcher produced the carrier.
_METHOD_HEAVY: Final[str] = "trafilatura+rendered"

#: The converter :func:`~threetears.search.page_read.page_written` is recorded as: what reads a textual carrier, or a
#: page's markup, as written. Read off the function, so a move renames the record with it.
_PAGE_WRITTEN: Final[str] = f"{page_written.__module__}.{page_written.__qualname__}"

#: The note on a page's source fetched as served, and on one a heavy fetcher rendered first.
_SOURCE_FETCHED_NOTE: Final[str] = (
    "This is the page's HTML as fetched, not its article; scripts that run later are not run."
)
_SOURCE_RENDERED_NOTE: Final[str] = (
    "This is the page's HTML after a browser rendered it and ran its scripts, not its article and not the HTML "
    "as served."
)

#: The cap scopes the standalone transport refuses under (``standalone.RESPONSE_BYTES_SCOPE``
#: and ``standalone.CONTENT_TYPE_SCOPE``), spelled here because this module must not import the
#: ``[standalone]`` extra; a test holds the two spellings equal.
_RESPONSE_BYTES_SCOPE: Final[str] = "response-bytes"
_CONTENT_TYPE_SCOPE: Final[str] = "content-type"

#: Cap on a ``robots.txt`` read. Google's own limit, and generous.
_ROBOTS_MAX_BYTES: Final[int] = 512 * 1024

#: Characters a URL keeps when it is percent-encoded for a sentence: what RFC 3986 reserves, and ``%``.
_URL_SAFE: Final[str] = ":/?#[]@!$&'()*+,;=%~"

#: The longest frame address a sentence carries.
_SHOWN_URL_CHARS: Final[int] = 500

#: The least time worth spending on a frame; less than this left and it is not followed.
_FRAME_MINIMUM_SECONDS: Final[float] = 1.0

#: :data:`EXTRACTION_REASON_FACET` of a read whose worker process died, and what next: the worker is replaced at the
#: next read. Never the reason a page the extractor could not read is recorded with, so a host tells the two apart.
_READER_DIED_REASON: Final[str] = "the page could not be read: the process reading it stopped before it finished"
_READER_DIED_NEXT_STEP: Final[str] = "try again"


@dataclass(frozen=True, slots=True)
class CarrierText:
    """What a :class:`CarrierReader` made of one carrier, and how much of it.

    Only the reader knows whether it read all of its carrier, so it says so: there is no default. A paged carrier
    gives its page counts too, and a short read of one is not whole (:class:`~threetears.search.contracts.TextCoverage`).

    :ivar text: the readable text
    :ivar title: the carrier's own title, when it states one
    :ivar published_at: when it says it was made, timezone-aware, when it says
    :ivar notes: what the reader should know about how the text was got, one sentence each
    :ivar whole: whether the text covers the whole carrier: False when the reader stopped short (a page limit)
    :ivar pages_read: pages read, for a paged carrier
    :ivar pages_total: the carrier's pages, for a paged carrier
    """

    text: str
    title: str | None = None
    published_at: datetime | None = None
    notes: tuple[str, ...] = ()
    _: KW_ONLY
    whole: bool
    pages_read: int | None = None
    pages_total: int | None = None

    def __post_init__(self) -> None:
        """Refuse an answer whose coverage contradicts itself, where the reader makes it.

        Checked by :class:`~threetears.search.contracts.TextCoverage`'s own rules, so the reader's answer and the
        record it becomes are held to one rule, not two copies of it.

        :raises ValueError: when the page counts and ``whole`` disagree (whole, with fewer pages read than the carrier
            has; one count without the other; more pages read than it has)
        """
        try:
            TextCoverage(
                characters=len(self.text), whole=self.whole, pages_read=self.pages_read, pages_total=self.pages_total
            )
        except ValidationError as exc:
            detail = "; ".join(str(error.get("ctx", {}).get("error", error["msg"])) for error in exc.errors())
            raise _ContradictoryCoverage(detail) from exc


class _ContradictoryCoverage(ValueError):
    """A :class:`CarrierText` whose coverage contradicts itself: the reader's defect, failing its own carrier only."""


class CarrierUnreadable(Exception):
    """A :class:`CarrierReader` could not read its carrier, and says why and what next.

    :param reason: why, in a sentence a person can read
    :ptype reason: str
    :param next_step: what the reader can do about it
    :ptype next_step: str | None
    :param refused: whether a limit declined the read (``refused``) rather than the read
        breaking (``failed``)
    :ptype refused: bool
    """

    def __init__(self, reason: str, *, next_step: str | None = None, refused: bool = False) -> None:
        super().__init__(reason)
        self.reason = reason
        self.next_step = next_step
        self.refused = refused


@dataclass(frozen=True, slots=True)
class CarrierReader:
    """A reader for a carrier the web path does not read itself -- a PDF, say.

    The caller owns the library that reads it; this package owns the fetch,
    robots, the caps and the record. The reader names itself (:attr:`converter`),
    so the record of every text it makes says what made it.

    :ivar kind: what the carrier is called in a sentence ("PDF")
    :ivar media_types: the declared media types it reads, as prefixes
    :ivar max_bytes: the most of one such carrier the fetch reads
    :ivar converter: the reader's name, version and every setting that changes its output; a version is required
    :ivar read: the reader itself; raises :class:`CarrierUnreadable` when it cannot
    """

    kind: str
    media_types: tuple[str, ...]
    max_bytes: int
    converter: Converter
    read: Callable[[bytes], Awaitable[CarrierText]] = field(compare=False)

    def __post_init__(self) -> None:
        """Refuse a reader that does not say which version of it made the text.

        :raises ValueError: when :attr:`converter` names no version
        """
        if self.converter.version is None:
            raise ValueError(f"the {self.kind} reader's converter {self.converter.name!r} must name its version")

    def reads(self, media_type: str | None) -> bool:
        """Whether this reader takes a carrier declared as ``media_type``."""
        return media_type_accepted(media_type, self.media_types)


@dataclass(frozen=True, slots=True)
class _Read:
    """One carrier read through: its text and what is known about it."""

    text: str
    response: TransportResponse
    title: str | None
    published_at: datetime | None
    charset: str | None
    notes: tuple[str, ...]
    method: str
    #: the record of the carrier this text came from
    record: FetchRecord
    frame: str | None = None
    #: records of carriers received before this one whose text was not kept: the thin page a frame was read for
    earlier: tuple[FetchRecord, ...] = ()


@dataclass(frozen=True, slots=True)
class _Unread:
    """One carrier that was not read, with the record it earns."""

    status: str
    reason: str
    next_step: str | None = None
    #: the response, when one came back -- a page that turned out thin still has a body
    response: TransportResponse | None = None
    #: the record of every carrier whose response arrived, in order; empty when none did
    records: tuple[FetchRecord, ...] = ()


@dataclass(frozen=True, slots=True)
class _Arrival:
    """A carrier's response, the moment it arrived, and how it was asked for: what every record of it starts from."""

    response: TransportResponse
    url: str
    acquisition: Literal["served", "rendered"]
    at: datetime
    reached_by: ReachedBy
    reached_from: str | None
    #: the decoded body's SHA-256 in hex, made in the host's workers (never on the loop: a 20 MB PDF is ~9 ms of it);
    #: None until it is made, and for a body the transport could not decode
    body_sha256: str | None = None

    def record(
        self,
        *,
        converter: Converter | None = None,
        decoding: Decoding | None = None,
        coverage: TextCoverage | None = None,
        reason: str | None = None,
    ) -> FetchRecord:
        """The record of this carrier: its body's facts, and what (if anything) made text of it.

        :param converter: what turned the bytes into text, when something did
        :ptype converter: Converter | None
        :param decoding: the charset the text was decoded with, when the converter decodes by charset
        :ptype decoding: Decoding | None
        :param coverage: how much of the carrier the text covers, when text was made
        :ptype coverage: TextCoverage | None
        :param reason: why the bytes made no text that is kept, when they did not
        :ptype reason: str | None
        :return: the record
        :rtype: FetchRecord
        """
        response = self.response
        # the body facts are of a decoded body: none when the transport could not decode one
        decoded = response.content_undecodable is None
        if decoded and self.body_sha256 is None:
            raise RuntimeError("a decoded body's record was asked for before its digest was made (_digested)")
        body = response.body
        # the received facts are the transport's, never re-derived here, and only for bytes that crossed the wire
        wire = self.acquisition == "served"
        return FetchRecord(
            url=self.url,
            reached_by=self.reached_by,
            reached_from=self.reached_from,
            acquisition=self.acquisition,
            fetched_at=self.at,
            status_code=self.response.status_code,
            final_url=self.response.final_url or self.url,
            media_type=_declared_type(self.response),
            body_sha256=self.body_sha256 if decoded else None,
            body_length=len(body) if decoded else None,
            body_complete=response.body_complete if decoded else None,
            received_sha1_base32=response.received_sha1_base32 if wire else None,
            received_length=response.received_length if wire else None,
            content_encoding=response.content_encoding if wire else None,
            converter=converter,
            decoding=decoding,
            coverage=coverage,
            reason=reason,
        )

    def coverage(
        self, text: str, *, read_all: bool, pages_read: int | None = None, pages_total: int | None = None
    ) -> TextCoverage:
        """How much of this carrier ``text`` covers: whole only when the converter read all of a body that was whole.

        :param text: the text made
        :ptype text: str
        :param read_all: whether the converter read all of what it was given
        :ptype read_all: bool
        :param pages_read: pages read, for a paged carrier
        :ptype pages_read: int | None
        :param pages_total: the carrier's pages, for a paged carrier
        :ptype pages_total: int | None
        :return: the coverage
        :rtype: TextCoverage
        """
        return TextCoverage(
            characters=len(text),
            whole=read_all and self.response.body_complete,
            pages_read=pages_read,
            pages_total=pages_total,
        )


async def extract(
    candidate: Candidate,
    *,
    transport: FetchTransport,
    max_bytes: int = DEFAULT_MAX_BYTES,
    timeout_seconds: float | None = None,
    respect_robots: bool = True,
    user_agent: str = DEFAULT_USER_AGENT,
    heavy_fetcher: HeavyFetcher | None = None,
    revalidate: bool = False,
    robots_timeout_seconds: float = DEFAULT_ROBOTS_TIMEOUT_SECONDS,
    robots_unreadable: RobotsUnreadable = "deny",
    readers: Sequence[CarrierReader] = (),
    thin_page_chars: int | None = None,
    source: bool = False,
    workers: PageWorkers | None = None,
) -> Candidate:
    """Fill one candidate's content slot from its carrier.

    **Conditional revalidation (D30 / SR-M4) is opt-in and must not be
    inferred**; see the module docstring. Nothing is stored here, by anyone,
    ever (D14).

    :param candidate: the candidate to extract; untouched when it already carries content
        (SR-A2), unless ``revalidate`` is set and it carries a validator
    :ptype candidate: Candidate
    :param transport: the injected byte-capped fetch seam; used for the carrier, ``robots.txt``
        and a followed frame
    :ptype transport: FetchTransport
    :param max_bytes: hard cap on a fetched page (SR-G5); a reader's carrier has its own
    :ptype max_bytes: int
    :param timeout_seconds: per-fetch bound; None uses the transport's configured value
        (SR-G1). It is also the time a page and its frame share
    :ptype timeout_seconds: float | None
    :param respect_robots: honour ``robots.txt`` (D12's default); deployment config, never a
        per-call choice
    :ptype respect_robots: bool
    :param user_agent: the agent name robots rules are matched against; the deployment's own,
        the same one its transport sends
    :ptype user_agent: str
    :param heavy_fetcher: when given, the carrier is fetched through it -- the caller's explicit
        choice for this candidate, never an automatic fallback
    :ptype heavy_fetcher: HeavyFetcher | None
    :param revalidate: send a conditional request for a candidate that carries content and a
        validator
    :ptype revalidate: bool
    :param robots_timeout_seconds: the robots read's own bound
    :ptype robots_timeout_seconds: float
    :param robots_unreadable: what a robots file that cannot be read means: ``deny`` (the
        default) records the read failed, ``allow`` reads the page anyway. Deployment config
    :ptype robots_unreadable: RobotsUnreadable
    :param readers: readers for carriers that are not pages, each with its own media types and
        cap
    :ptype readers: Sequence[CarrierReader]
    :param thin_page_chars: when set, a page with less readable text than this that points at
        its article follows it one level (module docstring); None never follows
    :ptype thin_page_chars: int | None
    :param source: hand a page back as the markup that was fetched, not its extracted article,
        for a reader checking markup, scripts, forms or meta tags. Through ``heavy_fetcher`` that
        markup is the rendered page, after its scripts ran, and the note on it says so. A page's
        frame is not followed when its source is asked for; text and readers' carriers read as
        they always do
    :ptype source: bool
    :param workers: where a fetched carrier is read to text (:class:`PageWorkers`), so the CPU of
        decoding and extracting it never holds the caller's loop; None reads it on the caller's
        thread. A page is one job. A failure the read absorbs (its title and date unreadable) is
        recorded in this process, wherever the job ran. A worker that dies records the read failed,
        "try again", with a reason of its own (module docstring)
    :ptype workers: PageWorkers | None
    :return: the candidate with content, fidelity and extraction facets recorded; on a
        per-candidate failure, the candidate with its status, reason and next step and no new
        content. Either way :attr:`Candidate.fetches` holds a record of every carrier whose
        response arrived, and new content carries its own as :attr:`ContentSlot.fetch`
    :rtype: Candidate
    :raises threetears.search.contracts.errors.LocalCapExceeded: when the ``[extract]`` extra is
        not installed
    """
    if robots_unreadable not in (ROBOTS_UNREADABLE_DENY, ROBOTS_UNREADABLE_ALLOW):
        raise ValueError(f"robots_unreadable must be 'deny' or 'allow', got {robots_unreadable!r}")
    started = time.monotonic()
    conditional = _conditional_headers(candidate) if revalidate else {}
    if candidate.content is not None and not conditional:
        return candidate

    # A held text's validators belong to the carrier it came from: text a thin page's frame (or its
    # citation_pdf_url) supplied is revalidated at that carrier, never with its ETag sent to the page.
    held = candidate.content.fetch if conditional and candidate.content is not None else None
    followed = held is not None and held.reached_by != "address"
    url = held.url if held is not None and followed else _carrier_url(candidate)
    if url is None:
        return _marked(candidate, EXTRACTION_STATUS_FAILED, "it has no address to fetch")

    _require_extractor()
    rules = _Rules(
        transport=transport,
        user_agent=user_agent,
        respect_robots=respect_robots and heavy_fetcher is None,
        robots_timeout_seconds=robots_timeout_seconds,
        robots_unreadable=robots_unreadable,
    )
    robots_notes: list[str] = []
    refusal = await rules.permission(url, robots_notes)
    if refusal is not None:
        return _marked(candidate, refusal.status, refusal.reason, refusal.next_step)

    read = await _read_carrier(
        url,
        transport=transport,
        heavy_fetcher=heavy_fetcher,
        workers=workers,
        max_bytes=max_bytes,
        readers=readers,
        timeout_seconds=timeout_seconds,
        headers=conditional or None,
        reused=held,
        source=source,
        reached_by=held.reached_by if held is not None and followed else "address",
        reached_from=held.reached_from if held is not None and followed else None,
    )

    # The followed carrier answered neither 304 nor with text (moved, dropped, a stub): the page may now point at
    # another frame, or hold the article itself, so it is read afresh, as a first read is, with no validators.
    attempted: tuple[FetchRecord, ...] = ()
    if followed and isinstance(read, _Unread) and read.status != EXTRACTION_STATUS_UNCHANGED:
        attempted, followed = read.records, False
        url = _carrier_url(candidate)
        if url is None:
            return _marked(candidate, read.status, read.reason, read.next_step, fetches=attempted)
        refusal = await rules.permission(url, robots_notes)
        if refusal is not None:
            return _marked(candidate, refusal.status, refusal.reason, refusal.next_step, fetches=attempted)
        read = await _read_carrier(
            url,
            transport=transport,
            heavy_fetcher=heavy_fetcher,
            workers=workers,
            max_bytes=max_bytes,
            readers=readers,
            timeout_seconds=timeout_seconds,
            source=source,
        )

    if isinstance(read, _Unread) and read.status == EXTRACTION_STATUS_UNCHANGED and candidate.content is not None:
        revalidation = read.records[-1]
        return candidate.model_copy(
            update={
                "content": candidate.content.model_copy(update={"origin": "revalidated", "fetch": revalidation}),
                "facets": {**candidate.facets, EXTRACTION_STATUS_FACET: EXTRACTION_STATUS_UNCHANGED},
                "fetches": read.records,
            }
        )

    # text read as written, and a page's source, are never followed: only an extracted article is thin;
    # nor is a followed carrier read again at its own address (one that no longer answers sent the read
    # back to the page, above)
    if thin_page_chars is not None and heavy_fetcher is None and not followed:
        read = await _follow_a_thin_page(
            read,
            page_url=url,
            rules=rules,
            workers=workers,
            max_bytes=max_bytes,
            readers=readers,
            thin_page_chars=thin_page_chars,
            budget=_TimeBudget(
                started=started,
                seconds=timeout_seconds if timeout_seconds is not None else DEFAULT_FETCH_TIME_BUDGET_SECONDS,
            ),
            notes=robots_notes,
        )

    if isinstance(read, _Unread):
        kept: dict[str, JsonValue] = {}
        if isinstance(read, _UnreadWithText) and read.thin_text:
            kept[EXTRACTION_THIN_TEXT_FACET] = read.thin_text
        return _marked(
            candidate, read.status, read.reason, read.next_step, kept=kept, fetches=(*attempted, *read.records)
        )

    final_url = read.response.final_url or url
    facets: dict[str, JsonValue] = {
        **candidate.facets,
        EXTRACTION_STATUS_FACET: EXTRACTION_STATUS_COMPLETE,
        EXTRACTION_METHOD_FACET: read.method,
        EXTRACTION_FINAL_URL_FACET: final_url,
    }
    if read.charset:
        facets[EXTRACTION_CHARSET_FACET] = read.charset
    notes = [*robots_notes, *read.notes]
    if notes:
        facets[EXTRACTION_NOTES_FACET] = list(notes)
    update: dict[str, object] = {
        "content": ContentSlot(
            text=read.text,
            origin="later-fetch",
            mime_type=_declared_type(read.response),
            size_bytes=len(read.response.body),
            etag=_validator_header(read.response, "etag"),
            last_modified=_validator_header(read.response, "last-modified"),
            fetch=read.record,
        ),
        "fidelity_achieved": FIDELITY_CONTENT,
        "facets": facets,
        "fetches": (*attempted, *read.earlier, read.record),
    }
    if read.title and not candidate.title:
        update["title"] = read.title
    if read.published_at is not None and candidate.published_at is None:
        update["published_at"] = read.published_at
    return candidate.model_copy(update=update)


@dataclass(frozen=True, slots=True)
class _Rules:
    """How this call asks a site's permission: the transport, the name, the bound, the stance."""

    transport: FetchTransport
    user_agent: str
    respect_robots: bool
    robots_timeout_seconds: float
    robots_unreadable: RobotsUnreadable

    async def permission(self, url: str, notes: list[str]) -> _Unread | None:
        """``None`` when ``url`` may be read; otherwise the record a read that did not happen earns.

        :param url: the URL about to be fetched
        :ptype url: str
        :param notes: where a robots file read past under ``allow`` is said
        :ptype notes: list[str]
        :return: the refusal or failure, or None
        :rtype: _Unread | None
        """
        if not self.respect_robots:
            return None
        allowed, unreadable = await _robots_verdict(
            url,
            transport=self.transport,
            user_agent=self.user_agent,
            timeout_seconds=self.robots_timeout_seconds,
        )
        if unreadable is not None:
            reason = f"robots.txt could not be read ({unreadable})"
            if self.robots_unreadable == ROBOTS_UNREADABLE_ALLOW:
                notes.append(f"{reason}; this deployment reads a page whose robots.txt cannot be read.")
                return None
            return _Unread(EXTRACTION_STATUS_FAILED, reason, "try again")
        if not allowed:
            return _Unread(
                EXTRACTION_STATUS_REFUSED,
                "the site's robots.txt does not allow it to be read",
                "find the same facts on another site",
            )
        return None


@dataclass(frozen=True, slots=True)
class _TimeBudget:
    """The seconds a page and its frame share, counted from the start of the call."""

    started: float
    seconds: float

    def left(self) -> float:
        """What remains of the budget, never below zero."""
        return max(0.0, self.seconds - (time.monotonic() - self.started))


def _carrier_url(candidate: Candidate) -> str | None:
    """The locator the web path should read: the canonical one, else the first.

    :param candidate: the candidate being extracted
    :ptype candidate: Candidate
    :return: the URL to fetch, or None when the candidate carries no locator at all
    :rtype: str | None
    """
    for locator in candidate.locators:
        if locator.rel == "canonical":
            return locator.url
    return candidate.locators[0].url if candidate.locators else None


def _require_extractor() -> None:
    """Refuse, typed, when the HTML-to-text extractor is not installed.

    :return: nothing
    :rtype: None
    :raises threetears.search.contracts.errors.LocalCapExceeded: when the extra is not installed
    """
    if not TRAFILATURA_INSTALLED:
        raise LocalCapExceeded(
            f"extraction requires the {_EXTRACT_EXTRA} extra, which is not installed",
            spend=Spend(),
            remediation=f"install {_EXTRACT_EXTRA}",
            scope=EXTRACTOR_UNAVAILABLE_SCOPE,
        )


def _conditional_headers(candidate: Candidate) -> dict[str, str]:
    """The validators to send for this candidate, if it has any.

    :param candidate: the candidate whose stored validators to spend
    :ptype candidate: Candidate
    :return: conditional request headers, possibly empty
    :rtype: dict[str, str]
    """
    slot = candidate.content
    if slot is None:
        return {}
    headers: dict[str, str] = {}
    if slot.etag:
        headers["If-None-Match"] = slot.etag
    if slot.last_modified:
        headers["If-Modified-Since"] = slot.last_modified
    return headers


def _validator_header(response: TransportResponse, name: str) -> str | None:
    """Read one validator off a response, treating blank as absent.

    :param response: the fetched carrier
    :ptype response: TransportResponse
    :param name: the header name, lower-cased per the transport contract
    :ptype name: str
    :return: the header's value, or None when absent or blank
    :rtype: str | None
    """
    raw = response.headers.get(name)
    if raw is None:
        return None
    value = raw.strip()
    return value or None


async def _read_carrier(
    url: str,
    *,
    transport: FetchTransport,
    heavy_fetcher: HeavyFetcher | None,
    workers: PageWorkers | None,
    max_bytes: int,
    readers: Sequence[CarrierReader],
    timeout_seconds: float | None,
    headers: Mapping[str, str] | None = None,
    reused: FetchRecord | None = None,
    source: bool = False,
    reached_by: ReachedBy = "address",
    reached_from: str | None = None,
) -> _Read | _Unread:
    """Fetch one carrier and read it: a page through the extractor, text as written, anything else through its reader.

    Every response that arrives leaves a record (:class:`~threetears.search.contracts.FetchRecord`), made at the
    moment its facts are known: the body's when it arrives, the converter's when it returns.

    :param url: the carrier's address
    :ptype url: str
    :param transport: the ordinary byte-capped seam
    :ptype transport: FetchTransport
    :param heavy_fetcher: the caller's escalation, when they passed one
    :ptype heavy_fetcher: HeavyFetcher | None
    :param workers: where the carrier is read to text; None for here
    :ptype workers: PageWorkers | None
    :param max_bytes: the most of a page this read takes
    :ptype max_bytes: int
    :param readers: readers for carriers that are not pages
    :ptype readers: Sequence[CarrierReader]
    :param timeout_seconds: this fetch's bound
    :ptype timeout_seconds: float | None
    :param headers: conditional validators, or None
    :ptype headers: Mapping[str, str] | None
    :param reused: the record of the fetch whose text a 304 would let the caller keep, when it holds one
    :ptype reused: FetchRecord | None
    :param source: hand a page back as its markup rather than its article
    :ptype source: bool
    :param reached_by: how this carrier came to be fetched
    :ptype reached_by: ReachedBy
    :param reached_from: for a followed carrier, the URL that answered for the page that pointed here
    :ptype reached_from: str | None
    :return: what was read, or why nothing was
    :rtype: _Read | _Unread
    """
    largest = max([max_bytes, *(reader.max_bytes for reader in readers)])
    allowed = (
        HTML_CONTENT_TYPES + _TEXT_CONTENT_TYPES + tuple(media for reader in readers for media in reader.media_types)
    )
    try:
        response = await _fetch_carrier(
            url,
            transport=transport,
            heavy_fetcher=heavy_fetcher,
            max_bytes=largest,
            allowed_content_types=allowed,
            timeout_seconds=timeout_seconds,
            headers=headers,
        )
    except LocalCapExceeded as exc:
        return _cap_refusal(exc, largest=largest, max_bytes=max_bytes, readers=readers)
    except TimedOut:
        bound = f" within {timeout_seconds:g} s" if timeout_seconds is not None else " in time"
        return _Unread(EXTRACTION_STATUS_FAILED, f"the site did not answer{bound}", "try again")
    except SearchFailure as exc:
        return _Unread(
            EXTRACTION_STATUS_FAILED,
            f"the address could not be reached ({exc.message})",
            "check the address, or try again later",
        )
    arrival = _Arrival(
        response=response,
        url=url,
        acquisition="rendered" if heavy_fetcher is not None else "served",
        at=datetime.now(UTC),
        reached_by=reached_by,
        reached_from=reached_from,
    )

    if headers and response.status_code == _STATUS_NOT_MODIFIED:
        return _Unread(
            EXTRACTION_STATUS_UNCHANGED, "", response=response, records=(_revalidation(arrival, reused=reused),)
        )
    if not 200 <= response.status_code < 300:
        reason, next_step = _status_reason(response)
        # an undecodable body with no received bytes to record leaves no fact to keep, as for a 2xx (_undecodable)
        if _unrecorded_why(arrival) is not None:
            return _Unread(EXTRACTION_STATUS_FAILED, reason, next_step, response=response)
        digested = await _digested(arrival, workers)
        if isinstance(digested, _Unread):
            return digested
        return _Unread(
            EXTRACTION_STATUS_FAILED, reason, next_step, response=response, records=(digested.record(reason=reason),)
        )
    if response.content_undecodable is not None:
        return _undecodable(arrival)

    declared = _declared_type(response)
    reader = next((each for each in readers if each.reads(declared)), None)
    if reader is not None:
        digested = await _digested(arrival, workers)
        if isinstance(digested, _Unread):
            return digested
        return await _read_with(reader, digested)

    if len(response.body) > max_bytes:
        reason = f"the page is {_size(len(response.body))}, past the {_size(max_bytes)} a page may be"
        digested = await _digested(arrival, workers)
        if isinstance(digested, _Unread):
            return digested
        arrival = digested
        return _Unread(
            EXTRACTION_STATUS_REFUSED,
            reason,
            "find a shorter copy of it, or the same facts elsewhere",
            response=response,
            records=(arrival.record(reason=reason),),
        )
    content_type = response.headers.get("content-type", "")
    is_page = media_type_accepted(declared, HTML_CONTENT_TYPES)
    if (source and is_page) or (not is_page and media_type_accepted(declared, _TEXT_CONTENT_TYPES)):
        as_json = media_type_accepted(declared, ("application/json", "application/*+json"))
        try:
            written, charset, charset_source, unparsed, digest = await run_job(
                workers, page_written, response.body, content_type, as_json
            )
        except BrokenProcessPool as exc:
            return await _reader_died(exc, arrival, workers)
        arrival = replace(arrival, body_sha256=digest)
        return _as_written(
            written,
            unparsed_json=unparsed,
            arrival=arrival,
            converter=Converter(
                name=_PAGE_WRITTEN, version=SEARCH_VERSION, settings={"json_indent": JSON_INDENT} if as_json else {}
            ),
            decoding=Decoding(charset=charset, source=charset_source),
            declared=declared,
            source=source and is_page,
            rendered=heavy_fetcher is not None,
        )
    try:
        text, charset, charset_source, title, day, unread_facts, absorbed, read_in, digest = await run_job(
            workers, page_article, response.body, content_type, response.final_url or url
        )
    except BrokenProcessPool as exc:
        return await _reader_died(exc, arrival, workers)
    arrival = replace(arrival, body_sha256=digest)
    _record_from_elsewhere(absorbed, read_in)
    converter = Converter(name=_METHOD_TRAFILATURA, version=TRAFILATURA_VERSION, settings=dict(ARTICLE_OPTIONS))
    decoding = Decoding(charset=charset, source=charset_source)
    published_at: datetime | None = None if day is None else datetime.fromisoformat(day)
    notes: tuple[str, ...] = ()
    if unread_facts is not None:
        # the failure's type name, never its message: a message can quote the page, and this sentence reaches the reader
        notes = (f"The page's own title and date could not be read ({unread_facts}); it was read without them.",)
    method = _METHOD_HEAVY if heavy_fetcher is not None else _METHOD_TRAFILATURA
    coverage = arrival.coverage(text, read_all=True)
    if not text:
        reason = "the page has no readable text"
        return _Unread(
            EXTRACTION_STATUS_FAILED,
            reason,
            "it may be built by JavaScript, which the fetch does not run; find the same facts elsewhere",
            response=response,
            records=(arrival.record(converter=converter, decoding=decoding, coverage=coverage, reason=reason),),
        )
    return _Read(
        text=text,
        response=response,
        title=title,
        published_at=published_at,
        charset=charset,
        notes=notes,
        method=method,
        record=arrival.record(converter=converter, decoding=decoding, coverage=coverage),
    )


def _revalidation(arrival: _Arrival, *, reused: FetchRecord | None) -> FetchRecord:
    """The record of a 304: its own time, status and URL, and the reused fetch's facts carried forward.

    :param arrival: the 304 as it arrived
    :ptype arrival: _Arrival
    :param reused: the record of the fetch whose text is kept, when the caller held one; without it, nothing is
        carried forward and nothing is invented
    :ptype reused: FetchRecord | None
    :return: the revalidation's record
    :rtype: FetchRecord
    """
    carried: dict[str, object] = {}
    if reused is not None:
        carried = {
            "fetched_at": reused.fetched_at,
            "reused_acquisition": reused.reused_acquisition
            if reused.acquisition == "revalidated"
            else reused.acquisition,
            "media_type": reused.media_type,
            "body_sha256": reused.body_sha256,
            "body_length": reused.body_length,
            "body_complete": reused.body_complete,
            "received_sha1_base32": reused.received_sha1_base32,
            "received_length": reused.received_length,
            "content_encoding": reused.content_encoding,
            "converter": reused.converter,
            "decoding": reused.decoding,
            "coverage": reused.coverage,
        }
    return FetchRecord.model_validate(
        {
            "url": arrival.url,
            "reached_by": arrival.reached_by,
            "reached_from": arrival.reached_from,
            "acquisition": "revalidated",
            "fetched_at": None,
            "revalidated_at": arrival.at,
            "status_code": arrival.response.status_code,
            "final_url": arrival.response.final_url or arrival.url,
            **carried,
        }
    )


def _undecodable(arrival: _Arrival) -> _Unread:
    """The record for bytes the transport could not content-decode: what was received, and why, with no body.

    :param arrival: the carrier as it arrived
    :ptype arrival: _Arrival
    :return: the failure, with the received facts when there are some to record
    :rtype: _Unread
    """
    response = arrival.response
    reason = f"the page's bytes could not be decoded: {response.content_undecodable}"
    next_step = "try again later, or find the same facts elsewhere"
    unrecorded = _unrecorded_why(arrival)
    if unrecorded is not None:
        return _Unread(EXTRACTION_STATUS_FAILED, f"{reason} ({unrecorded})", next_step, response=response)
    return _Unread(
        EXTRACTION_STATUS_FAILED, reason, next_step, response=response, records=(arrival.record(reason=reason),)
    )


def _unrecorded_why(arrival: _Arrival) -> str | None:
    """Why a carrier whose bytes did not decode leaves no record; None when it leaves one, or its bytes decoded.

    With no body, a record of a carrier is the bytes it received (:class:`FetchRecord`'s one served record without body
    facts): only bytes that crossed the wire as served, and that the transport stated, are those. A renderer's answer
    never crossed the wire, whatever received facts it carries.

    :param arrival: the carrier as it arrived
    :ptype arrival: _Arrival
    :return: why there is nothing to record, or None
    :rtype: str | None
    """
    response = arrival.response
    if response.content_undecodable is None:
        return None
    if arrival.acquisition != "served":
        return "a rendered page has no received bytes to record"
    if response.received_sha1_base32 is None:
        # a transport that names an undecodable body owes what it received; one that does not leaves no fact to keep
        return "the transport did not say what it received"
    return None


def _record_from_elsewhere(
    absorbed: tuple[tuple[str, str, str, str, str], ...], read_in: tuple[str, int] | None
) -> None:
    """Record, in this process, what a page read that ran in another one absorbed.

    The job recorded it where it ran, which in a worker process is the worker's log and counters, read by no operator.
    A job that ran here (no workers, or a pool that ran it inline) has already recorded it, and is not counted twice.

    :param absorbed: what the job absorbed, each as (what it recorded, its type's module, its type's qualified name,
        its message, its traceback)
    :ptype absorbed: tuple[tuple[str, str, str, str, str], ...]
    :param read_in: the host name and process id the job ran in, or None where it absorbed nothing
    :ptype read_in: tuple[str, int] | None
    :return: nothing
    :rtype: None
    """
    if read_in is None or read_in == this_process():
        return
    for what, module, name, message, trace in absorbed:
        contain(
            _rebuilt(module, name, message),
            log=_logger,
            what=what,
            extra={"stage_host": read_in[0], "stage_pid": read_in[1], "stage_traceback": trace},
        )


def _rebuilt(module: str, name: str, message: str) -> Exception:
    """A failure that crossed from a worker as text, as an exception again.

    A built-in type is rebuilt as itself, so the record is counted under its own type and a programming error
    (``AttributeError``, ``TypeError``) reads as one. Any other type is not imported from a name a worker sent: it is a
    ``RuntimeError`` naming it.

    :param module: the type's module
    :ptype module: str
    :param name: the type's qualified name
    :ptype name: str
    :param message: the failure's message
    :ptype message: str
    :return: the failure
    :rtype: Exception
    """
    if module == "builtins":
        kind = getattr(builtins, name, None)
        if isinstance(kind, type) and issubclass(kind, Exception):
            try:
                return kind(message)
            except TypeError:
                # NOSILENT: a built-in type that takes more than a message (UnicodeDecodeError) is named instead
                pass
    return RuntimeError(f"{module}.{name}: {message}")


async def _reader_died(exc: BrokenProcessPool, arrival: _Arrival, workers: PageWorkers | None) -> _Unread:
    """The record for a carrier whose worker process died reading it: failed, "try again" (the pool is replaced).

    The body's digest went down with the job that was to make it, so it is made again, in the replaced pool.

    :param exc: the pool's error
    :ptype exc: BrokenProcessPool
    :param arrival: the fetched carrier
    :ptype arrival: _Arrival
    :param workers: where the body's digest is made; None for here
    :ptype workers: PageWorkers | None
    :return: the failure
    :rtype: _Unread
    """
    contain(exc, log=_logger, what="a fetched page's reading process died; the read is recorded failed")
    digested = await _digested(arrival, workers)
    if isinstance(digested, _Unread):
        return digested
    return _Unread(
        EXTRACTION_STATUS_FAILED,
        _READER_DIED_REASON,
        _READER_DIED_NEXT_STEP,
        response=arrival.response,
        records=(digested.record(reason=_READER_DIED_REASON),),
    )


async def _digested(arrival: _Arrival, workers: PageWorkers | None) -> _Arrival | _Unread:
    """``arrival`` with its decoded body's digest, made in the host's workers (here when there are none).

    A carrier read to text has its digest made by the job that reads it, from the bytes that job was handed; this is
    for the rest (a failed status, a body past its cap, a carrier a host's reader reads, a reader that died), so the
    digest is never made on the caller's loop when the host has workers.

    :param arrival: the fetched carrier, its body decoded
    :ptype arrival: _Arrival
    :param workers: the host's pool, or None
    :ptype workers: PageWorkers | None
    :return: the carrier with its digest; or, when the worker making it died too, the read failed, "try again", with
        no record (a record without the body's digest would not be one)
    :rtype: _Arrival | _Unread
    """
    if arrival.body_sha256 is not None or arrival.response.content_undecodable is not None:
        return arrival
    try:
        digest = await run_job(workers, body_sha256, arrival.response.body)
    except BrokenProcessPool as exc:
        contain(exc, log=_logger, what="a fetched body's digest lost its worker process; the read is recorded failed")
        return _Unread(EXTRACTION_STATUS_FAILED, _READER_DIED_REASON, _READER_DIED_NEXT_STEP, response=arrival.response)
    return replace(arrival, body_sha256=digest)


def _as_written(
    text: str,
    *,
    unparsed_json: bool,
    arrival: _Arrival,
    converter: Converter,
    decoding: Decoding,
    declared: str | None,
    source: bool,
    rendered: bool,
) -> _Read | _Unread:
    """A textual carrier, or a page's markup, handed back as it came.

    JSON that parses is shown indented, since an API's answer on one line is unreadable;
    anything else is the decoded body unchanged (:func:`~threetears.search.page_read.page_written`).

    :param text: the decoded body, JSON indented
    :ptype text: str
    :param unparsed_json: whether it says it is JSON but does not parse
    :ptype unparsed_json: bool
    :param arrival: the fetched carrier
    :ptype arrival: _Arrival
    :param converter: the converter that made the text, with its settings
    :ptype converter: Converter
    :param decoding: the charset it was decoded with, and where that came from
    :ptype decoding: Decoding
    :param declared: its declared media type
    :ptype declared: str | None
    :param source: whether a page's markup was asked for in place of its article
    :ptype source: bool
    :param rendered: whether a heavy fetcher rendered the carrier, so its scripts ran first
    :ptype rendered: bool
    :return: the text, or why there was none
    :rtype: _Read | _Unread
    """
    notes: tuple[str, ...] = ()
    if unparsed_json:
        notes = ("It says it is JSON but does not parse as JSON; it is shown as sent.",)
    if source:
        notes = (*notes, _SOURCE_RENDERED_NOTE if rendered else _SOURCE_FETCHED_NOTE)
    coverage = arrival.coverage(text, read_all=True)
    if not text.strip():
        reason = f"the address answered with nothing ({declared or 'no content type'}, empty)"
        return _Unread(
            EXTRACTION_STATUS_FAILED,
            reason,
            "check the address",
            response=arrival.response,
            records=(arrival.record(converter=converter, decoding=decoding, coverage=coverage, reason=reason),),
        )
    return _Read(
        text=text,
        response=arrival.response,
        title=None,
        published_at=None,
        charset=decoding.charset,
        notes=notes,
        method=EXTRACTION_METHOD_SOURCE if source else EXTRACTION_METHOD_TEXT,
        record=arrival.record(converter=converter, decoding=decoding, coverage=coverage),
    )


async def _read_with(reader: CarrierReader, arrival: _Arrival) -> _Read | _Unread:
    """A carrier read by the caller's reader, inside the reader's own cap.

    :param reader: the reader whose media types the carrier declared
    :ptype reader: CarrierReader
    :param arrival: the fetched carrier
    :ptype arrival: _Arrival
    :return: what was read, or why nothing was
    :rtype: _Read | _Unread
    """
    response = arrival.response
    if len(response.body) > reader.max_bytes:
        reason = (
            f"the {reader.kind} is {_size(len(response.body))}, past the {_size(reader.max_bytes)} "
            f"a {reader.kind} may be"
        )
        return _Unread(
            EXTRACTION_STATUS_REFUSED,
            reason,
            f"find a smaller copy of the {reader.kind}, or the same facts on a page",
            response=response,
            records=(arrival.record(reason=reason),),
        )
    try:
        read = await reader.read(response.body)
    except CarrierUnreadable as exc:
        status = EXTRACTION_STATUS_REFUSED if exc.refused else EXTRACTION_STATUS_FAILED
        return _Unread(
            status, exc.reason, exc.next_step, response=response, records=(arrival.record(reason=exc.reason),)
        )
    except _ContradictoryCoverage as exc:
        # the reader's own defect: its carrier fails, said in the record and the log, and every other carrier reads
        reason = (
            f"the {reader.kind} reader ({reader.converter.name} {reader.converter.version}) answered with coverage "
            f"that contradicts itself: {exc}"
        )
        _logger.warning("a carrier reader's answer was refused: %s", reason)
        return _Unread(
            EXTRACTION_STATUS_FAILED,
            reason,
            "the reader needs fixing; find the same facts elsewhere",
            response=response,
            records=(arrival.record(reason=reason),),
        )
    coverage = arrival.coverage(
        read.text, read_all=read.whole, pages_read=read.pages_read, pages_total=read.pages_total
    )
    if not read.text.strip():
        reason = f"the {reader.kind} has no readable text"
        return _Unread(
            EXTRACTION_STATUS_FAILED,
            reason,
            "it may be scanned images, which are not read; find the same facts elsewhere",
            response=response,
            records=(arrival.record(converter=reader.converter, coverage=coverage, reason=reason),),
        )
    return _Read(
        text=read.text,
        response=response,
        title=read.title,
        published_at=read.published_at,
        charset=None,
        notes=read.notes,
        method=reader.kind.lower(),
        record=arrival.record(converter=reader.converter, coverage=coverage),
    )


def _cap_refusal(exc: LocalCapExceeded, *, largest: int, max_bytes: int, readers: Sequence[CarrierReader]) -> _Unread:
    """The record for a fetch a local cap declined, saying which cap.

    :param exc: the transport's refusal
    :ptype exc: LocalCapExceeded
    :param largest: the cap the fetch was made under
    :ptype largest: int
    :param max_bytes: a page's cap
    :ptype max_bytes: int
    :param readers: the readers whose caps the fetch also allowed for
    :ptype readers: Sequence[CarrierReader]
    :return: the refusal
    :rtype: _Unread
    """
    if exc.scope == _CONTENT_TYPE_SCOPE:
        kinds = ["a page", "text", *(f"a {reader.kind}" for reader in readers)]
        named = ", ".join(kinds[:-1]) + f" or {kinds[-1]}"
        return _Unread(
            EXTRACTION_STATUS_REFUSED,
            f"the address is not {named}, so it is not read; an image, an archive, audio or video is not "
            f"read as text ({exc.message})",
            "find a page about it instead",
        )
    if exc.scope == _RESPONSE_BYTES_SCOPE:
        owner = next((reader for reader in readers if reader.max_bytes == largest and largest > max_bytes), None)
        if owner is not None:
            return _Unread(
                EXTRACTION_STATUS_REFUSED,
                f"the file is larger than {_size(largest)}, the most read for a {owner.kind} "
                f"(a page may be {_size(max_bytes)})",
                "find a smaller copy, or the same facts on a page",
            )
        return _Unread(
            EXTRACTION_STATUS_REFUSED,
            f"the page is larger than {_size(largest)}, the most a fetch reads",
            "find a shorter copy of it, or the same facts elsewhere",
        )
    return _Unread(EXTRACTION_STATUS_REFUSED, str(exc), None)


def _web_address(address: str | None, *, base: str | None) -> str | None:
    """An address a sentence may tell the reader to fetch: absolute http(s), as a plain URL, or None.

    Advice only ever names an address the fetch can read. ``about:blank``, ``data:``,
    ``javascript:`` or a relative path with nothing to resolve it against is not one, and naming
    it sends the reader to a fetch that cannot happen.

    :param address: the address as the site gave it
    :ptype address: str | None
    :param base: the URL that answered, to resolve a relative address against
    :ptype base: str | None
    :return: the absolute web address, percent-encoded and bounded, or None
    :rtype: str | None
    """
    if not address or not address.strip():
        return None
    try:
        absolute = urljoin(base or "", address.strip())
        parts = urlsplit(absolute)
    except ValueError:
        # NOSILENT: an address that will not split is no address the reader can be sent to
        return None
    if parts.scheme not in WEB_SCHEMES or not parts.netloc:
        return None
    return quote(absolute, safe=_URL_SAFE)[:_SHOWN_URL_CHARS]


def _size(count: int) -> str:
    """A byte count in words a person reads: ``2 MB``, ``512 KB``, ``900 bytes``."""
    if count >= 1024 * 1024:
        return f"{count / (1024 * 1024):.3g} MB"
    if count >= 1024:
        return f"{count / 1024:.3g} KB"
    return f"{count} bytes"


def _status_reason(response: TransportResponse) -> tuple[str, str]:
    """Why a non-2xx answer means the page was not read, and what to do about it.

    :param response: the answer
    :ptype response: TransportResponse
    :return: the reason and the next step
    :rtype: tuple[str, str]
    """
    status = response.status_code
    if status == 403:
        return (
            "the site refused the request (403 Forbidden); it may turn away automated readers",
            "find the same facts on another site",
        )
    if status == 401:
        return ("the page needs a login (401)", "it cannot be read without one; find the same facts elsewhere")
    if status in (404, 410):
        return (f"the page was not found ({status})", "check the address, or search for the page")
    if status == 429:
        wait = (response.headers.get("retry-after") or "").strip()
        asked = f"; it asks to wait {wait} s" if wait.isdigit() else ""
        return (
            f"the site is turning requests away for now (429 Too Many Requests){asked}",
            "wait and try again later, or find the same facts on another site",
        )
    if status >= 500:
        return (f"the site had an error ({status})", "try again shortly")
    if 300 <= status < 400:
        target = _web_address(response.headers.get("location"), base=response.final_url)
        if target is None:
            return (
                f"the site sent the fetch on to no web address it can follow ({status})",
                "find the same facts elsewhere",
            )
        return (
            f"the site sent the fetch further, to {target}, than it follows ({status})",
            f"fetch {target}",
        )
    return (f"the site answered {status}", "check the address")


async def _fetch_carrier(
    url: str,
    *,
    transport: FetchTransport,
    heavy_fetcher: HeavyFetcher | None,
    max_bytes: int,
    allowed_content_types: tuple[str, ...],
    timeout_seconds: float | None,
    headers: Mapping[str, str] | None = None,
) -> TransportResponse:
    """Read the carrier through whichever fetcher the caller chose.

    ``headers`` is passed to a heavy fetcher only when there is something to
    send: an implementer written before the parameter existed has no such
    parameter at all.

    :param url: the carrier's address
    :ptype url: str
    :param transport: the ordinary byte-capped seam
    :ptype transport: FetchTransport
    :param heavy_fetcher: the caller's escalation, when they passed one
    :ptype heavy_fetcher: HeavyFetcher | None
    :param max_bytes: hard cap on the body (SR-G5)
    :ptype max_bytes: int
    :param allowed_content_types: the gate the ordinary fetch refuses on before the body
    :ptype allowed_content_types: tuple[str, ...]
    :param timeout_seconds: per-fetch bound
    :ptype timeout_seconds: float | None
    :param headers: conditional validators to send, or ``None``
    :ptype headers: Mapping[str, str] | None
    :return: the fetched carrier
    :rtype: TransportResponse
    """
    if heavy_fetcher is not None:
        if headers:
            return await heavy_fetcher.fetch_rendered(
                url,
                max_bytes=max_bytes,
                timeout_seconds=timeout_seconds,
                headers=headers,
            )
        return await heavy_fetcher.fetch_rendered(url, max_bytes=max_bytes, timeout_seconds=timeout_seconds)
    return await transport.fetch(
        "GET",
        url,
        max_bytes=max_bytes,
        allowed_content_types=allowed_content_types,
        timeout_seconds=timeout_seconds,
        headers=headers,
    )


def robots_agent_token(user_agent: str) -> str:
    """The name robots rules are matched against: the user agent's product token.

    ``metallm/0.71.0 (+https://example.org)`` is ``metallm`` to a robots file, which names
    agents by product.

    :param user_agent: the full user agent the transport sends
    :ptype user_agent: str
    :return: its first product token, or the whole string when it has none
    :rtype: str
    """
    token = user_agent.strip().split(" ", 1)[0].split("/", 1)[0]
    return token or user_agent


async def _robots_verdict(
    url: str,
    *,
    transport: FetchTransport,
    user_agent: str,
    timeout_seconds: float,
) -> tuple[bool, str | None]:
    """Whether the host's ``robots.txt`` permits ``url``, or why its rules are unknown (D12).

    Fetched through the same seam as the carrier, under its own bound, with
    no content-type gate: a 2xx is a robots file whatever it says it is.

    :param url: the carrier URL whose permission is in question
    :ptype url: str
    :param transport: the injected fetch seam
    :ptype transport: FetchTransport
    :param user_agent: the agent name rules are matched against
    :ptype user_agent: str
    :param timeout_seconds: the robots read's own bound
    :ptype timeout_seconds: float
    :return: ``(allowed, None)`` when the rules are known, ``(False, why)`` when they are not
    :rtype: tuple[bool, str | None]
    """
    parts = urlsplit(url)
    robots_url = urljoin(f"{parts.scheme}://{parts.netloc}", "/robots.txt")
    try:
        response = await transport.fetch(
            "GET",
            robots_url,
            max_bytes=_ROBOTS_MAX_BYTES,
            allowed_content_types=None,
            timeout_seconds=timeout_seconds,
        )
    except TimedOut:
        return False, f"timed out after {timeout_seconds:g} s"
    except LocalCapExceeded:
        return False, f"it is larger than {_size(_ROBOTS_MAX_BYTES)}"
    except SearchFailure as exc:
        return False, f"the site could not be reached: {exc.message}"

    if 400 <= response.status_code < 500:
        return True, None
    if not 200 <= response.status_code < 300:
        return False, f"the server answered {response.status_code}"
    if response.content_undecodable is not None:
        # the body stands for nothing: parsed, it is a file of no rules, which allows every page
        return False, f"it could not be decoded: {response.content_undecodable}"

    parser = RobotFileParser()
    parser.parse(response.body.decode("utf-8", errors="replace").splitlines())
    return parser.can_fetch(robots_agent_token(user_agent), url), None


def _declared_type(response: TransportResponse) -> str | None:
    """The response's media type, without its parameters.

    :param response: the fetched carrier
    :ptype response: TransportResponse
    :return: the bare media type, or None when the response declared none
    :rtype: str | None
    """
    declared = response.headers.get("content-type", "")
    media_type = declared.split(";", 1)[0].strip()
    return media_type or None


#: Second-level labels under a country code that are registries rather than sites
#: (``example.co.uk``'s registrable part is three labels, not two).
_REGISTRY_LABELS: Final[frozenset[str]] = frozenset({"ac", "co", "com", "edu", "gov", "net", "org", "or", "ne", "go"})


def _registrable(host: str) -> str:
    """A host's registrable part, by the rule most of the public suffix list reduces to.

    Two labels (``example.org``), or three under a country code's registry label
    (``example.co.uk``). No suffix list ships with this leaf; a host this rule
    reads too widely is still fetched only through the guarded transport, with
    robots asked, so the rule decides only which frames are worth following.

    :param host: a hostname
    :ptype host: str
    :return: its registrable part, lower-cased
    :rtype: str
    """
    labels = [label for label in host.lower().rstrip(".").split(".") if label]
    if len(labels) >= 3 and len(labels[-1]) == 2 and labels[-2] in _REGISTRY_LABELS:
        return ".".join(labels[-3:])
    return ".".join(labels[-2:])


def same_site(first: str, second: str) -> bool:
    """Whether two URLs are on the same registrable site (``www.a.org`` and ``pdf.a.org`` are).

    :param first: a URL
    :ptype first: str
    :param second: another URL
    :ptype second: str
    :return: True when both have a host and the hosts share a registrable part
    :rtype: bool
    """
    one, two = urlsplit(first).hostname or "", urlsplit(second).hostname or ""
    return bool(one and two) and _registrable(one) == _registrable(two)


async def _follow_a_thin_page(
    read: _Read | _Unread,
    *,
    page_url: str,
    rules: _Rules,
    workers: PageWorkers | None,
    max_bytes: int,
    readers: Sequence[CarrierReader],
    thin_page_chars: int,
    budget: _TimeBudget,
    notes: list[str],
) -> _Read | _Unread:
    """A thin page's article, read from the frame it points at, when every condition holds.

    :param read: what the page itself gave
    :ptype read: _Read | _Unread
    :param page_url: the page asked for
    :ptype page_url: str
    :param rules: how permission is asked
    :ptype rules: _Rules
    :param workers: where the page and its frame are read; None for here
    :ptype workers: PageWorkers | None
    :param max_bytes: a page's cap; the frame gets what the page left of the cap
    :ptype max_bytes: int
    :param readers: readers for carriers that are not pages
    :ptype readers: Sequence[CarrierReader]
    :param thin_page_chars: readable text under this many characters makes a page thin
    :ptype thin_page_chars: int
    :param budget: the time the page and its frame share
    :ptype budget: _TimeBudget
    :param notes: the call's notes, which a followed frame adds to
    :ptype notes: list[str]
    :return: the frame's text, the page's own when it is not thin or points nowhere, or why the
        frame was not read
    :rtype: _Read | _Unread
    """
    if isinstance(read, _Read):
        if read.method not in (_METHOD_TRAFILATURA,) or len(read.text) >= thin_page_chars:
            return read
        response, thin_text, page_record = read.response, read.text, read.record
    else:
        no_text = read.status == EXTRACTION_STATUS_FAILED and read.reason == "the page has no readable text"
        if read.response is None or not no_text:
            return read
        response, thin_text, page_record = read.response, "", read.records[-1]

    page = response.final_url or page_url
    try:
        pointed, frames, outright = await run_job(
            workers, page_pointer, response.body, response.headers.get("content-type", ""), page
        )
    except BrokenProcessPool as exc:  # the page's own read stands, and says its frames were not looked for
        contain(exc, log=_logger, what="a thin page's frame scan lost its worker process")
        unparsed = "its frames could not be looked for (the process reading them stopped)"
        if isinstance(read, _Read):
            return replace(read, notes=(*read.notes, f"The page is thin, and {unparsed}; this may be only its menu."))
        return _with_reason(read, f"{read.reason}, and {unparsed}")
    except POINTER_UNREADABLE as exc:  # the page's own read stands, and says its frames were not looked for
        contain(exc, log=_logger, what="a thin page's frames and pointers could not be parsed")
        # the exception's type, not its message: a message can quote the page
        unparsed = f"its frames could not be looked for (the HTML parser raised {type(exc).__name__})"
        if isinstance(read, _Read):
            return replace(read, notes=(*read.notes, f"The page is thin, and {unparsed}; this may be only its menu."))
        return _with_reason(read, f"{read.reason}, and {unparsed}")
    if pointed is None:
        return read
    # The address comes from the page's own markup, so it is made a plain URL before a sentence
    # carries it: no spaces, no line breaks, nothing a reader could take for an instruction.
    target = _web_address(pointed, base=page)
    if target is None:
        return read

    # the page's text is not kept from here on, whatever becomes of the frame: its record says so
    menu = f"only the page's menu was readable; the article is at {target}"
    page_record = page_record.model_copy(update={"reason": menu})

    def menu_only(why: str, *, followed: tuple[FetchRecord, ...] = ()) -> _Unread:
        return _UnreadWithText(
            status=EXTRACTION_STATUS_FAILED,
            reason=menu,
            next_step=f"{why}; fetch {target} directly, or find the same facts elsewhere",
            response=response,
            records=(page_record, *followed),
            thin_text=thin_text,
        )

    if frames > 1 and not outright:
        return menu_only(f"the page holds {frames} frames, and which one is the article is not guessed")
    if not same_site(page, target):
        return menu_only("it is on another site, and a frame is followed only on the page's own site")
    used = len(response.body)
    frame_readers = [replace(r, max_bytes=r.max_bytes - used) for r in readers if r.max_bytes - used > 0]
    if max_bytes - used <= 0 and not frame_readers:
        return menu_only("the page used the whole size limit")
    left_seconds = budget.left()
    if left_seconds < _FRAME_MINIMUM_SECONDS:
        return menu_only("no time was left to read it")
    refusal = await rules.permission(target, notes)
    if refusal is not None:
        return menu_only(refusal.reason)
    framed = await _read_carrier(
        target,
        transport=rules.transport,
        heavy_fetcher=None,
        workers=workers,
        max_bytes=max(max_bytes - used, 1),
        readers=frame_readers,
        timeout_seconds=budget.left(),
        reached_by="citation_pdf_url" if outright else "frame",
        reached_from=page,
    )
    if isinstance(framed, _Unread):
        return menu_only(framed.reason, followed=framed.records)
    if len(framed.text) <= len(thin_text):
        held_less = "it held no more text than the page"
        return menu_only(held_less, followed=(framed.record.model_copy(update={"reason": held_less}),))
    return _Read(
        text=framed.text,
        response=framed.response,
        title=framed.title or (read.title if isinstance(read, _Read) else None),
        published_at=framed.published_at or (read.published_at if isinstance(read, _Read) else None),
        charset=framed.charset,
        notes=(
            *framed.notes,
            f"The page at {page} held only its menu; this is the article it frames, "
            f"from {framed.response.final_url or target}.",
        ),
        method=framed.method,
        record=framed.record,
        frame=target,
        earlier=(page_record, *framed.earlier),
    )


def _with_reason(read: _Unread, reason: str) -> _Unread:
    """The same unread carrier, its reason and its record's reason both now ``reason``.

    :param read: the carrier that was not read
    :ptype read: _Unread
    :param reason: why, as it now reads
    :ptype reason: str
    :return: the carrier with the one reason in both places
    :rtype: _Unread
    """
    records = read.records
    if records:
        records = (*records[:-1], records[-1].model_copy(update={"reason": reason}))
    return replace(read, reason=reason, records=records)


@dataclass(frozen=True, slots=True)
class _UnreadWithText(_Unread):
    """A thin page whose frame was not read, with the text the page itself held."""

    thin_text: str = ""


def _marked(
    candidate: Candidate,
    status: str,
    reason: str,
    next_step: str | None = None,
    *,
    kept: Mapping[str, JsonValue] | None = None,
    fetches: tuple[FetchRecord, ...] = (),
) -> Candidate:
    """The candidate with its extraction status, the reason and the next step recorded, and no new content.

    A content the candidate already held stays, with its own record; :attr:`Candidate.fetches` becomes this read's.

    :param candidate: the candidate whose extraction did not produce text
    :ptype candidate: Candidate
    :param status: the ``threetears.interfaces.media`` status to record
    :ptype status: str
    :param reason: why, in a sentence a person can read
    :ptype reason: str
    :param next_step: what the reader can do about it
    :ptype next_step: str | None
    :param kept: further facets to record, such as the text a thin page held
    :ptype kept: Mapping[str, JsonValue] | None
    :param fetches: the record of every carrier this read received a response from; empty when none answered
    :ptype fetches: tuple[FetchRecord, ...]
    :return: a copy carrying the status, reason and next-step facets, and this read's records
    :rtype: Candidate
    """
    facets: dict[str, JsonValue] = {
        **candidate.facets,
        EXTRACTION_STATUS_FACET: status,
        EXTRACTION_REASON_FACET: reason,
    }
    if next_step:
        facets[EXTRACTION_NEXT_STEP_FACET] = next_step
    facets.update(kept or {})
    return candidate.model_copy(update={"facets": facets, "fetches": fetches})
