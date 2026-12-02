"""A long JSON reply decoded a bounded piece at a time, on a thread taking turns with the caller's event loop.

``json.loads`` of a reply's bytes makes the whole document text first, in one C call that keeps the interpreter lock
throughout: a 12 MB reply's text is 3,000 pages of memory faulted in, 3-9 ms of CPU on a Linux host and 26-30 ms with
every core busy (2026-12-02), while the caller's loop waits for the lock. Only then does the decode reach its first
object, where an ``object_hook`` can let the loop run.

:func:`loads_in_turns` makes the text a piece at a time instead (:data:`_PIECE_BYTES` of bytes, an incremental decoder
of the encoding ``json`` itself detects, so a character split across two pieces is whole), and decodes a top-level
object's values one at a time from a window of the text, a top-level ``rows`` array an element at a time. The thread
takes its turn after each piece and wherever ``object_hook`` takes one. No step is longer than a piece or one value.

Its answer is ``json.loads``' answer, and its errors are ``json.loads``' errors: a document that is not one object,
or that fails here for any reason, is decoded again by ``json.loads`` in one call, which returns or raises exactly
as it always has. Only a reply that cannot be read pays for the second decode. A reply ``json.loads`` reads that this
reader refused is a defect here, one that puts the whole-document hold back: it is recorded (``contain``) as it is
answered.
"""

from __future__ import annotations

import codecs
import json
import re
from collections.abc import Callable
from typing import Any, Final

from threetears.core.loop_turns import LoopTurns
from threetears.observe import contain, get_logger

__all__ = ["loads_in_turns"]

#: the bytes made text in one call: a quarter of a megabyte is well under a millisecond of the lock on a busy host
_PIECE_BYTES: Final = 256 * 1024

#: the key whose array is decoded an element at a time: a reply's rows
_STREAMED_KEY: Final = "rows"

#: how near the window's end a value may end and still be decoded again with more text: past any number's length here
_CUT_TOKEN_CHARACTERS: Final = 64

#: JSON's whitespace, as ``json`` itself skips it
_WHITESPACE: Final = re.compile(r"[ \t\n\r]*")

_log = get_logger(__name__)


class _NotRead(ValueError):
    """the document is not one this reader decodes a piece at a time (not one object): ``json.loads`` decides."""


class _Window:
    """the document's text from the reading position on, a piece more made whenever a value runs past its end."""

    __slots__ = ("_bytes", "_decoder", "_json", "_made", "_piece", "_turns", "at", "text")

    def __init__(
        self, document: bytes, turns: LoopTurns, piece: int, object_hook: Callable[[dict[str, Any]], Any] | None
    ) -> None:
        self._bytes = memoryview(document)
        self._decoder = codecs.getincrementaldecoder(json.detect_encoding(document))("surrogatepass")
        self._json = json.JSONDecoder(object_hook=object_hook)
        self._made = 0
        self._piece = piece
        self._turns = turns
        self.text = ""
        self.at = 0

    def more(self) -> bool:
        """make more of the document text: a piece, or as much as the window holds past the position (so a value
        longer than a piece is read again a logarithmic number of times, never once a piece); False at the end."""
        if self._made >= len(self._bytes):
            return False
        wanted = max(self._piece, len(self.text) - self.at)
        end = min(len(self._bytes), self._made + wanted)
        made = self._decoder.decode(self._bytes[self._made : end], final=end == len(self._bytes))
        self._made = end
        self.text = self.text[self.at :] + made
        self.at = 0
        self._turns.take()
        return True

    def peek(self) -> str:
        """the next character past whitespace ("" at the end of the document), the position moved to it."""
        while True:
            matched = _WHITESPACE.match(self.text, self.at)
            self.at = matched.end() if matched is not None else self.at
            if self.at < len(self.text):
                return self.text[self.at]
            if not self.more():
                return ""

    def expect(self, character: str) -> None:
        """step past ``character``, the next past whitespace.

        :raises ValueError: when the next character is another
        """
        if self.peek() != character:
            raise ValueError(f"expected {character!r} at {self.at}")
        self.at += 1

    def value(self) -> Any:
        """the next JSON value, past whitespace, decoded whole; a value the window ends in is read again with more.

        :raises ValueError: when the text there is no JSON value
        """
        if not self.peek():
            raise ValueError("expected a value at the end of the document")
        while True:
            try:
                decoded, end = self._json.raw_decode(self.text, self.at)
            except json.JSONDecodeError:
                if self.more():
                    continue
                raise
            if len(self.text) - end < _CUT_TOKEN_CHARACTERS and self.more():
                # a number the window cut (``1.`` of ``1.5``) decodes as its first part: one ending this near the
                # window's end is decoded again with the rest
                continue
            self.at = end
            return decoded


