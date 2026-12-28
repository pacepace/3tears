"""Every analyst skill this package ships says how sure a finding is by its luck, and never in the retired wordings; and no
guide or skill states a rule for "better" and "worse" that the package no longer follows.

The owner retired the undecided wordings from everything the package prints (2026-12-22): "cannot tell apart" and the
"separated" forms before it each say less than the luck figure does, and a reader takes most of them for "the same". A
finding says its direction and carries its tag, "10 points lower (likely)". The renderer refuses the wordings above a
written page's appendix, and a report the writer drafts sits beside what the skill teaches, so a skill that teaches one
puts it back on the page. Held here on every Markdown file of every skill the package ships: the shipped skill and each
example's skills under ``examples/*/skills/``. A candidate skill is built from the shipped one where it runs, so no
checked-in copy is scanned.

The wordings are the page's own (:data:`~packages.evals.tests.retired_wording_support.RETIRED_UNDECIDED`), and the
statistical verb "separated" in any form. A skill names them only to forbid them, as one quoted list (:data:`AVOIDED`):
where the analyst is told what never to write (``writing.md``) and where the editor raises a draft that uses them
(``editor.md``). Anywhere else a wording fails, naming its file and line.

One directory is left out, by name: rung 5's ``skills/control/``, a frozen copy of the skill shipped on 2026-11-03.
Every rung-5 writer recording is keyed by its digest (and the lead-first arm's, which is built from it), so a word
changed there leaves all 14 reports unreplayable until they are recorded again at a model's price.

**The retired rules** (:data:`~packages.evals.tests.retired_wording_support.RETIRED_RULES`) are read over the same skill
files and over every guide: the package's (``docs/``), its README and its examples', and the report kit's.
The generated ones, ``reference.md`` and ``surface.md``, repeat the code's own descriptions, so a retired rule found there
is mended in the code.
A guide names a retired rule nowhere, the design rationale included: it says what was rejected once and why it is chosen
now, in words that state the rule as it is.

Mutations that turn this file red: a guide saying again that candidates are corrected apart, that the stricter test calls a
gap, or that a late criterion is never demoted, on one line or over two; a guide directory no longer scanned; a skill file writing "cannot tell the two apart", "not separated" or "separated
from zero" anywhere outside the quoted list; the list dropped from the analyst's rule or the editor's; the tag that
replaces them dropped from either; a skill directory added under an example without being scanned.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from pathlib import Path
from typing import Final

from packages.evals.tests.retired_wording_support import RETIRED_RULES, RETIRED_UNDECIDED
from threetears.evals.analysis.report.luck_words import LUCK_TAGS

PACKAGE: Final = Path(__file__).resolve().parents[1]

#: The shipped skill's directory, as the source tree holds it.
SHIPPED: Final = PACKAGE / "src" / "threetears" / "evals" / "analysis" / "analyst" / "skill"

#: Rung 5's frozen control: its recordings are keyed by its digest, so its words stay as recorded.
FROZEN: Final = PACKAGE / "examples" / "5-writer" / "skills" / "control"

#: The statistical verb in any form: "separated", "separates", "separating". "Separate charts" and "separately" are
#: other words.
RETIRED: Final = re.compile(r"\bseparat(?:ed|es|ing|ion)\b", re.IGNORECASE)

#: The one form a skill names the retired wordings in: quoted, as the words never to write.
AVOIDED: Final = '"cannot tell apart", "not separated" or "separated from zero"'

#: The files that name the retired wordings to forbid them: the analyst's rule and the editor's.
NAMING_FILES: Final = ("editor.md", "writing.md")


#: The report kit's guides, which a host building a page reads.
KIT: Final = PACKAGE.parents[1] / "docs" / "eval-report-kit"

#: A sentence of each retired rule as a guide or a skill once said it, one for each pattern in order.
ONCE_SAID: Final = (
    "there is no correction across candidates, and the page says so",
    "### One family per candidate",
    "Each candidate's aspects are one Holm family",
    "Each arm's gains and its drops are each shown wrongly at most 2.5% of the time",
    "the stricter test calls no difference on any reading",
    "read on the same bounded interval a floor reads",
    "how far a candidate may fall below the control there before it is shown worse",
    "A pass-rate size is for the stricter test",
    "The figure is per comparison and uncorrected",
    "it excludes zero exactly when the luck is under 10%",
    "Nothing was tested, so every comparison is a lead",
    "A heading states what a family's intervals hold at together",
    "a criterion set after its readings is disclosed, not demoted",
    "a bar and an aspect page's contrasts do not",
    "a word for it: under 1% is clear, 1–10% likely, over 10% `no clear difference`",
    "a finding carries a tag, 10 points lower (likely)",
    "True, and it is clearly worse, by an amount the margin happens to allow",
    "the line says when it was: `v2 better than v1, decided at 7 cases",
    "A heading states the level each interval is read at",
    "Where no question is asked, every reading is a lead and the control is kept",
    "Code says on page one, once, that a rerun has to confirm any difference",
)


def _skill_files() -> Iterator[Path]:
    """Every Markdown file of every skill the package ships, the frozen control's aside."""
    yield from SHIPPED.rglob("*.md")
    for skills in sorted((PACKAGE / "examples").glob("*/skills")):
        yield from (path for path in skills.rglob("*.md") if FROZEN not in path.parents)


