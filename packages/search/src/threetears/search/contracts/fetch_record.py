"""FetchRecord -- what one carrier's fetch received, and what made it text (#1469).

Only the fetcher ever holds a carrier's bytes. Extract hands the body to a converter and keeps the text, so whatever
is to be known later about the bytes -- that a later fetch saw different ones, or which archived copy is the same --
is known only at the fetch, and is recorded there, never reconstructed. One record per carrier whose response arrived:
a page, and separately a frame or a ``citation_pdf_url`` it pointed at, linked to it.

**The fingerprints are defined by test vectors, not by this code** (``packages/search/tests/test_fetch_record.py``),
and they are over two different sets of bytes, each named for its own:

- ``body_sha256`` (lower-case hex) and ``body_length`` are over the **body**: after transfer decoding (chunked) and
  content decoding (``gzip``, ``deflate``, ``zstd``), before charset decoding or any parsing. They identify the body
  whatever compression either side used.
- ``received_sha1_base32`` (SHA-1, RFC 4648 base32, upper case, 32 characters) and ``received_length`` are over the
  bytes **as received**: transfer decoding removed, content coding kept, so a ``gzip`` body is hashed compressed.
  That is the payload a web archive records (WARC 1.1 §5.9, the entity-body) and indexes each capture by (the CDX
  ``digest``), so it is the key a reader looks the capture up with. ``content_encoding`` says which codings it
  carries; with none, the received bytes are the body, and the two digests are over the same bytes.

A digest over extracted text is a third fact, and none of these may be compared with it.

**The received facts are optional at the seam.** Only a transport that sees the wire can state them; one that cannot
(a host's client that always decodes) states none, and the record then carries no archive key rather than a false
one. A rendered page and a provider's text have none either: neither arrived as wire bytes.

**A body the transport could not decode** (an unknown coding, bytes that do not match the header) is recorded as what
was received, with the reason, and no body facts: no decoded body is invented.

**Every step from bytes to text is named and versioned** (:class:`Converter`), so text can be traced to what made it,
and a converter found faulty can be found by name. How the bytes became characters is its own fact
(:class:`Decoding`), as is how much of the carrier the text covers (:class:`TextCoverage`).

**Typed, not facets.** A consumer can refuse a record that lacks a fact, and the record refuses to be built in a
state that cannot have happened (a provider's text with body fingerprints, a revalidation with no revalidation time).
"""

from __future__ import annotations

import base64
import hashlib
from typing import Literal, Self

from pydantic import AwareDatetime, Field, JsonValue, model_validator

from threetears.search.contracts._base import ContractModel

__all__ = [
    "Acquisition",
    "CharsetSource",
    "Converter",
    "Decoding",
    "FetchRecord",
    "ReachedBy",
    "TextCoverage",
    "sha1_base32",
    "sha256_hex",
]

#: How a carrier's bytes were got: the server's own response; rendered by a heavy fetcher (a browser ran the page's
#: scripts, so the bytes are a DOM, not what the server sent, and match no archive); text the search provider supplied
#: with its response (no bytes); or a revalidation, where the server said the copy already held is still current.
type Acquisition = Literal["served", "rendered", "provider-supplied", "revalidated"]

#: How a carrier came to be fetched: its own address; the one frame a thin page held; or the ``citation_pdf_url`` a
#: thin page named.
type ReachedBy = Literal["address", "frame", "citation_pdf_url"]

#: Where the charset a body was decoded with came from. The first three are declared by the carrier (its
#: ``Content-Type`` header, a byte-order mark, a ``<meta>`` tag); ``utf-8-valid`` is a body that declared nothing and
#: decodes as UTF-8; ``detected`` is a statistical detector's guess; ``utf-8-replacement`` is UTF-8 with every
#: undecodable byte replaced, the last resort when nothing else decoded.
type CharsetSource = Literal["header", "byte-order-mark", "meta", "utf-8-valid", "detected", "utf-8-replacement"]

#: The :data:`CharsetSource` values the carrier itself declared.
_DECLARED: frozenset[str] = frozenset({"header", "byte-order-mark", "meta"})

#: The acquisitions whose record holds the fetched body's facts.
_FETCHED: frozenset[str] = frozenset({"served", "rendered"})


