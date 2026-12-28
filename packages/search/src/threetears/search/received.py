"""A response body as received, made into the body: its fingerprint and its content decoding, plain data in and out.

**Why a module of its own.** The standalone transport reads a body raw (``httpx.Response.aiter_raw``: transfer coding
removed, content coding kept) so the bytes as received can be fingerprinted (SHA-1, the key a web archive indexes a
capture by, WARC 1.1 §5.9) and decoded here, with the standard library's zlib. Both are CPU that grows with the body:
on the event loop, every chunk's SHA-1 and inflate held it. So :func:`received_body` is a module function taking the
received chunks and plain values and answering plain values, which the transport hands to the host's workers
(:class:`~threetears.search.workers.PageWorkers`), and the read itself stays on the loop. :func:`body_sha256` is the
decoded body's fingerprint (:attr:`~threetears.search.contracts.FetchRecord.body_sha256`), for the same reason.

**The cap bounds the work as well as the answer.** Every coding hands on at most :data:`_DECODE_PIECE` bytes at a time,
and no form of the body may pass the cap: not the bytes received, not what one coding hands the next, not the decoded
body. Past it, decoding stops and the answer says so, holding little more than the cap. The forms in between are
counted because they can grow while the body does not: ``gzip, gzip`` around a small page followed by gigabytes of zero
padding, of empty gzip members or of bytes past the body's end decodes to that small page. :data:`_MOST_CODINGS`
bounds how many forms there are.

This module imports only the standard library, so the worker that imports it stays small.
"""

from __future__ import annotations

import base64
import hashlib
import zlib
from collections.abc import Iterator
from typing import Final

__all__ = ["DECODABLE_CODINGS", "body_sha256", "received_body"]

#: The content codings the standalone transport decodes itself, and so the only ones it asks for
#: (``Accept-Encoding``). ``br`` and ``zstd`` need codecs this package does not depend on; a server that sends one
#: unasked is answered with what it sent, and why.
DECODABLE_CODINGS: Final[tuple[str, ...]] = ("gzip", "deflate")

#: The other names of a coding this module decodes: RFC 9110 §8.4.1.3 has a recipient read ``x-gzip`` as ``gzip``.
_ALIASES: Final[dict[str, str]] = {"x-gzip": "gzip"}

#: Every coding in the IANA HTTP Content Coding Registry that this module cannot undo. Bytes coded one of these are
#: not the page, so they are refused. Any other token (``utf-8``, ``none``) names no coding at all: it is read past, as
#: httpx's decoder reads past a token it does not know, and the bytes are decoded by the codings that are named.
_UNDECODED_CODINGS: Final[frozenset[str]] = frozenset(
    {"aes128gcm", "br", "compress", "dcb", "dcz", "exi", "pack200-gzip", "x-compress", "zstd"}
)

#: The first two bytes of every gzip member (RFC 1952 §2.3.1).
_GZIP_MAGIC: Final[bytes] = b"\x1f\x8b"


#: The most codings undone for one response. Each may cost a cap's worth of work, and a header can name thousands.
#: Servers apply one, and a proxy may add another.
_MOST_CODINGS: Final[int] = 5


class _Undecodable(Exception):
    """The received bytes do not decode by the codings their header names."""


class _PastCap(Exception):
    """A form of the body, received, between two codings or decoded, passed the cap."""

    def __init__(self, count: int) -> None:
        """Record how far that form had grown.

        :param count: the form's bytes when it passed the cap
        :ptype count: int
        """
        super().__init__(count)  # the count alone, so the error can be rebuilt from its args in another process
        self.count = count


#: The most bytes one coding step hands on at a time. A step never decodes a received chunk in one call: a few KiB
#: of stacked codings (``gzip, gzip``) expand to gigabytes, so every step yields pieces of at most this size and the
#: cap is counted after each piece that leaves a step (SR-G5).
_DECODE_PIECE: Final[int] = 64 * 1024


def _wbits(coding: str) -> int:
    """The zlib window setting that reads ``coding``'s wrapper: gzip's, or zlib's for ``deflate``.

    :param coding: ``gzip`` or ``deflate``
    :ptype coding: str
    :return: the ``wbits`` argument
    :rtype: int
    """
    return zlib.MAX_WBITS | 16 if coding == "gzip" else zlib.MAX_WBITS