def _guides() -> Iterator[Path]:
    """Every guide that says how a comparison is read, those a generator writes included."""
    yield PACKAGE / "README.md"
    yield from (PACKAGE / "docs").glob("*.md")
    yield from (path for path in (PACKAGE / "examples").rglob("README.md") if FROZEN not in path.parents)
    yield from (KIT / name for name in ("README.md", "GENERATOR.md", "ANALYST.md", "kit/API.md"))


def _rules_in(text: str) -> list[tuple[int, str]]:
    """Each retired rule a text states, with the line it starts on. A sentence runs over line ends, so the lines are
    joined by one space each before it is read, and nothing moves."""
    joined = re.sub(r"\n[ \t]*", lambda end: " " + "\x00" * (len(end.group(0)) - 1), text)
    places = [place for place, mark in enumerate(joined) if mark != "\x00"]
    flat = joined.replace("\x00", "")
    return [
        (text.count("\n", 0, places[found.start()]) + 1, found.group(0))
        for rule in RETIRED_RULES
        for found in re.finditer(rule, flat, re.IGNORECASE)
    ]


def test_no_guide_or_skill_states_a_rule_for_better_and_worse_that_was_retired() -> None:
    hits = [
        f"{path.relative_to(PACKAGE.parents[1])}:{line}: {said!r}"
        for path in sorted({*_guides(), *_skill_files()})
        for line, said in _rules_in(path.read_text(encoding="utf-8"))
    ]
    assert hits == [], (
        "a guide states a retired rule; say what `docs/measuring-soundly.md`, 'When a gap is shown', says now:\n"
        + "\n".join(hits)
    )


def test_each_retired_rule_is_found_as_it_was_once_said_and_across_a_line_end() -> None:
    assert len(ONCE_SAID) == len(RETIRED_RULES), "one sentence for each rule, in the rules' order"
    for rule, said in zip(RETIRED_RULES, ONCE_SAID, strict=True):
        assert re.search(rule, said, re.IGNORECASE), f"{rule} does not find {said!r}"
        wrapped = "A guide.\n\n" + said.replace(" ", "\n  ")
        assert _rules_in(wrapped), f"{said!r} is missed once its lines wrap"
    assert _rules_in("One.\nTwo.\nThere is no correction\nacross candidates.") == [
        (3, "no correction across candidates")
    ]


def test_the_scan_reads_every_guide_and_those_generated_from_the_code() -> None:
    files = {path.relative_to(PACKAGE.parents[1]).as_posix() for path in _guides()}
    read = {f"packages/evals/docs/{name}.md" for name in ("measuring-soundly", "reference", "surface")}
    assert read | {"docs/eval-report-kit/GENERATOR.md"} <= files
    assert all((PACKAGE.parents[1] / path).is_file() for path in files), "a guide the scan names is gone"


def test_no_skill_file_writes_a_retired_wording_outside_the_quoted_list() -> None:
    files = sorted(_skill_files())
    hits = [
        f"{path.relative_to(PACKAGE)}:{number}: {match.group(0)!r}"
        for path in files
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1)
        for pattern in (RETIRED_UNDECIDED, RETIRED)
        for match in pattern.finditer(line.replace(AVOIDED, ""))
    ]
    assert hits == [], (
        "a skill teaches a retired wording; write the direction and its tag, '10 points lower (likely)':\n"
        + ("\n".join(hits))
    )


def test_the_analyst_and_the_editor_each_forbid_the_retired_wordings_and_name_the_tag_that_replaces_them() -> None:
    for name in NAMING_FILES:
        text = (SHIPPED / name).read_text(encoding="utf-8")
        assert AVOIDED in text, f"{SHIPPED.relative_to(PACKAGE)}/{name} does not name the retired wordings to avoid"
        assert "the direction and its tag" in text, f"{SHIPPED.relative_to(PACKAGE)}/{name} names no replacement"
        assert f"({LUCK_TAGS['likely']})" in text, f"{SHIPPED.relative_to(PACKAGE)}/{name} shows no tagged finding"


def test_every_retired_wording_the_list_names_is_one_the_page_refuses() -> None:
    """The quoted list and the page's own pattern are one rule: each wording the skill forbids is refused on a page."""
    for wording in re.findall(r'"([^"]+)"', AVOIDED):
        assert RETIRED_UNDECIDED.search(wording), wording


def test_the_scan_reads_every_skill_directory_and_leaves_out_only_the_frozen_control() -> None:
    files = set(_skill_files())
    assert SHIPPED / "statistics.md" in files
    assert PACKAGE / "examples" / "5-writer" / "skills" / "lead-first.md" in files
    assert not any(FROZEN in path.parents for path in files)
    assert (FROZEN / "statistics.md").is_file(), "the frozen control moved; point FROZEN at it"


def test_the_pattern_reads_the_retired_verb_and_none_of_its_neighbours() -> None:
    for retired in ("not separated", "nothing separates", "Separated from zero", "separating the arms"):
        assert RETIRED.search(retired), retired
    for kept in ("separate charts", "show it separately", "likely worse"):
        assert not RETIRED.search(kept), kept
