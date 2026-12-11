"""Finding a quoted stretch in the text it quotes: the verbatim check every claim excerpt and evidence quote passes.

A model asked to copy a stretch of text rarely returns its exact characters. It straightens curly quotes or
guillemets, turns a dash into a hyphen, drops a soft hyphen or a zero-width character, changes case and closes up a run
of spaces. None of that changes what was said, so :func:`verbatim_span` folds both sides the same way before it looks,
and maps a match back to offsets in the original. What a caller stores is the original's own slice at those offsets,
never the model's string. A changed word never matches. Neither does an elided quote: the folded needle must stand
unbroken in the folded text, so an ellipsis matches only where the text itself holds one.

**The fold** (:data:`VERBATIM_FOLD`) reads Unicode's own classes, never a list made for one language, so a French,
German or Japanese text is folded by the same rule as an English one: Unicode NFKC and case folding; every quotation
mark (a character of the general categories Pi and Pf, or of Unicode's Quotation_Mark property, guillemets, ``„`` and
the CJK corner brackets among them) to ``"``; every dash (general category Pd) to ``-``; every format character
(category Cf: the soft hyphen, the zero-width characters) removed; and every whitespace run (Unicode's whitespace, a
no-break space included) as one space. A base character and the combining marks after it fold as one unit, so a
decomposed accent matches a composed one, and a match never starts or ends inside a unit: ``ss`` finds ``ß`` whole,
never half of it.

**An excerpt is found with its spaces dropped** (:func:`excerpt_span`): both sides folded, then every space left out,
so a space more or less (around a dash, between a word and a figure, at a line's end) never fails an excerpt. The
excerpt is still one unbroken stretch: every other character must stand in the segment, in order, with nothing
between.

**Its identity is the fold itself.** :attr:`VerbatimFold.identity` names the revision and a digest of the categories
it folds, the Quotation_Mark table and the Unicode database version the categories, NFKC and case folding read
(``unicodedata.unidata_version``). Every step that checks a quote with this fold names that identity, so an edited
class or a Python whose Unicode data differs is a changed definition that never pools with the old one, with no label
to remember to raise.

Engine-internal: the claims steps import it, and nothing here is exported.
"""

from __future__ import annotations

import unicodedata
from dataclasses import dataclass
from typing import Final

from threetears.evals.schema.hashing import canonical_digest


#: Unicode's Quotation_Mark property (PropList.txt), as code point ranges: the quotation marks that are no Pi or Pf
#: character (``"``, ``'``, ``„``, ``‚``, the CJK corner brackets, their full-width and small forms) beside those that
#: are. ``tests/test_verbatim.py`` holds it to the property as the ``regex`` package reads it.
QUOTATION_MARKS: Final[frozenset[str]] = frozenset(
    chr(code)
    for start, end in (
        (0x0022, 0x0022),
        (0x0027, 0x0027),
        (0x00AB, 0x00AB),
        (0x00BB, 0x00BB),
        (0x2018, 0x201F),
        (0x2039, 0x203A),
        (0x2E42, 0x2E42),
        (0x300C, 0x300F),
        (0x301D, 0x301F),
        (0xFE41, 0xFE44),
        (0xFF02, 0xFF02),
        (0xFF07, 0xFF07),
        (0xFF62, 0xFF63),
    )
    for code in range(start, end + 1)
)