class _Inflater:
    """One zlib-family coding: ``gzip`` (every member), or ``deflate`` (zlib-wrapped, or raw as some servers send it)."""

    def __init__(self, coding: str) -> None:
        self._coding = coding
        self._raw_fallback = coding == "deflate"
        self._started = False
        self._inflate = zlib.decompressobj(_wbits(coding))
        #: bytes after a finished gzip member too few to say whether another member starts: a lone ``1f``
        self._held = b""
        #: a finished gzip body was followed by bytes that start no member: everything after it is not the body
        self._past_the_body = False

    def decode(self, chunk: bytes) -> Iterator[bytes]:
        """Decode one chunk of the stream, in pieces of at most :data:`_DECODE_PIECE` bytes.

        :param chunk: the next coded bytes
        :ptype chunk: bytes
        :return: the bytes they decode to, piece by piece
        :rtype: Iterator[bytes]
        :raises _Undecodable: when the bytes are not this coding
        """
        data = chunk
        while data:
            if self._inflate.eof:
                data = self._next_member(data)
                if not data:
                    return
            try:
                out = self._inflate.decompress(data, _DECODE_PIECE)
            except zlib.error as exc:
                if self._raw_fallback and not self._started:
                    # a "deflate" body sent without its zlib wrapper, as some servers do: read it as raw deflate
                    self._raw_fallback = False
                    self._inflate = zlib.decompressobj(-zlib.MAX_WBITS)
                    continue
                raise _Undecodable(f"the {self._coding} stream is corrupt ({exc})") from exc
            self._started = True
            data = self._inflate.unconsumed_tail or (self._inflate.unused_data if self._inflate.eof else b"")
            if out:
                yield out

    def _next_member(self, data: bytes) -> bytes:
        """What follows a finished stream: a gzip body's next member, or bytes that refuse the body.

        RFC 1952 lets a gzip file hold several members, each decoded in turn, and zero bytes after one are padding.
        Bytes that do not begin another member (``1f 8b``) are not the body: zlib leaves them unused and httpx's decoder
        dropped them, so the page decoded so far stands and they are read past. A lone ``1f`` at the end of a chunk is
        held until the next byte says which it is.

        :param data: the bytes after the finished stream
        :ptype data: bytes
        :return: the bytes left to decode with a fresh decompressor; empty for padding, a held byte, or bytes past the
            body
        :rtype: bytes
        :raises _Undecodable: for bytes after a deflate stream's end
        """
        if self._coding != "gzip":
            raise _Undecodable(f"the {self._coding} stream has bytes after its end")
        if self._past_the_body:
            return b""
        rest = (self._held + data).lstrip(b"\x00")
        self._held = b""
        if rest == _GZIP_MAGIC[:1]:
            self._held = rest
            return b""
        if not rest:
            return b""
        if not rest.startswith(_GZIP_MAGIC):
            self._past_the_body = True
            return b""
        self._inflate = zlib.decompressobj(_wbits(self._coding))
        return rest

    def flush(self) -> bytes:
        """The stream's last bytes, refusing one that ended before its coding did.

        Every byte received has been decoded by :meth:`decode`, so what is left is at most zlib's own small buffer.

        :return: what was left
        :rtype: bytes
        :raises _Undecodable: when the stream stopped short of its end
        """
        out = self._inflate.flush()
        if self._started and not self._inflate.eof:
            raise _Undecodable(f"the {self._coding} stream ended before its end")
        return out