def sha256_hex(data: bytes) -> str:
    """SHA-256 in lower-case hex: the form of :attr:`FetchRecord.body_sha256`, over the decoded body.

    :param data: the bytes
    :ptype data: bytes
    :return: 64 hex characters
    :rtype: str
    """
    return hashlib.sha256(data).hexdigest()


def sha1_base32(data: bytes) -> str:
    """SHA-1 in RFC 4648 base32, upper case: the form of :attr:`FetchRecord.received_sha1_base32`, over received bytes.

    :param data: the bytes
    :ptype data: bytes
    :return: 32 base32 characters
    :rtype: str
    """
    # SHA-1 here is the identifier archives index captures by, not a security digest
    return base64.b32encode(hashlib.sha1(data, usedforsecurity=False).digest()).decode("ascii")


class Converter(ContractModel):
    """What turned a carrier's bytes (or a provider's answer) into text, exactly enough to run it again.

    3tears' own steps are named by qualified name with the version of the package that holds them; a library by its
    distribution name and version; a search provider by its id. A future model reader (OCR, an image read) fills the
    same fields with its model and prompt version.
    """

    #: what made the text: ``trafilatura``, ``threetears.search.page_read.page_written``, a provider's id.
    name: str = Field(min_length=1)
    #: its version. None only for a search provider's text (or a revalidation that reuses it): a provider states
    #: none, and none is invented.
    version: str | None = Field(default=None, min_length=1)
    #: every option passed to it that changes its output; empty means its defaults at ``version``.
    settings: dict[str, JsonValue] = Field(default_factory=dict)


class Decoding(ContractModel):
    """The charset a body was decoded to text with, and where that charset came from."""

    #: the codec's canonical name (``utf-8``, ``cp1252``, ``shift_jis``).
    charset: str = Field(min_length=1)
    #: where it came from: declared by the carrier, or detected.
    source: CharsetSource

    @property
    def declared(self) -> bool:
        """Whether the carrier declared the charset (header, byte-order mark or meta tag), rather than it being detected.

        :return: True for a declared charset
        :rtype: bool
        """
        return self.source in _DECLARED


class TextCoverage(ContractModel):
    """How much of its carrier the text covers.

    ``whole`` is about what the converter read, not what it chose to keep: an article extractor that drops a page's
    menu read the whole page, and is named (with its version) by the :class:`Converter`. A PDF read only to its
    fiftieth page, or text made from a body that was cut, is not whole.
    """

    #: characters of text made.
    characters: int = Field(ge=0)
    #: whether the text covers the whole carrier.
    whole: bool
    #: pages read, for a paged carrier; None for one that is not paged.
    pages_read: int | None = Field(default=None, ge=0)
    #: the carrier's pages, for a paged carrier; None for one that is not paged.
    pages_total: int | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def _pages_agree(self) -> Self:
        """Page counts come as a pair, the read never exceed the total, and a short read is not whole.

        :return: this coverage
        :rtype: Self
        :raises ValueError: when the counts or ``whole`` contradict one another
        """
        if (self.pages_read is None) != (self.pages_total is None):
            raise ValueError("pages_read and pages_total are given together, or neither is")
        if self.pages_read is not None and self.pages_total is not None:
            if self.pages_read > self.pages_total:
                raise ValueError(f"pages_read ({self.pages_read}) exceeds pages_total ({self.pages_total})")
            if self.whole and self.pages_read < self.pages_total:
                raise ValueError(f"{self.pages_read} of {self.pages_total} pages read is not whole")
        return self


