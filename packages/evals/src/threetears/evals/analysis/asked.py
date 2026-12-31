"""What a case asked, read apart from the world state its host wrote into it.

A host that shows a judge the world a case ran in writes it into the case's own text: a part per kind of state, each a
``## <name>`` heading over JSON, among the parts that hold what was asked::

    The world as it stood before the first turn:

    ## garden
    {"beds": [...]}

    ## visitor
    what is in flower?

Two readers need the difference. A page never prints a host's JSON open (:func:`asked_parts`), and a text kept to a
length keeps what was asked before it keeps any state (:func:`cut_asked`): the state runs to thousands of characters and
usually comes first, so the first few hundred characters of such a case hold none of what it asked.

State is only what reads as JSON, or as near to it as a host's own shortening or a language's own notation leaves it
(``[1, 2, ...]``, ``{'open': True}``), whole or as far as a cut left it. A page leaves state out, so anything else under
a heading (``[User] Where can I park?``, a question after the JSON) is the case's own words, however it opens.
"""

from __future__ import annotations

import re
from bisect import bisect_left
from collections.abc import Callable, Sequence
from dataclasses import dataclass

__all__ = ["asked_parts", "cut_asked"]

#: A heading in what a case asked: a ``## <name>`` line, which opens a part.
_HEADING = re.compile(r"^## (?P<name>[^\n]+)$", re.MULTILINE)

_BLANKS = re.compile(r"\s*")

#: What stands between a part that was cut and what follows it, so where its JSON stops can still be read.
_BREAK = "\n\n"

#: Where JSON that was cut short stops: at the mark of the cut, with a blank line or nothing after it. JSON a host
#: writes holds no blank line of its own.
_CUT_SHORT = re.compile(r"(?:…|\.\.\.)(?=\r?\n\r?\n|\s*\Z)")

#: What may follow whole JSON on its last line: nothing but the mark of a cut. A list with more after it is prose
#: (``[1] as the note says``).
_LINE_ENDS = re.compile(r"[ \t]*…?[ \t]*(?:\r?\n|\Z)")

_QUOTED = r"""(?:"(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*')"""

#: An object with a quoted key, which no prose opens on, so words may follow it on its own line.
_KEYED = re.compile(rf"\{{\s*{_QUOTED}\s*:", re.DOTALL)

#: The words JSON holds, with those a host's own language writes for them.
_WORDS = ("true", "false", "null", "True", "False", "None", "NaN", "Infinity", "-Infinity")

#: One token of JSON, a mark of what was left out of it, or the blanks between two. A string may hold a line break as
#: written.
_TOKEN = re.compile(
    rf"\s+|{_QUOTED}|[{{}}\[\],:]|{'|'.join(_WORDS)}|-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?|…|\.\.\.",
    re.DOTALL,
)

#: What is left of a number a cut ended inside, past the digits that still read as one.
_CUT_NUMBER = re.compile(r"[-+.eE\d]+")


@dataclass(frozen=True)
class _AskedPart:
    """One part of what a case asked, in the case's order; the parts' texts join to the whole text.

    :ivar name: Its heading; empty for the text before the first one, and for words that follow a part's JSON.
    :ivar text: Its whole text, its heading's line included.
    :ivar body: Its text without its heading's line.
    :ivar json: Whether its body is JSON, whole or cut short, with nothing else in it.
    :ivar cut: Whether that JSON stops at the mark of a cut, which may have taken words after it too.
    """

    name: str
    text: str
    body: str
    json: bool
    cut: bool

    @property
    def state(self) -> bool:
        """Whether it is world state: JSON under a heading of its own."""
        return self.json and bool(self.name)


def _read_json(text: str, at: int, stop: int) -> tuple[int, bool]:
    """Where the JSON that opens at ``at`` stops reading, before ``stop``, and whether it closed there."""
    depth = 0
    while (token := _TOKEN.match(text, at, stop)) is not None:
        at = token.end()
        depth += {"{": 1, "[": 1, "}": -1, "]": -1}.get(token[0], 0)
        if depth == 0:
            return at, True
    return at, False


