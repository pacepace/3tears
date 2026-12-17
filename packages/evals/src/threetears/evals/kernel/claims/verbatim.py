"""Finding a quoted stretch in the text it quotes: the verbatim check an extractor's excerpt and restatement pass.

A model asked to copy a stretch of text rarely returns its exact characters. It straightens curly quotes or
guillemets, turns a dash into a hyphen, drops a soft hyphen or a zero-width character, changes case and closes up a run
of spaces. None of that changes what was said, so :func:`verbatim_span` folds both sides the same way before it looks,
and maps a match back to offsets in the original. What a caller stores is the original's own slice at those offsets,
never the model's string. A changed word never matches. Neither does an elided quote: the folded needle must stand
unbroken in the folded text, so an ellipsis matches only where the text itself holds one.

**The fold** (:data:`VERBATIM_FOLD`) reads Unicode's own classes, never a list made for one language, so a French,
German or Japanese text is folded by the same rule as an English one: Unicode NFKC and case folding; every quotation
mark (a character of the general categories Pi and Pf, or of Unicode's Quotation_Mark property as the ``regex``
package reads it, guillemets, ``„`` and the CJK corner brackets among them) to ``"``; every dash (general category Pd) to ``-``; every format character
(category Cf: the soft hyphen, the zero-width characters) removed; and every whitespace run (Unicode's whitespace, a
no-break space included) as one space. A base character and the combining marks after it fold as one unit, so a
decomposed accent matches a composed one, and a match never starts or ends inside a unit: ``ss`` finds ``ß`` whole,
never half of it.

**A match starts and ends on a word's edge.** The edges are Unicode's default word boundaries (UAX #29, as the
``regex`` package draws them), read in the folded text: so a needle never starts or ends inside a word or a number.
``legal`` does not stand in ``illegal``, ``Lee`` not in ``Leeds``, ``he`` not in ``the`` or ``she``, and, since a
separator inside a number joins it, ``3`` not in ``13``, ``79`` not in ``1979``, ``1980`` not in ``1980s`` and ``5
million`` not in ``$1.5 million``. An apostrophe between letters is an edge, since the fold makes every apostrophe a
quotation mark, which joins no word: ``Ann Lee`` stands in ``Ann Lee's`` and in ``d'Ann Lee``. A script set without
spaces between words keeps the boundaries Unicode gives it: one between every two Han ideographs, so ``東京`` stands
in ``東京都``, and around a run of katakana, so ``アン・リー`` stands in ``アン・リーは``. :meth:`VerbatimFold.span`
is the one place every match is made: an extractor's excerpt, located in the candidate's own output, and the quote a
restatement names its original by. No citation of evidence is matched here: a citation names sentence ids, and its
words are the grader's, never checked.

**An excerpt is found with its spaces dropped** (:func:`excerpt_span`): both sides folded, then every space left out,
so a space more or less (around a dash, between a word and a figure, at a line's end) never fails an excerpt. The
excerpt is still one unbroken stretch: every other character must stand in the segment, in order, with nothing
between, and its ends are read on the segment's word edges with its spaces in place.

**Its identity is the fold itself.** :attr:`VerbatimFold.identity` names the revision and a digest of the categories
it folds, the Quotation_Mark property's members, the word-edge rule with a digest of the Unicode data ``regex`` draws
word boundaries from (:func:`regex_unicode_data`: ``regex`` names no Unicode version, so its data stands for one), and
the Unicode database version the categories, NFKC and case folding read (``unicodedata.unidata_version``). Every step that reads text under this fold names that identity, so an edited
class or a Python whose Unicode data differs is a changed definition that never pools with the old one, with no label
to remember to raise.

Engine-internal: the claims steps import it, and nothing here is exported.
"""

from __future__ import annotations

import unicodedata
import sys
from dataclasses import dataclass
from functools import cache, cached_property
from typing import Final

import regex

from threetears.evals.schema.hashing import canonical_digest


#: A character of Unicode's Quotation_Mark property: the quotation marks that are no Pi or Pf character (``"``,
#: ``'``, ``„``, ``‚``, the CJK corner brackets, their full-width and small forms) beside those that are.
QUOTATION_MARK: Final = regex.compile(r"\p{Quotation_Mark}")

#: A place where Unicode's default word boundaries (UAX #29) allow a break: where a needle may start or end.
_WORD_EDGE: Final = regex.compile(r"\b", flags=regex.WORD | regex.V1)

#: The word-edge rule, in words: part of the fold's identity.
_WORD_EDGE_RULE: Final = (
    "word-edges-v1: a match starts and ends where Unicode's default word boundaries (UAX #29, the regex package's "
    "WORD flag) break the folded text; every apostrophe is folded to a quotation mark first, which joins no word"
)


#: The Word_Break values UAX #29 draws word boundaries from, beside Extended_Pictographic.
_WORD_BREAK_VALUES: Final = (
    "ALetter",
    "Numeric",
    "MidNum",
    "MidLetter",
    "MidNumLet",
    "Katakana",
    "Hebrew_Letter",
    "ExtendNumLet",
    "Extend",
    "Format",
    "ZWJ",
    "Regional_Indicator",
    "Double_Quote",
    "Single_Quote",
    "WSegSpace",
    "CR",
    "LF",
    "Newline",
)