class _ContentDecoder:
    """The codings a response names, undone in the reverse of the order they were applied."""

    def __init__(self, codings: tuple[str, ...], max_bytes: int) -> None:
        """Build the chain, refusing a registered coding this transport does not decode, or too many codings, and
        reading past a token that names no coding.

        :param codings: the response's codings, in the order applied
        :ptype codings: tuple[str, ...]
        :param max_bytes: the most bytes any form of the body may be
        :ptype max_bytes: int
        :raises _Undecodable: for a coding in :data:`_UNDECODED_CODINGS`, or more than :data:`_MOST_CODINGS`
        """
        lacking = [coding for coding in codings if coding in _UNDECODED_CODINGS]
        if lacking:
            raise _Undecodable(
                f"it is coded {', '.join(lacking)}, which this transport does not decode "
                f"(it decodes {', '.join(DECODABLE_CODINGS)})"
            )
        named = [_ALIASES.get(coding, coding) for coding in reversed(codings)]
        self._chain = [_Inflater(coding) for coding in named if coding in DECODABLE_CODINGS]
        if len(self._chain) > _MOST_CODINGS:
            raise _Undecodable(
                f"it names {len(self._chain)} content codings, more than the {_MOST_CODINGS} this transport undoes"
            )
        self._max_bytes = max_bytes
        # the bytes so far of each form of the body: as received, after each coding undone, the last being the body
        self._sizes = [0] * (len(self._chain) + 1)

    def decode(self, chunk: bytes) -> Iterator[bytes]:
        """Decode one received chunk through every coding, a bounded piece at a time.

        :param chunk: the received bytes
        :ptype chunk: bytes
        :return: the decoded bytes, in pieces of at most :data:`_DECODE_PIECE` (the received chunk itself when the
            response names no coding)
        :rtype: Iterator[bytes]
        :raises _Undecodable: when a coding does not decode
        :raises _PastCap: when any form of the body passes the cap
        """
        return self._through(0, chunk)

    def _through(self, step: int, data: bytes) -> Iterator[bytes]:
        """``data`` counted, then decoded by the steps from ``step`` on, so no step holds more than one piece.

        :param step: the first step to apply
        :ptype step: int
        :param data: that step's input
        :ptype data: bytes
        :return: the chain's output
        :rtype: Iterator[bytes]
        :raises _Undecodable: when a coding does not decode
        :raises _PastCap: when any form of the body passes the cap
        """
        self._sizes[step] += len(data)
        if self._sizes[step] > self._max_bytes:
            raise _PastCap(self._sizes[step])
        if step == len(self._chain):
            if data:
                yield data
            return
        for piece in self._chain[step].decode(data):
            yield from self._through(step + 1, piece)

    def flush(self) -> Iterator[bytes]:
        """Drain every coding at the end of the stream, each step's remainder through the steps after it.

        :return: the last decoded bytes, piece by piece
        :rtype: Iterator[bytes]
        :raises _Undecodable: when a coding stopped short of its end
        :raises _PastCap: when any form of the body passes the cap
        """
        for step, inflater in enumerate(self._chain):
            yield from self._through(step + 1, inflater.flush())


def body_sha256(body: bytes) -> str:
    """SHA-256 of a decoded body in lower-case hex: the form of ``FetchRecord.body_sha256``.

    The same digest as :func:`threetears.search.contracts.sha256_hex`, here so a worker computes it without importing
    the contracts.

    :param body: the decoded body
    :ptype body: bytes
    :return: 64 hex characters
    :rtype: str
    """
    return hashlib.sha256(body).hexdigest()


def received_body(
    chunks: tuple[bytes, ...], codings: tuple[str, ...], max_bytes: int
) -> tuple[bytes, str, str | None, int | None]:
    """The received chunks fingerprinted as received, and decoded by their codings under the cap.

    :param chunks: the bytes as received, in order (content coding kept), at most ``max_bytes`` in all
    :ptype chunks: tuple[bytes, ...]
    :param codings: the response's content codings in the order applied, ``identity`` dropped
    :ptype codings: tuple[str, ...]
    :param max_bytes: the most bytes the body may be in any form: received, between two codings, or decoded
    :ptype max_bytes: int
    :return: the decoded body (empty when undecodable or past the cap); the received bytes' SHA-1 in RFC 4648 base32,
        upper case; why they did not decode, or None; and the count at which a form of the body passed the cap, or None
    :rtype: tuple[bytes, str, str | None, int | None]
    """
    received = hashlib.sha1(usedforsecurity=False)  # the identifier archives index captures by
    for chunk in chunks:
        received.update(chunk)
    fingerprint = base64.b32encode(received.digest()).decode("ascii")
    try:
        decoder = _ContentDecoder(codings, max_bytes)
        pieces = [piece for chunk in chunks for piece in decoder.decode(chunk)]
        pieces.extend(decoder.flush())
    except _Undecodable as exc:
        return b"", fingerprint, str(exc), None
    except _PastCap as exc:
        return b"", fingerprint, None, exc.count
    return b"".join(pieces), fingerprint, None, None