def _json_ends(text: str, at: int, cuts: Sequence[tuple[int, int]]) -> int | None:
    """Where the JSON object or list that opens at ``at`` ends, the mark of a cut included; None where none does: other
    text, prose that opens on a bracket among it. ``cuts`` is where each mark of a cut stands (:data:`_CUT_SHORT`)."""
    if not text.startswith(("{", "["), at):
        return None
    end, closed = _read_json(text, at, len(text))
    if closed:
        line = _LINE_ENDS.match(text, end)
        if line is not None:
            return line.end()
        return end if _KEYED.match(text, at) is not None else None
    after = bisect_left(cuts, (at, 0))
    if after == len(cuts):
        return None
    marked, past = cuts[after]
    stopped, closed = _read_json(text, at, marked)
    left = text[stopped:marked]
    inside = (
        not left
        or left.startswith(('"', "'"))
        or _CUT_NUMBER.fullmatch(left) is not None
        or any(word.startswith(left) for word in _WORDS)
    )
    return past if inside and not closed else None


def _past_blanks(text: str, at: int) -> int:
    """The first place from ``at`` that is not blank."""
    blanks = _BLANKS.match(text, at)
    return blanks.end() if blanks is not None else at


def asked_parts(text: str) -> list[_AskedPart]:
    """The parts of what a case asked: the text before its first heading, where there is any, then a part per heading,
    each up to the next heading or the end. A part whose body opens on JSON ends where its JSON does, so a heading
    written inside a string opens no part, and words that follow the JSON are a part of their own, with no name.

    :param text: What the case asked, as the judge was shown it, whole or cut.
    :return: The parts; the whole text as one unnamed part where it holds no heading and opens on no JSON, and none for
        an empty text.
    """
    cuts = [mark.span() for mark in _CUT_SHORT.finditer(text)]
    parts: list[_AskedPart] = []
    at = 0
    while at < len(text):
        heading = _HEADING.match(text, at)
        body = min(heading.end() + 1, len(text)) if heading is not None else at
        end = opens = _past_blanks(text, body)
        while (closes := _json_ends(text, end, cuts)) is not None:
            end = _past_blanks(text, closes)
        holds_json = end > opens
        if not holds_json:
            following = _HEADING.search(text, body)
            end = following.start() if following is not None else len(text)
        name = heading["name"].strip() if heading is not None else ""
        marked = bisect_left(cuts, (end, 0)) - 1
        cut = holds_json and marked >= 0 and cuts[marked][1] > opens and not text[cuts[marked][1] : end].strip()
        parts.append(_AskedPart(name=name, text=text[at:end], body=text[body:end], json=holds_json, cut=cut))
        at = end
    return parts


def _least(part: _AskedPart, cut: Callable[[str, int], str]) -> int:
    """The least room a state part takes that still reads as one: its heading and the character its JSON opens on, cut
    there, and the break after it."""
    opens = len(part.text) - len(part.body.lstrip()) + 1
    return len(cut(part.text, opens + 1)) + len(_BREAK)


def cut_asked(text: str, cap: int, cut: Callable[[str, int], str]) -> str:
    """What a case asked in at most ``cap`` characters, its own words kept before any world state.

    A text that fits is itself, and one with no state is cut as any text is. Where it holds state, its words are kept
    whole, in place, and the state gets the room they leave: each state part in turn, as many as have room for at least
    their headings, so the text still says which state the case came with. Words too long for the room alone are cut at
    their end, and no state is kept beside them.

    :param text: What the case asked, whole or already cut.
    :param cap: The most characters to keep, each cut's marker included.
    :param cut: How the caller cuts a text to a length from its start, marking the cut with ``…``.
    :return: The text, at most ``cap`` characters.
    """
    if len(text) <= cap:
        return text
    parts = asked_parts(text)
    room = cap - sum(len(part.text) for part in parts if not part.state)
    owed: list[int] = []
    for part in parts:
        if part.state:
            if sum(owed) + (least := _least(part, cut)) > room:
                break
            owed.append(least)
    kept: list[str] = []
    for part in parts:
        if not part.state:
            kept.append(part.text)
        elif owed:
            owed.pop(0)
            after = "" if part is parts[-1] else _BREAK
            share = room - sum(owed)
            held = part.text if len(part.text) <= share else cut(part.text, share - len(after)) + after
            kept.append(held)
            room -= len(held)
    return cut("".join(kept), cap)