def loads_in_turns(
    document: bytes,
    turns: LoopTurns,
    *,
    object_hook: Callable[[dict[str, Any]], Any] | None = None,
    piece: int = _PIECE_BYTES,
) -> Any:
    """``json.loads(document, object_hook=object_hook)``, made text and decoded a piece at a time, the thread taking
    ``turns`` between pieces.

    :param document: the JSON document's bytes, in any encoding ``json.loads`` reads
    :ptype document: bytes
    :param turns: the thread's turns with the caller's loop
    :ptype turns: LoopTurns
    :param object_hook: as ``json.loads`` takes it: called with each object decoded, the document's own last. An object
        the window cut is decoded, and handed to it, again with more text: it must do nothing but answer (and take a
        turn)
    :ptype object_hook: Callable[[dict[str, Any]], Any] | None
    :param piece: the bytes made text in one call
    :ptype piece: int
    :return: the document's value, as ``json.loads`` answers it
    :rtype: Any
    :raises ValueError: as ``json.loads`` raises it, for a document that is not JSON
    """
    try:
        return _object(_Window(document, turns, piece, object_hook), object_hook)
    except (
        _NotRead
    ):  # NOSILENT: not one object, so json.loads reads it in one call and returns or raises as it always has
        return json.loads(document, object_hook=object_hook)
    except ValueError as refused:
        # json.loads reads it again in one call, and returns or raises exactly as it always has; when it answers, this
        # reader refused a document it should have read, and the whole-document hold it exists to end is back
        answered = json.loads(document, object_hook=object_hook)
        contain(
            refused,
            log=_log,
            what="a JSON reply json.loads reads was refused by the piecewise reader: decoded whole, holding the loop",
            extra={"document_bytes": len(document), "piece": piece},
        )
        return answered


def _object(window: _Window, object_hook: Callable[[dict[str, Any]], Any] | None) -> Any:
    """the document's one top-level object, its ``rows`` array an element at a time.

    :raises ValueError: when the document is not one object (:class:`_NotRead`), or not JSON
    """
    if window.peek() != "{":
        raise _NotRead("not one object")
    window.at += 1
    decoded: dict[str, Any] = {}
    if window.peek() == "}":
        window.at += 1
    else:
        while True:
            if window.peek() != '"':
                raise ValueError(f"expected a key at {window.at}")
            key = window.value()
            window.expect(":")
            decoded[key] = _array(window) if key == _STREAMED_KEY and window.peek() == "[" else window.value()
            following = window.peek()
            window.at += 1
            if following == "}":
                break
            if following != ",":
                raise ValueError(f"expected ',' or '}}' at {window.at - 1}")
    if window.peek():
        raise ValueError(f"extra data at {window.at}")
    return decoded if object_hook is None else object_hook(decoded)


def _array(window: _Window) -> list[Any]:
    """the array at the position, an element at a time.

    :raises ValueError: when it is not a JSON array
    """
    window.expect("[")
    elements: list[Any] = []
    if window.peek() == "]":
        window.at += 1
        return elements
    while True:
        elements.append(window.value())
        following = window.peek()
        window.at += 1
        if following == "]":
            return elements
        if following != ",":
            raise ValueError(f"expected ',' or ']' at {window.at - 1}")