@cache
def _every_character() -> str:
    return "".join(chr(code) for code in range(sys.maxunicode + 1) if not 0xD800 <= code <= 0xDFFF)


@cache
def unicode_property(name: str) -> tuple[str, ...]:
    """Every character of a Unicode property as the ``regex`` package reads it, in code point order: what an
    identity digests, so the property's data is part of the definition it names.

    :param name: The property's name (``Quotation_Mark``, ``Sentence_Terminal``, ``Word_Break=Numeric``).
    :return: Its characters.
    """
    return tuple(regex.findall(rf"\p{{{name}}}", _every_character()))


@cache
def regex_unicode_data() -> str:
    """A digest of the Unicode data ``regex`` draws word boundaries from: each character's Word_Break value and
    Extended_Pictographic, as it reads them. ``regex`` names no Unicode version, so its data stands for one: a
    ``regex`` whose Unicode data moves the boundaries moves every identity that reads the fold, and one that does not
    moves none. Computed once per process: the installed data cannot change under it.

    :return: A sha256 hex digest.
    """
    return canonical_digest(
        {
            **{value: unicode_property(f"Word_Break={value}") for value in _WORD_BREAK_VALUES},
            "Extended_Pictographic": unicode_property("Extended_Pictographic"),
        }
    )


@dataclass(frozen=True)
class VerbatimFold:
    """How two texts are folded alike before a quote is looked for, and what that fold is called: by Unicode's
    classes alone.

    :ivar revision: The rule's revision, raised with any change to how :meth:`fold` uses the classes.
    :ivar quote_categories: The general categories folded to ``"``, beside :attr:`quotation_property`'s characters.
    :ivar quotation_property: The Unicode property whose characters are folded to ``"`` too.
    :ivar dash_categories: The general categories folded to ``-``.
    :ivar removed_categories: The general categories that fold to nothing.
    """

    revision: str
    quote_categories: frozenset[str] = frozenset({"Pi", "Pf"})
    quotation_property: str = "Quotation_Mark"
    dash_categories: frozenset[str] = frozenset({"Pd"})
    removed_categories: frozenset[str] = frozenset({"Cf"})

    @property
    def identity(self) -> str:
        """``<revision>:<sha12>``: the revision, and a digest of its classes and the Unicode database version, so a
        change to any of them is a changed identity. Cheap to read: the Unicode data it digests is digested once per
        process (:func:`regex_unicode_data`)."""
        digest = canonical_digest(
            {
                "revision": self.revision,
                "quote_categories": sorted(self.quote_categories),
                "quotation_marks": unicode_property(self.quotation_property),
                "word_edges": [_WORD_EDGE_RULE, regex_unicode_data()],
                "dash_categories": sorted(self.dash_categories),
                "removed_categories": sorted(self.removed_categories),
                "unicode": unicodedata.unidata_version,
            }
        )
        return f"{self.revision}:{digest[:12]}"

    @cached_property
    def _quotation(self) -> regex.Pattern[str]:
        return regex.compile(rf"\p{{{self.quotation_property}}}")

    def _folded(self, character: str) -> str:
        """One character of NFKC and case-folded text as the fold gives it: ``"``, ``-``, a space, nothing, or itself."""
        category = unicodedata.category(character)
        if category in self.removed_categories:
            return ""
        if character.isspace():
            return " "
        if category in self.quote_categories or self._quotation.match(character):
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
        """Where ``needle`` stands in ``haystack``, both folded alike, as offsets in the original: the one place every
        match is made.

        ``haystack[start:end]`` is the original's own stretch, curly quotes, soft hyphens and all. The first match is
        the one returned, so a needle the text holds twice is placed at its first occurrence.

        :param needle: The stretch a model quoted. Its ends' whitespace is ignored.
        :param haystack: The text it says it quotes.
        :param spaces: Whether a space is matched as one; False leaves every space out of both sides, and reads the
            match's word edges in the haystack with its spaces in place.
        :return: ``(start, end)`` in ``haystack``, or None when the folded needle is blank, is not in the folded
            haystack, or matches only from or to the middle of a fold unit or of a word.
        """
        sought = self.fold(needle)[0].strip()
        folded, origins = self.fold(haystack)
        places = list(range(len(folded)))
        searched = folded
        if not spaces:
            sought = sought.replace(" ", "")
            places = [at for at, character in enumerate(folded) if character != " "]
            searched = "".join(folded[at] for at in places)
        if not sought:
            return None
        at = searched.find(sought)
        while at != -1:
            start, end = places[at], places[at + len(sought) - 1] + 1
            starts_a_unit = start == 0 or origins[start - 1] != origins[start]
            ends_a_unit = end == len(folded) or origins[end] != origins[end - 1]
            if starts_a_unit and ends_a_unit and _WORD_EDGE.match(folded, start) and _WORD_EDGE.match(folded, end):
                return origins[start][0], origins[end - 1][1]
            at = searched.find(sought, at + 1)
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
#: ellipsis; revision 3 reads Unicode's classes in place of a table of English typography; revision 4 matches on
#: word edges.
VERBATIM_FOLD: Final = VerbatimFold(revision="verbatim-fold-v4")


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
