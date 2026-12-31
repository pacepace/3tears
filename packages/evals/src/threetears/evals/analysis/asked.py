"""What a case asked, read apart from the world state its host wrote into it.

A host that shows a judge the world a case ran in writes it into the case's own text: a part per kind of state, each a
``## <name>`` heading over JSON, among the parts that hold what was asked::

    The world as it stood before the first turn:

    ## music
    {"catalog": [...]}

    ## Jules
    what time is it?

Two readers need the difference. A page never prints a host's JSON open (:func:`asked_parts`), and a text kept to a
length keeps what was asked before it keeps any state (:func:`cut_asked`): the state runs to thousands of characters and
usually comes first, so the first few hundred characters of such a case hold none of what it asked.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass

__all__ = ["AskedPart", "asked_parts", "cut_asked"]

#: A heading in what a case asked: a ``## <name>`` line, which opens a part.
_HEADING = re.compile(r"^## (?P<name>[^\n]+)$", re.MULTILINE)

#: What a state's body opens on.
_STATE_OPENS = ("{", "[")

#: What stands between a part that was cut and the next heading, which must start its own line to be read as one.
_BREAK = "\n\n"


@dataclass(frozen=True)
class AskedPart:
    """One part of what a case asked, in the case's order; the parts' texts join to the whole text.

    :ivar name: Its heading; empty for the text before the first one.
    :ivar text: Its whole text, its heading's line included.
    :ivar state: Whether it is world state: its body opens on JSON (``{`` or ``[``).
    """

    name: str
    text: str
    state: bool

    @property
    def body(self) -> str:
        """Its text without its heading's line."""
        return self.text.partition("\n")[2] if self.name else self.text


def asked_parts(text: str) -> list[AskedPart]:
    """The parts of what a case asked: the text before its first heading, where there is any, then a part per heading,
    each up to the next heading or the end.

    :param text: What the case asked, as the judge was shown it.
    :return: The parts; the whole text as one unnamed part where it holds no heading, and none for an empty text.
    """
    found = list(_HEADING.finditer(text))
    starts = [*(match.start() for match in found), len(text)]
    lead = text[: starts[0]]
    parts = [AskedPart(name="", text=lead, state=False)] if lead else []
    for match, end in zip(found, starts[1:], strict=True):
        parts.append(
            AskedPart(
                name=match["name"].strip(),
                text=text[match.start() : end],
                state=text[match.end() : end].lstrip().startswith(_STATE_OPENS),
            )
        )
    return parts


def _least(part: AskedPart, cut: Callable[[str, int], str]) -> str:
    """The least of a state part that still reads as one: its heading and the character its JSON opens on, cut there."""
    opens = len(part.text) - len(part.body.lstrip()) + 1
    return cut(part.text, opens + 1)


def cut_asked(text: str, cap: int, cut: Callable[[str, int], str]) -> str:
    """What a case asked in at most ``cap`` characters, its own words kept before any world state.

    A text that fits is itself, and one with no state is cut as any text is. Where it holds state, its words are kept
    whole, in place, and the state gets the room they leave: each state part in turn, every one keeping at least its
    heading, so the text still says which state the case came with. Words too long for the room alone are cut at their
    end.

    :param text: What the case asked, whole or already cut.
    :param cap: The most characters to keep, each cut's marker included.
    :param cut: How the caller cuts a text to a length from its start, marking the cut.
    :return: The text, at most ``cap`` characters.
    """
    if len(text) <= cap:
        return text
    parts = asked_parts(text)
    owed = [len(_least(part, cut)) + len(_BREAK) for part in parts if part.state]
    if not owed:
        return cut(text, cap)
    room = cap - sum(len(part.text) for part in parts if not part.state)
    kept: list[str] = []
    for index, part in enumerate(parts):
        if not part.state:
            kept.append(part.text)
            continue
        least = owed.pop(0)
        after = "" if index == len(parts) - 1 else _BREAK
        share = max(room - sum(owed), least) - len(after)
        held = part.text if len(part.text) <= share + len(after) else cut(part.text, share) + after
        kept.append(held)
        room -= len(held)
    return cut("".join(kept), cap)
