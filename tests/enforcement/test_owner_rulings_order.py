"""Enforcement: ``.prawduct/owner-rulings.md`` runs newest first, holds each paragraph once, and points by date.

The file's header says its entries run newest first, so a reader takes the first entry on a topic as the newest. A
block of entries merged in from another line keeps that line's order, and a merge can bring one ruling in twice;
either makes the header false, and "the ruling above" then names the older ruling. Each entry opens with its date in
bold (``**2026-12-23 (...)**`` or ``**2026-12-23.**``):

- no entry is dated after the entry before it;
- no paragraph appears twice;
- no entry names another as "the ruling above", "the entry below", "item 2 above" or "(below, ...)": within one date
  the order is not promised, so an entry names the one it means by its date and subject.
"""

from __future__ import annotations

import re
from collections import Counter
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
_RULINGS = _REPO_ROOT / ".prawduct" / "owner-rulings.md"

#: An entry's opening date, in bold.
_DATE = re.compile(r"^\*\*(\d{4}-\d{2}-\d{2})")

#: A pointer to another entry by where it sits: "the ruling above", "rulings below", "the entries above", "Item 2
#: above", "item (3) below", "(below, at their own dates)". "Below C" and "above its spend" are not pointers.
_POSITIONAL = re.compile(
    r"\b(?:rulings?|entry|entries|[Ii]tem \(?\d+\)?)\s+(?:above|below)\b|\(\s*(?:above|below)\b",
)


def _paragraphs(text: str) -> list[tuple[int, str]]:
    """Each paragraph (lines between blank lines) with the line it starts on."""
    paragraphs: list[tuple[int, str]] = []
    lines: list[str] = []
    start = 0
    for number, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            if lines:
                paragraphs.append((start, "\n".join(lines)))
                lines = []
            continue
        if not lines:
            start = number
        lines.append(line)
    if lines:
        paragraphs.append((start, "\n".join(lines)))
    return paragraphs


def _entry_paragraphs(text: str) -> list[tuple[int, str]]:
    """The paragraphs from the first dated entry on: the title and the header comment are not entries."""
    paragraphs = _paragraphs(text)
    first = next((i for i, (_, para) in enumerate(paragraphs) if _DATE.match(para)), len(paragraphs))
    return paragraphs[first:]


def out_of_order(text: str) -> list[str]:
    """Each entry dated after the entry before it, by line and both dates."""
    found: list[str] = []
    previous: tuple[int, str] | None = None
    for line, para in _entry_paragraphs(text):
        match = _DATE.match(para)
        if match is None:
            continue
        date = match.group(1)
        if previous is not None and date > previous[1]:
            found.append(f"line {line}: {date} sits after the {previous[1]} entry at line {previous[0]}")
        previous = (line, date)
    return found


def repeated(text: str) -> list[str]:
    """Each paragraph that appears more than once, by the lines it starts on."""
    entries = _entry_paragraphs(text)
    counts = Counter(" ".join(para.split()) for _, para in entries)
    found: list[str] = []
    for key, count in counts.items():
        if count > 1:
            lines = [line for line, para in entries if " ".join(para.split()) == key]
            found.append(f"lines {lines}: {key[:80]!r} appears {count} times")
    return found


def positional(text: str) -> list[str]:
    """Each pointer to another entry by its place in the file."""
    found: list[str] = []
    for line, para in _entry_paragraphs(text):
        for match in _POSITIONAL.finditer(para):
            at = line + para.count("\n", 0, match.start())
            found.append(f"line {at}: {match.group(0)!r}")
    return found


def test_the_entries_run_newest_first_by_date() -> None:
    found = out_of_order(_RULINGS.read_text())
    assert not found, "owner-rulings.md runs newest first; move each entry to its date:\n" + "\n".join(found)


def test_no_paragraph_appears_twice() -> None:
    found = repeated(_RULINGS.read_text())
    assert not found, "owner-rulings.md holds each ruling once; drop the copy:\n" + "\n".join(found)


def test_no_entry_points_at_another_by_its_place() -> None:
    found = positional(_RULINGS.read_text())
    assert not found, "name the entry meant by its date and subject, not above or below:\n" + "\n".join(found)


_PLANTED = (
    "# Owner Rulings\n\n<!-- newest first -->\n\n"
    "**2026-12-21 (b).** Kept, under the 2026-12-20 ruling (a).\n\n"
    "*Reading:* a continuation paragraph.\n\n"
    "**2026-12-20 (a).** Below C reads as acceptance; a cap sits above its spend.\n"
)


def test_a_file_in_order_with_no_repeat_and_no_pointer_passes() -> None:
    assert out_of_order(_PLANTED) == []
    assert repeated(_PLANTED) == []
    assert positional(_PLANTED) == []


def test_an_entry_dated_after_the_one_before_it_is_named() -> None:
    planted = _PLANTED + "\n**2026-12-22 (c).** Out of place.\n"
    found = out_of_order(planted)
    assert len(found) == 1 and "2026-12-22 sits after the 2026-12-20 entry" in found[0], found


def test_a_paragraph_given_twice_is_named() -> None:
    planted = _PLANTED + "\n**2026-12-21 (b).** Kept, under the 2026-12-20 ruling (a).\n"
    found = repeated(planted)
    assert len(found) == 1 and "appears 2 times" in found[0], found


def test_each_positional_pointer_shape_is_named() -> None:
    shapes = ("the ruling above", "the rulings below", "in the entries above", "Item 2 above", "item (3) below")
    planted = _PLANTED + "".join(f"\n**2026-12-19 (p{i}).** Under {shape}.\n" for i, shape in enumerate(shapes))
    planted += "\n**2026-12-18 (q).** Two earlier rulings (below, at their own dates).\n"
    found = positional(planted)
    assert len(found) == len(shapes) + 1, found