@dataclass(frozen=True)
class VerbatimFold:
    """How two texts are folded alike before a quote is looked for, and what that fold is called: by Unicode's
    classes alone.

    :ivar revision: The rule's revision, raised with any change to how :meth:`fold` uses the classes.
    :ivar quote_categories: The general categories folded to ``"``, beside :attr:`quotation_marks`.
    :ivar quotation_marks: The characters of Unicode's Quotation_Mark property, folded to ``"``.
    :ivar dash_categories: The general categories folded to ``-``.
    :ivar removed_categories: The general categories that fold to nothing.
    """

    revision: str
    quote_categories: frozenset[str] = frozenset({"Pi", "Pf"})
    quotation_marks: frozenset[str] = QUOTATION_MARKS
    dash_categories: frozenset[str] = frozenset({"Pd"})
    removed_categories: frozenset[str] = frozenset({"Cf"})

    @property
    def identity(self) -> str:
        """``<revision>:<sha12>``: the revision, and a digest of its classes and the Unicode database version, so a
        change to any of them is a changed identity."""
        digest = canonical_digest(
            {
                "revision": self.revision,
                "quote_categories": sorted(self.quote_categories),
                "quotation_marks": sorted(self.quotation_marks),
                "dash_categories": sorted(self.dash_categories),
                "removed_categories": sorted(self.removed_categories),
                "unicode": unicodedata.unidata_version,
            }
        )
        return f"{self.revision}:{digest[:12]}"

    def _folded(self, character: str) -> str:
        """One character of NFKC and case-folded text as the fold gives it: ``"``, ``-``, a space, nothing, or itself."""
        category = unicodedata.category(character)
        if category in self.removed_categories:
            return ""
        if character.isspace():
            return " "
        if category in self.quote_categories or character in self.quotation_marks:
            return '"'
        if category in self.dash_categories:
            return "-"
        return character

    def fold(self, text: str) -> tuple[str, list[tuple[int, int]]]:
        """``text`` folded, and for each folded character the offsets of the unit of ``text`` it came from.

        :param text: The text to fold.
        :return: The folded text, and one ``(start, end)`` per folded character.
        """
        folded: list[str] = []
        origins: list[tuple[int, int]] = []
        for start, end in _units(text):
            for character in unicodedata.normalize("NFKC", text[start:end]).casefold():
                character = self._folded(character)
                if not character:
                    continue
                if character == " ":
                    if folded and folded[-1] == " ":
                        origins[-1] = (origins[-1][0], end)
                        continue
                folded.append(character)
                origins.append((start, end))
        return "".join(folded), origins

    def span(self, needle: str, haystack: str, *, spaces: bool = True) -> tuple[int, int] | None:
        """Where ``needle`` stands in ``haystack``, both folded alike, as offsets in the original.

        ``haystack[start:end]`` is the original's own stretch, curly quotes, soft hyphens and all. The first match is
        the one returned, so a needle the text holds twice is placed at its first occurrence.

        :param needle: The stretch a model quoted. Its ends' whitespace is ignored.
        :param haystack: The text it says it quotes.
        :param spaces: Whether a space is matched as one; False leaves every space out of both sides.
        :return: ``(start, end)`` in ``haystack``, or None when the folded needle is blank, is not in the folded
            haystack, or matches only from or to the middle of a fold unit.
        """
        sought = self.fold(needle)[0].strip()
        folded, origins = self.fold(haystack)
        if not spaces:
            sought = sought.replace(" ", "")
            kept = [at for at, character in enumerate(folded) if character != " "]
            folded, origins = "".join(folded[at] for at in kept), [origins[at] for at in kept]
        if not sought:
            return None
        at = folded.find(sought)
        while at != -1:
            last = at + len(sought) - 1
            starts_a_unit = at == 0 or origins[at - 1] != origins[at]
            ends_a_unit = last == len(folded) - 1 or origins[last + 1] != origins[last]
            if starts_a_unit and ends_a_unit:
                return origins[at][0], origins[last][1]
            at = folded.find(sought, at + 1)
        return None


def _units(text: str) -> list[tuple[int, int]]:
    """Each fold unit of ``text`` as its ``(start, end)`` offsets: a character and the combining marks after it."""
    units: list[tuple[int, int]] = []
    for index, character in enumerate(text):
        if units and unicodedata.combining(character):
            units[-1] = (units[-1][0], index + 1)
        else:
            units.append((index, index + 1))
    return units


#: The fold every claims step checks a quote with. Revision 2 dropped revision 1's refusal of any needle holding an
#: ellipsis; revision 3 reads Unicode's classes in place of a table of English typography.
VERBATIM_FOLD: Final = VerbatimFold(revision="verbatim-fold-v3")


#: How an excerpt is found in its segment, by revision and in words: part of the extractor's identity.
EXCERPT_RULE: Final = (
    "excerpt-v2: the excerpt and its segment are folded by the verbatim fold, every space then left out of both, and "
    "the excerpt must stand unbroken in the segment, starting and ending on whole fold units"
)


def excerpt_span(needle: str, haystack: str) -> tuple[int, int] | None:
    """Where an excerpt stands in its segment: under :data:`VERBATIM_FOLD`, with every space left out of both.

    :param needle: The excerpt a model gave.
    :param haystack: The segment's text.
    :return: ``(start, end)`` in ``haystack``, or None.
    """
    return VERBATIM_FOLD.span(needle, haystack, spaces=False)


def verbatim_span(needle: str, haystack: str) -> tuple[int, int] | None:
    """Where ``needle`` stands in ``haystack`` under :data:`VERBATIM_FOLD` (:meth:`VerbatimFold.span`).

    :param needle: The stretch a model quoted.
    :param haystack: The text it says it quotes.
    :return: ``(start, end)`` in ``haystack``, or None.
    """
    return VERBATIM_FOLD.span(needle, haystack)


__all__: list[str] = []