class FetchRecord(ContractModel):
    """What one carrier's fetch received, how it was got, and what made it text.

    Built when the response arrives and the converter returns, never afterwards. Which facts a record holds follows
    from :attr:`acquisition`:

    - ``served``: the response's status and the URL that answered; the body facts (:attr:`body_sha256`,
      :attr:`body_length`, :attr:`body_complete`); and the received facts (:attr:`received_sha1_base32`,
      :attr:`received_length`, :attr:`content_encoding`) when the transport could see the wire. A body the transport
      could not decode holds the received facts and a :attr:`reason`, and no body facts, converter or coverage.
    - ``rendered``: as ``served``, with no received facts: a rendered DOM never crossed the wire.
    - ``provider-supplied``: no status, body or received facts (there were no bytes); the converter names the provider.
    - ``revalidated``: the server's 304 (its status, the URL that answered, :attr:`revalidated_at`), with the body and
      received facts, :attr:`fetched_at`, converter, decoding and coverage of the fetch whose text is reused carried
      forward, and how those bytes were got in :attr:`reused_acquisition`. When the caller held no record of that
      fetch, the carried-forward facts are absent, never invented.

    Each group of facts is recorded together, or none of it is. A carrier whose bytes arrived but made no text (a
    refused PDF, a page with no readable text, an error page) has a record too: its facts, and :attr:`reason` saying
    why there is no text.

    **Completeness.** A transport's cap counts the decoded bytes, the ones held (it is what bounds a decompression
    bomb), and the received ones too. :attr:`body_complete` is False when the read stopped before either stream ended;
    the digests are then still over what arrived, and match nothing.
    """

    #: the address fetched.
    url: str
    #: how this carrier came to be fetched.
    reached_by: ReachedBy = "address"
    #: for a frame or a ``citation_pdf_url``: the URL that answered for the page that pointed here.
    reached_from: str | None = None
    #: how the bytes were got.
    acquisition: Acquisition
    #: when the response arrived (a provider's: when the search response arrived). For a revalidation, the time of
    #: the fetch whose text is reused; None only when no record of that fetch was held.
    fetched_at: AwareDatetime | None
    #: for a revalidation, when the server confirmed the copy current.
    revalidated_at: AwareDatetime | None = None
    #: for a revalidation, how the reused bytes were got; None when no record of that fetch was held.
    reused_acquisition: Literal["served", "rendered", "provider-supplied"] | None = None
    #: the status of the response that answered.
    status_code: int | None = None
    #: the URL that answered, after redirects.
    final_url: str | None = None
    #: the media type the response declared, without parameters.
    media_type: str | None = None
    #: SHA-256 of the decoded body, lower-case hex (module docstring).
    body_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    #: bytes in the decoded body: the same bytes :attr:`body_sha256` is over.
    body_length: int | None = Field(default=None, ge=0)
    #: whether the body is the whole response; a fingerprint of part of a body matches nothing.
    body_complete: bool | None = None
    #: SHA-1 of the bytes as received (content coding kept), RFC 4648 base32, upper case, 32 characters: the key a web
    #: archive indexes the capture by (module docstring). None when the transport could not see the wire.
    received_sha1_base32: str | None = Field(default=None, pattern=r"^[A-Z2-7]{32}$")
    #: bytes as received: the same bytes :attr:`received_sha1_base32` is over.
    received_length: int | None = Field(default=None, ge=0)
    #: the content codings the response's ``Content-Encoding`` lists, in its order, each lower-cased and trimmed,
    #: ``identity`` dropped; ``()`` when it had none, so the received bytes are the body.
    content_encoding: tuple[str, ...] | None = None
    #: what turned the bytes into text; None when nothing did.
    converter: Converter | None = None
    #: the charset the text was decoded with; None when the converter does not decode by charset (a PDF reader).
    decoding: Decoding | None = None
    #: how much of the carrier the text covers; None when no text was made.
    coverage: TextCoverage | None = None
    #: why this carrier's bytes made no text that was kept, in a sentence a person can read; None when they did.
    reason: str | None = None

    @model_validator(mode="after")
    def _facts_follow_the_acquisition(self) -> Self:
        """Refuse a record whose facts could not have come from its acquisition.

        :return: this record
        :rtype: Self
        :raises ValueError: when a fact is present that the acquisition cannot have, or missing that it must have
        """
        body = (self.body_sha256, self.body_length, self.body_complete)
        if any(fact is None for fact in body) and any(fact is not None for fact in body):
            raise ValueError("a body's fingerprint, length and completeness are recorded together, or none is")
        received = (self.received_sha1_base32, self.received_length, self.content_encoding)
        if any(fact is None for fact in received) and any(fact is not None for fact in received):
            raise ValueError("the received bytes' fingerprint, length and codings are recorded together, or none is")
        has_body = self.body_sha256 is not None
        has_received = self.received_sha1_base32 is not None
        if has_body and has_received and self.content_encoding == () and self.received_length != self.body_length:
            raise ValueError("with no content coding the received bytes are the body, so their lengths agree")
        if self.content_encoding is not None and any(
            not coding or coding != coding.strip().lower() or coding == "identity" for coding in self.content_encoding
        ):
            raise ValueError("content codings are lower-cased and trimmed, with identity dropped")
        if (self.reached_by == "address") != (self.reached_from is None):
            raise ValueError("reached_from names the page a frame or citation_pdf_url was followed from, and only then")
        if (self.coverage is not None or self.decoding is not None) and self.converter is None:
            raise ValueError("text coverage and decoding need the converter that made the text")
        if self.coverage is not None and self.coverage.whole and self.body_complete is False:
            raise ValueError("text made from a body that was cut is not whole")
        provider_text = "provider-supplied" in (self.acquisition, self.reused_acquisition)
        if self.converter is not None and self.converter.version is None and not provider_text:
            raise ValueError(
                "only a search provider's text, or a revalidation of it, may name a converter with no version"
            )
        if self.acquisition in _FETCHED:
            self._require_fetched(has_body=has_body, has_received=has_received)
        elif self.acquisition == "provider-supplied":
            self._require_provider_supplied(has_body=has_body or has_received)
        else:
            self._require_revalidated(has_body=has_body, has_received=has_received)
        return self

    def _require_fetched(self, *, has_body: bool, has_received: bool) -> None:
        """A served or rendered record holds its response and its body, and nothing of a revalidation.

        The one served record without body facts is a body the transport could not decode: what was received, and why.

        :param has_body: whether the body facts are present
        :ptype has_body: bool
        :param has_received: whether the received facts are present
        :ptype has_received: bool
        :raises ValueError: when it does not
        """
        if self.fetched_at is None or self.status_code is None or self.final_url is None:
            raise ValueError(f"a {self.acquisition} record holds its fetched_at, status and final URL")
        if self.revalidated_at is not None or self.reused_acquisition is not None:
            raise ValueError(f"a {self.acquisition} record is not a revalidation")
        if self.acquisition == "rendered" and has_received:
            raise ValueError("a rendered page never crossed the wire, so it has no received facts")
        if has_body:
            return
        undecodable = self.acquisition == "served" and has_received and self.reason is not None
        if not undecodable:
            raise ValueError(
                f"a {self.acquisition} record holds its body facts, or (served, undecodable) its received facts and why"
            )
        if self.converter is not None or self.coverage is not None:
            raise ValueError("a body that could not be decoded made no text: no converter, no coverage")

    def _require_provider_supplied(self, *, has_body: bool) -> None:
        """A provider's text has no bytes and no response of its own, and names the provider.

        :param has_body: whether the body facts are present
        :ptype has_body: bool
        :raises ValueError: when it does not hold that shape
        """
        if has_body or self.status_code is not None or self.decoding is not None:
            raise ValueError("a provider's text has no body, received bytes, status or decoding of its own")
        if self.fetched_at is None or self.converter is None:
            raise ValueError("a provider's text records when it arrived and the provider that supplied it")
        if self.revalidated_at is not None or self.reused_acquisition is not None or self.reached_by != "address":
            raise ValueError("a provider's text is neither a revalidation nor a followed carrier")

    def _require_revalidated(self, *, has_body: bool, has_received: bool) -> None:
        """A revalidation holds the 304's own facts; what it carries forward comes whole, or not at all.

        :param has_body: whether the carried-forward body facts are present
        :ptype has_body: bool
        :param has_received: whether the carried-forward received facts are present
        :ptype has_received: bool
        :raises ValueError: when it does not
        """
        if self.revalidated_at is None or self.status_code is None or self.final_url is None:
            raise ValueError("a revalidation records when it happened, its status and the URL that answered")
        carried = self.reused_acquisition is not None
        if carried != (self.fetched_at is not None):
            raise ValueError("a revalidation carries forward the reused fetch's time and acquisition together")
        if (has_body or has_received) and not carried:
            raise ValueError("a revalidation carries body facts forward only from a record of the reused fetch")
        if has_received and self.reused_acquisition != "served":
            raise ValueError("only a reused served fetch crossed the wire, so only it carries received facts forward")
        if self.reused_acquisition in _FETCHED and not has_body:
            raise ValueError(f"a reused {self.reused_acquisition} fetch carries its body facts forward")
